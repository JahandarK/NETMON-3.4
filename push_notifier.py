"""
push_notifier.py
=================
Sends phone push notifications via ntfy.sh (https://ntfy.sh) using a
plain HTTPS POST request built with the standard library only
(`urllib`) - no extra dependency to install.

Why this exists: on some domain-joined/corporate networks, outbound
SMTP is intercepted and reset by a firewall or antivirus's mail
protection module - even when the SMTP port itself shows as reachable
(see email_notifier.py). Plain HTTPS on port 443, the same traffic
pattern as ordinary web browsing, usually is not subject to that same
protocol-specific inspection, which makes ntfy.sh a good fallback
notification channel in that situation.

Retry queue: if an alert cannot be delivered (internet blip, ntfy.sh
briefly down), it is NOT lost - it is kept in memory and re-sent, oldest
first, as soon as sending works again (the GUI calls
:meth:`PushNotifier.flush_pending` every minute). A re-sent message says
when it was originally created. Messages older than 24 hours, or beyond
the newest 50, are dropped. The queue lives in memory only: closing the
app discards it.

Only TEMPORARY failures are retried (no connection, timeout, server
error, "too many requests"). A message the server rejects for good (any
other 4xx answer) is logged and discarded - otherwise it would sit at
the head of the queue for 24 hours and hold back every later alert.

This module NEVER raises: a failed notification must not crash the
scan thread that calls it. Failures are written to
``logs/push_errors.log`` (and to stderr when a console is attached).
"""

from __future__ import annotations

import datetime as _dt
import re
import secrets
import sys
import threading
import time
import urllib.error
import urllib.request
from collections import deque
from dataclasses import dataclass
from typing import Deque, Dict

from config import LOGS_DIR, NTFY_ENABLED, NTFY_SERVER, NTFY_TOPIC

#: _post() outcomes
_SENT = "sent"
_RETRY = "retry"        # temporary problem - worth trying again later
_REJECTED = "rejected"  # server refused this message for good - don't retry

#: 4xx answers that are still temporary.
_RETRYABLE_HTTP_CODES = frozenset({408, 425, 429})

_MAX_PENDING: int = 50
_MAX_PENDING_AGE = _dt.timedelta(hours=24)
#: The same failure text is written to push_errors.log at most this often,
#: so a long outage (retried every minute) doesn't flood the file.
_FAILURE_LOG_INTERVAL_S: float = 1800.0


#: What ntfy accepts as a topic name.
_TOPIC_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
#: No look-alikes (0/o, 1/l/i): the topic is typed by hand on the phone.
_TOPIC_ALPHABET = "abcdefghjkmnpqrstuvwxyz23456789"


def normalize_topic(text: str, server: str = NTFY_SERVER) -> str:
    """Clean a typed topic; a pasted "https://ntfy.sh/name" becomes "name"."""
    text = (text or "").strip()
    host = server.split("://", 1)[-1].rstrip("/")
    return re.sub(rf"^(?:https?://)?{re.escape(host)}/", "", text, flags=re.IGNORECASE).rstrip("/")


def is_valid_topic(topic: str) -> bool:
    return bool(_TOPIC_RE.match(topic))


def generate_topic() -> str:
    """A hard-to-guess topic name, e.g. "netmon-k7m2xq9wd4hp"."""
    return "netmon-" + "".join(secrets.choice(_TOPIC_ALPHABET) for _ in range(12))


@dataclass
class _PendingPush:
    """One notification waiting to be re-sent."""

    title: str
    message: str
    priority: str
    tags: str
    created: _dt.datetime


class PushNotifier:
    """Sends alert push notifications to a subscribed ntfy.sh topic."""

    def __init__(
        self,
        enabled: bool = NTFY_ENABLED,
        server: str = NTFY_SERVER,
        topic: str = NTFY_TOPIC,
    ) -> None:
        self.enabled = enabled
        self._server = server.rstrip("/")
        self._topic = topic.strip()
        self._pending: Deque[_PendingPush] = deque()
        self._lock = threading.Lock()
        self._flushing = False

    def configure(self, enabled: bool, topic: str) -> None:
        """Apply new Settings values; the next message already uses them."""
        self.enabled = enabled
        self._topic = topic.strip()
        if not enabled:
            with self._lock:
                self._pending.clear()   # don't surprise the phone if turned on again later

    def is_configured(self) -> bool:
        """Return True if a topic has been set."""
        return bool(self._topic)

    def has_pending(self) -> bool:
        """True if some notification is waiting to be re-sent."""
        with self._lock:
            return bool(self._pending)

    def send_alert(
        self,
        title: str,
        message: str,
        priority: str = "high",
        tags: str = "warning",
        queue_on_failure: bool = True,
    ) -> bool:
        """Send a push notification.

        Safe to call from any thread (including a ping worker thread) -
        this performs blocking network I/O, so never call it from the
        GUI main thread.

        Args:
            title: Short ASCII notification title (HTTP headers must be
                ASCII-safe; ntfy shows this as the bold notification title).
            message: Full alert body. Unicode (e.g. Azerbaijani text) is
                fine here since it's sent in the POST body, not a header.
            priority: One of ntfy's priority levels ("min", "low",
                "default", "high", "urgent").
            tags: ntfy tag(s), comma separated; known names become an
                emoji in the notification (e.g. "warning" -> ⚠,
                "white_check_mark" -> ✅).
            queue_on_failure: Keep the message for a later retry if it
                can't be delivered now. Pass False for messages that
                have their own retry logic (the daily report).

        Returns:
            True if the message was delivered now, False otherwise
            (including when push alerts are disabled/unconfigured, or
            when it was queued for a later retry).
        """
        if not self.enabled:
            return False
        if not self.is_configured():
            self._report_failure("ntfy alerts are enabled but NTFY_TOPIC is empty; skipping.")
            return False

        if queue_on_failure and self.has_pending():
            # Older messages are still waiting: queue this one behind them
            # so the phone receives everything in the right order.
            self._enqueue(title, message, priority, tags)
            self.flush_pending()
            return not self.has_pending()

        outcome = self._post(title, message, priority, tags)
        if outcome == _SENT:
            return True
        if outcome == _RETRY and queue_on_failure:
            self._enqueue(title, message, priority, tags)
        return False

    def flush_pending(self) -> None:
        """Try to deliver queued messages, oldest first.

        Stops at the first failure (the network is evidently still down;
        the next call tries again). Only one flush runs at a time; a call
        made while another flush is running returns immediately - the
        running flush also picks up anything queued meanwhile.
        """
        with self._lock:
            if self._flushing or not self._pending:
                return
            self._flushing = True
        try:
            while True:
                with self._lock:
                    cutoff = _dt.datetime.now() - _MAX_PENDING_AGE
                    while self._pending and self._pending[0].created < cutoff:
                        self._pending.popleft()
                    if not self._pending:
                        return
                    item = self._pending[0]

                outcome = self._post(
                    item.title, self._delayed_body(item), item.priority, item.tags
                )
                if outcome == _RETRY:
                    return  # still offline - next call tries again
                # _SENT, or _REJECTED (never deliverable): either way remove it

                with self._lock:
                    if self._pending and self._pending[0] is item:
                        self._pending.popleft()
        finally:
            with self._lock:
                self._flushing = False

    # ------------------------------------------------------------------ #
    # Internals
    # ------------------------------------------------------------------ #
    def _enqueue(self, title: str, message: str, priority: str, tags: str) -> None:
        with self._lock:
            if len(self._pending) >= _MAX_PENDING:
                self._pending.popleft()  # drop the oldest
            self._pending.append(
                _PendingPush(title, message, priority, tags, _dt.datetime.now())
            )

    @staticmethod
    def _delayed_body(item: _PendingPush) -> str:
        """Prefix a re-sent message with when it was originally created."""
        if item.created.date() == _dt.date.today():
            when = item.created.strftime("%H:%M")
        else:
            when = item.created.strftime("%d.%m %H:%M")
        return f"(Gecikmiş bildiriş - {when}-da yaranıb)\n\n{item.message}"

    def _post(self, title: str, message: str, priority: str, tags: str) -> str:
        """One HTTPS POST to ntfy. Never raises.

        Returns:
            _SENT, _RETRY (temporary failure) or _REJECTED (permanent).
        """
        url = f"{self._server}/{self._topic}"
        request = urllib.request.Request(
            url,
            data=message.encode("utf-8"),
            method="POST",
            headers={
                "Title": title,
                "Priority": priority,
                "Tags": tags,
            },
        )
        try:
            with urllib.request.urlopen(request, timeout=15) as response:
                if 200 <= response.status < 300:
                    return _SENT
                self._report_failure(f"ntfy answered HTTP {response.status}; will retry.")
                return _RETRY
        except urllib.error.HTTPError as exc:  # server answered with an error code
            if 400 <= exc.code < 500 and exc.code not in _RETRYABLE_HTTP_CODES:
                self._report_failure(
                    f"ntfy rejected the notification (HTTP {exc.code}: {exc.reason}); "
                    "it will not be retried."
                )
                return _REJECTED
            self._report_failure(f"ntfy answered HTTP {exc.code} ({exc.reason}); will retry.")
            return _RETRY
        except (urllib.error.URLError, OSError, ValueError) as exc:
            self._report_failure(
                f"Failed to send ntfy notification: {type(exc).__name__}: {exc}"
            )
            return _RETRY

    _last_failure_logged: Dict[str, float] = {}

    @classmethod
    def _report_failure(cls, message: str) -> None:
        """Best-effort failure reporting that never raises.

        Writes to stderr when a console is attached (normal `python
        main.py` runs), and to `logs/push_errors.log`. The same message
        is logged at most once per 30 minutes.
        """
        now = time.monotonic()
        last = cls._last_failure_logged.get(message)
        if last is not None and now - last < _FAILURE_LOG_INTERVAL_S:
            return
        cls._last_failure_logged[message] = now

        timestamp = _dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        line = f"[{timestamp}] [PushNotifier] {message}"

        if sys.stderr is not None:
            try:
                print(line, file=sys.stderr)
            except (OSError, ValueError):
                pass

        try:
            LOGS_DIR.mkdir(parents=True, exist_ok=True)
            log_path = LOGS_DIR / "push_errors.log"
            with open(log_path, "a", encoding="utf-8") as handle:
                handle.write(line + "\n")
        except OSError:
            pass
