"""
status_model.py
===============
Per-device monitoring state for the v3.0 dashboard: the last N check
samples of every device and the rules that turn them into a status.

Pure logic + a thread-safe container - no GUI code, so it is easy to test.

Statuses (exactly one per device, so the KPI counts always add up):

* ``inactive``  - "Deaktiv": AKTIV = Xeyr in Devices.csv (maintenance; not pinged).
* ``unchecked`` - "Yoxlanılmayıb": no check yet, or the newest one is stale.
* ``offline``   - the newest check failed. While the failure is not yet
                  confirmed (fewer than ALERT_FAILURE_THRESHOLD failures in a
                  row) the view says so ("təsdiq gözlənilir").
* ``unstable``  - "Qeyri-stabil": answers now, but the packet-loss test
                  failed, or the recent history shows repeated drops.
* ``online``    - answers, nothing suspicious.

"Yüksək ping" is a separate WARNING flag, not a status.
"""

from __future__ import annotations

import threading
import time
from collections import deque
from dataclasses import dataclass, field
from typing import Deque, Dict, Iterable, List, Optional, Sequence, Tuple

ONLINE = "online"
OFFLINE = "offline"
UNSTABLE = "unstable"
UNCHECKED = "unchecked"
INACTIVE = "inactive"

STATUS_LABELS: Dict[str, str] = {
    ONLINE: "Online",
    OFFLINE: "Offline",
    UNSTABLE: "Qeyri-stabil",
    UNCHECKED: "Yoxlanılmayıb",
    INACTIVE: "Deaktiv",
}
#: Default sort: problems first.
STATUS_ORDER: Dict[str, int] = {OFFLINE: 0, UNSTABLE: 1, UNCHECKED: 2, ONLINE: 3, INACTIVE: 4}


@dataclass(frozen=True, slots=True)
class CheckSample:
    """One check of one device."""

    ts: float                 # time.time() when the check finished
    ok: bool                  # got at least one reply
    ms: Optional[float]       # average round trip of the replies, if any
    sent: int = 0             # echo requests sent in this check (0 = unknown)
    received: int = 0         # replies received
    source: str = ""          # "auto", "manual", "watch", ...

    @property
    def lost(self) -> int:
        return max(0, self.sent - self.received)


@dataclass(slots=True)
class QualityInfo:
    """Result of the latest packet-loss test of a device."""

    ts: float
    sent: int
    received: int
    avg_ms: Optional[float]
    max_ms: Optional[float]
    unstable: bool

    @property
    def lost(self) -> int:
        return max(0, self.sent - self.received)


@dataclass(slots=True)
class Thresholds:
    """Everything the status rules depend on (filled from runtime_config)."""

    alert_failures: int = 2
    unstable_min_samples: int = 10
    unstable_min_drops: int = 3
    unstable_fail_percent: int = 10
    latency_ms: int = 100
    latency_min_hits: int = 3
    latency_window: int = 5
    stale_after_s: float = 3600.0


@dataclass(slots=True)
class DeviceView:
    """Everything the table / details panel needs for one device."""

    status: str
    confirming: bool = False          # offline, but not yet confirmed
    high_latency: bool = False
    unstable_reason: str = ""
    last: Optional[CheckSample] = None
    last_ok: Optional[CheckSample] = None
    offline_since: Optional[float] = None
    samples: List[CheckSample] = field(default_factory=list)
    quality: Optional[QualityInfo] = None


# --------------------------------------------------------------------------- #
# Pure rules
# --------------------------------------------------------------------------- #
def count_drops(samples: Sequence[CheckSample]) -> int:
    """How many times the device went from OK to failed within ``samples``."""
    drops = 0
    for prev, cur in zip(samples, samples[1:]):
        if prev.ok and not cur.ok:
            drops += 1
    return drops


def failure_streak(samples: Sequence[CheckSample]) -> int:
    """Failed checks in a row at the END of ``samples``."""
    streak = 0
    for sample in reversed(samples):
        if sample.ok:
            break
        streak += 1
    return streak


def check_failure_percent(samples: Sequence[CheckSample]) -> Optional[float]:
    """Failed checks / completed checks x 100 (None without samples)."""
    if not samples:
        return None
    return 100.0 * sum(1 for s in samples if not s.ok) / len(samples)


def packet_loss(samples: Iterable[CheckSample]) -> Tuple[int, int]:
    """(lost, sent) ICMP packets over the samples whose sent count is known."""
    lost = sent = 0
    for s in samples:
        if s.sent > 0:
            sent += s.sent
            lost += s.lost
    return lost, sent


def history_unstable(samples: Sequence[CheckSample], th: Thresholds) -> Tuple[bool, str]:
    """Repeated drops in the recent history? Returns (unstable, reason)."""
    if len(samples) < th.unstable_min_samples:
        return False, ""
    drops = count_drops(samples)
    if drops >= th.unstable_min_drops:
        return True, f"son {len(samples)} yoxlamada {drops} kəsilmə"
    fail_pct = check_failure_percent(samples) or 0.0
    if drops >= 2 and fail_pct >= th.unstable_fail_percent:
        return True, f"son {len(samples)} yoxlamanın {fail_pct:.0f}%-i uğursuz"
    return False, ""


def high_latency(samples: Sequence[CheckSample], th: Thresholds) -> bool:
    """At least latency_min_hits of the last latency_window OK checks were slow."""
    recent = [s for s in samples if s.ok and s.ms is not None][-th.latency_window:]
    if len(recent) < th.latency_min_hits:
        return False
    return sum(1 for s in recent if s.ms > th.latency_ms) >= th.latency_min_hits


def sample_kind(sample: Optional[CheckSample], latency_ms: int) -> Optional[str]:
    """Colour code for one history cell: 'G' ok, 'R' failed, 'Y' slow/partial loss."""
    if sample is None:
        return None
    if not sample.ok:
        return "R"
    if sample.lost > 0 or (sample.ms is not None and sample.ms > latency_ms):
        return "Y"
    return "G"


def offline_since(samples: Sequence[CheckSample]) -> Optional[float]:
    """When the current failure streak started (first failed check), if any."""
    streak = failure_streak(samples)
    if streak == 0:
        return None
    return samples[-streak].ts


def compute_view(
    is_active: bool,
    samples: Sequence[CheckSample],
    quality: Optional[QualityInfo],
    th: Thresholds,
    now: Optional[float] = None,
) -> DeviceView:
    """Turn a device's samples into its status (see module docstring)."""
    now = time.time() if now is None else now
    samples = list(samples)
    last = samples[-1] if samples else None
    last_ok = next((s for s in reversed(samples) if s.ok), None)
    view = DeviceView(status=UNCHECKED, last=last, last_ok=last_ok, samples=samples, quality=quality)

    if not is_active:
        view.status = INACTIVE
        return view
    if last is None or now - last.ts > th.stale_after_s:
        view.status = UNCHECKED
        return view
    if not last.ok:
        view.status = OFFLINE
        view.confirming = failure_streak(samples) < th.alert_failures
        view.offline_since = offline_since(samples)
        return view

    view.high_latency = high_latency(samples, th)
    if quality is not None and quality.unstable:
        view.status = UNSTABLE
        view.unstable_reason = f"itki testi: {quality.lost}/{quality.sent} paket itdi"
        return view
    unstable, reason = history_unstable(samples, th)
    if unstable:
        view.status = UNSTABLE
        view.unstable_reason = reason
        return view
    view.status = ONLINE
    return view


# --------------------------------------------------------------------------- #
# Thread-safe container
# --------------------------------------------------------------------------- #
class MonitorModel:
    """Recent samples + loss-test results of every device (thread-safe).

    Worker threads add samples; the GUI thread reads views.
    """

    def __init__(self, history_length: int = 30) -> None:
        self._length = history_length
        self._lock = threading.Lock()
        self._samples: Dict[str, Deque[CheckSample]] = {}
        self._quality: Dict[str, QualityInfo] = {}

    def load(self, samples_by_ip: Dict[str, List[CheckSample]]) -> None:
        """Replace everything with samples loaded from the database."""
        with self._lock:
            self._samples = {
                ip: deque(sorted(items, key=lambda s: s.ts)[-self._length:], maxlen=self._length)
                for ip, items in samples_by_ip.items()
            }

    def load_quality(self, quality_by_ip: Dict[str, QualityInfo]) -> None:
        with self._lock:
            self._quality.update(quality_by_ip)

    def add_sample(self, ip: str, sample: CheckSample) -> None:
        with self._lock:
            bucket = self._samples.get(ip)
            if bucket is None:
                bucket = deque(maxlen=self._length)
                self._samples[ip] = bucket
            bucket.append(sample)

    def set_quality(self, ip: str, quality: QualityInfo) -> None:
        with self._lock:
            self._quality[ip] = quality

    def clear_quality_flag(self, ip: str) -> None:
        with self._lock:
            info = self._quality.get(ip)
            if info is not None:
                info.unstable = False

    def samples(self, ip: str) -> List[CheckSample]:
        with self._lock:
            return list(self._samples.get(ip, ()))

    def quality(self, ip: str) -> Optional[QualityInfo]:
        with self._lock:
            return self._quality.get(ip)

    def rename(self, old_ip: str, new_ip: str) -> None:
        """Keep a device's history when its IP is edited."""
        with self._lock:
            if old_ip in self._samples:
                self._samples[new_ip] = self._samples.pop(old_ip)
            if old_ip in self._quality:
                self._quality[new_ip] = self._quality.pop(old_ip)

    def forget_failures(self, ip: str, start_ts: float, end_ts: float) -> int:
        """Drop FAILED samples with start_ts <= ts < end_ts (maintenance
        drops); successful samples and anything outside the window stay.
        If the latest loss test ran inside the window, its "unstable" flag
        is cleared too. Returns how many samples were removed."""
        with self._lock:
            bucket = self._samples.get(ip)
            removed = 0
            if bucket:
                keep = [s for s in bucket if s.ok or not (start_ts <= s.ts < end_ts)]
                removed = len(bucket) - len(keep)
                if removed:
                    self._samples[ip] = deque(keep, maxlen=self._length)
            info = self._quality.get(ip)
            if info is not None and info.unstable and info.ts >= start_ts:
                info.unstable = False
            return removed

    def forget(self, ip: str) -> None:
        with self._lock:
            self._samples.pop(ip, None)
            self._quality.pop(ip, None)

    def view(self, ip: str, is_active: bool, th: Thresholds, now: Optional[float] = None) -> DeviceView:
        with self._lock:
            samples = list(self._samples.get(ip, ()))
            quality = self._quality.get(ip)
        return compute_view(is_active, samples, quality, th, now)
