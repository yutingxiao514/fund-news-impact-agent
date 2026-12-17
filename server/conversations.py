# -*- coding: utf-8 -*-
"""对话会话持久化：db/conversations/<YYYY-MM-DD>.jsonl

每条记录：{session_id, role, content, actions, at}
用途：刷新页面/换设备后仍能从服务端恢复对话上下文（不再只靠前端传 history）。
"""
import datetime
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT / "tools"), str(ROOT / "server")]

from common import DB, read_jsonl, append_jsonl  # noqa: E402


def _dir():
    d = DB / "conversations"
    d.mkdir(parents=True, exist_ok=True)
    return d


def new_session_id():
    import uuid
    return "s-" + uuid.uuid4().hex[:12]


def append_message(session_id, role, content, actions=None, date=None):
    if not session_id:
        return
    date = date or datetime.date.today().isoformat()
    rec = {
        "session_id": session_id,
        "role": role,
        "content": content or "",
        "actions": actions or [],
        "at": datetime.datetime.now().isoformat(timespec="seconds"),
    }
    append_jsonl(_dir() / (date + ".jsonl"), [rec])


def load_history(session_id, limit=10):
    """按时间顺序取该会话最近 limit 条 user/assistant 消息，返回 [{role, content}]。"""
    if not session_id:
        return []
    rows = []
    for p in sorted(_dir().glob("*.jsonl")):
        for r in read_jsonl(p):
            if r.get("session_id") == session_id and r.get("role") in ("user", "assistant"):
                rows.append(r)
    rows = rows[-limit:]
    return [{"role": r["role"], "content": r.get("content", "")} for r in rows]


def load_session(session_id):
    """取回某会话全部记录（回放/审计用）。"""
    out = []
    for p in sorted(_dir().glob("*.jsonl")):
        for r in read_jsonl(p):
            if r.get("session_id") == session_id:
                out.append(r)
    return out
