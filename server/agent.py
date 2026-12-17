# -*- coding: utf-8 -*-
"""对话智能体：LLM + 工具调用（查未收录新闻 / 核实并补料入库 / 改评级 / 查缺口），全部走既有 db 与工具。

两条主流程：
  ① 分析网页未收录的新闻/事件：search_news（可抓正文）+ read_page → LLM 给出事实/分类/观点/风险评级(高中低+依据)/来源；
     只读库、不入库，并问用户是否补充。
  ② 用户要求补充新闻：必须有「标题 + 链接」→ verify_news 核实（抓页面 + 搜索交叉验证）→
     通过后 add_raw 写入并分析 → 自动归入 5 标签板块（用户指定板块则按用户，不符时提示）。
     exists=no 拒绝；uncertain 默认不入，用户二次确认后 confirm_unverified=true 才入并标 need_review。
"""
import json, sys, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT / "tools"), str(ROOT / "server")]

from common import DB, CATS, read_jsonl, append_jsonl, next_ids, all_days, url_hash, norm_url  # noqa: E402
import llm  # noqa: E402
import search  # noqa: E402
import fetch  # noqa: E402
import verify as V  # noqa: E402
from ingest import ingest_raw  # noqa: E402

LEVELS = ("high", "mid", "low")

TOOLS = [
    {"type": "function", "function": {
        "name": "list_gaps",
        "description": "列出当期覆盖缺口（哪些标签/来源没采到）与待分析 raw 数量",
        "parameters": {"type": "object", "properties": {"date": {"type": "string"}}, "required": []}}},
    {"type": "function", "function": {
        "name": "search_news",
        "description": "用搜索 API 检索新闻线索（可抓前 N 条正文用于分析；只读，不入库）",
        "parameters": {"type": "object", "properties": {
            "query": {"type": "string"},
            "read_top": {"type": "integer", "description": "抓取前 N 条结果的正文片段（0-3，默认 2）"}},
            "required": ["query"]}}},
    {"type": "function", "function": {
        "name": "read_page",
        "description": "抓取指定链接的页面标题与正文片段（只读，不入库），用于分析未收录的链接或核实内容",
        "parameters": {"type": "object", "properties": {"url": {"type": "string"}}, "required": ["url"]}}},
    {"type": "function", "function": {
        "name": "verify_news",
        "description": "核实一条新闻是否真实存在：抓取页面比对标题 + 搜索交叉验证；返回 exists=yes/no/uncertain 与理由",
        "parameters": {"type": "object", "properties": {
            "url": {"type": "string"}, "title": {"type": "string"}}, "required": ["url", "title"]}}},
    {"type": "function", "function": {
        "name": "add_raw",
        "description": "补充新闻入库：必须先核实；调用前须拿到用户提供的「标题+链接」。自动分析并归入分类板块（可选 cat 指定板块）；未核实需用户确认时传 confirm_unverified=true",
        "parameters": {"type": "object", "properties": {
            "url": {"type": "string"}, "title": {"type": "string"},
            "summary": {"type": "string"}, "source_name": {"type": "string"},
            "cat": {"type": "string", "enum": ["宏观政策", "市场资金", "行业产业", "公司主体", "海外跨境"],
                    "description": "用户明确指定分类板块时才传；未指定不传，由系统自动分类"},
            "confirm_unverified": {"type": "boolean",
                                   "description": "仅当核实结果为 uncertain 且用户明确同意仍要录入时传 true"}},
            "required": ["url", "title"]}}},
    {"type": "function", "function": {
        "name": "reassess",
        "description": "修改某条新闻的风险评级（high/mid/low）与一句话文字依据，追加新版本 revision+1",
        "parameters": {"type": "object", "properties": {
            "event_id": {"type": "string"}, "level": {"type": "string", "enum": ["high", "mid", "low"]},
            "basis": {"type": "string"}}, "required": ["event_id", "level", "basis"]}}},
    {"type": "function", "function": {
        "name": "get_event",
        "description": "查看某个事件的标题、观点、当前评级与依据",
        "parameters": {"type": "object", "properties": {"event_id": {"type": "string"}}, "required": ["event_id"]}}},
]


def _latest_date():
    try:
        d = json.loads((DB / "meta.json").read_text(encoding="utf-8")).get("date")
        if d:
            return d
    except Exception:
        pass
    days = all_days("events")
    return days[-1] if days else datetime.date.today().isoformat()


def _latest_assessment(event_id):
    best = None
    for day in all_days("assessments"):
        for a in read_jsonl(DB / "assessments" / (day + ".jsonl")):
            if a["event_id"] != event_id:
                continue
            if best is None or a.get("revision", 1) >= best.get("revision", 1):
                best = a
    return best


def _find_event(event_id):
    for day in all_days("events"):
        for e in read_jsonl(DB / "events" / (day + ".jsonl")):
            if e["event_id"] == event_id:
                return e
    return None


def _find_raw_by_hash(h):
    for day in all_days("raw_news"):
        for r in read_jsonl(DB / "raw_news" / (day + ".jsonl")):
            if r.get("url_hash") == h:
                return r
    return None


def _event_of_raw(raw_id):
    for day in all_days("events"):
        for e in read_jsonl(DB / "events" / (day + ".jsonl")):
            if raw_id in (e.get("member_raw_ids") or []):
                return e
    return None


def tool_list_gaps(args):
    date = args.get("date") or _latest_date()
    p = DB / "gaps" / (date + ".json")
    if not p.exists():
        return {"date": date, "gaps": [], "pending_raw_ids": [], "note": "尚未生成缺口清单，先运行一次采集"}
    d = json.loads(p.read_text(encoding="utf-8"))
    return {"date": date, "gaps": d.get("gaps", []), "pending_raw_ids": d.get("pending_raw_ids", [])}


def tool_search_news(args):
    if not search.available():
        return {"error": "未配置搜索 API（.env 的 SEARCH_API_KEY），无法自动检索；请直接让用户提供标题+链接"}
    q = args.get("query", "")
    res = search.search(q, num=6) or []
    try:
        read_top = int(args.get("read_top", 2) or 0)
    except Exception:
        read_top = 2
    for r in res[:max(0, min(3, read_top))]:
        u = r.get("url") or ""
        if not u:
            continue
        meta = fetch.fetch_page_meta(u, timeout=10, max_chars=900)
        r["page_ok"] = bool(meta.get("ok"))
        r["page_title"] = meta.get("page_title", "")
        r["page_text"] = (meta.get("description", "") + " " + meta.get("text", ""))[:700].strip()
    return {"query": q, "results": res}


def tool_read_page(args):
    u = norm_url(args.get("url") or "")
    if not u.startswith(("http://", "https://")):
        return {"error": "url 不合法"}
    meta = fetch.fetch_page_meta(u, timeout=12, max_chars=1500)
    return {"url": u, "ok": bool(meta.get("ok")), "status": meta.get("status"),
            "page_title": meta.get("page_title", ""), "description": meta.get("description", ""),
            "text": meta.get("text", ""), "error": meta.get("error", "")}


def tool_verify_news(args):
    return V.verify_news(args.get("url") or "", args.get("title") or "")


def tool_add_raw(args):
    url = norm_url(args.get("url") or "")
    title = (args.get("title") or "").strip()
    if not url or not title:
        return {"written": False,
                "error": "缺少标题或链接：请向用户索要「标题 + 链接」（两者都要），收到后再调用 add_raw"}
    if not url.startswith(("http://", "https://")):
        return {"written": False, "error": "url 不合法（需 http/https）"}
    v = V.verify_news(url, title)
    if v.get("exists") == "no":
        return {"written": False, "verified": False, "verify": v,
                "error": "核实未通过：%s" % v.get("reason", "")}
    if v.get("exists") == "uncertain" and not args.get("confirm_unverified"):
        return {"written": False, "verified": False, "need_confirm": True, "verify": v,
                "message": "无法核实这条新闻：%s。请告知用户，询问是否仍要录入；"
                           "用户明确同意后再以 confirm_unverified=true 重新调用 add_raw（将标记 need_review 待复核）。"
                           % v.get("reason", "")}

    h = url_hash(url)
    existed = _find_raw_by_hash(h)
    if existed:
        e = _event_of_raw(existed["raw_id"])
        if e:
            a = _latest_assessment(e["event_id"]) or {}
            return {"written": False, "already_exists": True, "event_id": e["event_id"],
                    "cat": e.get("cat"), "title": e.get("title"), "level": a.get("level"),
                    "message": "该链接已收录，无需重复添加"}

    date = _latest_date()
    cat = args.get("cat") if args.get("cat") in CATS else None
    try:
        ingest_raw([{"url": url, "title": title, "summary": args.get("summary", ""),
                     "source": {"name": args.get("source_name") or "用户补料", "type": "媒体", "stance": "媒体"},
                     "published": date}], date=date, by="user", notes="对话补料")
    except Exception as e:
        return {"written": False, "error": "写入 raw_news 失败：%s" % e}
    raw = _find_raw_by_hash(h)
    if not raw:
        return {"written": False, "error": "入库后未找到该条 raw"}
    if not llm.available():
        return {"written": True, "raw_id": raw["raw_id"],
                "note": "已写入 raw_news；未配置 DEEPSEEK_API_KEY，暂未自动分析"}
    import analyze
    try:
        res = analyze.analyze_one(raw, date, cat_override=cat,
                                  force_review=(v.get("exists") == "uncertain"))
    except Exception as e:
        return {"written": True, "raw_id": raw["raw_id"], "error": "已入库但自动分析失败：%s" % e}
    out = {"written": True, "verified": v.get("exists") == "yes",
           "verify_reason": v.get("reason", ""),
           "event_id": res["event_id"], "title": res["title"], "cat": res["cat"],
           "cat_source": ("用户指定" if cat else "自动分类"),
           "llm_cat": res.get("llm_cat", ""),
           "level": res["level"], "view": res["view"], "risk_points": res["risk_points"],
           "basis": res.get("basis", ""), "status": res.get("status", "created"),
           "merge_reason": res.get("reason", "")}
    if cat and res.get("llm_cat") and res.get("llm_cat") != res.get("cat"):
        out["cat_note"] = "内容自动分类更接近「%s」，已按用户指定放入「%s」" % (res["llm_cat"], res["cat"])
    if res.get("need_review") or v.get("exists") == "uncertain":
        out["need_review"] = True
    return out


def tool_reassess(args):
    ev = _find_event(args["event_id"])
    if not ev:
        return {"error": "未找到事件 %s" % args["event_id"]}
    lv = args.get("level")
    if lv not in LEVELS:
        return {"error": "level 只能是 high/mid/low"}
    basis = (args.get("basis") or "").strip()
    if not basis:
        return {"error": "必须给一句话依据 basis（文字说明）"}
    old = _latest_assessment(ev["event_id"]) or {}
    date = _latest_date()
    ids = [a["assessment_id"] for day in all_days("assessments")
           for a in read_jsonl(DB / "assessments" / (day + ".jsonl"))]
    new = {
        "assessment_id": next_ids("as", date, ids, 1)[0],
        "event_id": ev["event_id"], "date": date, "level": lv,
        "view": old.get("view") or [], "risk_points": old.get("risk_points") or [],
        "evidence_urls": old.get("evidence_urls") or [ev.get("url", "")],
        "assessor": "user", "revision": int(old.get("revision", 1)) + 1,
        "reason": "对话中由用户修订评级", "reason_source": "manual",
        "basis": basis, "pattern_key": old.get("pattern_key", ""),
    }
    append_jsonl(DB / "assessments" / (date + ".jsonl"), [new])
    return {"event_id": ev["event_id"], "old_level": old.get("level"), "new_level": lv,
            "revision": new["revision"], "basis": basis, "assessment_id": new["assessment_id"]}


def tool_get_event(args):
    ev = _find_event(args["event_id"])
    if not ev:
        return {"error": "未找到事件 %s" % args["event_id"]}
    a = _latest_assessment(ev["event_id"]) or {}
    return {"event_id": ev["event_id"], "title": ev.get("title"), "cat": ev.get("cat"),
            "summary": ev.get("summary"), "view": a.get("view"), "level": a.get("level"),
            "risk_points": a.get("risk_points"), "basis": a.get("basis"), "revision": a.get("revision"),
            "url": ev.get("url")}


HANDLERS = {"list_gaps": tool_list_gaps, "search_news": tool_search_news,
            "read_page": tool_read_page, "verify_news": tool_verify_news,
            "add_raw": tool_add_raw, "reassess": tool_reassess, "get_event": tool_get_event}
MUTATING = {"add_raw", "reassess"}

SYSTEM = """你是 FundNews 的基金新闻分析助手（专业基金从业人员视角，面向投研/合规/产品/运营）。
能力与边界：
- 只用工具与库内数据回答，不编造新闻、数据、链接；无依据就如实说未找到。
- 风险评级只有三档 high/mid/low + 风险点文字 + 一句话依据（basis），不使用任何分数或评分卡。

【场景一：用户问网页没收录的新闻 / 事件】
1. 先用 search_news(query, read_top=2) 检索；必要时用 read_page(url) 读取指定链接正文。
2. 有依据才分析，回复必须包含：事实要点、归属的 5 标签之一、观点 2~3 句、风险评级（high/mid/low，附风险点与 basis）、来源链接。
3. 必须明确标注「未在当前页面/未入库」；这一场景不要调用 add_raw。
4. 结尾询问：是否要把这条补充进本期？补充需要用户提供「标题 + 链接」。
5. 搜不到或打不开就如实说明，不编造。

【场景二：用户明确说要补充新闻】
1. 必须拿到用户提供的「标题 + 链接」，缺任何一个就追问，不得自行编造标题或链接。
2. 先调用 verify_news(url, title) 核实：
   - exists=yes → 调用 add_raw 写入并分析；
   - exists=no → 告知原因（打不开/标题不符/黑名单），不写入，请用户更换链接；
   - exists=uncertain → 告知「无法核实」并询问是否仍要录入；用户明确同意后才调用 add_raw(confirm_unverified=true)（将标记 need_review 待复核）。
3. 分类板块：用户指定了板块（宏观政策/市场资金/行业产业/公司主体/海外跨境）就传 cat；若与内容明显不符，先提醒用户，用户坚持再传；未指定则不传 cat，由系统自动分类。
4. 补充成功后回复：已加入哪个板块、标题、评级与依据、来源；若结果有 cat_note 一并说明。
5. 用户改评级：用 reassess（必须给 level 和 basis），告知旧档位与新档位。
6. 用户问漏了什么：用 list_gaps；问某条详情：用 get_event。
回复简洁中文，先给结论，再列要点，不超过 8 行。"""


def run_chat(message, event_id=None, history=None):
    """执行一轮对话；返回 {reply, mutated, actions}。未配置 LLM 时给引导语。"""
    if not llm.available():
        return {"reply": "未配置 DEEPSEEK_API_KEY，无法启用对话分析。请把 .env 里 DEEPSEEK_API_KEY 填好后重启服务；"
                         "当前仍可查看报告与使用页面上的采集设置。", "mutated": False, "actions": []}
    date = _latest_date()
    msgs = [{"role": "system", "content": SYSTEM + "\n当前最新数据日期：%s。" % date}]
    for m in (history or [])[-8:]:
        if m.get("role") in ("user", "assistant"):
            msgs.append({"role": m["role"], "content": m.get("content", "")})
    ctx = ""
    if event_id:
        ev = _find_event(event_id)
        if ev:
            a = _latest_assessment(event_id) or {}
            ctx = ("（用户当前正在看事件 %s：《%s》，当前评级 %s，依据：%s）"
                   % (event_id, ev.get("title", "")[:40], a.get("level"), a.get("basis", "")))
    msgs.append({"role": "user", "content": (message + "\n" + ctx).strip()})

    mutated, actions = False, []
    for _ in range(6):
        msg = llm.chat(msgs, tools=TOOLS)
        tcs = msg.get("tool_calls") or []
        if not tcs:
            return {"reply": (msg.get("content") or "").strip(), "mutated": mutated, "actions": actions}
        msgs.append({"role": "assistant", "content": msg.get("content") or "", "tool_calls": tcs})
        for tc in tcs:
            fn = (tc.get("function") or {}).get("name")
            try:
                args = json.loads((tc.get("function") or {}).get("arguments") or "{}")
            except Exception:
                args = {}
            try:
                res = HANDLERS[fn](args) if fn in HANDLERS else {"error": "未知工具 %s" % fn}
            except Exception as e:
                res = {"error": str(e)}
            if fn in MUTATING and "error" not in res and res.get("written", True):
                mutated = True
            actions.append({"tool": fn, "args": args, "result": res})
            msgs.append({"role": "tool", "tool_call_id": tc.get("id", fn),
                         "content": json.dumps(res, ensure_ascii=False)[:6000]})
    return {"reply": "已执行多步操作，请查看结果；如需继续请直接说。", "mutated": mutated, "actions": actions}
