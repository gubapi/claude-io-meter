"""
Settings for claude-io-meter, stored in data/config.json.

The dashboard's Settings panel writes here through Config.update(), which
validates every value. Unknown keys are kept, so older and newer versions can
share the file (the updater keeps its "updates" section here too).
"""
from __future__ import annotations

import copy
import json
import os
import threading
from pathlib import Path

SEGMENTS = ("account", "model", "context", "five_hour", "seven_day", "eta", "last", "cost", "hint")

DEFAULTS = {
    "alerts": {
        "enabled": True,          # master switch
        "desktop": True,          # Windows / macOS / Linux notifications
        "five_hour": [80, 95],    # % thresholds
        "seven_day": [80, 95],
        "on_reset": True,         # tell me when a window I was warned about resets
        "forecast": True,         # warn when the current pace hits the 5-hour limit soon
        "forecast_minutes": 30,
    },
    "statusline": {
        "segments": {"account": True, "model": True, "context": True, "five_hour": True,
                     "seven_day": True, "eta": True, "last": True, "cost": False, "hint": True},
        "compact": False,
    },
    "data": {
        "retention_days": None,   # None: the server's --retention-days (90)
        "auto_backup": True,      # weekly snapshot in data/backups
        "backups_keep": 4,
    },
    "tray": {"enabled": True},    # Windows tray icon
    "health": {"quiet_days": 3},
}


class ConfigError(ValueError):
    pass


def _merge(base: dict, extra: dict) -> dict:
    out = copy.deepcopy(base)
    for k, v in (extra or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _merge(out[k], v)
        else:
            out[k] = v
    return out


def _bool(v, name):
    if not isinstance(v, bool):
        raise ConfigError(f"{name} must be true or false")
    return v


def _int(v, name, lo, hi):
    if isinstance(v, bool) or not isinstance(v, (int, float)) or int(v) != v:
        raise ConfigError(f"{name} must be a whole number")
    if not lo <= v <= hi:
        raise ConfigError(f"{name} must be between {lo} and {hi}")
    return int(v)


def _thresholds(v, name):
    if not isinstance(v, list) or len(v) > 4:
        raise ConfigError(f"{name} must be a list of up to 4 percentages")
    return sorted({_int(x, name, 1, 100) for x in v})


def validate(patch: dict) -> dict:
    """Check a partial settings object; returns a cleaned copy."""
    if not isinstance(patch, dict):
        raise ConfigError("settings must be an object")
    out = {}
    if "alerts" in patch:
        a, o = patch["alerts"] or {}, {}
        for k in ("enabled", "desktop", "on_reset", "forecast"):
            if k in a:
                o[k] = _bool(a[k], f"alerts.{k}")
        for k in ("five_hour", "seven_day"):
            if k in a:
                o[k] = _thresholds(a[k], f"alerts.{k}")
        if "forecast_minutes" in a:
            o["forecast_minutes"] = _int(a["forecast_minutes"], "alerts.forecast_minutes", 5, 240)
        out["alerts"] = o
    if "statusline" in patch:
        s, o = patch["statusline"] or {}, {}
        if "segments" in s:
            seg = s["segments"] or {}
            unknown = set(seg) - set(SEGMENTS)
            if unknown:
                raise ConfigError("unknown status line segment: " + ", ".join(sorted(unknown)))
            o["segments"] = {k: _bool(v, f"statusline.segments.{k}") for k, v in seg.items()}
        if "compact" in s:
            o["compact"] = _bool(s["compact"], "statusline.compact")
        out["statusline"] = o
    if "data" in patch:
        d, o = patch["data"] or {}, {}
        if "retention_days" in d:
            o["retention_days"] = None if d["retention_days"] is None else \
                _int(d["retention_days"], "data.retention_days", 7, 3650)
        if "auto_backup" in d:
            o["auto_backup"] = _bool(d["auto_backup"], "data.auto_backup")
        if "backups_keep" in d:
            o["backups_keep"] = _int(d["backups_keep"], "data.backups_keep", 1, 20)
        out["data"] = o
    if "tray" in patch:
        t = patch["tray"] or {}
        out["tray"] = {"enabled": _bool(t["enabled"], "tray.enabled")} if "enabled" in t else {}
    if "health" in patch:
        h = patch["health"] or {}
        out["health"] = {"quiet_days": _int(h["quiet_days"], "health.quiet_days", 1, 60)} \
            if "quiet_days" in h else {}
    if "updates" in patch:
        u = patch["updates"] or {}
        o = {}
        if "mode" in u:
            if u["mode"] not in ("off", "weekly", "release"):
                raise ConfigError("updates.mode must be off, weekly or release")
            o["mode"] = u["mode"]
        if "verify" in u:
            if u["verify"] not in ("auto", "strict"):
                raise ConfigError("updates.verify must be auto or strict")
            o["verify"] = u["verify"]
        out["updates"] = o
    return out


class Config:
    def __init__(self, path):
        self.path = Path(path)
        self._lock = threading.Lock()

    def _raw(self) -> dict:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8-sig") or "{}")
            return data if isinstance(data, dict) else {}
        except (OSError, ValueError):
            return {}

    def load(self) -> dict:
        return _merge(DEFAULTS, self._raw())

    def get(self, *path, default=None):
        d = self.load()
        for p in path:
            if not isinstance(d, dict) or p not in d:
                return default
            d = d[p]
        return d

    def update(self, patch: dict) -> dict:
        clean = validate(patch)
        with self._lock:
            raw = _merge(self._raw(), clean)
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_name(self.path.name + ".tmp")
            tmp.write_text(json.dumps(raw, indent=2) + "\n", encoding="utf-8")
            os.replace(tmp, self.path)
        return self.load()
