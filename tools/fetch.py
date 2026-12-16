# -*- coding: utf-8 -*-
"""程序抓取通道：抓列表页锚点 / RSS，返回标题+链接候选（不落库，由 collect.py 入库）。"""
import re
from html.parser import HTMLParser
from urllib.parse import urljoin, urlsplit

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
        title = link = ""
        for ch in it:
            tag = ch.tag.split("}")[-1]
            if tag == "title":
                title = (ch.text or "").strip()
            elif tag == "link":
                link = (ch.text or ch.attrib.get("href") or "").strip()
        if title and link:
            out.append({"title": title, "url": link})
        if len(out) >= limit:
            break
    return out


def fetch_source(src, limit=40):
    """按 sources.yaml 的 crawl 配置抓一个源；返回候选列表。失败抛异常由上层记录。"""
    crawl = src.get("crawl") or {}
    kind = crawl.get("kind")
    url = crawl.get("url")
    if kind not in ("list", "rss") or not url:
        return []
    text = fetch_page(url)
    if kind == "rss":
        return parse_rss(text, limit=limit)
    return parse_list(text, url, domain=src.get("domain"),
                      include=crawl.get("include"), exclude=crawl.get("exclude"), limit=limit)
