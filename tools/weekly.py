# -*- coding: utf-8 -*-
"""生成首页「本周新闻全景」：站在基金公司视角，归纳本周核心驱动与下周关注。

输出 db/weekly/<窗口结束日>.json，由 export_report.py 导出到页面视图；
每条结论通过 event_id 关联到原文事件，不编造数据。

用法：
    py -3 tools/weekly.py --date 2026-12-22
    py -3 tools/weekly.py --date 2026-12-22 --window-days 7
"""
import argparse, datetime, json, sys, time
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path[:0] = [str(HERE), str(ROOT / "server")]

from common import DB, all_days, read_jsonl  # noqa: E402
import sources as S  # noqa: E402
import llm  # noqa: E402

FOCUS_KEYWORDS = [ 
    # 投研·市场与资产
    "沪指", "上证指数", "深成指", "创业板指", "科创50", "北证", "A股", "沪深", "成交额",
    "两市", "大盘", "指数", "收盘", "国债", "债市", "收益率", "逆回购", "MLF", "DR00",
    "资金面", "央行", "利率", "降准", "降息", "LPR", "流动性", "黄金", "金价", "白银",
    "贵金属", "原油", "油价", "商品", "期货", "大宗", "美股", "道指", "纳指", "标普",
    "日经", "恒生", "港股", "欧股", "美联储", "美元", "非农", "CPI", "PCE", "日本央行",
    "欧洲央行", "海外", "全球市场", "韩国", "台股", "英国央行", "美债",
    # 产品·发行与创新
    "ETF", "指数基金", "被动", "产品", "发行", "募集", "新发", "成立", "上市", "联接基金",
    "REITs", "QDII", "基金合同", "费率", "管理费", "托管费", "销售服务费", "业绩比较基准",
    "指数授权", "申报", "获批", "产品创新",
    # 销售·资金与渠道
    "净申购", "净赎回", "净流入", "净流出", "申购", "赎回", "规模", "份额", "渠道", "代销",
    "银行", "券商", "三方", "投顾", "销售", "保有", "投资者", "资金流向",
    # 合规·监管与风险
    "监管", "证监会", "基金业协会", "中基协", "金融监管总局", "处罚", "警示函", "责令改正",
    "立案", "合规", "新规", "管理办法", "规定", "细则", "指引", "征求意见", "清盘", "清算",
    "违约", "流动性风险", "风险等级", "适当性", "整改",
    # 经营·同业与人事
    "基金公司", "公募", "基金经理", "高管", "董事长", "总经理", "人事", "离任", "任职",
    "变更", "股权", "经营", "营收", "利润", "竞争", "排名", "头部", "中小公募", "团队",
    "组织架构", "行业统计",
]
TAG_BONUS = {"ETF": "ETF资金", "科技": "科技", "AI": "人工智能", "黄金": "黄金"}


def _active_events(start, end):
    out = []
    for day in all_days("events"):
        for e in read_jsonl(DB / "events" / (day + ".jsonl")):
            if e.get("merged_into"):
                continue
            pd = e.get("pub_date") or ""
            if pd and start <= pd <= end:
                out.append(e)
    return out


def _latest_assessments():
    best = {}
    for day in all_days("assessments"):
        for a in read_jsonl(DB / "assessments" / (day + ".jsonl")):
            if a.get("superseded_by"):
                continue
            cur = best.get(a["event_id"])
            if cur is None or a.get("revision", 1) >= cur.get("revision", 1):
                best[a["event_id"]] = a
    return best


def _raw_sources(events):
    raws = {}
    for day in all_days("raw_news"):
        for r in read_jsonl(DB / "raw_news" / (day + ".jsonl")):
            raws[r["raw_id"]] = r
    out = {}
    for e in events:
        src = {"name": "原文", "url": e.get("url", "")}
        for rid in e.get("member_raw_ids") or []:
            r = raws.get(rid)
            if r:
                s = r.get("source") or {}
                src = {"name": s.get("name") or "原文", "url": r.get("url") or e.get("url", "")}
                break
        out[e["event_id"]] = src
    return out


def _select_events(events, latest, limit=150):
    """按基金公司关注关键词 + 风险等级挑选输入事件，控制模型输入体积。"""
    risk_w = {"high": 30, "mid": 10, "low": 3}
    scored = []
    for e in events:
        a = latest.get(e["event_id"]) or {}
        text = (e.get("title") or "") + " " + (e.get("summary") or "")
        score = risk_w.get(a.get("level"), 0)
        score += sum(8 for k in FOCUS_KEYWORDS if k in text)
        for tag, kw in TAG_BONUS.items():
            if tag in (e.get("tags") or []):
                score += 12 + (6 if kw in text else 0)
        if score > 0:
            scored.append((score, e))
    scored.sort(key=lambda x: (-x[0], x[1].get("pub_date") or "", x[1]["event_id"]))
    return [e for _, e in scored[:limit]]


REPORT_SYSTEM = """你是基金公司资深从业者，站在基金公司投研、产品、销售、合规、经营视角，
为首页「本周新闻全景」撰写「本周核心驱动」与「下周关注」。
只输出一个 JSON 对象，不要解释、不要 markdown 代码块。结构：
{
 "summary": "一句话概括本周对基金公司最重要的市场与行业主线（50~100字）",
 "drivers": [{"text": "本周核心驱动（一段话，严格控制在45~55字，最多不超过60字，写清结论、原因和对基金公司的影响，不分点、不加标签）", "event_ids": ["事件ID"]}],
 "next_week": [{"text": "下周关注（一句话）", "event_ids": ["事件ID"]}]
}
规则：
1. 只使用事件清单中的事实与数字，不得编造数据、机构或链接；每条都必须给出 event_ids，event_ids 只能引用清单内事件ID。
2. drivers 3~4 条，每条写成一段话，严格控制在 45~55 字（最多不超过 60 字，超过 60 字视为不合格，需要重写精简）。必须把核心结论、事件原因和对基金公司（投研、产品、销售、合规或经营）的影响压在同一条里，按“结论 + 事实原因 + 影响”的语序自然衔接；不要分点，不要加“总结/原因/影响”等标签，精炼不重复。示例：跨境ETF溢价近40%触发停牌、QDII限购收紧，销售端需前置风险提示与适当性管理，防范客诉。
3. next_week 2~3 条，写清下周需要跟踪的事件、数据或政策节点；每条一句话，不重复。
4. 不写具体投资建议、目标价、买卖方向或产品推荐。
5. 没有任何依据的内容不要写，宁可少写。"""


def _format_events(events):
    lines = []
    for e in sorted(events, key=lambda x: (x.get("pub_date") or "", x["event_id"])):
        d = (e.get("pub_date") or "")[5:]
        tags = ",".join(e.get("tags") or []) or "-"
        summary = (e.get("summary") or "").replace("\n", " ")[:130]
        lines.append("%s | %s | %s | %s | %s" % (
            e["event_id"], d, tags, e.get("title", ""), summary))
    return "\n".join(lines)


def _call_llm(events_txt, window_label):
    user = ("本周时间窗：%s\n事件清单（格式：事件ID | 日期 | 二级标签 | 标题 | 摘要）：\n%s\n\n"
            "请站在基金公司视角输出 JSON。" % (window_label, events_txt))
    last = None
    for _ in range(2):
        try:
            return llm.chat_json(REPORT_SYSTEM, user, timeout=150)
        except Exception as e:
            last = e
            time.sleep(1.0)
    raise last


def _clean_summary(text, limit=400):
    return " ".join(str(text or "").split())[:limit]


def _clean_ids(values, allowed):
    out = []
    for v in values or []:
        v = str(v).strip()
        if v in allowed and v not in out:
            out.append(v)
    return out


def _refs(ids, ev_map, src_map):
    out = []
    for eid in ids:
        e = ev_map.get(eid)
        if not e:
            continue
        s = src_map.get(eid) or {}
        out.append({
            "event_id": eid, "title": e.get("title", ""),
            "url": e.get("url") or s.get("url", ""),
            "source": s.get("name", "原文"),
            "date": _label(e.get("pub_date")),
        })
    return out


def _label(pd):
    try:
        d = datetime.date.fromisoformat(str(pd or "")[:10])
        return "%d月%d日" % (d.month, d.day)
    except ValueError:
        return str(pd or "")


def _clean_items(raw, allowed, ev_map, src_map, limit):
    out = []
    for x in raw or []:
        if isinstance(x, str):
            text, ids = x.strip(), []
        elif isinstance(x, dict):
            text = _clean_summary(x.get("text") or x.get("summary") or "", 240)
            ids = _clean_ids(x.get("event_ids") or x.get("event_id") or [], allowed)
        else:
            continue
        if not text or not ids:
            continue
        out.append({"text": text, "refs": _refs(ids[:4], ev_map, src_map)})
        if len(out) >= limit:
            break
    return out


def build_weekly(date, days=None):
    if not llm.available():
        print("!! 未配置 DEEPSEEK_API_KEY，跳过本周新闻全景生成")
        return None
    if days is None:
        days = S.effective_window()
    start, end = S.window_range(date, days)
    events = _active_events(start, end)
    if not events:
        print("!! 窗口 %s 至 %s 内没有事件，跳过本周新闻全景生成" % (start, end))
        return None
    latest = _latest_assessments()
    picked = _select_events(events, latest)
    print("本周新闻全景：窗口 %s 至 %s，窗口内事件 %d 个，送入模型 %d 个"
          % (start, end, len(events), len(picked)), flush=True)
    ev_map = {e["event_id"]: e for e in picked}
    src_map = _raw_sources(picked)
    allowed = set(ev_map)
    window_label = "%s 至 %s" % (start, end)

    payload = _call_llm(_format_events(picked), window_label)
    if not isinstance(payload, dict):
        raise RuntimeError("模型返回不是 JSON 对象")

    drivers = _clean_items(payload.get("drivers"), allowed, ev_map, src_map, 4)
    for _ in range(2):
        if drivers and len(drivers) >= 3 and all(len(x.get("text") or "") <= 65 for x in drivers):
            break
        retry = _call_llm(_format_events(picked), window_label)
        if not isinstance(retry, dict):
            continue
        retry_drivers = _clean_items(retry.get("drivers"), allowed, ev_map, src_map, 4)
        if retry_drivers:
            payload, drivers = retry, retry_drivers

    out = {
        "date": end, "window_start": start, "window_end": end, "window_days": days,
        "generated_at": datetime.datetime.now().isoformat(timespec="seconds"),
        "summary": _clean_summary(payload.get("summary"), 300) or "本周暂无足够新闻归纳基金公司主线。",
        "drivers": drivers,
        "next_week": _clean_items(payload.get("next_week"), allowed, ev_map, src_map, 3),
    }
    path = DB / "weekly" / (end + ".json")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8")
    print("本周新闻全景已写入：%s（驱动 %d 条，下周关注 %d 条）"
          % (path, len(out["drivers"]), len(out["next_week"])))
    return out


def main():
    ap = argparse.ArgumentParser(description="生成首页本周新闻全景（基金公司视角：核心驱动 + 下周关注）")
    ap.add_argument("--date", default=datetime.date.today().isoformat())
    ap.add_argument("--window-days", type=int, default=None)
    a = ap.parse_args()
    build_weekly(a.date, days=a.window_days)


if __name__ == "__main__":
    main()
