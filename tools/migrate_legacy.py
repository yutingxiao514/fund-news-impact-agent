# -*- coding: utf-8 -*-
"""一次性迁移：把旧 assets/report_data.py 的 NEWS_SECTIONS 拆进 db/。

映射关系：
    1 条新闻  -> 1 个 event + N 条 raw（N = 该新闻的 src 来源数）+ 1 张 assessment
    view / risk（若为 high/mid/low 且有 points）原样搬运，level 不做重新计算；
    无 risk 的条目 level 记为 unrated（不假装是 low）。

用法：
    py -3 tools/migrate_legacy.py
    py -3 tools/migrate_legacy.py --dry-run
"""
import argparse, sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT / "tools"), str(ROOT / "assets")]

from common import CATS  # noqa: E402


def build_payload(D):
    events = []
    for si, sec in enumerate(D.NEWS_SECTIONS):
        cat = sec["name"].split("、", 1)[1] if "、" in sec["name"] else sec["name"]
        if cat not in CATS:
            raise SystemExit("!! 未知板块名：%r" % sec["name"])
        for it in sec["items"]:
            srcs = [{"name": s.get("n", "未知"), "url": s.get("u", "")} for s in (it.get("src") or [])]
            risk = it.get("risk") or {}
            events.append({
                "cat": cat,
                "title": it["t"],
                "url": it["u"],
                "summary": it.get("s", ""),
                "date_label": it.get("d", ""),
                "sources": srcs,
                "view": it.get("view") or [],
                "risk": ({"level": risk.get("level"),
                          "points": [p.get("text") if isinstance(p, dict) else p
                                     for p in (risk.get("points") or [])]}
                         if risk.get("level") in ("high", "mid", "low") else None),
                "merge_reason": "legacy 迁移：原 NEWS_SECTIONS 单条（%d 个来源，未做新聚类）" % max(1, len(srcs)),
            })
    return {"date": D.DATE, "window": D.WINDOW, "events": events}


def main():
    ap = argparse.ArgumentParser(description="旧数据迁移进 db")
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args()

    import report_data as D
    payload = build_payload(D)
    print("待迁移事件：%d 条（日期 %s）" % (len(payload["events"]), payload["date"]))
    if a.dry_run:
        for e in payload["events"][:3]:
            print("  样例：", e["cat"], "|", e["title"][:30], "| view=%d" % len(e["view"]))
        return

    from ingest import ingest
    ingest(payload, date=D.DATE, by="agent-legacy")


if __name__ == "__main__":
    main()
