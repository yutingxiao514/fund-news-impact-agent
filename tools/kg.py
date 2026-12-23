# -*- coding: utf-8 -*-
"""按栏目生成知识图谱视图（供页面「其他」二级分类右侧展示）。

口径：读取 db/events 全部日期（不随首页时间窗裁剪），按标签筛选该栏目的全部新闻事件。
当前仅内置 ETF 的词典配置；以后要支持 科技 / AI / 黄金，只需在 TAG_CONFIGS 里增加一项，
export_report.py 会自动把所有配置生成的数据带进页面，模板按栏目名对应展示。
"""
import math
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import DB, all_days, read_jsonl
import dates

ETF_CONFIG = {
    "themes": {
        "宽基指数": ["宽基", "沪深300", "中证500", "中证1000", "中证2000", "中证A500", "A500", "上证50", "中证800"],
        "科创": ["科创", "科创板"],
        "半导体芯片": ["半导体", "芯片", "集成电路", "存储", "晶圆"],
        "科技软件": ["软件", "科技", "算力", "人工智能", "AI", "机器人", "通信", "计算机", "互联网", "消费电子"],
        "美股QDII": ["纳指", "纳斯达克", "标普500", "美股", "标普油气", "标普"],
        "港股跨境": ["港股", "恒生", "恒指", "南向", "港股通", "跨境", "QDII", "日经", "亚洲"],
        "债券": ["债券", "债基", "政金债", "存单", "同业存单", "REITs", "科创债"],
        "红利高股息": ["红利", "高股息", "低波"],
        "黄金": ["黄金", "金价", "贵金属"],
        "创新药": ["创新药", "生物科技", "医药"],
        "能源化工": ["能源化工", "化工", "光伏", "油气", "煤炭", "新能源"],
        "消费": ["消费", "食品饮料", "白酒"],
        "主动ETF": ["主动ETF"],
        "全市场ETF": [],  # 兜底：未命中任何具体赛道的泛 ETF 新闻
    },
    "fallback_theme": "全市场ETF",
    "events": {
        "资金净流入": ["净流入", "净申购", "吸金", "净买入", "资金流入", "加仓", "扫货", "借ETF", "借道ETF", "进场"],
        "资金净流出": ["净流出", "净赎回", "赎回", "抛售", "减持", "份额创近一年新低"],
        "高溢价停牌": ["溢价", "停牌", "风险提示"],
        "举牌增持": ["举牌", "增持"],
        "成立发行": ["成立", "募集", "上报", "合同生效", "获批发售", "首只ETF"],
        "清盘预警": ["清盘", "规模不足", "低于5000万", "清算", "合同终止"],
        "限购调整": ["限购", "暂停申购", "限额", "大额申购"],
        "成交放量": ["成交额", "成交", "放量"],
        "调仓调样": ["调仓", "换仓", "调样", "重仓股", "持仓"],
        "分红": ["分红"],
        "两融": ["融资融券", "两融"],
    },
    "companies": ["华泰柏瑞", "易方达", "华夏", "嘉实", "南方东英", "南方", "国泰", "广发", "富国", "博时",
                  "招商", "景顺长城", "汇添富", "天弘", "宏利", "海富通", "华商", "永赢", "银华", "建信",
                  "浦银", "华安", "平安", "万家", "工银", "景顺"],
    "indices": {
        "沪深300": ["沪深300"],
        "中证500": ["中证500"],
        "中证1000": ["中证1000"],
        "中证A500": ["中证A500", "A500"],
        "上证科创板50": ["上证科创板50", "科创板50", "科创50"],
        "创业板指": ["创业板"],
        "纳斯达克100": ["纳斯达克100", "纳斯达克", "纳指100", "纳指"],
        "标普500": ["标普500"],
        "恒生指数": ["恒生指数", "恒指"],
        "恒生科技": ["恒生科技"],
        "中证港股通": ["港股通"],
    },
    "index_theme": {
        "沪深300": "宽基指数", "中证500": "宽基指数", "中证1000": "宽基指数", "中证A500": "宽基指数",
        "创业板指": "宽基指数", "上证科创板50": "科创",
        "纳斯达克100": "美股QDII", "标普500": "美股QDII",
        "恒生指数": "港股跨境", "恒生科技": "港股跨境", "中证港股通": "港股跨境",
    },
    # 产品：名称 -> (基金公司, 跟踪指数 or None, 覆盖赛道, 别名)
    "products": {
        "华泰柏瑞沪深300ETF": ("华泰柏瑞", "沪深300", ["宽基指数"], ["华泰柏瑞沪深300ETF"]),
        "华夏沪深300ETF": ("华夏", "沪深300", ["宽基指数"], ["华夏沪深300ETF"]),
        "华泰柏瑞中证A500ETF": ("华泰柏瑞", "中证A500", ["宽基指数"], ["华泰柏瑞中证A500ETF"]),
        "广发中证1000ETF": ("广发", "中证1000", ["宽基指数"], ["广发中证1000ETF"]),
        "嘉实中证500ETF": ("嘉实", "中证500", ["宽基指数"], ["嘉实中证500ETF"]),
        "易方达上证科创板50ETF": ("易方达", "上证科创板50", ["科创"], ["易方达上证科创板50ETF"]),
        "华夏科创半导体ETF": ("华夏", None, ["科创", "半导体芯片"], ["华夏科创半导体ETF", "科创半导体ETF华夏"]),
        "富国纳斯达克100ETF": ("富国", "纳斯达克100", ["美股QDII"], ["富国纳斯达克100ETF"]),
        "国泰纳指ETF": ("国泰", "纳斯达克100", ["美股QDII"], ["纳指ETF国泰", "国泰基金纳指ETF", "国泰纳指ETF"]),
        "博时恒生港股通红利低波动ETF": ("博时", "中证港股通", ["港股跨境", "红利高股息"], ["博时恒生港股通红利低波动ETF"]),
        "广发中证港股通内地金融ETF": ("广发", "中证港股通", ["港股跨境"], ["广发中证港股通内地金融ETF"]),
        "富国中证全指软件ETF": ("富国", None, ["科技软件"], ["富国中证全指软件ETF"]),
        "华泰柏瑞东南亚科技ETF": ("华泰柏瑞", None, ["科技软件"], ["华泰柏瑞东南亚科技ETF"]),
        "易方达机器人ETF": ("易方达", None, ["科技软件"], ["易方达机器人ETF", "易方达国证机器人产业ETF"]),
        "建信能源化工ETF": ("建信", None, ["能源化工"], ["建信能源化工ETF", "能源化工ETF建信"]),
    },
    "min_event": 3,      # 事件类型至少相关新闻数
    "min_theme_event": 2,  # 赛道—事件连线最小共现
    "min_theme_company": 3,
    "min_index": 2,
    "min_product": 2,
    "top_company": 10,
}

TECH_CONFIG = {
    "themes": {
        "半导体芯片": ["半导体", "芯片", "存储", "晶圆", "SK海力士", "美光", "台积电", "集成电路", "先进封装",
                       "HBM", "光刻", "刻蚀", "沪硅产业", "佰维存储", "中昊芯英", "晶存科技", "出口管制"],
        "电子与硬件": ["电子", "PCB", "元器件", "面板", "DRAM", "消费电子", "手机", "苹果", "硬件"],
        "AI与算力": ["算力", "人工智能", "AI", "英伟达", "GPU", "AIDC", "数据中心", "光模块", "CPO", "服务器",
                     "大模型", "智能体"],
        "软件与互联网": ["软件", "互联网", "网络安全", "云计算", "操作系统", "应用软件", "工业软件", "信创", "计算机"],
        "机器人与具身智能": ["机器人", "具身智能", "人形机器人", "机械臂", "DexRUA"],
        "港股科技": ["恒生科技", "港股科技", "港股", "恒指", "恒生指数", "南向"],
        "美股科技": ["美股", "纳指", "纳斯达克", "费城半导体", "科技股", "标普500"],
        "日韩科技": ["韩国", "KOSPI", "日经", "日本", "日韩", "软银"],
        "A股科技": ["创业板指", "创业板", "科创50", "科创板50", "A股", "沪指", "深成指", "上证指数"],
        "科技主题基金": ["科技主题基金", "科技ETF", "科技基金", "科技主题", "科技类基金", "半导体ETF",
                         "半导体主题ETF", "软件ETF", "机器人ETF", "科创半导体ETF", "科技股基金", "公募"],
        "科技综合": [],  # 兜底：未命中具体主题的泛科技新闻
    },
    "fallback_theme": "科技综合",
    "events": {
        "行情涨跌": ["收涨", "收跌", "涨超", "跌超", "高开", "低开", "开盘", "收盘", "大涨", "大跌", "走强", "走弱",
                     "上涨", "下跌", "反弹", "回落", "飘红", "普跌", "普涨", "拉升", "失守"],
        "技术产品发布": ["发布", "推出", "量产", "突破", "首款", "上线", "开源", "首发", "新品"],
        "机构观点": ["评级", "目标价", "看好", "研报", "券商", "基金经理", "展望", "共识", "建议", "晨会", "关注"],
        "政策监管": ["政策", "监管", "证监会", "四部门", "方案", "规定", "调查", "处罚", "违法", "约谈", "管理办法"],
        "资金流入": ["净流入", "净申购", "吸金", "加仓", "增持", "举牌", "买入", "布局"],
        "资金流出": ["净流出", "净赎回", "减持", "清仓", "抛售", "赎回", "流出"],
        "发行募集": ["成立", "募集", "发行", "上报", "备案", "获批", "合同生效", "首只"],
        "产能涨价": ["涨价", "提价", "扩产", "产能", "短缺", "需求", "订单", "出货", "涨价函"],
        "业绩财报": ["财报", "营收", "利润", "业绩", "季报", "年报", "交付", "盈利"],
    },
    "companies": ["英伟达", "美光", "SK海力士", "台积电", "英特尔", "微软", "谷歌", "苹果", "特斯拉", "华为",
                  "中芯国际", "中际旭创", "新易盛", "沪硅产业", "佰维存储", "寒武纪", "海光信息", "中昊芯英",
                  "晶存科技", "易方达", "华夏", "华泰柏瑞", "广发", "富国", "汇添富", "招商", "嘉实", "国泰",
                  "景顺长城", "景顺", "博时", "南方"],
    "indices": {
        "恒生科技": ["恒生科技"],
        "创业板指": ["创业板指", "创业板"],
        "纳斯达克100": ["纳斯达克100", "纳指100", "纳指"],
        "韩国KOSPI": ["韩国KOSPI", "KOSPI", "韩国综指"],
        "费城半导体": ["费城半导体"],
        "日经225": ["日经225", "日经"],
        "科创50": ["科创50", "科创板50"],
    },
    "index_theme": {
        "恒生科技": "港股科技", "创业板指": "A股科技", "科创50": "A股科技",
        "纳斯达克100": "美股科技", "费城半导体": "美股科技",
        "韩国KOSPI": "日韩科技", "日经225": "日韩科技",
    },
    "products": {
        "华夏科创半导体ETF": ("华夏", None, ["半导体芯片"], ["华夏科创半导体ETF", "科创半导体ETF华夏"]),
        "易方达机器人ETF": ("易方达", None, ["机器人与具身智能"], ["易方达机器人ETF", "易方达国证机器人产业ETF"]),
        "富国中证全指软件ETF": ("富国", None, ["软件与互联网"], ["富国中证全指软件ETF"]),
        "纳指科技ETF景顺": ("景顺长城", None, ["美股科技"], ["纳指科技ETF景顺"]),
    },
    "min_event": 3,
    "min_theme_event": 3,
    "min_theme_company": 3,
    "min_index": 2,
    "min_product": 2,
    "min_company": 2,
    "top_company": 12,
}

AI_CONFIG = {
    "themes": {
        "大模型与应用": ["大模型", "ChatGPT", "Gemini", "Claude", "Anthropic", "OpenAI", "智能体", "AI应用", "Grok",
                         "开源", "模型", "算法", "推理"],
        "算力与芯片": ["算力", "英伟达", "GPU", "芯片", "半导体", "台积电", "HBM", "存储", "美光", "服务器",
                       "光模块", "CPU"],
        "数据中心与能源": ["数据中心", "AIDC", "能源", "电力", "液冷", "基础设施", "算力中心"],
        "机器人与具身智能": ["机器人", "具身智能", "人形机器人", "DexRUA", "机械臂"],
        "AI政策与监管": ["政策", "监管", "证监会", "四部门", "国家数据局", "合作组织", "方案", "会议", "理事会",
                         "王毅", "张国清", "查处", "人工智能合作"],
        "AI投融资与估值": ["融资", "估值", "市值", "泡沫", "私募", "投资", "减持", "财报", "IPO", "上市", "备案",
                           "资本", "付费"],
        "金融机构AI": ["工作台", "自动下单", "智能投顾", "投顾", "券商", "银行", "金融机构", "金融AI", "AI+金融",
                       "私募", "招商证券", "南方基金", "华夏基金", "公募"],
        "海外AI动态": ["美股", "纳斯达克", "纳指", "港股", "海外AI", "欧洲", "日本", "韩国", "美国"],
        "AI安全与风险": ["安全", "风险", "攻击", "网络攻击", "威胁", "通胀", "资本充足", "泡沫", "放缓", "失业", "伦理"],
        "AI综合": [],  # 兜底
    },
    "fallback_theme": "AI综合",
    "events": {
        "资金动向": ["净流入", "净申购", "吸金", "加仓", "增持", "减持", "清仓", "融资", "投资", "私募", "基金",
                     "市值", "估值", "备案"],
        "行情表现": ["收涨", "收跌", "涨超", "跌超", "大涨", "大跌", "走强", "走弱", "上涨", "下跌", "反弹",
                     "回落", "高开", "低开", "拉升", "飘红", "普跌"],
        "产品发布": ["发布", "推出", "上线", "开源", "新模型", "版本", "首款", "量产", "首发"],
        "政策监管": ["政策", "监管", "证监会", "四部门", "国家数据局", "合作组织", "方案", "会议", "调查", "处罚",
                     "查处", "约谈"],
        "业绩商业化": ["营收", "利润", "业绩", "财报", "付费", "收入", "交付", "订单", "盈利", "变现"],
        "机构观点": ["评级", "目标价", "看好", "研报", "券商", "基金经理", "展望", "警告", "共识", "调查", "建议"],
        "风险警示": ["泡沫", "风险", "警告", "放缓", "威胁", "攻击", "通胀", "估值过高", "看跌", "警示", "担忧"],
    },
    "companies": ["英伟达", "Anthropic", "OpenAI", "美光", "智谱", "台积电", "英特尔", "谷歌", "微软", "腾讯",
                  "阿里", "百度", "字节", "华为", "AMD", "博通", "甲骨文", "Meta", "特斯拉", "Robinhood",
                  "中际旭创", "新易盛", "寒武纪", "海光信息", "科大讯飞", "商汤", "月之暗面",
                  "南方基金", "华夏基金", "招商证券"],
    "indices": {
        "纳斯达克100": ["纳斯达克100", "纳指100", "纳指"],
        "创业板指": ["创业板指", "创业板"],
        "科创50": ["科创50", "科创板50"],
    },
    "index_theme": {
        "纳斯达克100": "海外AI动态", "创业板指": "AI投融资与估值", "科创50": "算力与芯片",
    },
    "products": {},
    "min_event": 3,
    "min_theme_event": 4,
    "min_theme_company": 2,
    "min_index": 2,
    "min_product": 2,
    "min_company": 2,
    "top_company": 12,
}

GOLD_CONFIG = {
    "themes": {
        "金价行情": ["金价", "现货黄金", "COMEX黄金", "盎司", "黄金期货", "纽约金", "伦敦金"],
        "美联储与美元": ["美联储", "加息", "降息", "美元指数", "美元", "美债", "实际利率", "通胀", "就业"],
        "白银与贵金属": ["白银", "贵金属", "铂金", "钯金", "银价"],
        "避险与地缘": ["避险", "地缘", "委内瑞拉", "局势", "冲突", "央行购金", "购金"],
        "黄金股与ETF": ["黄金股", "黄金ETF", "赤峰黄金", "黄金板块", "黄金产业", "贵金属板块"],
        "机构研判": ["期货", "道富", "BCA", "光大", "华泰", "评级", "展望", "预测", "目标价", "操作", "建议", "观点"],
        "黄金综合": [],  # 兜底
    },
    "fallback_theme": "黄金综合",
    "events": {
        "价格上涨": ["上涨", "收涨", "涨超", "站上", "突破", "反弹", "走高", "涨0", "涨1", "涨2", "涨3", "创新高",
                     "偏强", "拉升", "涨近"],
        "价格下跌": ["下跌", "收跌", "跌超", "失守", "回落", "抛售", "走低", "下挫", "下行", "跌0", "跌1", "跌2",
                     "跌3", "跌4", "大跌"],
        "加息与紧缩": ["加息", "紧缩", "鹰派", "利率", "收益率", "降息"],
        "避险需求": ["避险", "地缘", "局势", "冲突", "央行购金", "购金", "风险"],
        "机构评级": ["评级", "下调", "上调", "减持", "中性", "观点", "建议", "展望", "预测", "操作"],
        "资金流向": ["净流入", "净流出", "持仓", "增持", "减持", "ETF"],
    },
    "companies": ["赤峰黄金", "紫金矿业", "山东黄金", "招金矿业", "中金黄金", "湖南黄金", "西部黄金", "道富",
                  "BCA", "光大期货", "华泰期货", "南华期货", "永安期货", "易方达", "华夏", "华安", "博时",
                  "广发", "国泰", "汇添富"],
    "indices": {
        "现货黄金": ["现货黄金", "伦敦金"],
        "COMEX黄金": ["COMEX黄金", "纽约金"],
        "白银": ["白银", "COMEX白银", "沪银"],
    },
    "index_theme": {
        "现货黄金": "金价行情", "COMEX黄金": "金价行情", "白银": "白银与贵金属",
    },
    "products": {},
    "min_event": 3,
    "min_theme_event": 2,
    "min_theme_company": 1,
    "min_index": 2,
    "min_product": 2,
    "min_company": 1,
    "top_company": 10,
}

# 新增栏目只需在这里加配置（结构同 ETF_CONFIG）
TAG_CONFIGS = {
    "ETF": ETF_CONFIG,
    "科技": TECH_CONFIG,
    "AI": AI_CONFIG,
    "黄金": GOLD_CONFIG,
}

# ---------- 布局参数（与页面 SVG viewBox 坐标一致，单位≈知识图谱里的 1 个坐标单位） ----------
R_TH, R_SAT_IN, R_SAT_OUT, R_CORE = 2.35, 5.35, 7.0, 0.62
CHARW = {"index": 0.24, "event": 0.26, "company": 0.26, "product": 0.24}
FONTSIZE = {"index": 0.23, "event": 0.25, "company": 0.25, "product": 0.23}


def load_tag_events(tag):
    """读取 db/events 全部日期（跳过已合并条目），筛选带该标签或标题含该标签的事件。"""
    out = []
    for day in all_days("events"):
        for e in read_jsonl(DB / "events" / (day + ".jsonl")):
            if e.get("merged_into"):
                continue
            if tag in (e.get("tags") or []) or tag in (e.get("title") or ""):
                out.append(e)
    out.sort(key=lambda e: (e.get("pub_date") or e.get("date") or "", e.get("event_id") or ""), reverse=True)
    return out


def _extract(events, cfg):
    themes, events_kw = cfg["themes"], cfg["events"]
    fallback = cfg.get("fallback_theme")
    theme_hits = {t: set() for t in themes}
    ev_hits = {k: set() for k in events_kw}
    comp_hits = {}
    idx_hits = {k: set() for k in cfg["indices"]}
    prod_hits = {k: set() for k in cfg["products"]}
    te_pairs, tc_pairs = {}, {}
    all_hits = set()

    for i, e in enumerate(events):
        t = (e.get("title") or "") + " " + (e.get("summary") or "")
        all_hits.add(i)
        ts = [th for th, kws in themes.items() if kws and any(w in t for w in kws)]
        if not ts and fallback in themes:
            ts = [fallback]
        es = [k for k, kws in events_kw.items() if any(w in t for w in kws)]
        cs = [c for c in cfg["companies"] if c in t]
        if "南方东英" in cs and "南方" in cs:
            cs.remove("南方")
        if "景顺长城" in cs and "景顺" in cs:
            cs.remove("景顺")
        cs = [("景顺长城" if c == "景顺" else c) for c in cs]
        ix = [k for k, kws in cfg["indices"].items() if any(w in t for w in kws)]
        ps = [p for p, spec in cfg["products"].items() if any(a in t for a in spec[3])]
        for th in ts:
            theme_hits.setdefault(th, set()).add(i)
        for k in es:
            ev_hits[k].add(i)
        for c in cs:
            comp_hits.setdefault(c, set()).add(i)
        for k in ix:
            idx_hits[k].add(i)
        for p in ps:
            prod_hits[p].add(i)
        for th in ts:
            for k in es:
                te_pairs[(th, k)] = te_pairs.get((th, k), 0) + 1
            for c in cs:
                tc_pairs[(th, c)] = tc_pairs.get((th, c), 0) + 1
    return {
        "all": all_hits, "theme": theme_hits, "event": ev_hits, "company": comp_hits,
        "index": idx_hits, "product": prod_hits, "te": te_pairs, "tc": tc_pairs,
    }


def _circ_mean(pairs):
    s = sum(w * math.sin(math.radians(a)) for a, w in pairs)
    c = sum(w * math.cos(math.radians(a)) for a, w in pairs)
    return math.degrees(math.atan2(s, c))


def _relax(items, radius, extra=0.45):
    """圆周角度松弛：按标签宽度把挤在一起的节点推开，避免文字重叠。
    items: [(name, kind, anchor_deg)] -> {name: angle_deg}"""
    items = sorted(items, key=lambda x: -x[2])
    n = len(items)
    if n == 0:
        return {}
    half = [math.degrees((len(name) * CHARW[kind] + 0.28) / 2 / radius) for name, kind, _ in items]
    angs = [it[2] for it in items]
    for _ in range(1500):
        moved = False
        for i in range(n):
            j = (i + 1) % n
            a1 = angs[i]
            a2 = angs[j] - 360 if j == 0 else angs[j]
            need = half[i] + half[j] + extra
            gap = a1 - a2
            if gap < need:
                shift = (need - gap) / 2
                angs[i] += shift
                angs[j] -= shift
                moved = True
        if not moved:
            break
    return {it[0]: ((a + 180) % 360) - 180 for it, a in zip(items, angs)}


def build_tag_view(tag, cfg):
    events = load_tag_events(tag)
    if not events:
        return None
    hits = _extract(events, cfg)

    news = [[e.get("title") or "", dates.format_label(e.get("pub_date") or e.get("date")), e.get("url") or ""]
            for e in events]

    def days_idx(s):
        return sorted(s, reverse=True)

    # ---- 实体节点（label 即 id）----
    nodes = [{"id": tag, "type": "core", "w": len(events), "n": days_idx(hits["all"])}]

    themes = {k: v for k, v in hits["theme"].items() if v}
    for th in sorted(themes, key=lambda k: (-len(themes[k]), k)):
        nodes.append({"id": th, "type": "theme", "w": len(themes[th]), "n": days_idx(themes[th])})

    ev_items = [(k, v) for k, v in hits["event"].items() if len(v) >= cfg["min_event"]]
    ev_items.sort(key=lambda kv: (-len(kv[1]), kv[0]))
    evs = [k for k, _ in ev_items]
    for k, v in ev_items:
        nodes.append({"id": k, "type": "event", "w": len(v), "n": days_idx(v)})

    idxs = sorted(((k, v) for k, v in hits["index"].items() if len(v) >= cfg["min_index"]),
                  key=lambda kv: (-len(kv[1]), kv[0]))
    idx_names = [k for k, _ in idxs]
    for k, v in idxs:
        nodes.append({"id": k, "type": "index", "w": len(v), "n": days_idx(v)})

    prods = {p: hits["product"][p] for p in cfg["products"] if len(hits["product"][p]) >= cfg["min_product"]}
    prod_company = {p: cfg["products"][p][0] for p in prods}
    comp_counts = {c: len(v) for c, v in hits["company"].items()}
    for c in prod_company.values():
        comp_counts.setdefault(c, 0)
    min_comp = cfg.get("min_company", 1)
    top_comps = [(c, n) for c, n in sorted(comp_counts.items(), key=lambda kv: (-kv[1], kv[0]))
                 if n >= min_comp][:cfg["top_company"]]
    comps = {c: n for c, n in top_comps}
    for c in prod_company.values():
        comps.setdefault(c, comp_counts.get(c, 0))
    comp_list = sorted(comps, key=lambda x: (-comps[x], x))
    for c in comp_list:
        nodes.append({"id": c, "type": "company", "w": comps[c],
                      "n": days_idx(hits["company"].get(c, set()))})
    for p in sorted(prods, key=lambda x: (-len(prods[x]), x)):
        nodes.append({"id": p, "type": "product", "w": len(prods[p]), "n": days_idx(prods[p])})

    # ---- 关系边： [源, 目标, 类别, 权重] ----
    edges = []
    for th, s in themes.items():
        edges.append([tag, th, "core", len(s)])
    for ix in idx_names:
        th = cfg["index_theme"].get(ix)
        if th in themes:
            edges.append([ix, th, "index", len(hits["index"][ix])])
    for (th, k), w in sorted(hits["te"].items()):
        if th in themes and k in evs and w >= cfg["min_theme_event"]:
            edges.append([th, k, "theme_event", w])
    for (th, c), w in sorted(hits["tc"].items()):
        if th in themes and c in comps and w >= cfg["min_theme_company"]:
            edges.append([th, c, "company", w])
    for p, spec in cfg["products"].items():
        if p not in prods:
            continue
        c, ix, ths = spec[0], spec[1], spec[2]
        if c in comps:
            edges.append([c, p, "product", 1])
        if ix in idx_names:
            edges.append([p, ix, "product", 1])
        else:
            for th in ths:
                if th in themes:
                    edges.append([p, th, "product", 1])

    # 兜底连通：若某节点因阈值未连上任何边，则挂到共现最多的主题上，避免出现孤点
    connected = set()
    for e in edges:
        connected.add(e[0]); connected.add(e[1])
    for k in evs:
        if k not in connected:
            cand = [(w, a) for (a, b), w in hits["te"].items() if b == k and a in themes]
            if cand:
                w, a = max(cand)
                edges.append([a, k, "theme_event", w])
    for c in comp_list:
        if c not in connected:
            cand = [(w, a) for (a, b), w in hits["tc"].items() if b == c and a in themes]
            if cand:
                w, a = max(cand)
                edges.append([a, c, "company", w])
    for p in prods:
        if p not in connected:
            for th in cfg["products"][p][2]:
                if th in themes:
                    edges.append([p, th, "product", 1])
                    break

    # ---- 布局：中心 + 赛道圈 + 内圈(指数/事件) + 外圈(公司/产品) ----
    th_list = [n["id"] for n in nodes if n["type"] == "theme"]
    ang_deg = {t: 90 - i * 360 / len(th_list) for i, t in enumerate(th_list)}

    # 卫星锚点
    in_items, out_items = [], []
    for ix in idx_names:
        th = cfg["index_theme"].get(ix)
        if th in ang_deg:
            in_items.append((ix, "index", ang_deg[th]))
    for k in evs:
        ps = [(ang_deg[a], w) for (a, b), w in hits["te"].items()
              if b == k and a in ang_deg and w >= cfg["min_theme_event"]]
        in_items.append((k, "event", _circ_mean(ps) if ps else 90.0))
    for ci, c in enumerate(comp_list):
        ps = [(ang_deg[a], w) for (a, b), w in hits["tc"].items()
              if b == c and a in ang_deg and w >= cfg["min_theme_company"]]
        if not ps:
            ps = [(ang_deg[th], 1) for p, (pc, ix, ths, al) in cfg["products"].items()
                  if p in prods and pc == c for th in ths if th in ang_deg]
        out_items.append((c, "company", _circ_mean(ps) if ps else 90.0 - 360.0 * ci / max(1, len(comp_list))))
    for p in prods:
        c, ix, ths, al = cfg["products"][p]
        anchor = ang_deg.get(ix)
        if anchor is None:
            anchor = next((ang_deg[th] for th in ths if th in ang_deg), 90.0)
        out_items.append((p, "product", anchor))

    ang_in = _relax(in_items, R_SAT_IN)
    ang_out = _relax(out_items, R_SAT_OUT)

    by_id = {n["id"]: n for n in nodes}
    by_id[tag].update({"x": 0.0, "y": 0.0, "r": R_CORE})

    def node_r(kind, w):
        if kind == "theme":
            return 0.16 + 0.055 * math.sqrt(w)
        if kind == "event":
            return 0.14 + 0.050 * math.sqrt(w)
        if kind == "product":
            return 0.13 + 0.040 * math.sqrt(w)
        return 0.15 + 0.050 * math.sqrt(w)

    for t in th_list:
        a = math.radians(ang_deg[t])
        n = by_id[t]
        n.update({"x": round(R_TH * math.cos(a), 3), "y": round(R_TH * math.sin(a), 3),
                  "r": round(node_r("theme", n["w"]), 3)})

    for ring, items, angs in (("inner", in_items, ang_in), ("outer", out_items, ang_out)):
        rad = R_SAT_IN if ring == "inner" else R_SAT_OUT
        for name, kind, _ in items:
            a = math.radians(angs[name])
            n = by_id[name]
            n.update({"x": round(rad * math.cos(a), 3), "y": round(rad * math.sin(a), 3),
                      "r": round(node_r(kind, n["w"]), 3)})

    # ---- 标签位置与文字锚点 ----
    def place_label(n, radius, fs, kind):
        a = math.atan2(n["y"], n["x"]) if (n["x"] or n["y"]) else math.pi / 2
        ca, sa = math.cos(a), math.sin(a)
        lx = (radius + 0.36) * ca
        ly = (radius + 0.36) * sa
        ha = "start" if ca > 0.18 else ("end" if ca < -0.18 else "middle")
        va = "top" if sa > 0.30 else ("bottom" if sa < -0.30 else "middle")
        if ha == "middle":
            lx = (radius + 0.36 + 0.12) * ca
        n.update({"lx": round(lx, 3), "ly": round(ly, 3), "ha": ha, "va": va, "fs": fs})
        return n

    xmin = ymin = 1e9
    xmax = ymax = -1e9

    def stretch(x, y, hw=0.0, hh=0.0):
        nonlocal xmin, ymin, xmax, ymax
        xmin = min(xmin, x - hw); xmax = max(xmax, x + hw)
        ymin = min(ymin, y - hh); ymax = max(ymax, y + hh)

    for n in nodes:
        stretch(n["x"], n["y"], n["r"], n["r"])
        kind = n["type"]
        if kind == "core":
            n.update({"lx": 0.0, "ly": 0.98, "ha": "middle", "va": "top", "fs": 0.24})
            stretch(0, 0, 0.62, 0.62)
            stretch(0, 0.98, 0.55, 0.3)
        elif kind == "theme":
            place_label(n, R_TH, 0.26, kind)
        else:
            radius = R_SAT_OUT if kind in ("company", "product") else R_SAT_IN
            place_label(n, radius, FONTSIZE[kind], kind)
        if kind != "core":
            fs = n["fs"]
            w = len(n["id"]) * fs * 0.98
            h = fs * 1.15
            lx, ly, ha, va = n["lx"], n["ly"], n["ha"], n["va"]
            if ha == "start":
                stretch(lx + w / 2, ly, w / 2, 0)
            elif ha == "end":
                stretch(lx - w / 2, ly, w / 2, 0)
            else:
                stretch(lx, ly, w / 2, 0)
            if va == "top":
                stretch(lx, ly + h / 2, 0, h / 2)
            elif va == "bottom":
                stretch(lx, ly - h / 2, 0, h / 2)
            else:
                stretch(lx, ly, 0, h / 2)

    pad = 0.55
    vx, vy = xmin - pad, ymin - pad
    vw, vh = (xmax - xmin) + 2 * pad, (ymax - ymin) + 2 * pad
    view_box = "%.2f %.2f %.2f %.2f" % (vx, vy, vw, vh)

    counts = {"core": 1, "theme": len(th_list), "event": len(evs),
              "index": len(idx_names), "company": len(comps), "product": len(prods)}
    day_list = sorted({(e.get("date") or e.get("pub_date") or "")[:10] for e in events if (e.get("date") or e.get("pub_date"))})
    date_range = ""
    if day_list:
        date_range = "%s ~ %s" % (dates.format_label(day_list[0]), dates.format_label(day_list[-1]))

    return {
        "tag": tag,
        "count": len(events),
        "days": day_list,
        "range": date_range,
        "viewBox": view_box,
        "counts": counts,
        "news": news,
        "nodes": nodes,
        "edges": edges,
    }


def build_kg_views():
    """生成所有已配置栏目的知识图谱视图：{tag: view}。失败不影响导出主流程。"""
    out = {}
    for tag, cfg in TAG_CONFIGS.items():
        try:
            v = build_tag_view(tag, cfg)
            if v:
                out[tag] = v
        except Exception as e:  # 单个栏目失败不影响其他栏目
            print("!! 知识图谱生成失败（%s）：%s" % (tag, e))
    return out


if __name__ == "__main__":
    views = build_kg_views()
    for tag, v in views.items():
        print("%s: 新闻 %d 条，节点 %d，连线 %d，日期 %s" %
              (tag, v["count"], len(v["nodes"]), len(v["edges"]), v["range"]))
