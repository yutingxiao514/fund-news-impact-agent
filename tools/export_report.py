# -*- coding: utf-8 -*-
"""从 db/ 导出渲染视图 assets/report_data_generated.py。

原则：库是真相源，报告是视图。本脚本只读 db 事件/评级，只写导出视图与 db/meta.json。

窗口口径（与 tools/sources.effective_window 一致）：
    未启用定时采集 → 默认近 7 天（含今天）；启用定时采集 → 按 settings.window_days。
事件纳入条件（严格）：事件真实发布日期 pub_date 落在 [start, end] 窗口内。
    pub_date 为空（日期无法确认）或不在窗口内的，不展示（页面只呈现真实发生日在窗口内的新闻）。

用法：
    py -3 tools/export_report.py                        # 今天为窗口终点，天数按设置
    py -3 tools/export_report.py --date 2026-12-17 --window-days 7
"""
import argparse, datetime, json, sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "assets"))
from common import (DB, ASSETS, SECTION_NAMES, read_jsonl, all_days,
                    load_meta, save_meta, py_literal)
import sources as S
import dates
from kg import build_kg_views

LEVELS = ("high", "mid", "low")


def load_raw_index():
    """全量载入 raw_news：返回 (raw_id->记录, raw_id->所在日期分片)。"""
    raws, day_of = {}, {}
    for day in all_days("raw_news"):
        for r in read_jsonl(DB / "raw_news" / (day + ".jsonl")):
            raws[r["raw_id"]] = r
            day_of[r["raw_id"]] = day
    return raws, day_of


def load_events_in_window(start, end, day_of=None):
    """窗口内事件（严格按真实发布日期）：event.pub_date ∈ [start, end] 才纳入；
    无 pub_date（日期未核实）或窗口外的一律不展示。返回 (事件列表, 剔除统计)。"""
    out, excluded = [], {"out_of_window": 0, "no_date": 0}
    for day in all_days("events"):
        for e in read_jsonl(DB / "events" / (day + ".jsonl")):
            if e.get("merged_into"):
                continue  # 已被并入其他事件的重复条目，不出现在报告
            pd = e.get("pub_date") or ""
            if not pd:
                excluded["no_date"] += 1
                continue
            if dates.in_window(pd, start, end):
                out.append(e)
            else:
                excluded["out_of_window"] += 1
    return out, excluded


def latest_assessments(event_ids=None):
    """每个 event 取 revision 最大的评估（未被 superseded 覆盖），跨全部日期。"""
    best = {}
    for day in all_days("assessments"):
        for a in read_jsonl(DB / "assessments" / (day + ".jsonl")):
            if event_ids is not None and a.get("event_id") not in event_ids:
                continue
            if a.get("superseded_by"):
                continue
            cur = best.get(a["event_id"])
            if cur is None or a.get("revision", 1) >= cur.get("revision", 1):
                best[a["event_id"]] = a
    return best


def _related_links(a):
    """取关联推演实际引用到的相关新闻，供页面在风险板块后以链接展示。"""
    corr = a.get("correlation") or {}
    rel_map = {r.get("event_id"): r for r in (corr.get("related") or []) if r.get("event_id")}
    used_ids = []
    for x in (corr.get("related_used") or []):
        eid = x.get("event_id") if isinstance(x, dict) else None
        if eid and eid in rel_map and eid not in used_ids:
            used_ids.append(eid)
    out = []
    for eid in used_ids:
        r = rel_map[eid]
        out.append({
            "event_id": eid,
            "title": r.get("title") or "",
            "date": dates.format_label(r.get("pub_date") or ""),
            "cat": r.get("cat") or "",
            "url": r.get("url") or "",
        })
    return out


def build_sections(start, end, corr_test=None):
    raws, day_of = load_raw_index()
    events, excluded = load_events_in_window(start, end, day_of)
    asmt = latest_assessments({e["event_id"] for e in events})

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
                  "s": e.get("summary", ""), "src": src,
                  "d": dates.format_label(e.get("pub_date"))}
            if e.get("tags"):
                it["tags"] = list(e["tags"])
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
            if not corr_test or e["event_id"] == corr_test:
                rel_links = _related_links(a)
                if rel_links:
                    it["related_news"] = rel_links
            items.append(it)
        sections.append({"name": SECTION_NAMES[si] if si < len(SECTION_NAMES) else "板块%d" % si,
                         "items": items})

    missing = [s["name"] for s in sections if not s["items"]]
    if missing:
        print("!! 警告：以下板块在窗口内无事件，页面导航会缺项：%s" % "、".join(missing))
    return sections, excluded


def load_weekly(end):
    """读取首页本周新闻全景（不存在或损坏时返回空对象，页面降级展示）。"""
    p = DB / "weekly" / (end + ".json")
    if not p.exists():
        return {}
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return {}
    return data if isinstance(data, dict) else {}


def main():
    ap = argparse.ArgumentParser(description="db -> report_data_generated.py")
    ap.add_argument("--date", help="窗口终点日期 YYYY-MM-DD（默认今天）")
    ap.add_argument("--window-days", type=int, help="窗口天数（默认按 settings：未启用定时采集=7）")
    ap.add_argument("--out", default=str(ASSETS / "report_data_generated.py"))
    ap.add_argument("--corr-test", default="", help="仅对指定 event_id 输出相关新闻链接（单条测试；不传则全部输出）")
    a = ap.parse_args()

    settings = S.load_settings()
    target = a.date or datetime.date.today().isoformat()
    days = int(a.window_days) if a.window_days else S.effective_window(settings)
    days = max(1, min(30, days))
    start, end = S.window_range(target, days)
    window_label = "%s 至 %s" % (start, end)

    sections, excluded = build_sections(start, end, corr_test=(a.corr_test or None))
    n_news = sum(len(s["items"]) for s in sections)
    if n_news == 0:
        raise SystemExit("!! 窗口 %s（%d 天）内没有任何事件，拒绝生成空视图" % (window_label, days))

    try:
        import analysis_data as A
        impact_n = len(A.IMPACT_SECTIONS)
        hist_n = len(A.HISTORY_SECTIONS)
        # institutions 口径为「机构观点条数」= 各机构组 views 之和（非组数）
        inst_n = sum(len(g.get("views", [])) for g in A.INST_SECTIONS)
    except Exception:
        impact_n = hist_n = inst_n = 0

    weekly = load_weekly(end)
    # 知识图谱视图：按栏目名生成（不随首页时间窗裁剪，取新闻库内该栏目全部事件）
    kg_views = build_kg_views()

    body = []
    body.append("# -*- coding: utf-8 -*-")
    body.append("# 本文件由 tools/export_report.py 从 db/ 自动生成，请勿手改；")
    body.append("# 要改内容请改 db/ 或 analysis_data.py，然后运行 run.py --rebuild。")
    body.append("from analysis_data import (IMPACT_SECTIONS, HISTORY_SECTIONS, INST_SECTIONS,")
    body.append("                           METHOD_LIST, INST_NOTES)")
    body.append("")
    body.append(py_literal("NEWS_SECTIONS", sections))
    body.append(py_literal("WEEKLY_MARKET", weekly))
    body.append(py_literal("KG_VIEWS", kg_views))
    body.append('REFRESH_STATS = {"news": %d, "institutions": %d, "impacts": %d, "histories": %d}'
                % (n_news, inst_n, impact_n, hist_n))
    body.append("")
    body.append('DATE = %r' % end)
    body.append('WINDOW = %r' % window_label)
    body.append('WINDOW_DAYS = %d' % days)
    body.append('WINDOW_START = %r' % start)
    body.append('WINDOW_END = %r' % end)
    body.append("")

    out = Path(a.out)
    out.write_text("\n".join(body), encoding="utf-8")

    # 同步 db/meta.json：其他脚本/接口（/api/ping 等）从这里读最近日期与窗口
    meta = load_meta()
    meta.update({
        "date": end,
        "window": window_label,
        "window_days": days,
        "window_start": start,
        "window_end": end,
        "updated_at": datetime.datetime.now().isoformat(timespec="seconds"),
    })
    save_meta(meta)

    print("已生成视图：%s（窗口 %s，%d 天；news=%d sections=%d；剔除 窗口外=%d 日期未核实=%d；本周全景=%s）"
          % (out, window_label, days, n_news, len(sections),
             excluded.get("out_of_window", 0), excluded.get("no_date", 0),
             "有" if weekly.get("summary") else "无"))


if __name__ == "__main__":
    main()
