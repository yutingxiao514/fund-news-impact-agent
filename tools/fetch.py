# -*- coding: utf-8 -*-
"""程序抓取通道：抓列表页锚点 / RSS，返回标题+链接候选（不落库，由 collect.py 入库）。"""
import re
from html.parser import HTMLParser
from urllib.parse import urljoin, urlsplit

import dates

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/124.0 Safari/537.36")
DATE_RE = re.compile(r"(20\d{2})[-年/.](\d{1,2})[-月/.](\d{1,2})")


class _AnchorParser(HTMLParser):
    def __init__(self):
        super().__init__()
        self.links = []
        self._href = None
        self._text = []

    def handle_starttag(self, tag, attrs):
        if tag == "a":
            self._href = dict(attrs).get("href")
            self._text = []

    def handle_data(self, data):
        if self._href is not None:
            self._text.append(data)

    def handle_endtag(self, tag):
        if tag == "a" and self._href is not None:
            title = " ".join("".join(self._text).split())
            if title:
                self.links.append((self._href, title))
            self._href = None
            self._text = []


def _decode(content, headers):
    for enc in ("utf-8", "gb18030"):
        try:
            return content.decode(enc)
        except UnicodeDecodeError:
            continue
    return content.decode("utf-8", errors="ignore")


def fetch_page(url, timeout=15):
    import httpx
    with httpx.Client(follow_redirects=True, timeout=timeout, headers={"User-Agent": UA}) as c:
        r = c.get(url)
        r.raise_for_status()
        return _decode(r.content, r.headers)


_TITLE_RE = re.compile(r"<title[^>]*>(.*?)</title>", re.S | re.I)
_META_DESC_1 = re.compile(r'<meta[^>]+name=["\']description["\'][^>]*?content=["\']([^"\']*)["\']', re.I)
_META_DESC_2 = re.compile(r'<meta[^>]+content=["\']([^"\']*)["\'][^>]*?name=["\']description["\']', re.I)
_DROP_TAG_RE = re.compile(r"<script\b.*?</script>|<style\b.*?</style>|<!--.*?-->", re.S | re.I)
_ANY_TAG_RE = re.compile(r"<[^>]+>", re.S)


def _plain(s):
    import html as _html
    s = _ANY_TAG_RE.sub(" ", s or "")
    s = _html.unescape(s)
    return " ".join(s.split())


def fetch_page_meta(url, timeout=15, max_chars=1500):
    """抓单个新闻页面并抽取标题/描述/正文文本/发布日期（不落库，用于核实、分析与日期补全）。
    返回 {ok, status, page_title, description, text, published, published_src, error}。"""
    import httpx
    out = {"ok": False, "status": 0, "page_title": "", "description": "", "text": "",
           "published": "", "published_src": "", "error": ""}
    try:
        with httpx.Client(follow_redirects=True, timeout=timeout, headers={"User-Agent": UA}) as c:
            r = c.get(url)
            out["status"] = r.status_code
            if r.status_code >= 400:
                out["error"] = "HTTP %d" % r.status_code
                return out
            html = _decode(r.content, r.headers)
    except Exception as e:
        out["error"] = str(e)[:160]
        return out
    m = _TITLE_RE.search(html)
    if m:
        out["page_title"] = _plain(m.group(1))[:200]
    m = _META_DESC_1.search(html) or _META_DESC_2.search(html)
    if m:
        out["description"] = _plain(m.group(1))[:200]
    pub, pub_src = dates.date_from_html(html)
    if pub:
        out["published"], out["published_src"] = pub, pub_src
    body = _DROP_TAG_RE.sub(" ", html)
    body = _plain(body)
    out["text"] = body[:max_chars]
    out["ok"] = bool(out["page_title"] or out["text"])
    return out


def parse_list(html, base_url, domain=None, include=None, exclude=None, limit=60):
    p = _AnchorParser()
    p.feed(html)
    out, seen = [], set()
    host = (urlsplit(base_url).netloc or "").lower()
    for href, title in p.links:
        if not href or href.startswith(("javascript:", "#", "mailto:")):
            continue
        full = urljoin(base_url, href).split("#")[0]
        sp = urlsplit(full)
        if sp.scheme not in ("http", "https"):
            continue
        if domain and domain not in sp.netloc and domain not in host:
            if sp.netloc.lower() != host:
                continue
        if len(title) < 8 or len(title) > 80:
            continue
        if include and not re.search(include, title):
            continue
        if exclude and re.search(exclude, title):
            continue
        if full in seen:
            continue
        seen.add(full)
        out.append({"title": title, "url": full})
        if len(out) >= limit:
            break
    return out


def parse_rss(xml_text, limit=60):
    import xml.etree.ElementTree as ET
    out = []
    try:
        root = ET.fromstring(xml_text.strip())
    except ET.ParseError:
        return out
    for it in root.iter():
        if it.tag.split("}")[-1] not in ("item", "entry"):
            continue
        title = link = published = ""
        for ch in it:
            tag = ch.tag.split("}")[-1]
            if tag == "title":
                title = (ch.text or "").strip()
            elif tag == "link":
                link = (ch.text or ch.attrib.get("href") or "").strip()
            elif tag in ("pubDate", "published", "date"):
                published = _rss_date((ch.text or "").strip())
        if title and link:
            out.append({"title": title, "url": link, "published": published})
        if len(out) >= limit:
            break
    return out


def _rss_date(s):
    """RSS/Atom 日期（如 Thu, 17 Dec 2026 08:00:00 GMT）→ YYYY-MM-DD。"""
    if not s:
        return ""
    try:
        from email.utils import parsedate_to_datetime
        return parsedate_to_datetime(s).date().isoformat()
    except Exception:
        pass
    d, _ = dates.parse_date_text(s)
    return d or ""


def parse_json_state(html, var="initialData", base=None, limit=50):
    """解析页面内嵌状态 JSON（形如 var initialData = [ {...}, ... ];）。
    返回 [{title, url, summary, published}]；用于前端渲染列表的站点（如中国基金报）。
    字段兼容：title、detailUrl/url、summary、publishedTime、external（external=true 跳过）。"""
    import json as _json
    m = re.search(r"var\s+%s\s*=\s*(\[.*?\])\s*;" % re.escape(var), html, re.S)
    if not m:
        return []
    try:
        arr = _json.loads(m.group(1))
    except ValueError:
        return []
    out = []
    for x in arr:
        if not isinstance(x, dict) or x.get("external") is True:
            continue
        title = str(x.get("title") or "").strip()
        u = str(x.get("detailUrl") or x.get("url") or "").strip()
        if not title or not u:
            continue
        if base and u.startswith("/"):
            u = base.rstrip("/") + u
        out.append({"title": title, "url": u,
                    "summary": str(x.get("summary") or "").strip(),
                    "published": str(x.get("publishedTime") or "").strip()})
        if len(out) >= limit:
            break
    return out


def fetch_source(src, limit=40):
    """按 sources.yaml 的 crawl 配置抓一个源；返回候选列表。失败抛异常由上层记录。
    kind=list：<a> 锚点列表；kind=rss：订阅源；kind=json_state：页面内嵌 JSON（var <json_var> = [...]）。"""
    crawl = src.get("crawl") or {}
    kind = crawl.get("kind")
    url = crawl.get("url")
    try:
        limit = int(crawl.get("limit") or limit)
    except (TypeError, ValueError):
        pass
    if not url or kind not in ("list", "rss", "json_state"):
        return []
    text = fetch_page(url)
    if kind == "rss":
        return parse_rss(text, limit=limit)
    if kind == "json_state":
        base = crawl.get("base") or ("https://" + (src.get("domain") or ""))
        return parse_json_state(text, var=crawl.get("json_var") or "initialData",
                                base=base, limit=limit)
    return parse_list(text, url, domain=src.get("domain"),
                      include=crawl.get("include"), exclude=crawl.get("exclude"), limit=limit)
