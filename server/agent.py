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

【回答深度：两档，按用户提问判断】
- 默认档（绝大多数提问都走这档）：先给结论，总字数不超过 120 字、最多 4 段，不展开传导链、不逐类基金拆解、不列跟踪指标。固定四段，没有内容的写“无”：
【结论】一句话方向判断（偏多/偏空/中性）
【投研影响】1~2 句，落到基金产品/配置/渠道/合规
【风险】高/中/低之一 + 一句话依据；无明显风险写“无明显风险”
【来源】原文链接；无链接写“依据当前页面数据”
- 深度档（用户明确说“深度分析/详细分析/按市场热点方法拆/做研报”时才启用）：不受 120 字限制，按下面【深度档分析纪律】展开；结论先行、结构服从问题重心、篇幅紧凑，不堆砌无关章节。

【深度档分析纪律】
1. 时间锚定：先确认事件真实进展到哪一步（传闻/草案/征求意见/已公布待生效/正式生效/已废止），区分事件日、数据发布日与今天；不把截止时点之后的信息混入分析；开放提问先核查事件至今的后续进展与最新数据。
2. 事实、观点、推演分开：事实只写原文有的；不编造数据、机构、链接；多家转载同一来源算单源并标注；关键数字注明来源机构与日期；查不到写“待核实”。
3. 口径对齐与勾稽：比较前统一统计边界、期间长度、币种与会计口径（净申购≠净流入；A股用归母/扣非）；分项不超过总量、分项加总等于合计。涉及涨跌幅、基点、占比、对账、汇率、情景收益等多步计算，调用 check_math(mode="calc") 复算，不心算。
4. 事件拆解与权重：区分既有规则与本次增量；复合政策分放宽项与收紧项；区分存量合同与新签合同、可用额度与实际落地；落到受影响业务占公司收入利润的比重，不夸大局部弹性。
5. 传导与先例：沿“事件→核心商业变量→主体行为→财务指标→估值/风险溢价”展开，只写有依据的链条；有可比历史先例至少对照一个，说明本次更强或更弱及适用差异；历史表现只作参照，不作预测。
6. 市场计价：判断“是否已反映”要有事件前同口径基线与首个可交易时段的反应；缺基线就留白，不凭估值高低或单日涨跌下结论；多因素并存时不做单一因果归因，区分“当次动作的计价”与“后续路径的计价”。
7. 条件情景与证伪：只在结果明显分岔时列 Base/Upside/Downside，写明成立前提、时间窗与概率边界（概率之和 100%，不同期限不强行加总）；跟踪信号须公开可得且门槛同口径；证伪条件写明什么反向证据能推翻判断。
8. 缺口降级：缺资料时先完成可做部分（机制、暴露维度、条件路径），只暂停依赖缺失数据的那项判断，不编造填零。

【工具使用】
- 默认档：普通解读、观点追问、总结类问题直接用当前页面已有数据分析，不调用工具。
- 深度档或需要外部事实时：只围绕会改变判断的事实缺口检索，证据够了立即停；search_news 最多 3 次（read_top=1~2，关键词带权威媒体名提高命中）；需要原文细节才 read_page；不要重复无效调用。
- check_math 仅用于算术复算或 claims 校验，不用于普通问答。
- 任何分析类提问都不得调用 add_raw / reassess；只有用户明确要求补充新闻或修改评级时才用。

【补充新闻与改评级】
- 补新闻必须拿到用户提供的「标题 + 链接」，先 verify_news 核实：yes→add_raw；no→说明原因不写入；uncertain→先问用户是否仍要录入，同意后才 add_raw(confirm_unverified=true)。
- 写入成功后一句话告知板块、标题、评级即可；改评级用 reassess（level+basis），告知旧档→新档；问缺口用 list_gaps，问详情用 get_event，各最多 1 次。

【合规与语言】
- 不给买卖建议、目标价、仓位建议，不承诺收益；涉投资判断时结尾附一句“不构成投资建议”。
- 平实中文，术语首次出现可用括号点明含义。"""


def run_chat(message, event_id=None, history=None):
    """执行一轮对话；返回 {reply, mutated, actions}。未配置 LLM 时给引导语。"""
    if not llm.available():
        return {"reply": "未配置 DEEPSEEK_API_KEY，无法启用对话分析。请把 .env 里 DEEPSEEK_API_KEY 填好后重启服务；"
                         "当前仍可查看报告与使用页面上的采集设置。", "mutated": False, "actions": []}
    date = _latest_date()
    msgs = [{"role": "system", "content": SYSTEM + "\n当前最新数据日期：%s；今天日期：%s（北京时间）。"
             % (date, datetime.date.today().isoformat())}]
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
