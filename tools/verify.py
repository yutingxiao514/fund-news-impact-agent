# -*- coding: utf-8 -*-
"""对话补料核实：verify_news(url, title) —— 抓取页面 + 搜索交叉验证，确认新闻是否真实存在。

判定（exists）：
  yes       页面可打开且标题/内容与给定标题相符；或页面打不开但搜索交叉验证命中（同 URL / 高相似标题）
  no        链接命中黑名单/合集页；或页面可打开但内容与标题明显不符（且搜索无线索）
  uncertain 链接无法打开且搜索未找到匹配（需用户二次确认后才可录入，并标 need_review）

每次核实写日志：db/verify_log/<YYYY-MM-DD>.jsonl
"""
import datetime, sys
from pathlib import Path
from urllib.parse import urlsplit

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

from common import DB, read_jsonl, append_jsonl, next_ids, norm_url  # noqa: E402
import sources as S  # noqa: E402
import fetch  # noqa: E402
import cluster  # noqa: E402

MATCH_YES = 0.42        # 页面标题/正文与用户标题相符阈值
MATCH_PARTIAL = 0.20    # 部分相符（灰区）
SEARCH_TITLE_HIT = 0.55  # 搜索标题命中阈值
SEARCH_HOST_TITLE = 0.35  # 同域名时略放宽


def _black(url):
    try:
        bl = S.load_sources().get("blacklist") or []
    except Exception:
        bl = []
    low = (url or "").lower()
    return next((b for b in bl if b in low), None)


def _search_hits(title, url, num=5):
    import search
    if not search.available():
        return {"configured": False, "hits": []}
    res = search.search(title, num=num) or []
    host = urlsplit(norm_url(url)).netloc.lower()
    hits = []
    for r in res:
        ru = r.get("url") or ""
        same_url = norm_url(ru) == norm_url(url)
        same_host = bool(host) and urlsplit(ru).netloc.lower() == host
        sim = cluster.title_sim(r.get("title") or "", title)
        if same_url or sim >= SEARCH_TITLE_HIT or (same_host and sim >= SEARCH_HOST_TITLE):
            hits.append({"title": r.get("title", ""), "url": ru, "same_url": same_url,
                         "same_host": same_host, "sim": sim})
    return {"configured": True, "hits": hits}


def _write_log(rec):
    date = datetime.date.today().isoformat()
    p = DB / "verify_log" / (date + ".jsonl")
    existing = [r.get("verify_id") for r in read_jsonl(p)]
    vid = next_ids("vf", date, existing, 1)[0]
    r = dict(rec)
    r["verify_id"] = vid
    append_jsonl(p, [r])


def verify_news(url, title, use_search=True, write_log=True):
    url = norm_url(url or "")
    title = (title or "").strip()
    out = {"url": url, "title": title, "exists": "uncertain", "url_ok": False, "status": 0,
           "page_title": "", "match_score": 0.0, "search": {"configured": False, "hits": []},
           "published": "", "published_src": "",
           "reason": "", "checked_at": datetime.datetime.now().isoformat(timespec="seconds")}
    if not title:
        out["exists"] = "no"
        out["reason"] = "缺少标题，无法核实"
        return out
    if not url.startswith(("http://", "https://")):
        out["exists"] = "no"
        out["reason"] = "链接不合法（需 http/https）"
        return out
    hit_black = _black(url)
    if hit_black:
        out["exists"] = "no"
        out["reason"] = "链接属于黑名单或合集页（%s），按链接铁律不收" % hit_black
        return out

    meta = fetch.fetch_page_meta(url)
    out.update({"status": meta.get("status", 0), "page_title": meta.get("page_title", ""),
                "url_ok": bool(meta.get("ok")), "page_error": meta.get("error", ""),
                "published": meta.get("published", ""), "published_src": meta.get("published_src", "")})
    corpus = " ".join([meta.get("page_title", ""), meta.get("description", ""),
                       meta.get("text", "")[:300]])
    score = max(cluster.title_sim(meta.get("page_title", ""), title), cluster.title_sim(corpus, title))
    out["match_score"] = round(score, 3)

    if use_search:
        out["search"] = _search_hits(title, url)
    any_hit = bool(out["search"].get("hits"))

    if meta.get("ok"):
        if score >= MATCH_YES:
            out["exists"] = "yes"
            out["reason"] = "页面可打开且标题/内容与所给标题相符（匹配度 %.2f）" % score
        elif any_hit:
            out["exists"] = "yes"
            out["reason"] = "页面标题匹配度一般，但搜索交叉验证命中同源报道（匹配度 %.2f）" % score
        elif score >= MATCH_PARTIAL:
            out["exists"] = "uncertain"
            out["reason"] = "页面可打开，但标题与页面内容仅部分相符（匹配度 %.2f），请用户确认" % score
        else:
            out["exists"] = "no"
            out["reason"] = "页面可打开，但内容与所给标题明显不符（匹配度 %.2f）" % score
    else:
        if any_hit:
            out["exists"] = "yes"
            out["reason"] = "链接未能直接打开（%s），但搜索交叉验证命中同 URL/同源报道" % (meta.get("error") or "反爬/超时")
        else:
            out["exists"] = "uncertain"
            out["reason"] = "链接无法打开（%s）且搜索未找到匹配，无法确认是否真实存在" % (meta.get("error") or "反爬/超时")

    if write_log:
        try:
            _write_log(out)
        except Exception:
            pass
    return out
