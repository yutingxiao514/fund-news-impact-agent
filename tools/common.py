# -*- coding: utf-8 -*-
"""P0 公共工具：路径、URL 规范化与哈希、JSONL 读写、ID 序号、Python 字面量输出。

所有脚本零第三方依赖，仅用标准库。
"""
import hashlib, json, os, re
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit, parse_qsl, urlencode

ROOT = Path(__file__).resolve().parent.parent
DB = Path(os.environ.get("FUNDNEWS_DB") or (ROOT / "db"))
ASSETS = ROOT / "assets"
SCHEMAS = ROOT / "schemas"


def load_env(path=None):
    """极简 .env 加载（KEY=VALUE），已有环境变量不覆盖。供 tools/ 与 server/ 共用，
    保证命令行直接运行 collect.py/analyze.py 时也能读到 DEEPSEEK_API_KEY、SEARCH_API_KEY。"""
    p = Path(path) if path else (ROOT / ".env")
    if not p.exists():
        return
    for line in p.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        k, v = k.strip(), v.strip().strip('"').strip("'")
        if k and v and k not in os.environ:
            os.environ[k] = v


load_env()

CATS = ["宏观政策", "市场资金", "行业产业", "公司主体", "海外跨境"]
CAT_CODES = ["MACRO", "MARKET", "INDUSTRY", "COMPANY", "OVERSEAS"]
SECTION_NAMES = ["一、宏观政策", "二、市场资金", "三、行业产业", "四、公司主体", "五、海外跨境"]

# 跟踪参数 / 分享参数：不参与去重指纹
DROP_QUERY = {
    "from", "froms", "source", "spm", "share", "share_token", "tt_from", "ref", "ncid",
    "utm_source", "utm_medium", "utm_campaign", "utm_term", "utm_content", "eqid", "f",
}


def norm_url(u):
    """URL 规范化：去掉注入用户名、跟踪参数、锚点；保留路径原样（不剥离末尾斜杠，避免改动有效链接）。"""
    if not u:
        return ""
    u = str(u).strip()
    u = re.sub(r"^(https?://)[^/@]*@", r"\1", u)      # scheme://user:pass@host -> scheme://host
    u = u.split("#", 1)[0]                             # 去锚点
    parts = urlsplit(u)
    q = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True)
         if k.lower() not in DROP_QUERY]
    path = parts.path or "/"
    return urlunsplit((parts.scheme.lower(), parts.netloc.lower(), path, urlencode(q), ""))


def url_hash(u):
    return hashlib.sha1(norm_url(u).encode("utf-8")).hexdigest()[:16]


def read_jsonl(p):
    p = Path(p)
    if not p.exists():
        return []
    out = []
    with p.open(encoding="utf-8") as f:
        for ln, line in enumerate(f, 1):
            line = line.strip()
            if not line:
                continue
            try:
                out.append(json.loads(line))
            except json.JSONDecodeError as e:
                raise SystemExit("!! %s:%d JSON 解析失败：%s" % (p, ln, e))
    return out


def append_jsonl(p, recs):
    p = Path(p)
    p.parent.mkdir(parents=True, exist_ok=True)
    with p.open("a", encoding="utf-8") as f:
        for r in recs:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")


def next_ids(prefix, date, existing, n):
    """按 前缀-YYYYMMDD-NNN 续接编号，existing 为已占用 id 列表。"""
    d = date.replace("-", "")
    pat = re.compile(r"^%s-%s-(\d+)$" % (re.escape(prefix), d))
    mx = 0
    for x in existing:
        m = pat.match(str(x or ""))
        if m:
            mx = max(mx, int(m.group(1)))
    return ["%s-%s-%03d" % (prefix, d, mx + i + 1) for i in range(n)]


def all_days(kind):
    """列出某类库已存在的日期分片（升序）。"""
    d = DB / kind
    if not d.exists():
        return []
    return sorted(p.stem for p in d.glob("*.jsonl"))


def load_meta():
    p = DB / "meta.json"
    if not p.exists():
        return {}
    return json.loads(p.read_text(encoding="utf-8"))


def save_meta(obj):
    p = DB / "meta.json"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(obj, ensure_ascii=False, indent=2), encoding="utf-8")


def py_literal(name, obj, width=118):
    """把对象写成 Python 字面量赋值语句。"""
    from pprint import pformat
    return "%s = %s\n" % (name, pformat(obj, width=width, sort_dicts=False))
