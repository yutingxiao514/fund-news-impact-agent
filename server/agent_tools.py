# -*- coding: utf-8 -*-
"""分析助手工具集（与框架解耦）：带类型注解的纯函数 + 统一调用入口。

供两份实现共用：
  - server/agent.py      legacy：手写 function-calling 循环（AGENT_IMPL=legacy）
  - server/agent_fw.py   framework：Pydantic AI 工具注册（AGENT_IMPL=framework，默认）

工具：list_gaps / search_news / read_page / verify_news / add_raw / reassess / get_event / check_math
约束不变：标题+链接必填、verify 核实、add_raw 写库并分析、reassess 追加 revision+1。
"""
import datetime
import inspect
import json
import sys
from pathlib import Path
from typing import Optional

ROOT = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT / "tools"), str(ROOT / "server")]

from common import DB, CATS, read_jsonl, append_jsonl, next_ids, all_days, url_hash, norm_url  # noqa: E402
import dates  # noqa: E402
import sources as S  # noqa: E402
import llm  # noqa: E402
import search  # noqa: E402
import fetch  # noqa: E402
import verify as V  # noqa: E402
from ingest import ingest_raw  # noqa: E402

LEVELS = ("high", "mid", "low")
MUTATING = {"add_raw", "reassess"}


# ---------------- 内部读取辅助 ----------------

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


# ---------------- 工具实现（入参为普通关键字参数，供框架按签名生成 schema） ----------------

def list_gaps(date: Optional[str] = None) -> dict:
    """列出当期覆盖缺口（哪些标签/来源没采到）与待分析 raw 数量。"""
    date = date or _latest_date()
    p = DB / "gaps" / (date + ".json")
    if not p.exists():
        return {"date": date, "gaps": [], "pending_raw_ids": [], "note": "尚未生成缺口清单，先运行一次采集"}
    d = json.loads(p.read_text(encoding="utf-8"))
    return {"date": date, "gaps": d.get("gaps", []), "pending_raw_ids": d.get("pending_raw_ids", [])}


def search_news(query: str, read_top: int = 2) -> dict:
    """用搜索 API 检索新闻线索（只读，不入库）。read_top 为抓取前 N 条结果的正文片段数（0-3）。"""
    if not search.available():
        return {"error": "未配置搜索 API（.env 的 SEARCH_API_KEY），无法自动检索；请直接让用户提供标题+链接"}
    q = query or ""
    res = search.search(q, num=6) or []
    try:
        top = int(read_top or 0)
    except (TypeError, ValueError):
        top = 2
    for r in res[:max(0, min(3, top))]:
        u = r.get("url") or ""
        if not u:
            continue
        meta = fetch.fetch_page_meta(u, timeout=10, max_chars=900)
        r["page_ok"] = bool(meta.get("ok"))
        r["page_title"] = meta.get("page_title", "")
        r["page_text"] = (meta.get("description", "") + " " + meta.get("text", ""))[:700].strip()
    return {"query": q, "results": res}


def read_page(url: str) -> dict:
    """抓取指定链接的页面标题与正文片段（只读，不入库），用于分析未收录的链接或核实内容。"""
    u = norm_url(url or "")
    if not u.startswith(("http://", "https://")):
        return {"error": "url 不合法"}
    meta = fetch.fetch_page_meta(u, timeout=12, max_chars=1500)
    return {"url": u, "ok": bool(meta.get("ok")), "status": meta.get("status"),
            "page_title": meta.get("page_title", ""), "description": meta.get("description", ""),
            "text": meta.get("text", ""), "published": meta.get("published", ""),
            "error": meta.get("error", "")}


def verify_news(url: str, title: str) -> dict:
    """核实一条新闻是否真实存在：抓取页面比对标题 + 搜索交叉验证；返回 exists=yes/no/uncertain 与理由。"""
    return V.verify_news(url or "", title or "")


def add_raw(url: str, title: str, summary: str = "", source_name: str = "",
            cat: Optional[str] = None, confirm_unverified: bool = False) -> dict:
    """补充新闻入库：调用前须拿到用户提供的「标题+链接」；自动先核实再分析并归入分类板块（可选 cat 指定板块）。
    核实结果 uncertain 且用户明确同意仍要录入时传 confirm_unverified=true（将标记 need_review）。"""
    url = norm_url(url or "")
    title = (title or "").strip()
    if not url or not title:
        return {"written": False,
                "error": "缺少标题或链接：请向用户索要「标题 + 链接」（两者都要），收到后再调用 add_raw"}
    if not url.startswith(("http://", "https://")):
        return {"written": False, "error": "url 不合法（需 http/https）"}
    v = V.verify_news(url, title)
    if v.get("exists") == "no":
        return {"written": False, "verified": False, "verify": v,
                "error": "核实未通过：%s" % v.get("reason", "")}
    if v.get("exists") == "uncertain" and not confirm_unverified:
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
    # 真实发布日期必须在当前窗口内（未启用定时采集=近 7 天；启用=settings.window_days）
    start, end = S.window_range(date, S.effective_window())
    pub_date = v.get("published") or dates.date_from_url(url, date) or ""
    pub_src = v.get("published_src") or ("url" if pub_date else "")
    if not pub_date:
        return {"written": False, "published": "", "window": "%s 至 %s" % (start, end),
                "error": "无法确认该新闻的真实发布日期，未加入本期（当前窗口 %s 至 %s）" % (start, end)}
    if not dates.in_window(pub_date, start, end):
        return {"written": False, "published": pub_date, "window": "%s 至 %s" % (start, end),
                "error": "该新闻真实发布日期为 %s，不在当前窗口 %s 至 %s 内，未加入本期"
                         % (pub_date, start, end)}
    cat_v = cat if cat in CATS else None
    try:
        ingest_raw([{"url": url, "title": title, "summary": summary or "",
                     "source": {"name": source_name or "用户补料", "type": "媒体", "stance": "媒体"},
                     "published": pub_date, "pub_date": pub_date, "pub_date_src": pub_src}],
                   date=date, by="user", notes="对话补料")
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
        res = analyze.analyze_one(raw, date, cat_override=cat_v,
                                  force_review=(v.get("exists") == "uncertain"))
    except Exception as e:
        return {"written": True, "raw_id": raw["raw_id"], "error": "已入库但自动分析失败：%s" % e}
    out = {"written": True, "verified": v.get("exists") == "yes",
           "verify_reason": v.get("reason", ""), "published": pub_date,
           "event_id": res["event_id"], "title": res["title"], "cat": res["cat"],
           "cat_source": ("用户指定" if cat_v else "自动分类"),
           "llm_cat": res.get("llm_cat", ""),
           "level": res["level"], "view": res["view"], "risk_points": res["risk_points"],
           "basis": res.get("basis", ""), "status": res.get("status", "created"),
           "merge_reason": res.get("reason", "")}
    if cat_v and res.get("llm_cat") and res.get("llm_cat") != res.get("cat"):
        out["cat_note"] = "内容自动分类更接近「%s」，已按用户指定放入「%s」" % (res["llm_cat"], res["cat"])
    if res.get("need_review") or v.get("exists") == "uncertain":
        out["need_review"] = True
    return out


def reassess(event_id: str, level: str, basis: str) -> dict:
    """修改某条新闻的风险评级（high/mid/low）与一句话文字依据，追加新版本 revision+1。"""
    ev = _find_event(event_id)
    if not ev:
        return {"error": "未找到事件 %s" % event_id}
    if level not in LEVELS:
        return {"error": "level 只能是 high/mid/low"}
    basis = (basis or "").strip()
    if not basis:
        return {"error": "必须给一句话依据 basis（文字说明）"}
    old = _latest_assessment(ev["event_id"]) or {}
    date = _latest_date()
    ids = [a["assessment_id"] for day in all_days("assessments")
           for a in read_jsonl(DB / "assessments" / (day + ".jsonl"))]
    new = {
        "assessment_id": next_ids("as", date, ids, 1)[0],
        "event_id": ev["event_id"], "date": date, "level": level,
        "view": old.get("view") or [], "risk_points": old.get("risk_points") or [],
        "evidence_urls": old.get("evidence_urls") or [ev.get("url", "")],
        "assessor": "user", "revision": int(old.get("revision", 1)) + 1,
        "reason": "对话中由用户修订评级", "reason_source": "manual",
        "basis": basis, "pattern_key": old.get("pattern_key", ""),
    }
    append_jsonl(DB / "assessments" / (date + ".jsonl"), [new])
    return {"event_id": ev["event_id"], "old_level": old.get("level"), "new_level": level,
            "revision": new["revision"], "basis": basis, "assessment_id": new["assessment_id"]}


def check_math(mode: str = "calc", payload: Optional[dict] = None) -> dict:
    """确定性计算与校验（只读，不入库）。
    mode=calc：计算涨跌幅、基点、分项占比、分项加总对账、汇率折算、情景收益（需 payload 含 changes/shares/reconciliations/fx_conversions/scenarios 等数组）。
    mode=claims：校验证据时点是否晚于 as_of、事件法律状态（rumor/proposed/announced/adopted/effective/superseded/repealed）能否当事实或量化、传导链有无环路或孤立节点、判断“市场已计价”的证据是否齐备。"""
    try:
        import event_claim_engine as E
    except Exception as e:
        return {"error": "计算引擎不可用：%s" % e}
    if not isinstance(payload, dict):
        return {"error": "payload 必须是 JSON 对象"}
    m = (mode or "calc").strip().lower()
    try:
        if m == "claims":
            return E.evaluate_event_claims(payload)
        return E.evaluate_calculations(payload)
    except E.InputError as e:
        return {"error": "输入不合法：%s" % e}
    except Exception as e:
        return {"error": "计算失败：%s" % e}


def get_event(event_id: str) -> dict:
    """查看某个事件的标题、观点、当前评级与依据。"""
    ev = _find_event(event_id)
    if not ev:
        return {"error": "未找到事件 %s" % event_id}
    a = _latest_assessment(ev["event_id"]) or {}
    return {"event_id": ev["event_id"], "title": ev.get("title"), "cat": ev.get("cat"),
            "summary": ev.get("summary"), "view": a.get("view"), "level": a.get("level"),
            "risk_points": a.get("risk_points"), "basis": a.get("basis"), "revision": a.get("revision"),
            "url": ev.get("url")}


# ---------------- 注册与调用入口 ----------------

TOOL_FUNCS = {
    "list_gaps": list_gaps, "search_news": search_news, "read_page": read_page,
    "verify_news": verify_news, "add_raw": add_raw, "reassess": reassess, "get_event": get_event,
    "check_math": check_math,
}


def call_tool(name, args=None):
    """legacy 入口：按 dict 参数调用（按函数签名过滤多余键）。"""
    fn = TOOL_FUNCS.get(name)
    if fn is None:
        return {"error": "未知工具 %s" % name}
    args = args or {}
    sig = inspect.signature(fn)
    kwargs = {k: v for k, v in args.items() if k in sig.parameters}
    return fn(**kwargs)


def is_mutated(name, res):
    """工具调用是否写库：add_raw 需要 written=True；reassess 无 error 即可。"""
    if not isinstance(res, dict) or "error" in res:
        return False
    if name == "add_raw":
        return bool(res.get("written"))
    return name in MUTATING
