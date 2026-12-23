"""
logger.py
=========
Scan logs and the application error log.

Scan logs - ONE file per day (``logs/YYYY-MM-DD.txt``). Every check cycle
(manual or an Auto Refresh rule) appends a short block to today's file: a
header line saying when and what was scanned, then one line per device.
Daily files older than ``LOG_RETENTION_DAYS`` are deleted automatically
(checked once per day). Old per-scan files from earlier versions
(``YYYY-MM-DD_HH-MM-SS.txt``) are aged out by the same rule.

Application errors - :func:`log_app_error` appends unexpected exceptions
(with traceback) to ``logs/app_errors.log``, so problems that would
otherwise only be visible in a console window can be sent to support.
"""

from __future__ import annotations

import datetime as _dt
import re
import sys
import threading
import time
import traceback
from pathlib import Path
from typing import Optional, TextIO

from config import APP_ERRORS_LOG_MAX_BYTES, LOG_RETENTION_DAYS, LOGS_DIR

#: Matches daily scan logs ("2026-11-23.txt") and the old per-scan logs
#: ("2026-11-23_14-32-05.txt"); group 1 is the date. Nothing else in the
#: folder (push_errors.log, app_errors.log, ...) ever matches.
_SCAN_LOG_NAME_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})(?:_\d{2}-\d{2}-\d{2})?\.txt$")

APP_ERRORS_LOG_NAME: str = "app_errors.log"


class AppLogger:
    """Appends each check run to today's log file.

    Not thread-safe by itself: the GUI only uses it while holding its
    scan lock, so at most one session is open at a time.
    """

    def __init__(self, logs_dir: Path = LOGS_DIR, retention_days: int = LOG_RETENTION_DAYS) -> None:
        self._logs_dir = logs_dir
        self._retention_days = retention_days
        self._file_path: Optional[Path] = None
        self._file_handle: Optional[TextIO] = None
        self._last_cleanup_date: Optional[_dt.date] = None

    def start_session(self, label: str = "") -> Path:
        """Open today's log file for appending and write a block header.

        Args:
            label: What is being scanned, e.g. "Manual" or
                "Access Point (Auto Refresh)". Shown in the block header.

        Returns:
            The path of today's log file.

        Raises:
            PermissionError: If the logs directory or file cannot be
                created/written.
        """
        try:
            self._logs_dir.mkdir(parents=True, exist_ok=True)
        except PermissionError as exc:
            raise PermissionError(
                f"Cannot create logs directory at '{self._logs_dir}'."
            ) from exc

        now = _dt.datetime.now()
        self._file_path = self._logs_dir / f"{now:%Y-%m-%d}.txt"
        is_new_file = not self._file_path.exists()

        try:
            self._file_handle = open(self._file_path, "a", encoding="utf-8")
        except PermissionError as exc:
            raise PermissionError(
                f"Cannot write log file at '{self._file_path}'."
            ) from exc

        try:
            if is_new_file:
                header = (
                    f"{'Time':<10} {'IP':<16} {'Location':<25} {'Category':<15} "
                    f"{'Status':<10} {'Ping':<10}\n"
                )
                self._file_handle.write(header)
                self._file_handle.write("-" * (len(header) - 1) + "\n")
            title = f"{now:%H:%M:%S}" + (f" | {label}" if label else "")
            self._file_handle.write(f"\n===== {title} =====\n")
            self._file_handle.flush()
        except (OSError, ValueError):
            pass

        self._cleanup_old_logs()
        return self._file_path

    def log_result(
        self, ip: str, location: str, category: str, status: str, ping_ms: str
    ) -> None:
        """Append a single ``Time IP Location Category Status Ping`` line.

        Silently does nothing if no session has been started, and never
        raises on write failure (logging must never crash the app).
        """
        if self._file_handle is None:
            return
        time_str = _dt.datetime.now().strftime("%H:%M:%S")
        line = (
            f"{time_str:<10} {ip:<16} {location:<25} {category:<15} "
            f"{status:<10} {ping_ms:<10}\n"
        )
        try:
            self._file_handle.write(line)
            self._file_handle.flush()
        except (OSError, ValueError):
            pass

    def log_note(self, text: str) -> None:
        """Append a free-text line (e.g. a scan summary). Never raises."""
        if self._file_handle is None:
            return
        try:
            self._file_handle.write(f"{_dt.datetime.now():%H:%M:%S}   {text}\n")
            self._file_handle.flush()
        except (OSError, ValueError):
            pass

    def close_session(self) -> None:
        """Close the currently open log file, if any."""
        if self._file_handle is not None:
            try:
                self._file_handle.close()
            except OSError:
                pass
            finally:
                self._file_handle = None

    @property
    def current_log_path(self) -> Optional[Path]:
        """Path of the log file for the current session, if any."""
        return self._file_path

    def _cleanup_old_logs(self) -> None:
        """Delete scan logs older than `_retention_days` (at most once a day).

        Never raises: a cleanup failure (e.g. a file open elsewhere) must
        never prevent logging itself from working.
        """
        today = _dt.date.today()
        if self._last_cleanup_date == today:
            return
        self._last_cleanup_date = today
        if self._retention_days <= 0:
            return  # 0 or negative disables pruning entirely

        cutoff = today - _dt.timedelta(days=self._retention_days)
        try:
            candidates = list(self._logs_dir.glob("*.txt"))
        except OSError:
            return

        for log_file in candidates:
            match = _SCAN_LOG_NAME_RE.match(log_file.name)
            if not match:
                continue
            try:
                file_date = _dt.date.fromisoformat(match.group(1))
            except ValueError:
                continue
            if file_date < cutoff:
                try:
                    log_file.unlink()
                except OSError:
                    pass  # e.g. open elsewhere - try again tomorrow


# --------------------------------------------------------------------------- #
# Application error log
# --------------------------------------------------------------------------- #
_error_lock = threading.Lock()
_last_error_key: str = ""
_last_error_time: float = 0.0
_ERROR_REPEAT_SUPPRESS_S: float = 600.0


def log_app_error(context: str, exc: Optional[BaseException] = None) -> None:
    """Append an unexpected error (with traceback) to ``logs/app_errors.log``.

    Safe to call from any thread and never raises. The same error
    repeating back-to-back (e.g. every Auto Refresh cycle) is written
    only once per 10 minutes so the file stays readable.

    Args:
        context: Where it happened, e.g. "Auto Refresh: Camera".
        exc: The exception, if any.
    """
    global _last_error_key, _last_error_time

    if exc is not None:
        details = "".join(traceback.format_exception(type(exc), exc, exc.__traceback__))
        key = f"{context}|{type(exc).__name__}|{exc}"
    else:
        details = ""
        key = context

    timestamp = _dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    text = f"[{timestamp}] {context}\n{details}".rstrip() + "\n\n"

    with _error_lock:
        now = time.monotonic()
        if key == _last_error_key and now - _last_error_time < _ERROR_REPEAT_SUPPRESS_S:
            return
        _last_error_key = key
        _last_error_time = now

        try:
            LOGS_DIR.mkdir(parents=True, exist_ok=True)
            path = LOGS_DIR / APP_ERRORS_LOG_NAME
            if path.exists() and path.stat().st_size > APP_ERRORS_LOG_MAX_BYTES:
                path.replace(LOGS_DIR / "app_errors.old.log")
            with open(path, "a", encoding="utf-8") as handle:
                handle.write(text)
        except OSError:
            pass

    if sys.stderr is not None:
        try:
            print(text, file=sys.stderr, end="")
        except (OSError, ValueError):
            pass
