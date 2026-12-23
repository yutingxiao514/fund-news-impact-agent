# -*- coding: utf-8 -*-
"""生成 FundNews 单页应用 HTML，并把本期数据写入本地新闻数据库存档。

可移植：数据/模板目录默认取脚本所在目录，可用环境变量 FUNDNEWS_BASE 覆盖；
日期/时间窗可用 FUNDNEWS_DATE / FUNDNEWS_WINDOW 覆盖，否则取 report_data 模块
（DATE / WINDOW）或当天日期。
依赖：同目录下的 report_data.py、fundnews_template.html。
"""
import json, os, datetime, re

BASE = os.environ.get("FUNDNEWS_BASE") or os.path.dirname(os.path.abspath(__file__))
DBDIR = os.path.join(BASE, "fundnews-db")
TPL = os.path.join(BASE, "fundnews_template.html")

# 数据来源：优先用 tools/export_report.py 从 db/ 导出的视图；
# 设 FUNDNEWS_DATA=legacy（或 run.py --legacy）可强制回到旧 report_data.py。
_DATA_MODE = os.environ.get("FUNDNEWS_DATA") or "generated"
if _DATA_MODE == "legacy":
    import report_data as D
else:
    try:
        import report_data_generated as D
    except ImportError:
        import report_data as D

DATE = (os.environ.get("FUNDNEWS_DATE")
        or getattr(D, "DATE", None)
        or datetime.date.today().strftime("%Y-%m-%d"))
WINDOW = (os.environ.get("FUNDNEWS_WINDOW")
          or getattr(D, "WINDOW", None)
          or "近一周")
WINDOW_DAYS = getattr(D, "WINDOW_DAYS", None)
WINDOW_START = getattr(D, "WINDOW_START", None)
WINDOW_END = getattr(D, "WINDOW_END", None)

# ---- 重新爬取计数：每次实跑递增存档版本并保留上一期快照 ----
STATE_PATH = os.path.join(BASE, "refresh_state.json")
if os.path.exists(STATE_PATH):
    state = json.load(open(STATE_PATH, encoding="utf-8"))
else:
    state = {"count": 1, "history": [{"seq": 1, "dbId": "DB-" + DATE.replace("-", "") + "-001", "note": "首期生成"}]}
state["count"] = state.get("count", 1) + 1
seq = state["count"]
DB_ID = "DB-" + DATE.replace("-", "") + "-" + ("%03d" % seq)
REFRESH_AT = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
state.setdefault("history", []).append({"seq": seq, "dbId": DB_ID, "at": REFRESH_AT,
                                        "note": "按 5 标签重新分类并更新展示产物"})
json.dump(state, open(STATE_PATH, "w", encoding="utf-8"), ensure_ascii=False, indent=2)
ARCHIVE_COUNT = len(state.get("history", []))  # 累计存档版本数（与页面刷新语义一致）

# ---- 给每条新闻补唯一 id / 板块名 / 板块序号（并按日期倒序：最新在前）----
def _date_key(d):
    """把『12月16日 / 12月中旬 / 12月7–11日』等日期文案转成可排序的 (月,日)。"""
    d = d or ""
    m = re.search(r"(\d+)月(\d+)[日号]", d)
    if m:
        return (int(m.group(1)), int(m.group(2)))
    m = re.search(r"(\d+)月(\d+)\s*[–\-~～至]\s*(\d+)", d)
    if m:
        return (int(m.group(1)), int(m.group(3)))
    m = re.search(r"(\d+)月中旬", d)
    if m:
        return (int(m.group(1)), 15)
    m = re.search(r"(\d+)月", d)
    if m:
        return (int(m.group(1)), 1)
    return (0, 0)


# ---- 风险字段：从影响分析提取利空条目，按三维度判断等级，为新闻生成结构化 risk ----
# 三维度：① 事件方向与强度（直接利空 vs 间接/结构性利空 vs 仅推演）
#        ② 可传导性与波及面（传导清晰、系统性 vs 单点）
#        ③ 时间紧迫度（限期将至/跨年等近期兑现 vs 远期）
# 归档：高=直接利空+传导清晰+波及面广/紧迫；中=间接/结构性利空；低=仅推演潜在风险。
# 一票从简：任一风险点命中「直接利空」即至少 mid；多条直接利空或触及系统性则 high。

_BEAR = ("利空", "承压", "下行", "下跌", "走弱", "负面", "回落", "受挫", "减持",
         "下调", "收紧", "回撤", "违约", "处罚", "降级", "赎回", "清盘", "出清",
         "亏损", "压力", "风险上升", "偏空")
_STRUCT = ("拥挤", "竞争", "风格纠偏", "成本", "边际买盘减弱", "弹性收敛", "挤出",
           "分化", "分歧", "波动抬升", "赶顶", "抢跑")
_BULL = ("利多", "利好", "上行", "上涨", "走强", "正面", "受益", "增持", "上调",
         "扩容", "让利", "稳市", "降费", "托底", "长钱", "偏多", "支撑", "创新高")


def _risk_signal(d, txt):
    """判断某条影响的方向：1=直接利空 / 0.5=结构性利空 / 0=中性或利多。
    direction 非空时只依据 direction（不扫 chain，避免把"中性但提及风险"误判）；
    direction 为空时才退到 chain 文本兜底。"""
    s = (d or "").strip()
    if s:
        if any(k in s for k in _BEAR):
            return 1
        if any(k in s for k in _STRUCT):
            return 0.5
        return 0  # 含利多/中性/受益等，一律视为非利空
    t = txt or ""
    if any(k in t for k in _BEAR):
        return 1
    if any(k in t for k in _STRUCT):
        return 0.5
    return 0


def _build_risk(news_url):
    """按新闻原文 url 关联影响分析，把利空方向条目聚合为风险点，并按三维度定档。
    返回 {'level':..,'points':[{'text':..}]} 或无风险时返回 None。"""
    raw = []  # (signal, text)
    for im in D.IMPACT_SECTIONS:
        if im.get("url") != news_url:
            continue
        for key, field in (("assets", "chain"), ("sectors", "chain"), ("companies", "logic")):
            for x in im.get(key, []):
                txt = x.get(field) if field == "chain" else x.get("logic")
                d = x.get("direction", "") or ""
                sig = _risk_signal(d, txt)
                if sig > 0:
                    raw.append((sig, "{}：{}".format(x.get("name", ""), (txt or d or "")).strip("：")))
    if not raw:
        return None
    pts = [r[1] for r in raw[:5]]
    # 三维度定档：默认单条直接利空=mid；多条直接利空 或 明确系统性/宏观冲击 才 high
    direct = sum(1 for s, _ in raw if s == 1)       # 直接利空条数
    struct = sum(1 for s, _ in raw if s == 0.5)     # 结构性利空条数
    # 系统性信号：全市场/系统性/全球/流动性干涸/美联储/加息/利差/汇率（宏观冲击），不用宽泛的"行业/板块"
    systemic = any(k in "".join(pts) for k in ("全市场", "系统性", "全球", "美联储", "加息",
                                               "利差", "汇率", "流动性", "尾部", "中美"))
    # 时间紧迫：近期兑现
    urgent = any(k in "".join(pts) for k in ("限期", "1月1日", "落地", "跨年", "年底", "年末"))
    if direct >= 3 or (direct >= 2 and systemic) or (direct >= 1 and urgent and systemic):
        level = "high"
    elif direct >= 2 or struct >= 1:
        level = "mid"
    else:
        level = "low"
    return {"level": level, "points": [{"text": p} for p in pts]}


sections = []
for si, s in enumerate(D.NEWS_SECTIONS):
    items = []
    for it in sorted(s["items"], key=lambda it: _date_key(it.get("d", "")), reverse=True):
        x = dict(it)
        x["id"] = "n%d-%d" % (si + 1, len(items) + 1)
        x["cat"] = s["name"].split("、", 1)[1]
        x["si"] = si
        # 自动补 risk 字段（若 report_data 已显式写 risk 则保留）
        if not x.get("risk"):
            r = _build_risk(x.get("u", ""))
            if r:
                x["risk"] = r
        items.append(x)
    sections.append({"name": s["name"], "items": items})

news_count = sum(len(s["items"]) for s in sections)

# ---- 选头条：优先 report_data 指定的 HERO，否则取最新一条（日期最新）----
hero = getattr(D, "HERO", None)
if not hero or not any(it["id"] == hero for s in sections for it in s["items"]):
    hero = sections[0]["items"][0]["id"] if sections and sections[0]["items"] else "n1-1"

data = {
    "meta": {
        "brand": "FundNews",
        "date": DATE,
        "window": WINDOW,
        "windowDays": WINDOW_DAYS,
        "windowStart": WINDOW_START,
        "windowEnd": WINDOW_END,
        "dbId": DB_ID,
        "newsCount": news_count,
        "archiveCount": ARCHIVE_COUNT,
        "hero": hero,
        "generated": "FundNews 新闻影响分析 Agent",
        "refreshedAt": REFRESH_AT,
        "refreshNote": "本轮按 5 标签（宏观政策/市场资金/行业产业/公司主体/海外跨境）重新分类并整理",
        "newNewsCount": D.REFRESH_STATS.get("news", 0),
        "newInstCount": D.REFRESH_STATS.get("institutions", 0),
        "newImpactCount": D.REFRESH_STATS.get("impacts", 0),
        "newHistoryCount": D.REFRESH_STATS.get("histories", 0),
    },
    "sections": sections,
    "weekly": getattr(D, "WEEKLY_MARKET", {}) or {},
    "kg": getattr(D, "KG_VIEWS", {}) or {},
    "impacts": D.IMPACT_SECTIONS,
    "histories": D.HISTORY_SECTIONS,
    "institutions": D.INST_SECTIONS,
    "method": D.METHOD_LIST,
    "instNotes": D.INST_NOTES,
}

# ---- 1. 写入单期存档（按天命名：一期一个日期文件，不同日期互不覆盖）----
os.makedirs(DBDIR, exist_ok=True)
issue_path = os.path.join(DBDIR, DATE + ".json")
with open(issue_path, "w", encoding="utf-8") as f:
    json.dump(data, f, ensure_ascii=False, indent=2)
print("Archive issue written:", issue_path)

# ---- 2. 更新总索引（按日期追加/更新当天条目，保留历史各期）----
idx_path = os.path.join(DBDIR, "index.json")
index = []
if os.path.exists(idx_path):
    try:
        with open(idx_path, encoding="utf-8") as f:
            saved = json.load(f)
        if isinstance(saved, list):
            index = saved
        elif isinstance(saved, dict):
            index = saved.get("issues", [])
    except Exception:
        index = []
entry = {
    "date": DATE,
    "dbId": DB_ID,
    "file": DATE + ".json",
    "window": WINDOW,
    "windowDays": WINDOW_DAYS,
    "windowStart": WINDOW_START,
    "windowEnd": WINDOW_END,
    "newsCount": news_count,
    "impactEvents": len(D.IMPACT_SECTIONS),
    "historyPatterns": len(D.HISTORY_SECTIONS),
    "sections": [s["name"] for s in sections],
}
index = [x for x in index if x.get("date") != DATE] + [entry]
index.sort(key=lambda x: x.get("date", ""))
# 只保留最近 30 天（含当天）的存档：索引与磁盘文件一起清理
KEEP_DAYS = 30
try:
    cutoff = (datetime.date.fromisoformat(DATE) - datetime.timedelta(days=KEEP_DAYS - 1)).isoformat()
except (TypeError, ValueError):
    cutoff = (datetime.date.today() - datetime.timedelta(days=KEEP_DAYS - 1)).isoformat()
index = [x for x in index if x.get("date", "") >= cutoff]
with open(idx_path, "w", encoding="utf-8") as f:
    json.dump({"name": "FundNews 新闻数据库索引", "updated": max(x.get("date", "") for x in index),
               "issues": index}, f, ensure_ascii=False, indent=2)
with open(issue_path, "w", encoding="utf-8") as f:
    json.dump(data, f, ensure_ascii=False, indent=2)
print("Archive index written:", idx_path, "issues =", len(index), "| archiveCount =", ARCHIVE_COUNT)
# 删除超过 30 天的每日存档及旧版版本快照（YYYY-MM-DD-vNNN.json），不保留多余副本
removed = 0
for name in os.listdir(DBDIR):
    if not name.endswith(".json") or name == "index.json":
        continue
    if re.match(r"^\d{4}-\d{2}-\d{2}\.json$", name) and name[:-5] >= cutoff:
        continue
    try:
        os.remove(os.path.join(DBDIR, name))
        removed += 1
    except OSError:
        pass
if removed:
    print("Archive cleanup: removed %d files older than %s (keep %d days)" % (removed, cutoff, KEEP_DAYS))

# ---- 3. 注入模板生成 HTML ----
with open(TPL, encoding="utf-8") as f:
    html = f.read()
payload = json.dumps(data, ensure_ascii=False).replace("<", "\\u003c").replace(">", "\\u003e")
assert "__DATA_JSON__" in html, "template placeholder missing"
html = html.replace("__DATA_JSON__", payload)
out = os.path.join(BASE, "fundnews.html")
with open(out, "w", encoding="utf-8") as f:
    f.write(html)
print("HTML written:", out, len(html), "chars")
print("data source:", getattr(D, "__name__", "?"), "| events =", len(D.NEWS_SECTIONS))

print("stats: news=%d, impacts=%d, histories=%d, instGroups=%d, primaryLinks=%d" % (
    news_count, len(D.IMPACT_SECTIONS), len(D.HISTORY_SECTIONS), len(D.INST_SECTIONS),
    sum(len(i["src"]) for s in sections for i in s["items"])))
