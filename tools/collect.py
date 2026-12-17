# -*- coding: utf-8 -*-
"""采集编排：程序抓取（fetch）+ 搜索 API（Agent 检索通道）→ raw_news → 覆盖矩阵 / 缺口清单。

用法：
    py -3 tools/collect.py                 # 用 config/settings.json，采集今天
    py -3 tools/collect.py --date 2026-12-16 --render
    py -3 tools/collect.py --no-fetch --no-search   # 只重算覆盖矩阵与缺口
"""
import argparse, datetime, json, sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import DB, CATS, read_jsonl, all_days, norm_url, url_hash
import sources as S
import fetch, search
from ingest import ingest_raw


def _hit_any(text, kws):
    return any(k in text for k in kws)


def _black(url, bl):
    low = url.lower()
    return any(b in low for b in bl)


def collect_program(cfg, settings, date):
    """程序抓取通道：只抓 crawl.kind in (list, rss, json_state) 且启用的源。"""
    kws, bl = cfg["keywords"], cfg["blacklist"]
    items, stats = [], {"sources_ok": 0, "sources_fail": [], "candidates": 0}
    for src in cfg["sources"]:
        if not S.source_enabled(src, settings):
            continue
        if (src.get("crawl") or {}).get("kind") not in ("list", "rss", "json_state"):
            continue
        try:
            cands = fetch.fetch_source(src)
            stats["sources_ok"] += 1
        except Exception as e:
            stats["sources_fail"].append({"id": src["id"], "error": str(e)[:120]})
            continue
        for c in cands:
            if _black(c["url"], bl) or not _hit_any(c["title"], kws):
                continue
            items.append({"url": c["url"], "title": c["title"],
                          "summary": c.get("summary") or "",
                          "source": {"name": src["name"], "type": src.get("type", "媒体"),
                                     "stance": src.get("stance", "媒体")},
                          "published": c.get("published") or date})
    stats["candidates"] = len(items)
    return items, stats


def collect_search(cfg, settings, date):
    """搜索 API 通道（Agent 检索的服务化替身）：按 5 标签 query 模板检索。"""
    st = {"configured": search.available(), "queries": 0, "candidates": 0}
    if not search.available() or not settings.get("channels", {}).get("search", True):
        return [], st
    kws, bl = cfg["keywords"], cfg["blacklist"]
    dom2src = {s["domain"]: s for s in cfg["sources"]}
    y, m, d = date.split("-")
    dstr = "%s年%d月%d日" % (y, int(m), int(d))
    days = S.effective_window(settings)  # 窗口口径：未启用定时采集=7天，启用=settings.window_days
    items = []
    for cat, queries in (cfg.get("search_queries") or {}).items():
        for q in queries:
            qq = q.replace("{date}", dstr)
            st["queries"] += 1
            res = search.search(qq, num=5, days=days) or []
            for r in res:
                u = r.get("url") or ""
                if not u or _black(u, bl):
                    continue
                txt = (r.get("title") or "") + " " + (r.get("snippet") or "")
                if not _hit_any(txt, kws):
                    continue
                src = None
                for dom, s in dom2src.items():
                    if dom in u:
                        src = s
                        break
                items.append({"url": u, "title": r.get("title") or "", "summary": r.get("snippet") or "",
                              "source": {"name": src["name"] if src else "搜索结果",
                                         "type": src.get("type", "媒体") if src else "媒体",
                                         "stance": "媒体"},
                              "published": date, "query": qq, "dim": cat})
    st["candidates"] = len(items)
    return items, st


def build_coverage(cfg, settings, date, stats):
    """算 5 标签覆盖矩阵 + 缺口清单，写 db/coverage 与 db/gaps。"""
    events = [e for e in read_jsonl(DB / "events" / (date + ".jsonl")) if not e.get("merged_into")]
    raws = read_jsonl(DB / "raw_news" / (date + ".jsonl"))
    referenced = set()
    for day in all_days("events"):
        for e in read_jsonl(DB / "events" / (day + ".jsonl")):
            referenced.update(e.get("member_raw_ids") or [])

    by_cat = {c: sum(1 for e in events if e.get("cat") == c) for c in CATS}
    tier1 = [s for s in cfg["sources"] if s.get("tier") == 1]
    hit1 = {}
    for s in tier1:
        hit1[s["id"]] = any(s["domain"] in (r.get("url") or "") for r in raws)

    gaps, gi = [], 0
    for c in CATS:
        if by_cat[c] == 0:
            gi += 1
            gaps.append({
                "gap_id": "g-%s-%02d" % (date.replace("-", ""), gi),
                "dim": c, "source": "-",
                "reason": "该标签本期 0 条事件（未采集到或检索无结果）",
                "suggest_query": "对应标签核心来源 + 近3日关键词检索",
                "impact": "该标签评级样本缺失",
                "status": "open",
            })
    for s in tier1:
        if not hit1.get(s["id"]):
            gi += 1
            gaps.append({
                "gap_id": "g-%s-%02d" % (date.replace("-", ""), gi),
                "dim": "多标签", "source": s["domain"],
                "reason": "本期未采集到该一手来源专文",
                "suggest_query": "%s 基金 公告 新规 %s" % (s["name"], date),
                "impact": "一手事实核验不足，可信度下降",
                "status": "open",
            })

    pending = [r["raw_id"] for r in raws if r["raw_id"] not in referenced]
    cov = {
        "date": date,
        "generated_at": datetime.datetime.now().isoformat(timespec="seconds"),
        "window_days": S.effective_window(settings),
        "events_by_cat": by_cat,
        "raw_count": len(raws),
        "raw_pending_analysis": len(pending),
        "tier1_hit": hit1,
        "channels": stats,
        "gaps_count": len(gaps),
    }
    (DB / "coverage").mkdir(parents=True, exist_ok=True)
    (DB / "coverage" / (date + ".json")).write_text(json.dumps(cov, ensure_ascii=False, indent=2), encoding="utf-8")
    (DB / "gaps").mkdir(parents=True, exist_ok=True)
    (DB / "gaps" / (date + ".json")).write_text(
        json.dumps({"date": date, "gaps": gaps, "pending_raw_ids": pending}, ensure_ascii=False, indent=2),
        encoding="utf-8")
    return cov, gaps, pending


def main():
    ap = argparse.ArgumentParser(description="FundNews 采集编排")
    ap.add_argument("--date", default=datetime.date.today().isoformat())
    ap.add_argument("--no-fetch", action="store_true")
    ap.add_argument("--no-search", action="store_true")
    ap.add_argument("--render", action="store_true", help="采集后重渲染报告")
    a = ap.parse_args()

    cfg = S.load_sources()
    settings = S.load_settings()
    ch = settings.get("channels", {})

    stats = {}
    items = []
    if not a.no_fetch and ch.get("program", True):
        it, st = collect_program(cfg, settings, a.date)
        items += it
        stats["program"] = st
    else:
        stats["program"] = {"skipped": True}
    if not a.no_search and ch.get("search", True):
        it, st = collect_search(cfg, settings, a.date)
        items += it
        stats["search"] = st
    else:
        stats["search"] = {"skipped": True}

    n_new, n_skip, ids = ingest_raw(items, date=a.date, by="script")
    stats["ingested_raw"] = n_new
    stats["skipped_dup"] = n_skip

    cov, gaps, pending = build_coverage(cfg, settings, a.date, stats)
    print("采集完成 %s：新增 raw=%d 去重跳过=%d | 待分析 raw=%d | 缺口=%d"
          % (a.date, n_new, n_skip, len(pending), len(gaps)))
    print("  覆盖：%s" % cov["events_by_cat"])
    for g in gaps[:8]:
        print("  GAP %s [%s/%s] %s" % (g["gap_id"], g["dim"], g["source"], g["reason"]))

    if a.render:
        import subprocess
        r = subprocess.run([sys.executable, str(Path(__file__).resolve().parent.parent / "run.py"), "--rebuild"])
        sys.exit(r.returncode)


if __name__ == "__main__":
    main()
