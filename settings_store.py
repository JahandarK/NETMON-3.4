"""
settings_store.py
==================
Persists user settings between runs in a single JSON file
(``settings.json``) next to the app.

Covers everything the user shouldn't have to re-configure every
morning: Auto Refresh rules, window size/position, and table column
widths.

Kept separate from config.py (compile-time defaults) and
category_store.py (custom category names) so each file has one clear
job. Like those, nothing here ever raises - a missing or corrupt
settings file just means "use defaults".
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict, List

from config import BASE_DIR
from safe_io import atomic_write_text

SETTINGS_FILE: Path = BASE_DIR / "settings.json"

# Top-level keys used inside settings.json
KEY_AUTO_REFRESH_RULES: str = "auto_refresh_rules"
KEY_WINDOW_GEOMETRY: str = "window_geometry"
KEY_COLUMN_WIDTHS: str = "column_widths"
KEY_DAILY_REPORT_DATE: str = "daily_report_last_date"
KEY_DAILY_LOSS_SCAN_DATE: str = "daily_loss_scan_last_date"
KEY_QUIET_HOURS_ENABLED: str = "quiet_hours_enabled"
KEY_LOCAL_NETWORK: str = "local_network"


def load_settings() -> Dict[str, Any]:
    """Return the whole settings dict (empty dict if missing/corrupt)."""
    if not SETTINGS_FILE.exists():
        return {}
    try:
        data = json.loads(SETTINGS_FILE.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValueError):
        return {}


def save_settings(settings: Dict[str, Any]) -> bool:
    """Overwrite settings.json atomically. Returns True on success, never raises."""
    try:
        atomic_write_text(
            SETTINGS_FILE, json.dumps(settings, ensure_ascii=False, indent=2)
        )
        return True
    except (OSError, TypeError, ValueError):
        return False


def update_setting(key: str, value: Any) -> bool:
    """Set one top-level key and persist, leaving other keys untouched."""
    settings = load_settings()
    settings[key] = value
    return save_settings(settings)


# --------------------------------------------------------------------------- #
# Auto Refresh rules
# --------------------------------------------------------------------------- #
def load_auto_refresh_rules() -> List[Dict[str, Any]]:
    """Return saved Auto Refresh rules as a list of plain dicts.

    Each dict has: category (str), interval_minutes (int), enabled (bool).
    Malformed entries are skipped rather than crashing startup.
    """
    raw = load_settings().get(KEY_AUTO_REFRESH_RULES, [])
    if not isinstance(raw, list):
        return []

    rules: List[Dict[str, Any]] = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        category = str(item.get("category", "")).strip()
        if not category:
            continue
        try:
            interval = int(item.get("interval_minutes", 0))
        except (TypeError, ValueError):
            continue
        if interval <= 0:
            continue
        rules.append(
            {
                "category": category,
                "interval_minutes": interval,
                "enabled": bool(item.get("enabled", True)),
            }
        )
    return rules


def save_auto_refresh_rules(rules: List[Dict[str, Any]]) -> bool:
    """Persist the given Auto Refresh rules."""
    return update_setting(KEY_AUTO_REFRESH_RULES, rules)


# --------------------------------------------------------------------------- #
# Window geometry & column widths
# --------------------------------------------------------------------------- #
def load_window_geometry() -> str:
    """Return the saved Tk geometry string (e.g. "1200x700+100+50"), or ""."""
    value = load_settings().get(KEY_WINDOW_GEOMETRY, "")
    return value if isinstance(value, str) else ""


def save_window_geometry(geometry: str) -> bool:
    """Persist the window size/position."""
    return update_setting(KEY_WINDOW_GEOMETRY, geometry)


def load_column_widths() -> Dict[str, int]:
    """Return saved table column widths as {column_id: width}."""
    raw = load_settings().get(KEY_COLUMN_WIDTHS, {})
    if not isinstance(raw, dict):
        return {}

    widths: Dict[str, int] = {}
    for column, width in raw.items():
        try:
            width_int = int(width)
        except (TypeError, ValueError):
            continue
        if width_int > 0:
            widths[str(column)] = width_int
    return widths


def save_column_widths(widths: Dict[str, int]) -> bool:
    """Persist the table column widths."""
    return update_setting(KEY_COLUMN_WIDTHS, widths)


# --------------------------------------------------------------------------- #
# Daily "I'm alive" report
# --------------------------------------------------------------------------- #
def load_daily_report_date() -> str:
    """Return the date ("YYYY-MM-DD") the last daily report was sent, or ""."""
    value = load_settings().get(KEY_DAILY_REPORT_DATE, "")
    return value if isinstance(value, str) else ""


def save_daily_report_date(date_text: str) -> bool:
    """Remember that today's daily report was sent (survives a restart)."""
    return update_setting(KEY_DAILY_REPORT_DATE, date_text)


# --------------------------------------------------------------------------- #
# Daily loss scan
# --------------------------------------------------------------------------- #
def load_daily_loss_scan_date() -> str:
    """Return the date ("YYYY-MM-DD") the daily loss scan last ran, or ""."""
    value = load_settings().get(KEY_DAILY_LOSS_SCAN_DATE, "")
    return value if isinstance(value, str) else ""


def save_daily_loss_scan_date(date_text: str) -> bool:
    """Remember that today's loss scan has run (survives a restart)."""
    return update_setting(KEY_DAILY_LOSS_SCAN_DATE, date_text)


# --------------------------------------------------------------------------- #
# Night mode (quiet hours) switch
# --------------------------------------------------------------------------- #
def load_quiet_hours_enabled(default: bool) -> bool:
    """Saved state of the "Gecə rejimi" switch, or ``default`` if never set."""
    value = load_settings().get(KEY_QUIET_HOURS_ENABLED)
    return value if isinstance(value, bool) else default


def save_quiet_hours_enabled(enabled: bool) -> bool:
    """Remember the "Gecə rejimi" switch state."""
    return update_setting(KEY_QUIET_HOURS_ENABLED, bool(enabled))


# --------------------------------------------------------------------------- #
# v3.0: Settings-screen overrides and UI state
# --------------------------------------------------------------------------- #
KEY_OVERRIDES: str = "overrides"
KEY_UI_STATE: str = "ui_state"


def load_overrides() -> Dict[str, Any]:
    """Values changed on the Settings screen (see runtime_config.py)."""
    value = load_settings().get(KEY_OVERRIDES, {})
    return value if isinstance(value, dict) else {}


def save_overrides(values: Dict[str, Any]) -> bool:
    return update_setting(KEY_OVERRIDES, values)


def load_ui_state() -> Dict[str, Any]:
    """Remembered view settings: sort, filters, columns, sidebar."""
    value = load_settings().get(KEY_UI_STATE, {})
    return value if isinstance(value, dict) else {}


def save_ui_state(state: Dict[str, Any]) -> bool:
    return update_setting(KEY_UI_STATE, state)


def load_local_network() -> Dict[str, Any]:
    """Gateway(s) and own IP learned while monitoring worked (see monitor_engine)."""
    value = load_settings().get(KEY_LOCAL_NETWORK, {})
    return value if isinstance(value, dict) else {}


def save_local_network(info: Dict[str, Any]) -> bool:
    return update_setting(KEY_LOCAL_NETWORK, info)
