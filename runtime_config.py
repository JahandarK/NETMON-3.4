"""
runtime_config.py
=================
Settings that can be changed from the app's Settings screen without
editing config.py.

``get(name)`` returns the value saved from the Settings screen (stored in
settings.json under "overrides") or, if none was saved, the default from
config.py. Only names listed in EDITABLE can be overridden, so a damaged
settings.json can never change anything else.
"""

from __future__ import annotations

import threading
from typing import Any, Dict

import config
import settings_store

#: name -> type of the values the Settings screen may change.
EDITABLE: Dict[str, type] = {
    "QUIET_HOURS_START": str,
    "QUIET_HOURS_END": str,
    "QUIET_HOURS_ALLOWED_CATEGORIES": tuple,
    "ALERT_FAILURE_THRESHOLD": int,
    "ALERT_WATCH_SECONDS": int,
    "UNSTABLE_LOSS_THRESHOLD": int,
    "UNSTABLE_HISTORY_MIN_SAMPLES": int,
    "UNSTABLE_HISTORY_MIN_DROPS": int,
    "UNSTABLE_HISTORY_FAIL_PERCENT": int,
    "HIGH_LATENCY_MS": int,
    "UNCHECKED_AFTER_MINUTES": int,
    "CHECKS_RETENTION_DAYS": int,
    "HISTORY_RETENTION_DAYS": int,
    "DAILY_REPORT_TIME": str,
    "DAILY_LOSS_SCAN_TIME": str,
    "LOCAL_CHECK_HOSTS": tuple,
    "NTFY_ENABLED": bool,
    "NTFY_TOPIC": str,
}

#: Kept by reset_to_defaults(): "restore the default thresholds" must not
#: silently disconnect the user's phone.
_KEPT_ON_RESET = ("NTFY_ENABLED", "NTFY_TOPIC")

_lock = threading.Lock()
_overrides: Dict[str, Any] = {}


def _coerce(name: str, value: Any) -> Any:
    kind = EDITABLE[name]
    if kind is bool:
        if not isinstance(value, bool):
            raise ValueError(f"{name} must be true or false")
        return value
    if kind is tuple:
        if isinstance(value, str):
            value = [part.strip() for part in value.split(",")]
        return tuple(str(v).strip() for v in value if str(v).strip())
    return kind(value)


def load() -> None:
    """(Re)load the saved overrides from settings.json. Never raises."""
    raw = settings_store.load_overrides()
    clean: Dict[str, Any] = {}
    for name, value in raw.items():
        if name not in EDITABLE:
            continue
        try:
            clean[name] = _coerce(name, value)
        except (TypeError, ValueError):
            continue
    with _lock:
        _overrides.clear()
        _overrides.update(clean)


def get(name: str) -> Any:
    """Current value: the saved override, or the config.py default."""
    with _lock:
        if name in _overrides:
            return _overrides[name]
    return getattr(config, name)


def set_many(values: Dict[str, Any]) -> bool:
    """Validate, apply and save several overrides. Returns True if saved."""
    clean = {name: _coerce(name, value) for name, value in values.items() if name in EDITABLE}
    with _lock:
        _overrides.update(clean)
        to_save = {
            name: (list(v) if isinstance(v, tuple) else v) for name, v in _overrides.items()
        }
    return settings_store.save_overrides(to_save)


def reset_to_defaults() -> bool:
    """Forget the overrides (config.py defaults apply again), except the
    phone notification settings - see _KEPT_ON_RESET."""
    with _lock:
        for name in [n for n in _overrides if n not in _KEPT_ON_RESET]:
            del _overrides[name]
        to_save = {
            name: (list(v) if isinstance(v, tuple) else v) for name, v in _overrides.items()
        }
    return settings_store.save_overrides(to_save)
