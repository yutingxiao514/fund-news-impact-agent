# -*- coding: utf-8 -*-
"""对话智能体（framework 实现：Pydantic AI）。

默认实现：/api/chat 走本模块；设环境变量 AGENT_IMPL=legacy 可回退 server/agent.py（手写循环）。
工具实现统一在 server/agent_tools.py（同一套逻辑，两套实现共用）。
对外接口保持与 legacy 一致：run_chat(message, event_id=None, history=None) -> {reply, mutated, actions}
"""
import datetime
import os
import sys
from pathlib import Path
from typing import Optional

ROOT = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT / "tools"), str(ROOT / "server")]

import llm  # noqa: E402  同时负责加载 .env
import agent_tools as T  # noqa: E402
from agent_tools import _latest_date, _latest_assessment, _find_event  # noqa: E402
from agent import SYSTEM  # noqa: E402  两套实现共用同一提示词，避免行为漂移

from pydantic_ai import Agent, RunContext  # noqa: E402
from pydantic_ai.models.openai import OpenAIChatModel  # noqa: E402
from pydantic_ai.providers.openai import OpenAIProvider  # noqa: E402
from pydantic_ai.messages import ModelRequest, ModelResponse, UserPromptPart, TextPart  # noqa: E402


class _Deps:
    """本轮对话的运行上下文：记录工具调用与是否写库（对应 legacy 的 actions / mutated）。"""

    def __init__(self):
        self.actions = []
        self.mutated = False


def _run_tool(ctx: RunContext[_Deps], name, args, fn, **kw):
    try:
        res = fn(**kw)
    except Exception as e:  # 与 legacy 行为一致：异常转为 error 结果，不中断本轮
        res = {"error": str(e)}
    if T.is_mutated(name, res):
        ctx.deps.mutated = True
    ctx.deps.actions.append({"tool": name, "args": args, "result": res})
    return res


# ---------------- 工具定义（Pydantic AI 按类型注解 + docstring 自动生成 schema） ----------------

def list_gaps(ctx: RunContext[_Deps], date: Optional[str] = None) -> dict:
    """列出当期覆盖缺口（哪些标签/来源没采到）与待分析 raw 数量。"""
    return _run_tool(ctx, "list_gaps", {"date": date} if date else {}, T.list_gaps, date=date)


def search_news(ctx: RunContext[_Deps], query: str, read_top: int = 2) -> dict:
    """用搜索 API 检索新闻线索（只读，不入库）。read_top 为抓取前 N 条结果的正文片段数（0-3）。"""
    return _run_tool(ctx, "search_news", {"query": query, "read_top": read_top},
                     T.search_news, query=query, read_top=read_top)


def read_page(ctx: RunContext[_Deps], url: str) -> dict:
    """抓取指定链接的页面标题与正文片段（只读，不入库），用于分析未收录的链接或核实内容。"""
    return _run_tool(ctx, "read_page", {"url": url}, T.read_page, url=url)


def verify_news(ctx: RunContext[_Deps], url: str, title: str) -> dict:
    """核实一条新闻是否真实存在：抓取页面比对标题 + 搜索交叉验证；返回 exists=yes/no/uncertain 与理由。"""
    return _run_tool(ctx, "verify_news", {"url": url, "title": title}, T.verify_news, url=url, title=title)


def add_raw(ctx: RunContext[_Deps], url: str, title: str, summary: str = "", source_name: str = "",
            cat: Optional[str] = None, confirm_unverified: bool = False) -> dict:
    """补充新闻入库：调用前须拿到用户提供的「标题+链接」；自动先核实再分析并归入分类板块（可选 cat 指定板块）。
    核实结果 uncertain 且用户明确同意仍要录入时传 confirm_unverified=true（将标记 need_review）。"""
    args = {"url": url, "title": title, "summary": summary, "source_name": source_name,
            "cat": cat, "confirm_unverified": confirm_unverified}
    return _run_tool(ctx, "add_raw", args, T.add_raw, url=url, title=title, summary=summary,
                     source_name=source_name, cat=cat, confirm_unverified=confirm_unverified)


def reassess(ctx: RunContext[_Deps], event_id: str, level: str, basis: str) -> dict:
    """修改某条新闻的风险评级（high/mid/low）与一句话文字依据，追加新版本 revision+1。"""
    return _run_tool(ctx, "reassess", {"event_id": event_id, "level": level, "basis": basis},
                     T.reassess, event_id=event_id, level=level, basis=basis)


def get_event(ctx: RunContext[_Deps], event_id: str) -> dict:
    """查看某个事件的标题、观点、当前评级与依据。"""
    return _run_tool(ctx, "get_event", {"event_id": event_id}, T.get_event, event_id=event_id)


def check_math(ctx: RunContext[_Deps], mode: str = "calc", payload: Optional[dict] = None) -> dict:
    """确定性计算与校验（只读，不入库）。mode=calc 计算涨跌幅/基点/占比/加总对账/汇率折算/情景收益；mode=claims 校验证据时点、事件法律状态、传导链与市场计价证据是否齐备。"""
    return _run_tool(ctx, "check_math", {"mode": mode, "payload": payload},
                     T.check_math, mode=mode, payload=payload)


TOOL_FUNCS = [list_gaps, search_news, read_page, verify_news, add_raw, reassess, get_event, check_math]


def _build_agent(system_prompt):
    key = (os.environ.get("DEEPSEEK_API_KEY") or "").strip()
    base = (os.environ.get("DEEPSEEK_BASE_URL") or "https://api.deepseek.com").rstrip("/")
    mname = os.environ.get("DEEPSEEK_MODEL") or "deepseek-chat"
    model = OpenAIChatModel(mname, provider=OpenAIProvider(base_url=base, api_key=key))
    return Agent(model, system_prompt=system_prompt, deps_type=_Deps, tools=TOOL_FUNCS)


def _history_to_messages(history):
    msgs = []
    for m in (history or [])[-10:]:
        role = m.get("role")
        content = m.get("content", "")
        if role == "user":
            msgs.append(ModelRequest(parts=[UserPromptPart(content=content)]))
        elif role == "assistant":
            msgs.append(ModelResponse(parts=[TextPart(content=content)]))
    return msgs


def run_chat(message, event_id=None, history=None):
    """执行一轮对话；返回 {reply, mutated, actions}（与 legacy 同结构）。"""
    if not llm.available():
        return {"reply": "未配置 DEEPSEEK_API_KEY，无法启用对话分析。请把 .env 里 DEEPSEEK_API_KEY 填好后重启服务；"
                         "当前仍可查看报告与使用页面上的采集设置。", "mutated": False, "actions": []}
    date = _latest_date()
    agent = _build_agent(SYSTEM + "\n当前最新数据日期：%s；今天日期：%s（北京时间）。"
                         % (date, datetime.date.today().isoformat()))
    msgs = _history_to_messages(history)
    ctx = ""
    if event_id:
        ev = _find_event(event_id)
        if ev:
            a = _latest_assessment(event_id) or {}
            ctx = ("（用户当前正在看事件 %s：《%s》，当前评级 %s，依据：%s）"
                   % (event_id, ev.get("title", "")[:40], a.get("level"), a.get("basis", "")))
    prompt = (message + "\n" + ctx).strip()
    deps = _Deps()
    try:
        res = agent.run_sync(prompt, deps=deps, message_history=msgs or None)
        reply = (getattr(res, "output", None) or "").strip()
    except Exception as e:
        return {"reply": "分析助手暂时无法完成请求：%s" % str(e)[:200],
                "mutated": deps.mutated, "actions": deps.actions}
    return {"reply": reply, "mutated": deps.mutated, "actions": deps.actions}
