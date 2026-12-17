# -*- coding: utf-8 -*-
"""对话智能体：LLM + 工具调用（补料入库 / 检索 / 重评 / 查缺口），全部走既有 db 与工具。"""
import json, sys, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT / "tools"), str(ROOT / "server")]

from common import DB, read_jsonl, append_jsonl, next_ids, all_days, url_hash, norm_url  # noqa: E402
import llm  # noqa: E402
import search  # noqa: E402
from ingest import ingest_raw  # noqa: E402

LEVELS = ("high", "mid", "low")

TOOLS = [
    {"type": "function", "function": {
        "name": "list_gaps",
        "description": "列出当期覆盖缺口（哪些标签/来源没采到）与待分析 raw 数量",
        "parameters": {"type": "object", "properties": {"date": {"type": "string"}}, "required": []}}},
    {"type": "function", "function": {
        "name": "search_news",
        "description": "用搜索 API 检索新闻线索（只返回候选，不入库）；未配置搜索 API 时返回错误说明",
        "parameters": {"type": "object", "properties": {"query": {"type": "string"}}, "required": ["query"]}}},
    {"type": "function", "function": {
        "name": "add_raw",
        "description": "把用户补的新闻（链接+标题+可选摘要）写入 raw_news 并自动做风险分析，返回新事件与评级",
        "parameters": {"type": "object", "properties": {
            "url": {"type": "string"}, "title": {"type": "string"},
            "summary": {"type": "string"}, "source_name": {"type": "string"}},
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


def tool_list_gaps(args):
    date = args.get("date") or _latest_date()
    p = DB / "gaps" / (date + ".json")
    if not p.exists():
        return {"date": date, "gaps": [], "pending_raw_ids": [], "note": "尚未生成缺口清单，先运行一次采集"}
    d = json.loads(p.read_text(encoding="utf-8"))
    return {"date": date, "gaps": d.get("gaps", []), "pending_raw_ids": d.get("pending_raw_ids", [])}


def tool_search_news(args):
    if not search.available():
        return {"error": "未配置搜索 API（.env 的 SEARCH_API_KEY），无法自动检索；请直接贴链接或原文由我入库分析"}
    res = search.search(args["query"], num=5)
    return {"query": args["query"], "results": res or []}


def tool_add_raw(args):
    date = _latest_date()
    url = norm_url(args["url"])
    if not url.startswith("http"):
        return {"error": "url 不合法"}
    n, skipped, ids = ingest_raw([{
        "url": url, "title": args.get("title", ""), "summary": args.get("summary", ""),
        "source": {"name": args.get("source_name") or "用户补料", "type": "媒体", "stance": "媒体"},
        "published": date,
    }], date=date, by="user", notes="对话补料")
    h = url_hash(url)
    raw = None
    for r in read_jsonl(DB / "raw_news" / (date + ".jsonl")):
        if r["url_hash"] == h:
            raw = r
            break
    if raw is None:
        return {"error": "入库后未找到该条 raw"}
    # 若已有事件引用它，直接返回
    for day in all_days("events"):
        for e in read_jsonl(DB / "events" / (day + ".jsonl")):
            if raw["raw_id"] in (e.get("member_raw_ids") or []):
                a = _latest_assessment(e["event_id"]) or {}
                return {"event_id": e["event_id"], "title": e.get("title"), "level": a.get("level"),
                        "note": "该链接已存在，未重复创建"}
    if not llm.available():
        return {"raw_id": raw["raw_id"], "note": "已写入 raw_news；未配置 DEEPSEEK_API_KEY，暂未自动分析"}
    import analyze
    try:
        res = analyze.analyze_one(raw, date)
        return {"event_id": res["event_id"], "title": res["title"], "cat": res["cat"],
                "level": res["level"], "view": res["view"], "risk_points": res["risk_points"],
                "basis": res.get("basis", ""), "status": res.get("status", "created"),
                "merge_reason": res.get("reason", ""), "new_raw": n}
    except Exception as e:
        return {"raw_id": raw["raw_id"], "error": "已入库但自动分析失败：%s" % e}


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


HANDLERS = {"list_gaps": tool_list_gaps, "search_news": tool_search_news, "add_raw": tool_add_raw,
            "reassess": tool_reassess, "get_event": tool_get_event}
MUTATING = {"add_raw", "reassess"}

SYSTEM = """你是 FundNews 的基金新闻分析助手（专业基金从业人员视角，面向投研/合规/产品/运营）。
能力与边界：
- 只用工具与库内数据回答，不编造新闻、数据、链接；无搜索结果就如实说未找到。
- 风险评级只有三档 high/mid/low + 风险点文字 + 一句话依据（basis），不使用任何分数或评分卡。
- 用户补新闻：用 add_raw（需要 url 和 title；有摘要一并给）；补完告知新增事件的评级与观点。
- 用户改评级：用 reassess（必须给 level 和 basis）；告知旧档位与新档位。
- 用户问漏了什么：用 list_gaps 展示缺口；问某条详情：用 get_event。
- 回复简洁中文，先给结论，再列要点，不超过 6 行。"""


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
    for _ in range(4):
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
            if fn in MUTATING and "error" not in res:
                mutated = True
            actions.append({"tool": fn, "args": args, "result": res})
            msgs.append({"role": "tool", "tool_call_id": tc.get("id", fn),
                         "content": json.dumps(res, ensure_ascii=False)[:1800]})
    return {"reply": "已执行多步操作，请查看结果；如需继续请直接说。", "mutated": mutated, "actions": actions}
