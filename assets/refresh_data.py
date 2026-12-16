# -*- coding: utf-8 -*-
"""刷新增量新闻与机构观点（5 标签体系）。

由 report_data.py 导入时自动应用：把新一轮联网检索到的专文新闻追加到对应标签板块，
并追加新的机构观点组（eu 与新闻 u 精确匹配，用于详情页「查看机构分析原文」按钮）。

链接铁律：仅使用原文专文，早报/周报/合集/栏目滚动页不作为来源。

标签板块下标（si）：
    0 = 宏观政策（货币/财政/宏观监管/顶层会议/总量制度）
    1 = 市场资金（行情/指数/资金流向/回购/汇率/商品盘面/流动性）
    2 = 行业产业（产业链供需/行业专项政策/行业竞争/产业景气）
    3 = 公司主体（个体公告/财报/人事/处罚/违约/评级）
    4 = 海外跨境（海外央行/海外数据/海外市场/地缘经济）
"""

# 按板块下标追加的新闻（每轮重爬后填写，可重复追加；apply_refresh 按 URL 去重）
REFRESH_ITEMS = {
    0: [
        # {"t": "标题", "u": "原文链接", "s": "摘要", "src": [{"n": "来源名", "u": "来源链接"}], "d": "日期"},
    ],
    1: [],
    2: [],
    3: [],
    4: [],
}

# 新增机构观点组（id 唯一；eu 必须与某条新闻 u 精确匹配）
REFRESH_INST_GROUPS = [
    # {"id": "i11", "name": "事件名", "event": "事件描述", "eu": "对应新闻原文链接",
    #  "views": [{"org": "机构名", "stance": "卖方/买方/评价方", "t": "观点", "u": "观点原文链接"}],
    #  "impact": "对大类资产/行业/公司的影响"},
]


def apply_refresh(news_sections, inst_sections):
    """按 URL 去重追加新闻与机构观点（幂等，可重复运行）。"""
    stats = {"news": 0, "institutions": 0}
    existing = {it["u"] for s in news_sections for it in s["items"]}
    for si, items in REFRESH_ITEMS.items():
        if si < 0 or si >= len(news_sections):
            continue
        for it in items:
            if it["u"] not in existing:
                news_sections[si]["items"].append(it)
                existing.add(it["u"])
                stats["news"] += 1
    for g in REFRESH_INST_GROUPS:
        if not any(x.get("id") == g.get("id") for x in inst_sections):
            inst_sections.append(g)
            stats["institutions"] += 1
    return stats
