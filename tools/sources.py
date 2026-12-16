# -*- coding: utf-8 -*-
"""加载 tools/sources.yaml 与 config/settings.json。"""
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SOURCES_YAML = Path(__file__).resolve().parent / "sources.yaml"
SETTINGS_JSON = ROOT / "config" / "settings.json"

DEFAULT_SETTINGS = {
    "schedule": {"enabled": False, "mode": "daily", "time": "08:30", "weekday": "mon"},
    "window_days": 1,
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


def source_enabled(src, settings):
    ov = (settings.get("sources_enabled") or {})
    if src["id"] in ov:
        return bool(ov[src["id"]])
    return bool(src.get("enabled", True))
