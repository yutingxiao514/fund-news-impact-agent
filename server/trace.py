# -*- coding: utf-8 -*-
"""每轮对话的可观测记录：db/trace/<YYYY-MM-DD>.jsonl

每条：{trace_id, session_id, impl, model, prompt_version, user_msg, event_id,
       tool_calls[{tool, args}], mutated, reply_chars, latency_ms, outcome, at}
只写本地文件，不外发任何遥测。
"""
import datetime
import hashlib
import os
import sys
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT / "tools"), str(ROOT / "server")]

from common import DB, append_jsonl  # noqa: E402


def prompt_version(system_prompt):
    return "p" + hashlib.md5((system_prompt or "").encode("utf-8")).hexdigest()[:8]


def log_trace(session_id, user_msg, impl, actions=None, reply="", latency_ms=0,
              mutated=False, event_id=None, prompt_ver="", date=None):
    date = date or datetime.date.today().isoformat()
    tools = []
    for a in actions or []:
        r = a.get("result") if isinstance(a.get("result"), dict) else {}
        tools.append({"tool": a.get("tool"), "args": a.get("args") or {},
                      "error": bool(r.get("error")) if r else False})
    rec = {
        "trace_id": "tr-" + uuid.uuid4().hex[:10],
        "session_id": session_id or "",
        "impl": impl,
        "model": os.environ.get("DEEPSEEK_MODEL") or "deepseek-chat",
        "prompt_version": prompt_ver,
        "user_msg": (user_msg or "")[:500],
        "event_id": event_id or "",
        "tool_calls": tools,
        "mutated": bool(mutated),
        "reply_chars": len(reply or ""),
        "latency_ms": int(latency_ms),
        "outcome": "ok",
        "at": datetime.datetime.now().isoformat(timespec="seconds"),
    }
    try:
        append_jsonl(DB / "trace" / (date + ".jsonl"), [rec])
    except Exception:
        pass
    return rec["trace_id"]
