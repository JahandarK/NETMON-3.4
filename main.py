"""
main.py
=======
Application entry point for NetworkChecker.

Run with::

    python main.py

Unexpected errors anywhere in the app (GUI callbacks, background threads,
startup) are written to ``logs/app_errors.log``.
"""

from __future__ import annotations

import socket
import sys
import threading
import traceback
from tkinter import messagebox
from typing import Optional

from config import APP_NAME, SINGLE_INSTANCE_PORT
from logger import log_app_error


def _log_thread_exception(args: threading.ExceptHookArgs) -> None:
    """Record exceptions that escape a background thread (otherwise they
    are only printed to a console nobody may be looking at)."""
    if args.exc_type is SystemExit:
        return
    thread_name = args.thread.name if args.thread is not None else "?"
    log_app_error(f"Unhandled error in thread '{thread_name}'", args.exc_value)


def _acquire_single_instance_lock() -> Optional[socket.socket]:
    """Try to claim a local-only port as a simple cross-platform mutex.

    Binding a TCP socket on 127.0.0.1 is a lightweight way to detect "is
    another copy of this app already running?" without needing a
    platform-specific mutex API or an extra dependency: only one process
    can hold a given port at a time, and the bind fails immediately (no
    blocking/timeout) if another instance already has it.

    Returns:
        The bound socket - keep a reference alive for the app's entire
        lifetime, or the OS releases the port when it's garbage
        collected/closed - or None if another instance is already running.
    """
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        sock.bind(("127.0.0.1", SINGLE_INSTANCE_PORT))
        sock.listen(1)
        return sock
    except OSError:
        sock.close()
        return None


def main() -> None:
    """Launch the NetworkChecker GUI application (only one copy at a time)."""
    threading.excepthook = _log_thread_exception

    lock_socket = _acquire_single_instance_lock()
    if lock_socket is None:
        try:
            messagebox.showwarning(
                APP_NAME,
                f"{APP_NAME} artıq işə salınıb.\n\n"
                "Eyni vaxtda yalnız bir nüsxə açıq ola bilər (təkrarlanan "
                "bildirişlərin qarşısını almaq üçün).",
            )
        except Exception:
            pass
        sys.exit(0)

    try:
        # Imported here (not at the top) so that even an error while
        # importing the GUI module ends up in app_errors.log.
        from gui import NetworkCheckerApp

        app = NetworkCheckerApp()
        app.mainloop()
    except Exception as exc:  # noqa: BLE001 - top-level safety net, must never crash silently
        log_app_error("Fatal error - application closed", exc)
        traceback.print_exc()
        try:
            messagebox.showerror(
                f"{APP_NAME} - Fatal Error",
                f"An unexpected error occurred and the application must close:\n\n{exc}",
            )
        except Exception:
            pass
        sys.exit(1)
    finally:
        lock_socket.close()


if __name__ == "__main__":
    main()
