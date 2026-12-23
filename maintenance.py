"""
maintenance.py
==============
"Texniki iş" (maintenance) mode - and phone commands that switch it on/off.

While the IT engineer unplugs / re-cables devices, the app must not alert
on them, must not start packet-loss tests on them, and the drops they
cause must not mark them "Qeyri-stabil" afterwards. A maintenance window
covers either every device or only the devices whose IP / name / location
/ category contains one of the given filter words.

Phone commands use the SAME ntfy topic the app already pushes alerts to:
the engineer types a message in the ntfy app (or on ntfy.sh/<topic> in the
phone browser), and the app reads new messages every
NTFY_COMMAND_POLL_SECONDS with a plain HTTPS GET (standard library only):

    texniki                    -> 60 min, every device
    texniki 30                 -> 30 min, every device
    texniki 30 ANBAR        -> 30 min, devices matching "ANBAR"
    texniki 2saat 192.168.30.    -> 2 hours, every device in 192.168.30.x
    texniki 45 ANBAR, OFIS   (several filters: comma or space)
    bitdi                      -> end now (devices are checked, report sent)
    status                     -> app answers with the current state

Messages the app itself sent (title starting with APP_NAME) and anything
that isn't a command are ignored. Commands older than COMMAND_MAX_AGE_S
(e.g. read after the PC was off) are ignored too.

This module never raises into the caller: network problems are written to
logs/push_errors.log (throttled) and the poller simply tries again.
"""

from __future__ import annotations

import json
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from typing import Callable, Optional, Tuple

#: A command read later than this (seconds after it was sent) is ignored.
COMMAND_MAX_AGE_S: float = 600.0

START_WORDS = frozenset({"texniki", "tamir", "temir", "təmir"})
STOP_WORDS = frozenset({"bitdi", "bitir", "bitti", "stop", "son"})
STATUS_WORDS = frozenset({"status", "vəziyyət", "veziyyet", "durum"})
_MINUTE_UNITS = frozenset({"dəq", "deq", "dq", "d", "m", "min", "dəqiqə", "deqiqe", "dk"})
_HOUR_UNITS = frozenset({"saat", "s", "h"})
_FULL_IP = re.compile(r"^\d{1,3}\.\d{1,3}\.\d{1,3}\.\d{1,3}$")
_DURATION = re.compile(r"^(\d{1,4})([a-zəıöüçşğ]*)$", re.IGNORECASE)


@dataclass(frozen=True)
class MaintenanceWindow:
    """One active maintenance period (immutable - replaced, never edited)."""

    started: float              #: time.time() when it began
    until: float                #: time.time() when it ends by itself
    filters: Tuple[str, ...]    #: lower-cased words; empty = every device
    source: str = "proqram"     #: "telefon" or "proqram" (for messages)

    def active(self, now: Optional[float] = None) -> bool:
        return (time.time() if now is None else now) < self.until

    def matches(self, haystack: str) -> bool:
        """True if this window covers a device described by ``haystack``."""
        if not self.filters:
            return True
        text = haystack.lower()
        padded = f" {text} "
        for word in self.filters:
            # A full IP ("192.168.30.22") must match exactly, not 192.168.30.220;
            # anything else ("192.168.30.", "anbar", "access") is a substring.
            if (f" {word} " in padded) if _FULL_IP.match(word) else (word in text):
                return True
        return False

    def describe(self) -> str:
        return "bütün cihazlar" if not self.filters else ", ".join(self.filters)

    def to_dict(self) -> dict:
        return {"started": self.started, "until": self.until, "filters": list(self.filters), "source": self.source}

    @classmethod
    def from_dict(cls, data: object) -> Optional["MaintenanceWindow"]:
        """Rebuild from settings.json; None if missing, broken or already over."""
        if not isinstance(data, dict):
            return None
        try:
            window = cls(
                started=float(data["started"]),
                until=float(data["until"]),
                filters=tuple(str(f).strip().lower() for f in data.get("filters", []) if str(f).strip()),
                source=str(data.get("source", "proqram")),
            )
        except (KeyError, TypeError, ValueError):
            return None
        return window if window.active() else None


def split_filters(text: str) -> Tuple[str, ...]:
    """'ANBAR, ofis 192.168.30.' -> ('anbar', 'ofis', '192.168.30.')"""
    words = re.split(r"[,\s;]+", (text or "").strip().lower())
    return tuple(dict.fromkeys(w for w in words if w))


def parse_command(text: str, default_minutes: int, max_minutes: int,
                  min_minutes: int = 5) -> Optional[Tuple[str, int, Tuple[str, ...]]]:
    """Parse a phone message.

    Returns ``("start", minutes, filters)``, ``("stop", 0, ())``,
    ``("status", 0, ())`` - or None if the text is not a command.
    """
    words = (text or "").strip().split()
    if not words:
        return None
    first = words[0].lower().strip(".,!:;")
    if first in STOP_WORDS:
        return ("stop", 0, ())
    if first in STATUS_WORDS:
        return ("status", 0, ())
    if first not in START_WORDS:
        return None
    rest = words[1:]
    if rest and rest[0].lower().strip(".,!") in STOP_WORDS:      # "texniki bitdi"
        return ("stop", 0, ())

    minutes = default_minutes
    if rest:
        match = _DURATION.match(rest[0])
        if match:
            number, unit = int(match.group(1)), match.group(2).lower()
            consumed = 1
            if not unit and len(rest) > 1 and rest[1].lower() in _MINUTE_UNITS | _HOUR_UNITS:
                unit, consumed = rest[1].lower(), 2          # "30 dəq", "2 saat"
            if unit in _HOUR_UNITS:
                minutes, rest = number * 60, rest[consumed:]
            elif unit == "" or unit in _MINUTE_UNITS:
                minutes, rest = number, rest[consumed:]
            # anything else ("30abc") is treated as a filter word, not a duration
    minutes = max(min_minutes, min(max_minutes, minutes))
    return ("start", minutes, split_filters(" ".join(rest)))


class NtfyCommandPoller:
    """Background thread: reads new messages on the ntfy topic and hands
    commands to ``on_command(command_tuple)`` (called from the poller thread -
    the receiver must hop to the GUI thread itself)."""

    def __init__(
        self,
        server: str,
        topic: str,
        interval_s: float,
        parse: Callable[[str], Optional[tuple]],
        on_command: Callable[[tuple], None],
        stop_event: threading.Event,
        own_title_prefix: str,
        report_failure: Callable[[str], None],
    ) -> None:
        self._url = f"{server.rstrip('/')}/{urllib.parse.quote(topic)}/json"
        self._interval = max(10.0, float(interval_s))
        self._parse = parse
        self._on_command = on_command
        self._stop = stop_event
        self._own_prefix = own_title_prefix
        self._report_failure = report_failure
        #: First poll asks for messages since the app started - older
        #: commands in ntfy's cache are never replayed.
        self._since = str(int(time.time()))

    def start(self) -> None:
        threading.Thread(target=self._loop, daemon=True, name="NtfyCommands").start()

    def _loop(self) -> None:
        while not self._stop.wait(self._interval):
            try:
                self.poll_once()
            except Exception as exc:  # noqa: BLE001 - the poller must never die
                self._report_failure(f"Phone commands: unexpected error: {type(exc).__name__}: {exc}")

    def poll_once(self) -> int:
        """One GET; returns how many commands were handed over."""
        url = f"{self._url}?poll=1&since={urllib.parse.quote(self._since)}"
        try:
            with urllib.request.urlopen(url, timeout=15) as response:
                raw = response.read().decode("utf-8", errors="replace")
        except (urllib.error.URLError, OSError, ValueError) as exc:
            self._report_failure(f"Phone commands: cannot read ntfy topic: {type(exc).__name__}: {exc}")
            return 0
        handed = 0
        now = time.time()
        for line in raw.splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                message = json.loads(line)
            except ValueError:
                continue
            if message.get("event") != "message":
                continue
            if message.get("id"):
                self._since = str(message["id"])
            if str(message.get("title", "")).startswith(self._own_prefix):
                continue                                     # our own alerts / replies
            try:
                sent_at = float(message.get("time", now))
            except (TypeError, ValueError):
                sent_at = now
            if now - sent_at > COMMAND_MAX_AGE_S:
                continue
            command = self._parse(str(message.get("message", "")))
            if command is not None:
                handed += 1
                self._on_command(command)
        return handed
