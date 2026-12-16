# -*- coding: utf-8 -*-
"""从 db/ 导出渲染视图 assets/report_data_generated.py。

原则：库是真相源，报告是视图。本脚本只读 db，不改库。

用法：
    py -3 tools/export_report.py                 # 导出库中全部日期
    py -3 tools/export_report.py --date 2026-12-16
"""
import argparse, sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "assets"))
from common import (DB, ASSETS, SECTION_NAMES, read_jsonl, all_days,
                    load_meta, py_literal)

LEVELS = ("high", "mid", "low")


def load_all(kind, only_date=None):
    out = []
    for day in all_days(kind):
        if only_date and day != only_date:
            continue
        out += read_jsonl(DB / kind / (day + ".jsonl"))
    return out


def latest_assessments(only_date=None):
    """每个 event 取 revision 最大的评估（未被 superseded 覆盖）。"""
    best = {}
    for a in load_all("assessments", only_date):
        if a.get("superseded_by"):
            continue
        cur = best.get(a["event_id"])
        if cur is None or a.get("revision", 1) >= cur.get("revision", 1):
            best[a["event_id"]] = a
    return best


def build_sections(only_date=None):
    events = load_all("events", only_date)
    raws = {r["raw_id"]: r for r in load_all("raw_news", only_date)}
    asmt = latest_assessments(only_date)

    buckets = {i: [] for i in range(len(SECTION_NAMES))}
    for e in events:
        si = int(e.get("section_index", 0))
        buckets.setdefault(si, []).append(e)

    sections = []
    for si in sorted(buckets):
        items = []
        for e in buckets[si]:
            a = asmt.get(e["event_id"]) or {}
            src = []
            for rid in e.get("member_raw_ids", []):
                r = raws.get(rid)
                if r:
                    src.append({"n": (r.get("source") or {}).get("name") or "未知", "u": r["url"]})
            if not src:
                src = [{"n": "原文", "u": e.get("url", "")}]
            it = {"t": e.get("title", ""), "u": e.get("url", ""),
                  "s": e.get("summary", ""), "src": src, "d": e.get("date_label", "")}
            if a.get("view"):
                it["view"] = list(a["view"])
            if a.get("level") in LEVELS and a.get("risk_points"):
                risk = {"level": a["level"], "points": list(a["risk_points"])}
                if a.get("basis"):
                    risk["basis"] = a["basis"]
                if a.get("revision"):
                    risk["revision"] = a["revision"]
                if a.get("pattern_key"):
                    risk["pattern_key"] = a["pattern_key"]
                it["risk"] = risk
            items.append(it)
        sections.append({"name": SECTION_NAMES[si] if si < len(SECTION_NAMES) else "板块%d" % si,
                         "items": items})

    missing = [s["name"] for s in sections if not s["items"]]
    if missing:
        print("!! 警告：以下板块无事件，页面导航会缺项：%s" % "、".join(missing))
    return sections


def main():
    ap = argparse.ArgumentParser(description="db -> report_data_generated.py")
    ap.add_argument("--date", help="只导出某一天（默认全部）")
    ap.add_argument("--out", default=str(ASSETS / "report_data_generated.py"))
    a = ap.parse_args()

    sections = build_sections(a.date)
    if not sections:
        raise SystemExit("!! 库中没有任何事件，拒绝生成空视图")

    meta = load_meta()
    date = a.date or meta.get("date") or ""
    window = meta.get("window") or ""

    try:
        import analysis_data as A
        impact_n = len(A.IMPACT_SECTIONS)
        hist_n = len(A.HISTORY_SECTIONS)
        # institutions 口径为「机构观点条数」= 各机构组 views 之和（非组数）
        inst_n = sum(len(g.get("views", [])) for g in A.INST_SECTIONS)
    except Exception:
        impact_n = hist_n = inst_n = 0

    n_news = sum(len(s["items"]) for s in sections)
    body = []
    body.append("# -*- coding: utf-8 -*-")
    body.append("# 本文件由 tools/export_report.py 从 db/ 自动生成，请勿手改；")
    body.append("# 要改内容请改 db/ 或 analysis_data.py，然后运行 run.py --rebuild。")
    body.append("from analysis_data import (IMPACT_SECTIONS, HISTORY_SECTIONS, INST_SECTIONS,")
    body.append("                           METHOD_LIST, INST_NOTES)")
    body.append("")
    body.append(py_literal("NEWS_SECTIONS", sections))
    body.append('REFRESH_STATS = {"news": %d, "institutions": %d, "impacts": %d, "histories": %d}'
                % (n_news, inst_n, impact_n, hist_n))
    body.append("")
    body.append('DATE = %r' % date)
    body.append('WINDOW = %r' % window)
    body.append("")

    out = Path(a.out)
    out.write_text("\n".join(body), encoding="utf-8")
    print("已生成视图：%s（news=%d sections=%d）" % (out, n_news, len(sections)))


if __name__ == "__main__":
    main()
