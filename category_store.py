"""
category_store.py
==================
Persists user-added device categories (beyond the built-ins hardcoded in
config.py) in a small JSON file next to the app, so categories added
from the GUI's "+ Kateqoriya" button survive after the app restarts.

Kept as its own tiny module - separate from config.py, which holds
compile-time defaults - because this data is user data, not code.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import List

from config import BASE_DIR
from safe_io import atomic_write_text

CATEGORIES_FILE: Path = BASE_DIR / "categories.json"


def load_custom_categories() -> List[str]:
    """Return the list of custom categories saved so far (possibly empty).

    Never raises: a missing or corrupt file is treated as "no custom
    categories yet" rather than crashing the app.
    """
    if not CATEGORIES_FILE.exists():
        return []
    try:
        raw = CATEGORIES_FILE.read_text(encoding="utf-8")
        data = json.loads(raw)
        if isinstance(data, list):
            return [str(item).strip() for item in data if str(item).strip()]
    except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValueError):
        pass
    return []


def save_custom_categories(categories: List[str]) -> bool:
    """Overwrite the saved custom-categories list atomically. Returns True on success."""
    try:
        atomic_write_text(
            CATEGORIES_FILE, json.dumps(categories, ensure_ascii=False, indent=2)
        )
        return True
    except OSError:
        return False


def add_custom_category(name: str) -> List[str]:
    """Add one new category (if not already present) and persist it.

    Returns the updated full list of custom categories.
    """
    name = name.strip()
    current = load_custom_categories()
    if name and name not in current:
        current.append(name)
        save_custom_categories(current)
    return current
