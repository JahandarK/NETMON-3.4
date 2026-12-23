"""
safe_io.py
==========
Crash-safe file writing helpers shared by every module that saves user
data (Devices.csv, settings.json, categories.json).

Why this exists: writing a file "in place" means a power cut or crash in
the middle of the write leaves a half-written, corrupt file behind - for
Devices.csv that would lose the whole device list. Instead, the new
content is written to a temporary file next to the real one and then
swapped in with a single atomic rename (``os.replace``). The file on disk
is therefore always either the complete old version or the complete new
version, never something in between.
"""

from __future__ import annotations

import datetime as _dt
import os
import shutil
import time
from pathlib import Path
from typing import Optional


def atomic_write_text(path: Path, text: str, encoding: str = "utf-8") -> None:
    """Replace ``path`` with ``text`` atomically.

    ``text`` is written exactly as given (no newline translation), so CSV
    content built with ``csv.writer`` keeps its own line endings.

    Raises:
        OSError: If the file could not be written or swapped in (for
            example it is open and locked in Excel). The original file is
            left untouched in that case.
    """
    tmp_path = path.with_name(path.name + ".tmp")
    try:
        with open(tmp_path, "w", encoding=encoding, newline="") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        _replace_with_retry(tmp_path, path)
    except BaseException:
        try:
            tmp_path.unlink()
        except OSError:
            pass
        raise


def _replace_with_retry(src: Path, dst: Path, attempts: int = 5, delay_s: float = 0.2) -> None:
    """``os.replace`` with a few short retries.

    On Windows an antivirus scanner or the search indexer can hold a
    file open for a split second, which makes the rename fail with
    PermissionError. Retrying briefly rides that out; a file that is
    genuinely locked (e.g. open in Excel) still fails after ~1 second.
    """
    for attempt in range(attempts):
        try:
            os.replace(src, dst)
            return
        except PermissionError:
            if attempt == attempts - 1:
                raise
            time.sleep(delay_s)


def backup_file(path: Path, backup_dir: Path, keep: int) -> Optional[Path]:
    """Copy ``path`` into ``backup_dir`` under a timestamped name.

    Example: ``Devices.csv`` -> ``backups/Devices_2026-11-23_14-32-05.csv``.
    Afterwards only the newest ``keep`` backups of that file are kept.

    Never raises: a failed backup must not block the actual save.

    Returns:
        The backup's path, or None if nothing was backed up.
    """
    if not path.exists():
        return None
    try:
        backup_dir.mkdir(parents=True, exist_ok=True)
        stamp = _dt.datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
        target = backup_dir / f"{path.stem}_{stamp}{path.suffix}"
        counter = 2
        while target.exists():  # two saves within the same second
            target = backup_dir / f"{path.stem}_{stamp}_{counter}{path.suffix}"
            counter += 1
        shutil.copy2(path, target)
    except OSError:
        return None

    _prune_backups(path, backup_dir, keep)
    return target


def _prune_backups(path: Path, backup_dir: Path, keep: int) -> None:
    """Delete the oldest backups of ``path`` beyond the newest ``keep``."""
    if keep <= 0:
        return
    try:
        # Names start with a timestamp after the stem, so sorting by name
        # is sorting by age (oldest first).
        backups = sorted(backup_dir.glob(f"{path.stem}_*{path.suffix}"))
    except OSError:
        return
    for old in backups[: max(0, len(backups) - keep)]:
        try:
            old.unlink()
        except OSError:
            pass
