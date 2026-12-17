# -*- coding: utf-8 -*-
"""跑一期流水线：collect（采集）→ analyze（LLM 分析）→ run.py --rebuild（重渲染）。

供 /api/run、调度器、对话补料后刷新复用。用子进程调用 tools 脚本，与命令行行为一致。
"""
import datetime, os, subprocess, sys, threading
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TOOLS = ROOT / "tools"
LOGS = ROOT / "logs"
LOCK = threading.Lock()
JOBS = {}
JOB_SEQ = {"n": 0}


def _run(cmd, log):
    env = dict(os.environ, PYTHONIOENCODING="utf-8")
    p = subprocess.run(cmd, cwd=str(ROOT), env=env, capture_output=True, text=True, encoding="utf-8", errors="ignore")
    log.append("$ " + " ".join(str(c) for c in cmd))
    log.append((p.stdout or "").strip())
    if p.stderr:
        log.append("[stderr] " + p.stderr.strip()[-800:])
    return p.returncode


def render_only():
    log = []
    rc = _run([sys.executable, str(ROOT / "run.py"), "--rebuild"], log)
    return {"ok": rc == 0, "log": log}


def run_pipeline(date=None, skip_collect=False, skip_analyze=False):
    date = date or datetime.date.today().isoformat()
    log = []
    ok = True
    if not skip_collect:
        ok &= _run([sys.executable, str(TOOLS / "collect.py"), "--date", date], log) == 0
    if not skip_analyze:
        _run([sys.executable, str(TOOLS / "analyze.py"), "--date", date], log)
    ok &= _run([sys.executable, str(ROOT / "run.py"), "--rebuild", "--date", date], log) == 0
    LOGS.mkdir(exist_ok=True)
    (LOGS / "pipeline.log").write_text("\n".join(log[-200:]), encoding="utf-8")
    return {"ok": ok, "date": date, "log": log}


def start_job(date=None, skip_collect=False, skip_analyze=False):
    with LOCK:
        JOB_SEQ["n"] += 1
        jid = "job-%d" % JOB_SEQ["n"]
        JOBS[jid] = {"id": jid, "status": "running", "date": date or datetime.date.today().isoformat(),
                     "started": datetime.datetime.now().isoformat(timespec="seconds"), "result": None}

    def _work():
        try:
            res = run_pipeline(date, skip_collect=skip_collect, skip_analyze=skip_analyze)
            JOBS[jid].update(status="done" if res["ok"] else "failed", result=res,
                             finished=datetime.datetime.now().isoformat(timespec="seconds"))
        except Exception as e:
            JOBS[jid].update(status="failed", result={"ok": False, "error": str(e)})

    threading.Thread(target=_work, daemon=True).start()
    return jid
