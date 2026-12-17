# -*- coding: utf-8 -*-
"""加载 tools/sources.yaml 与 config/settings.json。"""
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SOURCES_YAML = Path(__file__).resolve().parent / "sources.yaml"
SETTINGS_JSON = ROOT / "config" / "settings.json"

DEFAULT_WINDOW_DAYS = 7

DEFAULT_SETTINGS = {
    "schedule": {"enabled": False, "mode": "daily", "time": "08:30", "weekday": "mon"},
    "window_days": DEFAULT_WINDOW_DAYS,
    "channels": {"program": True, "search": True},
    "sources_enabled": {},
}


def load_sources():
    import yaml
    return yaml.safe_load(SOURCES_YAML.read_text(encoding="utf-8"))


def load_settings():
    if not SETTINGS_JSON.exists():
        return json.loads(json.dumps(DEFAULT_SETTINGS))
    s = json.loads(SETTINGS_JSON.read_text(encoding="utf-8"))
    out = json.loads(json.dumps(DEFAULT_SETTINGS))
    for k, v in s.items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k].update(v)
        else:
            out[k] = v
    return out


def save_settings(s):
    SETTINGS_JSON.parent.mkdir(parents=True, exist_ok=True)
    SETTINGS_JSON.write_text(json.dumps(s, ensure_ascii=False, indent=2), encoding="utf-8")


def effective_window(settings=None):
    """生效窗口天数：未启用定时采集 → 默认 7 天（近一周）；启用定时采集 → 用用户设置的 window_days。"""
    settings = settings if settings is not None else load_settings()
    sc = settings.get("schedule") or {}
    if sc.get("enabled"):
        try:
            n = int(settings.get("window_days") or DEFAULT_WINDOW_DAYS)
        except (TypeError, ValueError):
            n = DEFAULT_WINDOW_DAYS
        return max(1, min(30, n))
    return DEFAULT_WINDOW_DAYS


def window_range(target_date=None, days=None):
    """窗口区间（含 target_date 当天，往前共 days 天）。返回 (start_iso, end_iso)。"""
    import datetime
    if target_date is None:
        target_date = datetime.date.today()
    if isinstance(target_date, str):
        y, m, d = [int(x) for x in target_date.split("-")]
        target_date = datetime.date(y, m, d)
    if days is None:
        days = effective_window()
    days = max(1, min(30, int(days)))
    start = target_date - datetime.timedelta(days=days - 1)
    return start.isoformat(), target_date.isoformat()


def source_enabled(src, settings):
    ov = (settings.get("sources_enabled") or {})
    if src["id"] in ov:
        return bool(ov[src["id"]])
    return bool(src.get("enabled", True))
