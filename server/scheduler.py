# -*- coding: utf-8 -*-
"""定时调度：按 config/settings.json 的 schedule 配置跑采集流水线，页面改动热生效。"""
import datetime
from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.interval import IntervalTrigger

import pipeline

_sched = None
JOB_ID = "fundnews_collect"


def _job():
    res = pipeline.run_pipeline(datetime.date.today().isoformat(), source="scheduled")
    print("[scheduler] 定时采集完成 ok=%s date=%s" % (res["ok"], res["date"]), flush=True)


def init():
    global _sched
    if _sched is None:
        _sched = BackgroundScheduler(timezone="Asia/Shanghai")
        _sched.start()
    return _sched


def apply(settings):
    """根据 settings.schedule 重建任务；返回下次触发时间（字符串）或 None。"""
    sched = init()
    try:
        sched.remove_job(JOB_ID)
    except Exception:
        pass
    sc = settings.get("schedule") or {}
    if not sc.get("enabled"):
        return None
    try:
        hh, mm = [int(x) for x in (sc.get("time") or "08:30").split(":")[:2]]
    except Exception:
        hh, mm = 8, 30
    mode = sc.get("mode") or "daily"
    if mode == "weekly":
        trig = CronTrigger(day_of_week=sc.get("weekday") or "mon", hour=hh, minute=mm, timezone="Asia/Shanghai")
    elif mode == "interval":
        trig = IntervalTrigger(hours=max(1, int(sc.get("interval_hours") or 6)))
    else:
        trig = CronTrigger(hour=hh, minute=mm, timezone="Asia/Shanghai")
    job = sched.add_job(_job, trig, id=JOB_ID, replace_existing=True, max_instances=1, coalesce=True)
    return str(job.next_run_time)


def status():
    sched = init()
    j = sched.get_job(JOB_ID)
    return {"running": bool(j), "next_run_time": str(j.next_run_time) if j else None}


def shutdown():
    global _sched
    if _sched is not None:
        _sched.shutdown(wait=False)
        _sched = None
