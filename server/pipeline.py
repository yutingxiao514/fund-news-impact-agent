# -*- coding: utf-8 -*-
"""跑一期流水线：collect（采集）→ analyze（LLM 分析）→ run.py --rebuild（重渲染）。

供 /api/run、调度器、对话补料后刷新复用。用子进程调用 tools 脚本，与命令行行为一致。
"""
import datetime, json, os, subprocess, sys, threading
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TOOLS = ROOT / "tools"
LOGS = ROOT / "logs"
HISTORY_PATH = LOGS / "pipeline_history.json"
HISTORY_MAX = 100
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


def _summarize(log):
    """从流水线日志提取一行摘要，便于采集记录列表展示。"""
    text = "\n".join(log or [])
    keys = ("采集完成", "分析完成", "没有待分析")
    picked = []
    for line in text.splitlines():
        s = line.strip()
        if any(k in s for k in keys) and s not in picked:
            picked.append(s[:260])
    return " · ".join(picked[:4])


def load_history(limit=50):
    """读取采集记录（最近在前）。"""
    if not HISTORY_PATH.exists():
        return []
    try:
        arr = json.loads(HISTORY_PATH.read_text(encoding="utf-8"))
    except Exception:
        return []
    if not isinstance(arr, list):
        return []
    return list(reversed(arr[-max(1, int(limit)):]))


def _append_history(rec):
    LOGS.mkdir(exist_ok=True)
    arr = []
    if HISTORY_PATH.exists():
        try:
            arr = json.loads(HISTORY_PATH.read_text(encoding="utf-8"))
        except Exception:
            arr = []
        if not isinstance(arr, list):
            arr = []
    arr.append(rec)
    arr = arr[-HISTORY_MAX:]
    HISTORY_PATH.write_text(json.dumps(arr, ensure_ascii=False, indent=2), encoding="utf-8")


def run_pipeline(date=None, skip_collect=False, skip_analyze=False, source="manual"):
    date = date or datetime.date.today().isoformat()
    started = datetime.datetime.now().isoformat(timespec="seconds")
    log = []
    ok = True
    if not skip_collect:
        ok &= _run([sys.executable, str(TOOLS / "collect.py"), "--date", date], log) == 0
    if not skip_analyze:
        _run([sys.executable, str(TOOLS / "analyze.py"), "--date", date], log)
        _run([sys.executable, str(TOOLS / "analyze.py"), "--correlate", "--date", date], log)
        _run([sys.executable, str(TOOLS / "weekly.py"), "--date", date], log)
    ok &= _run([sys.executable, str(ROOT / "run.py"), "--rebuild", "--date", date], log) == 0
    LOGS.mkdir(exist_ok=True)
    (LOGS / "pipeline.log").write_text("\n".join(log[-200:]), encoding="utf-8")
    finished = datetime.datetime.now().isoformat(timespec="seconds")
    rec = {"id": "run-" + finished.replace("-", "").replace(":", "").replace("T", "-"),
           "started": started, "finished": finished, "date": date, "source": source,
           "status": "done" if ok else "failed", "ok": bool(ok),
           "summary": _summarize(log), "log": [str(x)[:2000] for x in log[-60:]]}
    _append_history(rec)
    return {"ok": ok, "date": date, "log": log, "run_id": rec["id"], "summary": rec["summary"]}


def start_job(date=None, skip_collect=False, skip_analyze=False, source="manual"):
    with LOCK:
        JOB_SEQ["n"] += 1
        jid = "job-%d" % JOB_SEQ["n"]
        JOBS[jid] = {"id": jid, "status": "running", "date": date or datetime.date.today().isoformat(),
                     "source": source,
                     "started": datetime.datetime.now().isoformat(timespec="seconds"), "result": None}

    def _work():
        try:
            res = run_pipeline(date, skip_collect=skip_collect, skip_analyze=skip_analyze, source=source)
            JOBS[jid].update(status="done" if res["ok"] else "failed", result=res,
                             finished=datetime.datetime.now().isoformat(timespec="seconds"))
        except Exception as e:
            finished = datetime.datetime.now().isoformat(timespec="seconds")
            _append_history({"id": "run-" + finished.replace("-", "").replace(":", "").replace("T", "-"),
                             "started": JOBS[jid].get("started"), "finished": finished,
                             "date": date or datetime.date.today().isoformat(), "source": source,
                             "status": "failed", "ok": False, "error": str(e)[:500],
                             "summary": "流水线异常：" + str(e)[:200], "log": []})
            JOBS[jid].update(status="failed", result={"ok": False, "error": str(e)})

    threading.Thread(target=_work, daemon=True).start()
    return jid
