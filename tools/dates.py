# -*- coding: utf-8 -*-
"""新闻真实发布日期解析与格式化（零第三方依赖）。

把「真实发生/发布日期」从页面元数据（meta / JSON-LD）、feed、搜索 API、URL、正文中解析为
YYYY-MM-DD，写入 raw_news.pub_date 与 events.pub_date，替代原来由 LLM 自由填写的 date_label。
窗口过滤与页面显示一律以 pub_date 为准；解析不出则视为日期未知（不展示）。
"""
import datetime, re

CN_RE = re.compile(r"(20\d{2})\s*年\s*(\d{1,2})\s*月\s*(\d{1,2})\s*日")
ISO_RE = re.compile(r"(20\d{2})[-/.](\d{1,2})[-/.](\d{1,2})")
MD_RE = re.compile(r"(?<![\d年])(\d{1,2})\s*月\s*(\d{1,2})\s*日")
URL_YMD_RE = re.compile(r"(?:^|[^\d])(20\d{2})[-_/](\d{1,2})[-_/](\d{1,2})(?:[^\d]|$)")
URL_COMPACT_RE = re.compile(r"(20\d{2})(\d{2})(\d{2})")

_META_KEYS = (r"article:published_time|og:published_time|og:release_date|"
              r"pubdate|publishdate|date|sailthru\.date|weibo:article:create_at")
_META_RES = [
    (re.compile(r"""<meta[^>]+(?:property|name)=["'](?:%s)["'][^>]*content=["']([^"']+)["']""" % _META_KEYS, re.I), "meta"),
    (re.compile(r"""<meta[^>]+content=["']([^"']+)["'][^>]*(?:property|name)=["'](?:%s)["']""" % _META_KEYS, re.I), "meta"),
    (re.compile(r"""["']datePublished["']\s*:\s*["']([^"']+)["']""", re.I), "json_ld"),
    (re.compile(r"""data-publishtime=["'](20\d{2}[-/.]\d{1,2}[-/.]\d{1,2}[^"']*)["']""", re.I), "meta"),
]
_TEXT_TIME_RE = re.compile(r"(20\d{2})[-/.](\d{1,2})[-/.](\d{1,2})\s+\d{1,2}:\d{2}")


def _to_date(y, m, d):
    try:
        return datetime.date(int(y), int(m), int(d))
    except (TypeError, ValueError):
        return None


def _ref_date(ref=None):
    if isinstance(ref, datetime.date):
        return ref
    if isinstance(ref, str) and re.match(r"^\d{4}-\d{2}-\d{2}$", ref.strip()):
        try:
            return datetime.date.fromisoformat(ref.strip())
        except ValueError:
            pass
    return datetime.date.today()


def parse_date_text(text, ref=None):
    """从文本解析日期，返回 (YYYY-MM-DD | None, fuzzy)。

    支持 2026-12-17 / 2026/12/17 / 2026.12.17 / 2026年12月17日 / 12月17日（年份按 ref 推，
    推得日期晚于 ref 则退一年，如 12-17 抓到的“12月31日”是 2025-12-31）。
    “12月上旬”等旬日期无法确定具体日，返回 (None, True)。
    """
    s = str(text or "").strip()
    if not s:
        return None, False
    ref_d = _ref_date(ref)
    m = CN_RE.search(s) or ISO_RE.search(s)
    if m:
        d = _to_date(*m.groups())
        if d:
            return d.isoformat(), False
    m = MD_RE.search(s)
    if m:
        mo, da = int(m.group(1)), int(m.group(2))
        d = _to_date(ref_d.year, mo, da)
        if d and d > ref_d:
            d = _to_date(ref_d.year - 1, mo, da)
        if d:
            return d.isoformat(), False
    if re.search(r"\d+\s*月\s*[上中下]旬", s):
        return None, True
    return None, False


def _plausible(d, ref_d):
    if not d:
        return False
    if d.year < 2015:
        return False
    return d <= ref_d + datetime.timedelta(days=1)


def date_from_url(url, ref=None):
    """从 URL 路径中提取发布日期（/2026-10-12/、/2026/04/13/、/20261012/、AR20261018...）。"""
    u = str(url or "")
    ref_d = _ref_date(ref)
    for rx in (URL_YMD_RE, URL_COMPACT_RE):
        for m in rx.finditer(u):
            d = _to_date(*m.groups())
            if _plausible(d, ref_d):
                return d.isoformat()
    return None


def date_from_html(html, ref=None):
    """从页面 HTML 提取发布日期（meta / JSON-LD / data-publishtime / 正文时间戳），
    返回 (YYYY-MM-DD | None, src)。"""
    html = str(html or "")
    for rx, src in _META_RES:
        for m in rx.finditer(html):
            d, _ = parse_date_text(m.group(1), ref)
            if d:
                return d, src
    ref_d = _ref_date(ref)
    for m in _TEXT_TIME_RE.finditer(html):
        d = _to_date(*m.groups())
        if _plausible(d, ref_d):
            return d.isoformat(), "html_text"
    return None, ""


def format_label(pub_date, today=None):
    """把 pub_date 格式化为页面显示用的日期标签：当年“12月17日”，跨年“2025年12月31日”。"""
    try:
        d = datetime.date.fromisoformat(str(pub_date or "")[:10])
    except ValueError:
        return "日期未核实"
    t = today or datetime.date.today()
    if d.year == t.year:
        return "%d月%d日" % (d.month, d.day)
    return "%d年%d月%d日" % (d.year, d.month, d.day)


def in_window(pub_date, start, end):
    """pub_date 是否落在 [start, end]（均为 YYYY-MM-DD）。空值一律 False。"""
    if not pub_date:
        return False
    d = str(pub_date)[:10]
    return bool(start) and bool(end) and start <= d <= end
