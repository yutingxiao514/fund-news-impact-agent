# -*- coding: utf-8 -*-
"""搜索 API 适配层：tavily / serpapi / bing 三选一（由环境变量 SEARCH_PROVIDER + SEARCH_API_KEY 决定）。

无 key 时返回 None（调用方据此降级并把缺口写进 gaps，不编造结果）。
"""
import os


def provider():
    return (os.environ.get("SEARCH_PROVIDER") or "tavily").strip().lower()


def api_key():
    return (os.environ.get("SEARCH_API_KEY") or "").strip()


def available():
    return bool(api_key())


def search(query, num=6, days=None):
    """返回 [{title, url, snippet, published_date}]；未配置 key 返回 None。"""
    key = api_key()
    if not key:
        return None
    p = provider()
    try:
        if p == "tavily":
            return _tavily(query, key, num, days)
        if p == "serpapi":
            return _serpapi(query, key, num)
        if p == "bing":
            return _bing(query, key, num)
    except Exception as e:  # 网络/配额错误不致命，交由上层记录缺口
        print("!! search 失败(%s): %s" % (p, e))
        return []
    print("!! 未知 SEARCH_PROVIDER=%r" % p)
    return []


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
