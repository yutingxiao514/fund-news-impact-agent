# -*- coding: utf-8 -*-
"""搜索 API 适配层：tavily / serpapi / bing 三选一（由环境变量 SEARCH_PROVIDER + SEARCH_API_KEY 决定）。

免密钥兜底：360 搜索网页版（SEARCH_PROVIDER=so360 可直接使用；其他 provider 未配 key
或调用失败时默认自动降级到 so360，可用 SEARCH_FALLBACK=off 关闭）。
未配置任何可用通道时返回 None（调用方据此降级并把缺口写进 gaps，不编造结果）。
"""
import html
import os
import re


def provider():
    return (os.environ.get("SEARCH_PROVIDER") or "tavily").strip().lower()


def api_key():
    return (os.environ.get("SEARCH_API_KEY") or "").strip()


def _fallback_enabled():
    v = (os.environ.get("SEARCH_FALLBACK") or "so360").strip().lower()
    return v not in ("", "0", "off", "none", "false", "no", "disabled")


def available():
    p = provider()
    if p in ("off", "none", "disabled"):
        return False
    if p in ("so360", "so", "360"):
        return True
    return bool(api_key()) or _fallback_enabled()


def search(query, num=6, days=None):
    """返回 [{title, url, snippet, published_date}]；无可用通道返回 None。"""
    p = provider()
    if p in ("off", "none", "disabled"):
        return None
    if p in ("so360", "so", "360"):
        return _so360(query, num)
    key = api_key()
    if not key:
        if _fallback_enabled():
            return _so360(query, num)
        return None
    try:
        if p == "tavily":
            out = _tavily(query, key, num, days)
        elif p == "serpapi":
            out = _serpapi(query, key, num)
        elif p == "bing":
            out = _bing(query, key, num)
        else:
            print("!! 未知 SEARCH_PROVIDER=%r" % p)
            out = []
    except Exception as e:  # 网络/配额错误不致命，交由上层记录缺口
        print("!! search 失败(%s): %s" % (p, e))
        out = []
    if not out and _fallback_enabled():
        fb = _so360(query, num)
        if fb:
            return fb
    return out


def _tavily(query, key, num, days=None):
    import httpx
    payload = {"api_key": key, "query": query, "max_results": num,
               "search_depth": "basic"}
    if days:
        payload["days"] = int(days)
    r = httpx.post("https://api.tavily.com/search", json=payload, timeout=25)
    r.raise_for_status()
    out = []
    for x in r.json().get("results", []):
        out.append({"title": x.get("title", ""), "url": x.get("url", ""),
                    "snippet": x.get("content", "")[:200],
                    "published_date": x.get("published_date") or ""})
    return out


def _serpapi(query, key, num):
    import httpx
    r = httpx.get("https://serpapi.com/search.json",
                  params={"q": query, "api_key": key, "num": num, "hl": "zh-cn"}, timeout=25)
    r.raise_for_status()
    out = []
    for x in r.json().get("organic_results", []):
        out.append({"title": x.get("title", ""), "url": x.get("link", ""),
                    "snippet": (x.get("snippet") or "")[:200]})
    return out


def _bing(query, key, num):
    import httpx
    r = httpx.get("https://api.bing.microsoft.com/v7.0/search",
                  params={"q": query, "count": num, "mkt": "zh-CN"},
                  headers={"Ocp-Apim-Subscription-Key": key}, timeout=25)
    r.raise_for_status()
    out = []
    for x in r.json().get("webPages", {}).get("value", []):
        out.append({"title": x.get("name", ""), "url": x.get("url", ""),
                    "snippet": (x.get("snippet") or "")[:200]})
    return out


def _clean_text(value):
    text = re.sub(r"<[^>]+>", "", value or "")
    return re.sub(r"\s+", " ", html.unescape(text)).strip()


def _attr(attrs, name):
    m = re.search(r'%s="([^"]*)"' % name, attrs or "")
    return html.unescape(m.group(1)) if m else ""


def _so360(query, num):
    """360 搜索网页结果（免密钥）。遭限流/验证码时返回 []。"""
    import httpx
    headers = {
        "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                       "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36"),
        "Accept-Language": "zh-CN,zh;q=0.9",
    }
    try:
        r = httpx.get("https://www.so.com/s", params={"q": query}, headers=headers,
                      timeout=20, follow_redirects=True)
        r.raise_for_status()
    except Exception as e:
        print("!! search 失败(so360): %s" % e)
        return []
    text = r.text or ""
    out = []
    for block in re.finditer(r'<li[^>]*class="[^"]*res-list[^"]*"[^>]*>(.*?)</li>', text, re.S):
        chunk = block.group(1)
        m = re.search(r"<h3[^>]*>\s*<a\b([^>]*)>(.*?)</a>", chunk, re.S)
        if not m:
            continue
        attrs = m.group(1)
        title = _clean_text(m.group(2))
        url = _attr(attrs, "data-mdurl") or _attr(attrs, "href")
        if not url.startswith(("http://", "https://")) or not title:
            continue
        snippet, published = "", ""
        sm = re.search(r'<p[^>]*class="[^"]*res-desc[^"]*"[^>]*>(.*?)</p>', chunk, re.S)
        if sm:
            raw_snip = _clean_text(sm.group(1))
            dm = re.match(r"^(\d{4}年\d{1,2}月\d{1,2}日)\s*[-–—]\s*(.*)$", raw_snip)
            if dm:
                y, mo, da = re.findall(r"\d+", dm.group(1))[:3]
                published = "%s-%02d-%02d" % (y, int(mo), int(da))
                raw_snip = dm.group(2)
            snippet = raw_snip[:200]
        out.append({"title": title, "url": url, "snippet": snippet, "published_date": published})
        if len(out) >= max(1, int(num or 6)):
            break
    if not out:
        print("!! search 失败(so360): 无结果或已被限流")
    return out
