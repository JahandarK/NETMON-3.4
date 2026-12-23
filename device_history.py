"""
device_history.py
==================
Keeps an in-memory, rolling record of each device's up/down transitions
so the app can answer "which devices have been flaky in the last 24
hours?" - the question that actually tells you which Access Point needs
replacing, as opposed to a single snapshot of who's down right now.

Only TRANSITIONS are recorded (online->offline and offline->online), not
every individual check, so a device checked every minute for a day adds
a couple of entries rather than 1,440.

Deliberately in-memory only: this is a live operational view for the
current session, not an audit trail - the per-check log files in
``logs/`` already serve that purpose and survive restarts.
"""

from __future__ import annotations

import datetime as _dt
import threading
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Sequence, Set, Tuple

#: ip -> how long the device was down (None if unknown).
RecoveredMap = Dict[str, Optional[_dt.timedelta]]

from config import (
    ALERT_FAILURE_THRESHOLD,
    HISTORY_MAX_EVENTS_PER_DEVICE,
    HISTORY_WINDOW_HOURS,
)


@dataclass(frozen=True, slots=True)
class HistoryEvent:
    """One recorded state transition for a device."""

    timestamp: _dt.datetime
    went_offline: bool  # True = went down, False = came back up


@dataclass
class DeviceSummary:
    """Aggregated stats for one device over the reporting window."""

    ip: str
    location: str
    category: str
    outage_count: int
    currently_offline: bool
    last_event_time: Optional[_dt.datetime] = None


@dataclass
class _DeviceRecord:
    """Internal per-device tracking state."""

    ip: str
    location: str
    category: str
    events: List[HistoryEvent] = field(default_factory=list)
    is_offline: bool = False
    consecutive_failures: int = 0
    last_checked: Optional[_dt.datetime] = None


class DeviceHistory:
    """Thread-safe tracker of per-device check results and transitions.

    `record_check` is called from ping worker threads, while the GUI
    thread reads summaries, so every public method takes a lock.
    """

    def __init__(
        self,
        window_hours: int = HISTORY_WINDOW_HOURS,
        max_events_per_device: int = HISTORY_MAX_EVENTS_PER_DEVICE,
    ) -> None:
        self._window_hours = window_hours
        self._max_events = max_events_per_device
        self._records: Dict[str, _DeviceRecord] = {}
        self._lock = threading.Lock()

    def record_check(
        self, ip: str, location: str, category: str, is_online: bool
    ) -> int:
        """Record one check result for a device.

        Returns:
            The device's CONSECUTIVE failure count after this check
            (0 if it's currently online). The caller uses this to decide
            whether a failure has persisted long enough to be worth
            alerting about - see config.ALERT_FAILURE_THRESHOLD.
        """
        now = _dt.datetime.now()
        with self._lock:
            record = self._records.get(ip)
            if record is None:
                record = _DeviceRecord(ip=ip, location=location, category=category)
                self._records[ip] = record
            else:
                # Keep names fresh if the CSV was edited mid-session.
                record.location = location
                record.category = category

            record.last_checked = now

            if is_online:
                if record.is_offline:
                    record.events.append(HistoryEvent(timestamp=now, went_offline=False))
                record.is_offline = False
                record.consecutive_failures = 0
            else:
                if not record.is_offline:
                    record.events.append(HistoryEvent(timestamp=now, went_offline=True))
                record.is_offline = True
                record.consecutive_failures += 1

            if len(record.events) > self._max_events:
                del record.events[: len(record.events) - self._max_events]

            return record.consecutive_failures

    def get_summaries(self, only_with_outages: bool = True) -> List[DeviceSummary]:
        """Return per-device summaries for the reporting window.

        Sorted by outage count (most problematic first), then by IP for
        a stable order among ties.
        """
        cutoff = _dt.datetime.now() - _dt.timedelta(hours=self._window_hours)
        summaries: List[DeviceSummary] = []

        with self._lock:
            for record in self._records.values():
                recent = [e for e in record.events if e.timestamp >= cutoff]
                outage_count = sum(1 for e in recent if e.went_offline)
                if only_with_outages and outage_count == 0 and not record.is_offline:
                    continue
                summaries.append(
                    DeviceSummary(
                        ip=record.ip,
                        location=record.location,
                        category=record.category,
                        outage_count=outage_count,
                        currently_offline=record.is_offline,
                        last_event_time=recent[-1].timestamp if recent else None,
                    )
                )

        summaries.sort(key=lambda s: (-s.outage_count, s.ip))
        return summaries

    def consecutive_failures(self, ip: str) -> int:
        """How many checks in a row this device has failed (0 if online/unknown)."""
        with self._lock:
            record = self._records.get(ip)
            return record.consecutive_failures if record is not None else 0

    def offline_since(self, ip: str) -> Optional[_dt.datetime]:
        """When the device's CURRENT outage started (its first failed
        check), or None if it is not currently offline / unknown."""
        with self._lock:
            record = self._records.get(ip)
            if record is None or not record.is_offline:
                return None
            for event in reversed(record.events):
                if event.went_offline:
                    return event.timestamp
            return None

    def get_tracked_device_count(self) -> int:
        """How many distinct devices have been checked this session."""
        with self._lock:
            return len(self._records)

    def clear(self) -> None:
        """Forget all history (used when the user resets the view)."""
        with self._lock:
            self._records.clear()


@dataclass(frozen=True, slots=True)
class CheckOutcome:
    """One device's result from a single check cycle (input to AlertTracker)."""

    ip: str
    location: str
    category: str
    is_online: bool


class AlertTracker:
    """Decides WHEN a device is worth alerting about.

    Owns the "already alerted about" set and applies two rules:

    * Flapping protection - a device must fail ``failure_threshold``
      checks IN A ROW before it alerts.
    * No repeats - once alerted, a device that stays down is never
      alerted about again until it recovers and fails again.

    Everything happens under one lock, together with the history update,
    so several scans finishing at the same moment (a manual Check plus a
    background Auto Refresh rule) can never both decide the same device
    is "newly offline" and double-alert.

    `results` passed to :meth:`process` is often only a SUBSET of all
    devices (e.g. just one category's rule cycle), so state is merged
    per-IP: devices not in this batch keep their remembered state.
    """

    def __init__(
        self,
        history: DeviceHistory,
        failure_threshold: int = ALERT_FAILURE_THRESHOLD,
    ) -> None:
        self._history = history
        self._threshold = failure_threshold
        self._alerted_offline: Set[str] = set()
        self._lock = threading.Lock()

    @property
    def threshold(self) -> int:
        """Consecutive failures needed before a device is alerted."""
        return self._threshold

    def process(self, outcomes: Sequence[CheckOutcome]) -> Tuple[Set[str], RecoveredMap]:
        """Record a batch of results and return what changed.

        Returns:
            ``(newly_offline_ips, recovered)`` - devices that just crossed
            the alert threshold, and a dict of devices that were alerted
            as offline earlier but are online again now, mapped to how
            long they were down.
        """
        with self._lock:
            # Read outage start times BEFORE recording, because recording
            # an online result closes the outage.
            now = _dt.datetime.now()
            down_since: Dict[str, Optional[_dt.datetime]] = {
                o.ip: self._history.offline_since(o.ip)
                for o in outcomes
                if o.is_online and o.ip in self._alerted_offline
            }

            failures: Dict[str, int] = {}
            for outcome in outcomes:
                failures[outcome.ip] = self._history.record_check(
                    ip=outcome.ip,
                    location=outcome.location,
                    category=outcome.category,
                    is_online=outcome.is_online,
                )

            batch_ips = {o.ip for o in outcomes}
            over_threshold = {
                o.ip
                for o in outcomes
                if not o.is_online and failures[o.ip] >= self._threshold
            }
            newly_offline = over_threshold - self._alerted_offline
            recovered: RecoveredMap = {
                ip: (now - since) if since is not None else None
                for ip, since in down_since.items()
            }

            # "Alerted" means threshold crossed, NOT merely "currently
            # down": a device that failed once (below threshold) must stay
            # out, or it would never alert when it later crosses the line.
            self._alerted_offline = (self._alerted_offline - batch_ips) | over_threshold
            return newly_offline, recovered
