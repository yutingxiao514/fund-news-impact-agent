# -*- coding: utf-8 -*-
"""入库：把一批事件写入 db（raw_news / events / assessments），幂等、只追加。

用法：
    py -3 tools/ingest.py --payload payload.json
    py -3 tools/ingest.py --payload payload.json --date 2026-12-16 --by user

payload 结构：
{
  "date": "2026-12-16",
  "window": "2026-12-09 至 2026-12-16",
  "events": [
    {
      "cat": "宏观政策",
      "title": "...", "url": "https://...", "summary": "...", "date_label": "12月15日",
      "sources": [{"name": "证券时报网", "url": "...", "type": "官网", "stance": "媒体"}],
      "view": ["...", "..."],
      "risk": {"level": "mid", "points": ["..."]},
      "merge_reason": "M5 同一稿件多平台转载",
      "need_review": false
    }
  ]
}

幂等规则：event 主 url_hash 已存在于库中 -> 跳过（不重复入库）。
"""
import argparse, datetime, sys
sys.path.insert(0, str(__import__("pathlib").Path(__file__).resolve().parent))

from common import (DB, CATS, CAT_CODES, SECTION_NAMES, norm_url, url_hash,
                    read_jsonl, append_jsonl, next_ids, load_meta, save_meta, all_days)
import dates


def _existing_by_hash():
    seen = {}
    for day in all_days("raw_news"):
        for r in read_jsonl(DB / "raw_news" / (day + ".jsonl")):
            seen[r["url_hash"]] = r
    return seen


def _existing_event_hashes():
    """event 主链接 hash -> event_id，用于幂等判重。"""
    out = {}
    for day in all_days("events"):
        for e in read_jsonl(DB / "events" / (day + ".jsonl")):
            out[url_hash(e.get("url", ""))] = e["event_id"]
    return out


def ingest(payload, date=None, by="agent"):
    date = date or payload.get("date") or datetime.date.today().isoformat()
    window = payload.get("window")
    events = payload.get("events") or []
    if not events:
        print("!! payload 中没有任何 events")
        return 0

    raw_seen = _existing_by_hash()
    ev_seen = _existing_event_hashes()

    raw_ids = [r["raw_id"] for day in all_days("raw_news")
               for r in read_jsonl(DB / "raw_news" / (day + ".jsonl"))]
    ev_ids = [e["event_id"] for day in all_days("events")
              for e in read_jsonl(DB / "events" / (day + ".jsonl"))]
    as_ids = [a["assessment_id"] for day in all_days("assessments")
              for a in read_jsonl(DB / "assessments" / (day + ".jsonl"))]

    new_raw, new_ev, new_as, skipped = [], [], [], []
    now = datetime.datetime.now().strftime("%Y-%m-%dT%H:%M:%S")

    for it in events:
        cat = it.get("cat")
        if cat not in CATS:
            raise SystemExit("!! 非法一级标签：%r（只允许 %s）" % (cat, "/".join(CATS)))
        main_hash = url_hash(it.get("url", ""))
        if main_hash in ev_seen:
            skipped.append((it.get("title", "")[:24], ev_seen[main_hash]))
            continue

        # 真实发布日期：优先 payload.pub_date，其次从 payload.date_label 文本解析（兼容旧 payload）
        pub_date = it.get("pub_date") or dates.parse_date_text(it.get("date_label", ""), date)[0]
        pub_src = it.get("pub_date_src") or ("payload" if pub_date else "")

        # 1) 主链接 + 附加来源，逐条落 raw（同 hash 复用已有记录）
        srcs = list(it.get("sources") or [])
        if not any(norm_url(s.get("url", "")) == norm_url(it.get("url", "")) for s in srcs):
            srcs.insert(0, {"name": it.get("source_name") or "原文", "url": it.get("url")})
        member = []
        for i, s in enumerate(srcs):
            u = s.get("url") or it.get("url")
            h = url_hash(u)
            if h in raw_seen:
                member.append(raw_seen[h]["raw_id"])
                continue
            rid = next_ids("rn", date, raw_ids + [r["raw_id"] for r in new_raw], 1)[0]
            rec = {
                "raw_id": rid,
                "url_hash": h,
                "url": norm_url(u),
                "title": it.get("title", ""),
                "summary": it.get("summary", ""),
                "source": {"name": s.get("name") or "未知", "url": norm_url(u),
                           "type": s.get("type") or "未知",
                           "stance": s.get("stance") or "未知",
                           "primary": i == 0},
                "published": it.get("date_label", ""),
                "pub_date": pub_date,
                "pub_date_src": pub_src,
                "captured_at": now,
                "fetched_by": by,
                "content_hash": "",
                "notes": "",
            }
            new_raw.append(rec)
            raw_seen[h] = rec
            member.append(rid)

        eid = next_ids("ev", date, ev_ids + [e["event_id"] for e in new_ev], 1)[0]
        ev = {
            "event_id": eid,
            "date": date,
            "cat": cat,
            "cat_code": CAT_CODES[CATS.index(cat)],
            "section_index": CATS.index(cat),
            "title": it.get("title", ""),
            "url": norm_url(it.get("url", "")),
            "summary": it.get("summary", ""),
            "date_label": dates.format_label(pub_date) if pub_date else "",
            "pub_date": pub_date,
            "member_raw_ids": member,
            "merge_reason": it.get("merge_reason") or "单源",
            "series_id": it.get("series_id") or "",
            "need_review": bool(it.get("need_review", False)),
        }
        new_ev.append(ev)
        ev_seen[main_hash] = eid

        risk = it.get("risk") or {}
        level = (risk.get("level") if isinstance(risk, dict) else None) or "unrated"
        points = risk.get("points") if isinstance(risk, dict) else None
        pts = []
        for p in (points or []):
            pts.append({"text": p} if isinstance(p, str) else p)
        aid = next_ids("as", date, as_ids + [a["assessment_id"] for a in new_as], 1)[0]
        new_as.append({
            "assessment_id": aid,
            "event_id": eid,
            "date": date,
            "level": level,
            "view": it.get("view") or [],
            "risk_points": pts,
            "evidence_urls": [r["url"] for r in new_raw if r["raw_id"] in member],
            "assessor": by,
            "revision": 1,
            "reason": it.get("reason") or ("legacy 迁移：沿用既有 risk 字段" if by == "agent-legacy"
                                           else "按 SKILL Phase4 评级"),
            "reason_source": "legacy" if by == "agent-legacy" else "manual",
            "score": it.get("score"),
            "superseded_by": "",
        })

    if new_raw:
        append_jsonl(DB / "raw_news" / (date + ".jsonl"), new_raw)
    if new_ev:
        append_jsonl(DB / "events" / (date + ".jsonl"), new_ev)
    if new_as:
        append_jsonl(DB / "assessments" / (date + ".jsonl"), new_as)

    meta = load_meta()
    meta["date"] = date
    if window:
        meta["window"] = window
    meta["updated_at"] = datetime.datetime.now().isoformat(timespec="seconds")
    save_meta(meta)

    print("入库完成：raw=%d events=%d assessments=%d 跳过(已存在)=%d" %
          (len(new_raw), len(new_ev), len(new_as), len(skipped)))
    for t, eid in skipped:
        print("  跳过：%s -> %s" % (t, eid))
    return len(new_ev)


def ingest_raw(items, date=None, by="agent", notes=""):
    """只写 raw_news（采集阶段用）：items=[{url,title,summary,source:{name,type,stance}}]。

    幂等：url_hash 已存在则跳过；返回 (新增条数, 跳过条数, 新增 raw_id 列表)。
    """
    date = date or datetime.date.today().isoformat()
    seen = _existing_by_hash()
    ids = [r["raw_id"] for day in all_days("raw_news")
           for r in read_jsonl(DB / "raw_news" / (day + ".jsonl"))]
    now = datetime.datetime.now().strftime("%Y-%m-%dT%H:%M:%S")
    new, skipped = [], 0
    for it in items:
        u = norm_url(it.get("url", ""))
        if not u:
            continue
        h = url_hash(u)
        if h in seen:
            skipped += 1
            continue
        rid = next_ids("rn", date, ids + [r["raw_id"] for r in new], 1)[0]
        src = it.get("source") or {}
        rec = {
            "raw_id": rid,
            "url_hash": h,
            "url": u,
            "title": (it.get("title") or "").strip()[:200],
            "summary": (it.get("summary") or it.get("snippet") or "").strip()[:400],
            "source": {"name": src.get("name") or "未知", "url": u,
                       "type": src.get("type") or "未知",
                       "stance": src.get("stance") or "未知",
                       "primary": True},
            "published": it.get("published") or "",
            "pub_date": it.get("pub_date") or None,
            "pub_date_src": it.get("pub_date_src") or "",
            "captured_at": now,
            "fetched_by": by,
            "content_hash": "",
            "notes": notes,
        }
        new.append(rec)
        seen[h] = rec
    if new:
        append_jsonl(DB / "raw_news" / (date + ".jsonl"), new)
    return len(new), skipped, [r["raw_id"] for r in new]


def main():
    ap = argparse.ArgumentParser(description="FundNews 事件入库（幂等追加）")
    ap.add_argument("--payload", required=True, help="payload JSON 路径")
    ap.add_argument("--date", help="覆盖日期 YYYY-MM-DD")
    ap.add_argument("--by", default="agent", choices=["agent", "user", "agent-legacy"])
    a = ap.parse_args()
    import json
    payload = json.loads(open(a.payload, encoding="utf-8").read())
    ingest(payload, date=a.date, by=a.by)


if __name__ == "__main__":
    main()
