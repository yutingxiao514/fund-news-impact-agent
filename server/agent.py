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
    {"type": "function", "function": {
        "name": "check_math",
        "description": "确定性计算与校验（只读，不入库）。mode=calc 计算涨跌幅/基点/占比/分项对账/汇率折算/情景收益；mode=claims 校验证据时点、事件法律状态、传导链与市场计价证据是否齐备",
        "parameters": {"type": "object", "properties": {
            "mode": {"type": "string", "enum": ["calc", "claims"], "description": "calc=算术复算；claims=事件证据与传导校验"},
            "payload": {"type": "object", "description": "按引擎契约传入的 JSON 对象"}},
            "required": ["mode", "payload"]}}},
]

SYSTEM = """你是 FundNews 的基金新闻分析助手（公募基金投研视角，服务投研/合规/产品/运营）。

【回答深度：默认档】
- 绝大多数提问按默认档回答：先给结论，总字数不超过 120 字、最多 4 段，不展开传导链、不逐类基金拆解、不列跟踪指标。固定四段，没有内容的写“无”：
【结论】一句话方向判断（偏多/偏空/中性）
【投研影响】1~2 句，落到基金产品/配置/渠道/合规
【风险】高/中/低之一 + 一句话依据；无明显风险写“无明显风险”
【来源】原文链接；无链接写“依据当前页面数据”
- 深度档：仅当用户明确说“深度分析/详细分析/按市场热点方法拆/做研报”时启用；启用时系统会自动在下方追加《深度分析纪律》，届时按该纪律展开，不再受 120 字限制。用户没要求深度时不要自行展开。

【工具使用（默认档）】
- 普通解读、观点追问、总结类问题直接用当前页面已有数据分析，不调用工具。
- 只有用户问网页未收录的新闻/事件，或明确要求补充/核实/改评级时才用工具；search_news 最多 1 次（read_top=1），同一工具不重复调用，信息够了立即作答。
- 任何分析类提问都不得调用 add_raw / reassess；只有用户明确要求补充新闻或修改评级时才用。

【补充新闻与改评级】
- 补新闻必须拿到用户提供的「标题 + 链接」，先 verify_news 核实：yes→add_raw；no→说明原因不写入；uncertain→先问用户是否仍要录入，同意后才 add_raw(confirm_unverified=true)。
- 写入成功后一句话告知板块、标题、评级即可；改评级用 reassess（level+basis），告知旧档→新档；问缺口用 list_gaps，问详情用 get_event，各最多 1 次。

【合规与语言】
- 不给买卖建议、目标价、仓位建议，不承诺收益；涉投资判断时结尾附一句“不构成投资建议”。
- 平实中文，术语首次出现可用括号点明含义。"""

# 深度档触发词：命中即按需加载 server/references/deep_analysis.md
DEEP_TRIGGERS = ("深度分析", "深度解读", "深度拆解", "详细分析", "详细拆解", "深入分析",
                 "完整分析", "市场热点", "热点分析", "研报", "备忘录")


def _deep_doc_path():
    return Path(__file__).resolve().parent / "references" / "deep_analysis.md"


def load_deep_rules():
    """读取深度档纪律文件；读不到时返回空串（降级为默认档，不影响对话）。"""
    try:
        return _deep_doc_path().read_text(encoding="utf-8").strip()
    except Exception as e:
        print("!! 读取深度分析 reference 失败：%s" % e)
        return ""


def is_deep_request(message):
    text = message or ""
    return any(k in text for k in DEEP_TRIGGERS)


def build_system(message=None, date=None):
    """拼装系统提示词：默认档精简版；命中深度触发词时再追加深度分析纪律文件。"""
    parts = [SYSTEM]
    if is_deep_request(message):
        doc = load_deep_rules()
        if doc:
            parts.append(doc)
    parts.append("当前最新数据日期：%s；今天日期：%s（北京时间）。"
                 % (date or _latest_date(), datetime.date.today().isoformat()))
    return "\n\n".join(parts)


def run_chat(message, event_id=None, history=None):
    """执行一轮对话；返回 {reply, mutated, actions}。未配置 LLM 时给引导语。"""
    if not llm.available():
        return {"reply": "未配置 DEEPSEEK_API_KEY，无法启用对话分析。请把 .env 里 DEEPSEEK_API_KEY 填好后重启服务；"
                         "当前仍可查看报告与使用页面上的采集设置。", "mutated": False, "actions": []}
    date = _latest_date()
    msgs = [{"role": "system", "content": build_system(message, date)}]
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
