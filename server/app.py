# -*- coding: utf-8 -*-
"""FundNews 本地后端（FastAPI）：报告、采集设置、定时调度、手动触发、对话补料。

启动：
    .venv\\Scripts\\python.exe -m uvicorn server.app:app --host 127.0.0.1 --port 8765
然后打开 http://127.0.0.1:8765/
"""
import json, os, time, sys, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT / "tools"), str(ROOT / "server")]

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel

import llm
import search
import pipeline
import scheduler
import conversations
import trace
import sources as S

_IMPL_CACHE = {}


def _agent_impl():
    """按 AGENT_IMPL 选对话助手实现：framework（默认，Pydantic AI）| legacy（手写循环）。"""
    name = (os.environ.get("AGENT_IMPL") or "framework").strip().lower()
    if name not in _IMPL_CACHE:
        if name == "legacy":
            import agent as m
            _IMPL_CACHE["name"] = "legacy"
            _IMPL_CACHE["mod"] = m
        else:
            try:
                import agent_fw as m
                _IMPL_CACHE["name"] = "framework"
                _IMPL_CACHE["mod"] = m
            except Exception as e:  # 框架不可用时回退 legacy，保证服务可用
                print("[chat] agent_fw 不可用，回退 legacy：%s" % e, flush=True)
                import agent as m
                _IMPL_CACHE["name"] = "legacy"
                _IMPL_CACHE["mod"] = m
    return _IMPL_CACHE["name"], _IMPL_CACHE["mod"]

ASSETS = ROOT / "assets"
app = FastAPI(title="FundNews Agent", version="2.0")


@app.on_event("startup")
def _startup():
    scheduler.init()
    scheduler.apply(S.load_settings())


@app.on_event("shutdown")
def _shutdown():
    scheduler.shutdown()


def _latest_issue():
    idx = ASSETS / "fundnews-db" / "index.json"
    if idx.exists():
        d = json.loads(idx.read_text(encoding="utf-8"))
        issues = d.get("issues") or []
        if issues:
            return issues[-1]
    return None


# ---------------- 页面 ----------------
@app.get("/")
def page():
    p = ASSETS / "fundnews.html"
    if not p.exists():
        raise HTTPException(404, "fundnews.html 不存在，请先运行 run.py --rebuild")
    return FileResponse(p, media_type="text/html; charset=utf-8")


# ---------------- API ----------------
@app.get("/api/ping")
def ping():
    st = S.load_settings()
    return {"ok": True, "date": _latest_date(),
            "llm_configured": llm.available(), "search_configured": search.available(),
            "agent_impl": _agent_impl()[0],
            "schedule": scheduler.status(), **_window_info(st)}


def _latest_date():
    try:
        return json.loads((ROOT / "db" / "meta.json").read_text(encoding="utf-8")).get("date")
    except Exception:
        return datetime.date.today().isoformat()


def _window_info(st=None):
    """生效窗口信息：未启用定时采集→默认 7 天；启用定时→按 settings.window_days。"""
    st = st if st is not None else S.load_settings()
    days = S.effective_window(st)
    start, end = S.window_range(datetime.date.today(), days)
    return {"effective_window": days, "window_start": start, "window_end": end,
            "schedule_enabled": bool((st.get("schedule") or {}).get("enabled"))}


@app.get("/api/report")
def report():
    iss = _latest_issue()
    if not iss:
        raise HTTPException(404, "暂无报告存档")
    p = ASSETS / "fundnews-db" / iss["file"]
    return JSONResponse(json.loads(p.read_text(encoding="utf-8")))


def _sources_view(settings):
    cfg = S.load_sources()
    out = []
    for s in cfg["sources"]:
        out.append({"id": s["id"], "name": s["name"], "tier": s.get("tier"),
                    "domain": s["domain"], "kind": (s.get("crawl") or {}).get("kind"),
                    "enabled": S.source_enabled(s, settings)})
    return out


@app.get("/api/settings")
def get_settings():
    st = S.load_settings()
    return {"settings": st, "sources": _sources_view(st), "schedule_status": scheduler.status(),
            **_window_info(st)}


class SettingsIn(BaseModel):
    schedule: dict | None = None
    window_days: int | None = None
    channels: dict | None = None
    sources_enabled: dict | None = None


@app.post("/api/settings")
def post_settings(inp: SettingsIn):
    st = S.load_settings()
    upd = inp.model_dump(exclude_none=True)
    for k, v in upd.items():
        if isinstance(v, dict) and isinstance(st.get(k), dict):
            st[k].update(v)
        else:
            st[k] = v
    if inp.window_days is not None:
        st["window_days"] = max(1, min(30, int(inp.window_days)))
    S.save_settings(st)
    nxt = scheduler.apply(st)
    return {"ok": True, "settings": st, "next_run_time": nxt, **_window_info(st)}


class RunIn(BaseModel):
    date: str | None = None
    skip_collect: bool = False
    skip_analyze: bool = False


@app.post("/api/run")
def run_now(inp: RunIn | None = None):
    inp = inp or RunIn()
    jid = pipeline.start_job(date=inp.date, skip_collect=inp.skip_collect, skip_analyze=inp.skip_analyze)
    return {"job_id": jid}


@app.get("/api/run/{job_id}")
def run_status(job_id: str):
    job = pipeline.JOBS.get(job_id)
    if not job:
        raise HTTPException(404, "job 不存在")
    return job


@app.get("/api/runs")
def list_runs(limit: int = 50):
    """采集记录：手动采集与定时采集的历史（最近在前）。"""
    return {"runs": pipeline.load_history(limit=limit)}


class ChatIn(BaseModel):
    message: str
    event_id: str | None = None
    history: list | None = None
    session_id: str | None = None


@app.post("/api/chat")
def chat(inp: ChatIn):
    impl_name, impl = _agent_impl()
    session_id = inp.session_id or conversations.new_session_id()
    history = inp.history
    if not history:
        history = conversations.load_history(session_id, limit=10)  # 刷新后从服务端恢复上下文
    t0 = time.time()
    res = impl.run_chat(inp.message, event_id=inp.event_id, history=history)
    latency_ms = int((time.time() - t0) * 1000)
    if res.get("mutated"):
        r = pipeline.render_only()
        res["report_updated"] = r["ok"]
    # 会话落库 + trace（仅本地文件）
    try:
        conversations.append_message(session_id, "user", inp.message)
        conversations.append_message(
            session_id, "assistant", res.get("reply", ""),
            actions=[{"tool": a.get("tool"), "args": a.get("args") or {}} for a in res.get("actions", [])])
        prompt_ver = ""
        try:
            prompt_ver = trace.prompt_version(getattr(impl, "SYSTEM", ""))
        except Exception:
            pass
        trace.log_trace(session_id, inp.message, impl_name, actions=res.get("actions", []),
                        reply=res.get("reply", ""), latency_ms=latency_ms,
                        mutated=bool(res.get("mutated")), event_id=inp.event_id, prompt_ver=prompt_ver)
    except Exception as e:
        print("[chat] persist/trace failed: %s" % e, flush=True)
    res["session_id"] = session_id
    res["impl"] = impl_name
    return res


@app.get("/api/gaps")
def gaps(date: str | None = None):
    date = date or _latest_date()
    p = ROOT / "db" / "gaps" / (date + ".json")
    if not p.exists():
        return {"date": date, "gaps": [], "pending_raw_ids": []}
    return json.loads(p.read_text(encoding="utf-8"))
