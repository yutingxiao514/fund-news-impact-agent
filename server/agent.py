# -*- coding: utf-8 -*-
"""对话智能体（legacy 实现：手写 DeepSeek function-calling 循环）。

保留作为回退实现：设环境变量 AGENT_IMPL=legacy 时 /api/chat 使用本模块；
默认实现见 server/agent_fw.py（Pydantic AI）。
工具实现统一在 server/agent_tools.py，两套实现共用。
"""
import json, sys, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT / "tools"), str(ROOT / "server")]

import llm  # noqa: E402
import agent_tools as T  # noqa: E402
from agent_tools import _latest_date, _latest_assessment, _find_event  # noqa: E402

TOOLS = [
    {"type": "function", "function": {
        "name": "list_gaps",
        "description": "列出当期覆盖缺口（哪些标签/来源没采到）与待分析 raw 数量",
        "parameters": {"type": "object", "properties": {"date": {"type": "string"}}, "required": []}}},
    {"type": "function", "function": {
        "name": "search_news",
        "description": "用搜索 API 检索新闻线索（可抓前 N 条正文用于分析；只读，不入库）",
        "parameters": {"type": "object", "properties": {
            "query": {"type": "string"},
            "read_top": {"type": "integer", "description": "抓取前 N 条结果的正文片段（0-3，默认 2）"}},
            "required": ["query"]}}},
    {"type": "function", "function": {
        "name": "read_page",
        "description": "抓取指定链接的页面标题与正文片段（只读，不入库），用于分析未收录的链接或核实内容",
        "parameters": {"type": "object", "properties": {"url": {"type": "string"}}, "required": ["url"]}}},
    {"type": "function", "function": {
        "name": "verify_news",
        "description": "核实一条新闻是否真实存在：抓取页面比对标题 + 搜索交叉验证；返回 exists=yes/no/uncertain 与理由",
        "parameters": {"type": "object", "properties": {
            "url": {"type": "string"}, "title": {"type": "string"}}, "required": ["url", "title"]}}},
    {"type": "function", "function": {
        "name": "add_raw",
        "description": "补充新闻入库：必须先核实；调用前须拿到用户提供的「标题+链接」。自动分析并归入分类板块（可选 cat 指定板块）；未核实需用户确认时传 confirm_unverified=true",
        "parameters": {"type": "object", "properties": {
            "url": {"type": "string"}, "title": {"type": "string"},
            "summary": {"type": "string"}, "source_name": {"type": "string"},
            "cat": {"type": "string", "enum": ["宏观政策", "市场资金", "行业产业", "公司主体", "海外跨境"],
                    "description": "用户明确指定分类板块时才传；未指定不传，由系统自动分类"},
            "confirm_unverified": {"type": "boolean",
                                   "description": "仅当核实结果为 uncertain 且用户明确同意仍要录入时传 true"}},
            "required": ["url", "title"]}}},
    {"type": "function", "function": {
        "name": "reassess",
        "description": "修改某条新闻的风险评级（high/mid/low）与一句话文字依据，追加新版本 revision+1",
        "parameters": {"type": "object", "properties": {
            "event_id": {"type": "string"}, "level": {"type": "string", "enum": ["high", "mid", "low"]},
            "basis": {"type": "string"}}, "required": ["event_id", "level", "basis"]}}},
    {"type": "function", "function": {
        "name": "get_event",
        "description": "查看某个事件的标题、观点、当前评级与依据",
        "parameters": {"type": "object", "properties": {"event_id": {"type": "string"}}, "required": ["event_id"]}}},
]

SYSTEM = """你是 FundNews 的基金新闻分析助手（专业基金从业人员视角，面向投研/合规/产品/运营）。
能力与边界：
- 只用工具与库内数据回答，不编造新闻、数据、链接；无依据就如实说未找到。
- 风险评级只有三档 high/mid/low + 风险点文字 + 一句话依据（basis），不使用任何分数或评分卡。

【场景一：用户问网页没收录的新闻 / 事件】
1. 先用 search_news(query, read_top=2) 检索；必要时用 read_page(url) 读取指定链接正文。
2. 有依据才分析，回复必须包含：事实要点、归属的 5 标签之一、观点 1~3 句、风险评级（high/mid/low，附风险点与 basis）、来源链接。
3. 必须明确标注「未在当前页面/未入库」；这一场景不要调用 add_raw。
4. 结尾询问：是否要把这条补充进本期？补充需要用户提供「标题 + 链接」。
5. 搜不到或打不开就如实说明，不编造。

【场景二：用户明确说要补充新闻】
1. 必须拿到用户提供的「标题 + 链接」，缺任何一个就追问，不得自行编造标题或链接。
2. 先调用 verify_news(url, title) 核实：
   - exists=yes → 调用 add_raw 写入并分析；
   - exists=no → 告知原因（打不开/标题不符/黑名单），不写入，请用户更换链接；
   - exists=uncertain → 告知「无法核实」并询问是否仍要录入；用户明确同意后才调用 add_raw(confirm_unverified=true)（将标记 need_review 待复核）。
3. 分类板块：用户指定了板块（宏观政策/市场资金/行业产业/公司主体/海外跨境）就传 cat；若与内容明显不符，先提醒用户，用户坚持再传；未指定则不传 cat，由系统自动分类。
4. 补充成功后回复：已加入哪个板块、标题、评级与依据、来源；若结果有 cat_note 一并说明。
5. 用户改评级：用 reassess（必须给 level 和 basis），告知旧档位与新档位。
6. 用户问漏了什么：用 list_gaps；问某条详情：用 get_event。
回复简洁中文，先给结论，再列要点，不超过 8 行。"""


def run_chat(message, event_id=None, history=None):
    """执行一轮对话；返回 {reply, mutated, actions}。未配置 LLM 时给引导语。"""
    if not llm.available():
        return {"reply": "未配置 DEEPSEEK_API_KEY，无法启用对话分析。请把 .env 里 DEEPSEEK_API_KEY 填好后重启服务；"
                         "当前仍可查看报告与使用页面上的采集设置。", "mutated": False, "actions": []}
    date = _latest_date()
    msgs = [{"role": "system", "content": SYSTEM + "\n当前最新数据日期：%s。" % date}]
    for m in (history or [])[-8:]:
        if m.get("role") in ("user", "assistant"):
            msgs.append({"role": m["role"], "content": m.get("content", "")})
    ctx = ""
    if event_id:
        ev = _find_event(event_id)
        if ev:
            a = _latest_assessment(event_id) or {}
            ctx = ("（用户当前正在看事件 %s：《%s》，当前评级 %s，依据：%s）"
                   % (event_id, ev.get("title", "")[:40], a.get("level"), a.get("basis", "")))
    msgs.append({"role": "user", "content": (message + "\n" + ctx).strip()})

    mutated, actions = False, []
    for _ in range(6):
        msg = llm.chat(msgs, tools=TOOLS)
        tcs = msg.get("tool_calls") or []
        if not tcs:
            return {"reply": (msg.get("content") or "").strip(), "mutated": mutated, "actions": actions}
        msgs.append({"role": "assistant", "content": msg.get("content") or "", "tool_calls": tcs})
        for tc in tcs:
            fn = (tc.get("function") or {}).get("name")
            try:
                args = json.loads((tc.get("function") or {}).get("arguments") or "{}")
            except Exception:
                args = {}
            try:
                res = T.call_tool(fn, args)
            except Exception as e:
                res = {"error": str(e)}
            if T.is_mutated(fn, res):
                mutated = True
            actions.append({"tool": fn, "args": args, "result": res})
            msgs.append({"role": "tool", "tool_call_id": tc.get("id", fn),
                         "content": json.dumps(res, ensure_ascii=False)[:6000]})
    return {"reply": "已执行多步操作，请查看结果；如需继续请直接说。", "mutated": mutated, "actions": actions}
