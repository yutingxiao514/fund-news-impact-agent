# -*- coding: utf-8 -*-
"""存量数据回填真实发布日期 pub_date：raw_news 逐条解析，events 回填并重算 date_label。

解析优先级：
  1) raw.pub_date 已有 → 保留
  2) raw.published 可信文本（不等于采集日、可解析出具体日；或 json_state/rss 源自带的发布时间）
  3) URL 路径日期（/2026-10-12/、/20261012/ 等）
  4) --fetch-pages：抓页面 meta / JSON-LD 的发布日期
  5) 仍无 → pub_date=None（日期未核实，页面不展示）

用法：
  py -3 tools/backfill_dates.py                        # dry-run 预览（不写库）
  py -3 tools/backfill_dates.py --fetch-pages          # 预览并联网抓页面补日期
  py -3 tools/backfill_dates.py --fetch-pages --apply  # 落库（之后 run.py --rebuild）
"""
import argparse, datetime, json, sys, tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from common import DB, all_days, read_jsonl  # noqa: E402
import dates  # noqa: E402
import fetch  # noqa: E402
import sources as S  # noqa: E402

CACHE = Path(tempfile.gettempdir()) / "fundnews_backfill_dates_cache.json"


def _load_cache():
    try:
        return json.loads(CACHE.read_text(encoding="utf-8"))
    except Exception:
        return {}


def _save_cache(c):
    try:
        CACHE.write_text(json.dumps(c, ensure_ascii=False), encoding="utf-8")
    except Exception:
        pass


def _feed_domains():
    try:
        cfg = S.load_sources()
    except Exception:
        return []
    return [s["domain"] for s in cfg.get("sources", [])
            if (s.get("crawl") or {}).get("kind") in ("json_state", "rss")]


def plan_events(ev, raw_pd):
    """事件的 pub_date：按 member_raw_ids 顺序，取第一个有 pub_date 的成员 raw。"""
    for rid in ev.get("member_raw_ids") or []:
        pd = raw_pd.get(rid)
        if pd:
            return pd
    return None


def main():
    ap = argparse.ArgumentParser(description="存量数据回填真实发布日期 pub_date")
    ap.add_argument("--fetch-pages", action="store_true", help="联网抓页面 meta 补日期")
    ap.add_argument("--apply", action="store_true", help="把结果写入 db（默认只预览）")
    ap.add_argument("--max-fetch", type=int, default=300, help="最多抓多少页面（默认 300）")
    a = ap.parse_args()

    feed_domains = _feed_domains()
    cache = _load_cache()

    # ---- 载入 raw ----
    raw_files, raws, day_of = {}, {}, {}
    for day in all_days("raw_news"):
        p = DB / "raw_news" / (day + ".jsonl")
        recs = read_jsonl(p)
        raw_files[day] = recs
        for r in recs:
            raws[r["raw_id"]] = r
            day_of[r["raw_id"]] = day

    resolved, need_fetch = {}, []
    for rid, r in raws.items():
        day = day_of[rid]
        url = r.get("url") or ""
        if r.get("pub_date"):
            resolved[rid] = (r["pub_date"], r.get("pub_date_src") or "existing")
            continue
        published = str(r.get("published") or "").strip()
        pd, _fuzzy = dates.parse_date_text(published, day)
        if published and pd and (published != day or any(d in url for d in feed_domains)):
            resolved[rid] = (pd, "published")
            continue
        pd = dates.date_from_url(url, day)
        if pd:
            resolved[rid] = (pd, "url")
            continue
        need_fetch.append(rid)

    fetched = 0
    if a.fetch_pages and need_fetch:
        todo = []
        for rid in need_fetch:
            u = raws[rid].get("url") or ""
            if u in cache:
                resolved[rid] = tuple(cache[u])
            elif fetched < a.max_fetch:
                todo.append((rid, u))
                fetched += 1

        def _one(pair):
            rid, u = pair
            try:
                meta = fetch.fetch_page_meta(u, timeout=8, max_chars=120)
            except Exception:
                return rid, None, ""
            if meta.get("published"):
                return rid, meta["published"], meta.get("published_src") or "meta"
            return rid, None, ""

        print("联网抓页面补日期：%d 篇（并发 8，超时 8s）..." % len(todo))
        with ThreadPoolExecutor(max_workers=8) as ex:
            for rid, pd, src in ex.map(_one, todo):
                u = raws[rid].get("url") or ""
                if pd:
                    resolved[rid] = (pd, src)
                    cache[u] = [pd, src]
        _save_cache(cache)

    raw_pd = {}
    for recs in raw_files.values():
        for r in recs:
            hit = resolved.get(r["raw_id"])
            raw_pd[r["raw_id"]] = hit[0] if hit else None

    # ---- 事件回填 ----
    ev_files, ev_plans = {}, []
    for day in all_days("events"):
        p = DB / "events" / (day + ".jsonl")
        recs = read_jsonl(p)
        ev_files[day] = recs
        for e in recs:
            if e.get("merged_into"):
                continue
            pd = plan_events(e, raw_pd)
            ev_plans.append((e, pd))

    # ---- 统计与预览 ----
    from collections import Counter
    src_cnt = Counter()
    for rid, r in raws.items():
        hit = resolved.get(rid)
        src_cnt[hit[1] if hit else "none"] += 1
    print("raw 共 %d 条：解析来源 %s；仍无日期 %d 条"
          % (len(raws), dict(src_cnt), sum(1 for v in raw_pd.values() if not v)))

    settings = S.load_settings()
    days = S.effective_window(settings)
    end = datetime.date.today().isoformat()
    start, end = S.window_range(end, days)
    print("当前窗口：%s 至 %s（%d 天）" % (start, end, days))

    inw, outside, nodate = [], [], []
    for e, pd in ev_plans:
        if not pd:
            nodate.append((e, pd))
        elif dates.in_window(pd, start, end):
            inw.append((e, pd))
        else:
            outside.append((e, pd))
    print("\n事件共 %d 条：窗口内展示 %d / 窗口外剔除 %d / 日期未核实剔除 %d"
          % (len(ev_plans), len(inw), len(outside), len(nodate)))

    def _dump(title, items, limit=80):
        print("\n--- %s（%d）---" % (title, len(items)))
        for e, pd in items[:limit]:
            print("  %s | 旧标签=%s -> pub_date=%s | %s"
                  % (e.get("event_id"), e.get("date_label") or "", pd or "None",
                     (e.get("title") or "")[:36]))
        if len(items) > limit:
            print("  ... 其余 %d 条省略" % (len(items) - limit))

    _dump("窗口外（将被剔除）", outside)
    _dump("日期未核实（将被剔除）", nodate)

    if not a.apply:
        print("\n以上为 dry-run 预览，未写入 db；确认后加 --apply 落库，再运行 run.py --rebuild")
        return

    # ---- 写库 ----
    for day, recs in raw_files.items():
        p = DB / "raw_news" / (day + ".jsonl")
        for r in recs:
            rid = r["raw_id"]
            hit = resolved.get(rid)
            r["pub_date"] = hit[0] if hit else None
            r["pub_date_src"] = hit[1] if hit else ""
        p.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in recs) + "\n", encoding="utf-8")
    for day, recs in ev_files.items():
        p = DB / "events" / (day + ".jsonl")
        for e in recs:
            if e.get("merged_into"):
                continue
            pd = plan_events(e, raw_pd)
            e["pub_date"] = pd
            e["date_label"] = dates.format_label(pd) if pd else ""
        p.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in recs) + "\n", encoding="utf-8")
    print("\n已写入 %d 个 raw 分片、%d 个 event 分片" % (len(raw_files), len(ev_files)))


if __name__ == "__main__":
    main()
