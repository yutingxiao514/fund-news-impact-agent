# -*- coding: utf-8 -*-
"""分析流水线（P3）：对「未入事件」的 raw_news 调 LLM 产出分类 / 观点 / 风险评级（高中低+文字）/ 摘要。

规则：评级只用 high/mid/low + risk_points + basis 文字说明，不用分数；拿不准标 need_review。
未配置 DEEPSEEK_API_KEY 时跳过（不编造）。

用法：
    py -3 tools/analyze.py --date 2026-12-16
    py -3 tools/analyze.py --date 2026-12-16 --limit 5
"""
import argparse, datetime, json, sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path[:0] = [str(HERE), str(ROOT / "server")]

from common import DB, CATS, CAT_CODES, read_jsonl, append_jsonl, next_ids, all_days, url_hash  # noqa: E402
import llm  # noqa: E402

SYSTEM = """你是专业基金从业人员（公募/资管视角），对一条基金相关新闻做结构化分析。
只输出一个 JSON 对象，不要解释、不要 markdown 代码块。字段：
{
 "cat": "宏观政策|市场资金|行业产业|公司主体|海外跨境 之一",
 "title": "不超过40字的标题",
 "summary": "60~150字的事件概括，只陈述原文事实",
 "date_label": "如 12月16日",
 "view": ["观点1", "观点2", "观点3"],
 "risk": null 或 {"level":"high|mid|low","points":["风险点1","风险点2"],"basis":"一句话评级依据"},
 "need_review": false
}
规则：
1. 5 标签唯一：宏观政策=货币财政与全市场制度；市场资金=行情/资金/债市/汇率商品盘面；行业产业=行业供需与行业统计；公司主体=单家公司公告/人事/处罚/产品；海外跨境=海外央行/数据/股市/地缘。
2. view 必须 2~3 句，每句一句话，结论先行：方向判断、核心逻辑、受益/受损方。
3. 风险：有风险才写 risk（level 三档 + 每条一句话的 points + 一句话 basis 文字说明）；无风险写 null，禁止硬凑低风险。
4. 事实必须来自给定原文标题与摘要，不得编造数据或链接；信息不足时 need_review=true 且 risk 可保守。
5. 不使用任何打分、分数、百分比评级。"""


def pending_raws(date):
    raws = read_jsonl(DB / "raw_news" / (date + ".jsonl"))
    ref = set()
    for day in all_days("events"):
        for e in read_jsonl(DB / "events" / (day + ".jsonl")):
            ref.update(e.get("member_raw_ids") or [])
    return [r for r in raws if r["raw_id"] not in ref]


def _existing_ids(kind, prefix):
    out = []
    for day in all_days(kind):
        for r in read_jsonl(DB / kind / (day + ".jsonl")):
            out.append(r.get("event_id") if kind == "events" else r.get("assessment_id"))
    return out


def analyze_one(raw, date):
    user = "来源：%s\n标题：%s\n摘要/片段：%s\n日期：%s" % (
        (raw.get("source") or {}).get("name", "未知"), raw.get("title", ""),
        raw.get("summary", "") or "（无摘要，仅标题）", raw.get("published") or date)
    d = llm.chat_json(SYSTEM, user)
    cat = d.get("cat")
    if cat not in CATS:
        raise ValueError("LLM 返回非法 cat=%r" % cat)
    view = [str(x).strip() for x in (d.get("view") or []) if str(x).strip()]
    if not (2 <= len(view) <= 3):
        raise ValueError("view 需 2~3 句，实际 %d" % len(view))
    risk = d.get("risk")
    level, points, basis = "unrated", [], ""
    if isinstance(risk, dict) and risk.get("level") in ("high", "mid", "low"):
        points = [str(p).strip() for p in (risk.get("points") or []) if str(p).strip()]
        basis = str(risk.get("basis") or "").strip()
        if not points or not basis:
            raise ValueError("有 level 但缺 risk points 或 basis")
        level = risk["level"]

    ev_ids = _existing_ids("events", "ev")
    as_ids = _existing_ids("assessments", "as")
    eid = next_ids("ev", date, ev_ids, 1)[0]
    aid = next_ids("as", date, as_ids, 1)[0]
    today = datetime.date.today().isoformat()
    src = raw.get("source") or {}
    ev = {
        "event_id": eid, "date": date, "cat": cat, "cat_code": CAT_CODES[CATS.index(cat)],
        "section_index": CATS.index(cat),
        "title": d.get("title") or raw.get("title", ""),
        "url": raw.get("url", ""),
        "summary": d.get("summary", ""),
        "date_label": d.get("date_label") or today[5:].replace("-", "月") + "日",
        "member_raw_ids": [raw["raw_id"]],
        "merge_reason": "auto: 单条 raw 独立事件（analyze.py）",
        "series_id": "", "need_review": bool(d.get("need_review", False)),
    }
    asm = {
        "assessment_id": aid, "event_id": eid, "date": date, "level": level,
        "view": view,
        "risk_points": [{"text": p} for p in points],
        "evidence_urls": [raw.get("url", "")],
        "assessor": "agent", "revision": 1,
        "reason": "analyze.py 自动分析（LLM）", "reason_source": "llm",
        "basis": basis, "pattern_key": "",
    }
    append_jsonl(DB / "events" / (date + ".jsonl"), [ev])
    append_jsonl(DB / "assessments" / (date + ".jsonl"), [asm])
    return ev, asm


def main():
    ap = argparse.ArgumentParser(description="待分析 raw → events/assessments（LLM）")
    ap.add_argument("--date", default=datetime.date.today().isoformat())
    ap.add_argument("--limit", type=int, default=30)
    a = ap.parse_args()

    raws = pending_raws(a.date)
    if not raws:
        print("没有待分析的 raw_news（%s）" % a.date)
        return
    if not llm.available():
        print("!! 未配置 DEEPSEEK_API_KEY，跳过自动分析；待分析 raw=%d 条（在 .env 填写后重试）" % len(raws))
        return
    ok = fail = 0
    for r in raws[:a.limit]:
        try:
            ev, asm = analyze_one(r, a.date)
            ok += 1
            print("  OK  %s [%s] %s -> %s" % (asm["assessment_id"], asm["level"], ev["cat"], ev["title"][:28]))
        except Exception as e:
            fail += 1
            print("  FAIL %s: %s" % (r.get("raw_id"), e))
    print("分析完成：成功 %d / 失败 %d / 剩余待分析 %d" % (ok, fail, max(0, len(raws) - ok - fail)))


if __name__ == "__main__":
    main()
