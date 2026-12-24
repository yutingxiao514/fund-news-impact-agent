# -*- coding: utf-8 -*-
"""关联新闻检索：为一条新闻事件从新闻库全部日期/全部板块中找最近的关联新闻。

口径：
  - 范围：db/events 全部未合并事件，不限日期、不限板块（允许跨日期、跨板块关联）；
  - 时间：以目标事件发布日期为中心，前后 30 天内（含同一天）；
  - 数量：默认最多 5 条；
  - 依据：共享关键词（公司/机构、指数/产品、行业主题词、宏观词、二级标签）+ 标题 2-gram 重叠。

只做检索与打分，不调用 LLM、不写库；供 analyze.py 的关联推演使用。
"""
import datetime
import re
from collections import defaultdict

from common import DB, all_days, read_jsonl

try:
    from kg import TAG_CONFIGS
except Exception:  # 词典不可用时退化为内置通用词
    TAG_CONFIGS = {}

# 过于宽泛的词不单独作为关联依据（权重降为 1）
GENERIC = {
    "AI", "科技", "港股", "美股", "基金", "公募", "私募", "市场", "股票", "指数", "板块", "行业", "公司",
    "黄金", "白银", "贵金属", "消费", "债券", "能源", "化工", "软件", "互联网", "通信", "计算机", "电子",
    "美国", "欧洲", "日本", "韩国", "日本", "亚洲", "全球", "国内", "海外", "中国", "A股", "ETF",
    "行情", "资金", "投资", "政策", "监管", "人工智能", "机器人", "算力", "芯片", "半导体", "光伏",
    "新能源", "医药", "创新药", "红利", "高股息", "银行", "券商", "保险", "地产", "房地产",
}

# 通用宏观/跨板块关键词（不依赖栏目词典）
MACRO_KEYWORDS = {
    "美联储", "加息", "降息", "央行", "证监会", "国务院", "商务部", "发改委", "财政部", "国家数据局",
    "中央经济工作会议", "关税", "出口管制", "人民币", "汇率", "美元指数", "美债", "国债", "收益率",
    "地方债", "专项债", "财政政策", "货币政策", "通胀", "CPI", "PPI", "PMI", "社融", "信贷",
    "逆回购", "MLF", "LPR", "公募基金", "ETF", "指数基金", "养老金", "社保基金", "险资", "北向资金",
    "南向资金", "两融", "IPO", "再融资", "并购重组", "退市", "原油", "油价", "黄金", "金价", "白银",
    "铜价", "有色", "稀土", "锂电", "储能", "风电", "电网", "军工", "白酒", "食品饮料", "房地产",
    "创新药", "医疗器械", "消费电子", "汽车", "新能源车", "低空经济", "商业航天", "量子", "信创",
    "国产替代", "数据要素", "反内卷", "市值管理", "分红", "回购", "减持", "增持", "举牌",
}

STOP_CHARS = set("的了和与及或在是有将为对从把被等中上下年来月日亿元万分之个只条项次说称报讯据者及")
BAD_BIGRAMS = {"今日", "今日报", "报道", "消息", "表示", "发布", "市场", "公司", "基金", "投资", "上涨", "下跌"}

# 太宽泛、不能作为关联依据的词（避免「都出现方案/政策」就被关联）
IGNORE_GENERIC = {
    "方案", "政策", "监管", "会议", "报告", "数据", "市场", "行业", "板块", "公司", "基金", "公募", "私募",
    "股票", "指数", "产品", "业务", "服务", "平台", "系统", "标准", "建设", "推进", "加快", "支持", "推动",
    "发展", "交易", "发行", "增长", "下降", "上涨", "下跌", "风险", "影响", "预期", "关注", "机会", "布局",
    "资金", "行情", "投资", "研究", "分析", "策略", "配置", "收益", "业绩", "机构", "券商", "银行", "保险",
    "经济", "金融", "资本", "企业", "项目", "领域", "产业", "板块", "个股", "龙头", "价值", "估值",
}


def _load_events():
    out = []
    for day in all_days("events"):
        for e in read_jsonl(DB / "events" / (day + ".jsonl")):
            if e.get("merged_into"):
                continue
            out.append(e)
    return out


def _parse_day(s):
    try:
        return datetime.date.fromisoformat((s or "")[:10])
    except Exception:
        return None


def _collect_keywords():
    """从 kg 词典 + 宏观词构建关键词权重表：词 -> 权重。"""
    kw = {}
    for name in MACRO_KEYWORDS:
        kw[name] = max(kw.get(name, 0), 3)
    for _tag, cfg in (TAG_CONFIGS or {}).items():
        for _theme, words in (cfg.get("themes") or {}).items():
            for w in words:
                w = str(w).strip()
                if len(w) >= 2:
                    kw[w] = max(kw.get(w, 0), 1 if w in GENERIC else 2)
        for c in cfg.get("companies") or []:
            c = str(c).strip()
            if len(c) >= 2:
                kw[c] = max(kw.get(c, 0), 4)
        for _idx, words in (cfg.get("indices") or {}).items():
            for w in words:
                w = str(w).strip()
                if len(w) >= 2:
                    kw[w] = max(kw.get(w, 0), 4)
        for p, spec in (cfg.get("products") or {}).items():
            for w in [p] + list(spec[3] if len(spec) > 3 else []):
                w = str(w).strip()
                if len(w) >= 2:
                    kw[w] = max(kw.get(w, 0), 5)
    return kw


KEYWORDS = _collect_keywords()
# 长词优先匹配，避免「华夏」抢占「华夏基金」等（这里只做集合，不需要位置）
_KW_BY_LEN = sorted(KEYWORDS, key=len, reverse=True)


def extract_signals(text):
    """抽取文本中出现的词典关键词 + 标题字符 2-gram。"""
    t = text or ""
    hits = set()
    for w in _KW_BY_LEN:
        if w in IGNORE_GENERIC:
            continue
        if w in t:
            hits.add(w)
    # 标题 2-gram（去掉标点空格后）
    clean = re.sub(r"[^\u4e00-\u9fa5A-Za-z0-9]", "", t)
    bigrams = set()
    for i in range(len(clean) - 1):
        bg = clean[i:i + 2]
        if bg in BAD_BIGRAMS:
            continue
        if any(ch in STOP_CHARS for ch in bg):
            continue
        bigrams.add(bg)
    return hits, bigrams


def _bigrams_of_title(title):
    clean = re.sub(r"[^\u4e00-\u9fa5A-Za-z0-9]", "", title or "")
    out = set()
    for i in range(len(clean) - 1):
        bg = clean[i:i + 2]
        if bg in BAD_BIGRAMS or any(ch in STOP_CHARS for ch in bg):
            continue
        out.add(bg)
    return out


class RelatedIndex:
    """预建倒排索引，支持反复查询每条事件的关联新闻。"""

    def __init__(self, events=None, max_days=30, top_n=5):
        self.events = events if events is not None else _load_events()
        self.max_days = max_days
        self.top_n = top_n
        self.by_id = {e["event_id"]: (i, e) for i, e in enumerate(self.events)}
        self.signals = []
        self.bigrams = []
        self.kw_index = defaultdict(set)
        self.bg_index = defaultdict(set)
        for i, e in enumerate(self.events):
            text = (e.get("title") or "") + " " + (e.get("summary") or "")
            kws, bgs = extract_signals(text)
            # 标题词权重更高：标题 2-gram 用于兜底
            tb = _bigrams_of_title(e.get("title") or "")
            self.signals.append(kws)
            self.bigrams.append(tb)
            for w in kws:
                self.kw_index[w].add(i)
            for bg in tb:
                self.bg_index[bg].add(i)

    def related_for(self, event_id, top_n=None, max_days=None, exclude_ids=None):
        max_days = max_days or self.max_days
        top_n = top_n or self.top_n
        if event_id not in self.by_id:
            return []
        ti, target = self.by_id[event_id]
        tday = _parse_day(target.get("pub_date") or target.get("date"))
        tk = self.signals[ti]
        tbg = self.bigrams[ti]
        tt = target.get("title") or ""
        tsum = target.get("summary") or ""
        ttags = set(target.get("tags") or [])
        tcat = target.get("cat") or ""
        exclude = set(exclude_ids or []) | {event_id}

        # 候选：共享关键词或标题 2-gram
        cand = set()
        for w in tk:
            cand |= self.kw_index.get(w, set())
        for bg in tbg:
            cand |= self.bg_index.get(bg, set())
        cand.discard(ti)

        scored = []
        for ci in cand:
            ce = self.events[ci]
            if ce.get("event_id") in exclude:
                continue
            cday = _parse_day(ce.get("pub_date") or ce.get("date"))
            if tday and cday:
                diff = abs((cday - tday).days)
                if diff > max_days:
                    continue
            else:
                diff = 31
            shared = tk & self.signals[ci]
            shared_bg = tbg & self.bigrams[ci]
            kw_score = sum(KEYWORDS.get(w, 1) for w in shared)
            # 公司/产品/指数等强关键词直接给较高基础分
            strong = sum(1 for w in shared if KEYWORDS.get(w, 1) >= 4)
            bg_score = min(6, len(shared_bg)) * 0.6
            # 必须至少有一个强关键词，或关键词总分>=3，或标题2-gram高度重叠(>=5)
            if strong < 1 and kw_score < 3 and len(shared_bg) < 5:
                continue
            score = kw_score + bg_score + strong * 1.5
            if tcat and ce.get("cat") and ce.get("cat") != tcat:
                score += 0.8  # 鼓励跨板块关联
            if tday and cday and cday != tday:
                score += 0.5  # 鼓励跨日期关联
            ctags = set(ce.get("tags") or [])
            if ttags & ctags:
                score += 1.2
            # 时间越近略加权（0~1.5）
            score += max(0.0, (max_days - diff) / max_days) * 1.0
            scored.append((score, ci, sorted(shared), sorted(shared_bg)[:6]))
        scored.sort(key=lambda x: (-x[0], self.events[x[1]].get("pub_date") or ""))
        picked = scored[:top_n]
        out = []
        for score, ci, shared, shared_bg in picked:
            ce = self.events[ci]
            out.append({
                "event_id": ce.get("event_id"),
                "title": ce.get("title") or "",
                "pub_date": ce.get("pub_date") or ce.get("date") or "",
                "cat": ce.get("cat") or "",
                "tags": list(ce.get("tags") or []),
                "url": ce.get("url") or "",
                "summary": (ce.get("summary") or "")[:220],
                "score": round(score, 2),
                "shared": shared[:8],
                "shared_title_grams": shared_bg,
            })
        return out


_INDEX_CACHE = {}


def get_index(max_days=30, top_n=5, refresh=False):
    key = (max_days, top_n)
    if refresh or key not in _INDEX_CACHE:
        _INDEX_CACHE[key] = RelatedIndex(max_days=max_days, top_n=top_n)
    return _INDEX_CACHE[key]


if __name__ == "__main__":
    import sys
    sys.path.insert(0, str(__import__("pathlib").Path(__file__).resolve().parent))
    import io
    sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8")
    idx = get_index()
    print("事件总数：%d，关键词数：%d" % (len(idx.events), len(KEYWORDS)))
    for e in idx.events[:3]:
        rel = idx.related_for(e["event_id"], top_n=5)
        print("\n[目标] %s %s %s" % (e.get("pub_date"), e.get("cat"), e.get("title", "")[:40]))
        for r in rel:
            print("   -> %s %s [%s] %s | 共享:%s" % (r["pub_date"], r["cat"], r["score"], r["title"][:40], ",".join(r["shared"][:5])))
