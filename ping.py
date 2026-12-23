"""
ping.py
=======
Multi-threaded ping engine.

Each device is pinged concurrently using a :class:`ThreadPoolExecutor`
so that scanning 100+ devices completes in a few seconds on a LAN
instead of the minutes that sequential pinging would take. The GUI
never blocks because :meth:`PingEngine.check_all` is always invoked
from a background worker thread by the GUI layer.
"""

from __future__ import annotations

import re
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from typing import Callable, Dict, List, Optional, Tuple

from config import (
    COLOR_ERROR_TEXT,
    COLOR_OK_TEXT,
    IS_WINDOWS,
    MAX_WORKERS,
    PING_COUNT,
    PING_QUICK_COUNT,
    PING_TIMEOUT_MS,
    UNKNOWN_LOCATION,
)
from csv_reader import Device
from hostname_resolver import resolve_hostname

#: Program-wide cap on short ping processes running at the same time, shared
#: by scans, "ping -t" watches and anything else using _run_ping - two jobs
#: running together (e.g. a scan and a watch during a mass outage) can never
#: start more than MAX_WORKERS ping.exe processes in total. (The long
#: 100-ping loss tests have their own limit, UNSTABLE_MAX_PARALLEL_TESTS.)
_PING_SLOTS = threading.BoundedSemaphore(MAX_WORKERS)

#: Text Windows ping prints when THIS PC cannot send at all (adapter off /
#: no network): "PING: transmit failed. General failure.", "Unable to contact
#: IP driver" - in English, Russian and Turkish.
_LOCAL_FAILURE_MARKERS = ("general failure", "transmit failed", "unable to contact ip driver",
                          "общий сбой", "genel hata", "genel arıza")
_thread_state = threading.local()

# Round-trip time on a Windows reply line, in ANY display language. The
# time is always the token right before "TTL=", e.g.
#   English: "Reply from 10.0.0.1: bytes=32 time=2ms TTL=64"
#   Russian: "Ответ от 10.0.0.1: число байт=32 время=2мс TTL=64"
#   Turkish: "10.0.0.1 yanıtı: bayt=32 süre=2ms TTL=64"
#   Fast:    "... time<1ms TTL=128"   ("<" means under 1 ms -> 0)
_WINDOWS_TIME_RE = re.compile(r"([=<])\s*(\d+)\S*\s+ttl=", re.IGNORECASE)

# Average round-trip time reported by Linux/macOS `ping`, e.g.
# "rtt min/avg/max/mdev = 0.020/0.025/0.030/0.005 ms".
_UNIX_AVG_RE = re.compile(r"=\s*[\d.]+/([\d.]+)/[\d.]+/[\d.]+\s*ms")


@dataclass(slots=True)
class PingResult:
    """Result of pinging a single device."""

    device: Device
    is_online: bool
    avg_ping_ms: Optional[float]
    error_message: str = ""
    #: Network name auto-resolved from the IP (reverse DNS / NetBIOS),
    #: the same way an IP-scanner tool would show it. Only attempted for
    #: devices that responded to the ping - empty string if unresolved
    #: or the device is offline.
    resolved_hostname: str = ""
    #: True if ping said THIS PC could not send ("General failure").
    local_failure: bool = False
    #: Echo requests sent / replies received during this check. Used to
    #: spot devices that answer but LOSE packets (see quality_test).
    sent: int = 0
    received: int = 0

    @property
    def lost(self) -> int:
        """Echo requests that got no reply during this check."""
        return max(0, self.sent - self.received)

    @property
    def ping_display(self) -> str:
        """Human-readable average ping time for the GUI/log."""
        if self.is_online and self.avg_ping_ms is not None:
            return f"{self.avg_ping_ms:.0f} ms"
        return "Timeout"

    @property
    def status_text(self) -> str:
        """Emoji + text status used by the GUI table and the log file."""
        return COLOR_OK_TEXT if self.is_online else COLOR_ERROR_TEXT


@dataclass(slots=True)
class QualityResult:
    """Outcome of a packet-loss test (see :meth:`PingEngine.quality_test`)."""

    device: Device
    sent: int
    received: int
    avg_ms: Optional[float]
    max_ms: Optional[float]

    @property
    def lost(self) -> int:
        return max(0, self.sent - self.received)


# Round-trip time on a Linux/macOS reply line, e.g. "... time=0.045 ms".
_UNIX_TIME_RE = re.compile(r"time[=<]\s*([\d.]+)\s*ms", re.IGNORECASE)


class PingEngine:
    """Runs ICMP ping checks against multiple devices in parallel."""

    def __init__(
        self,
        ping_count: int = PING_COUNT,
        timeout_ms: int = PING_TIMEOUT_MS,
        max_workers: int = MAX_WORKERS,
        quick_count: int = PING_QUICK_COUNT,
    ) -> None:
        self._quick_count = max(1, min(quick_count, ping_count))
        self._retry_count = max(0, ping_count - self._quick_count)
        self._timeout_ms = timeout_ms
        self._max_workers = max_workers

    def ping_device(self, device: Device) -> PingResult:
        """Ping a single device: a quick attempt first, a retry only if needed.

        The quick attempt sends ``quick_count`` echo request(s). If any is
        answered the device is ONLINE and we stop - so a healthy device
        costs a few milliseconds instead of ~3 seconds. Only when the
        quick attempt gets no answer are the remaining requests sent,
        so a single lost packet never turns a device red.

        This method never raises - any subprocess failure is captured
        and converted into an ERROR :class:`PingResult`.
        """
        try:
            _thread_state.local_failure = False
            sent = self._quick_count
            is_online, avg_ms, received = self._run_ping(device.ip, self._quick_count)
            if not is_online and self._retry_count > 0:
                sent += self._retry_count
                is_online, avg_ms, received = self._run_ping(device.ip, self._retry_count)

            # A name is only needed when the CSV left YER blank, and only
            # for devices that answered. The resolver caches its answers,
            # so this is slow at most once per device per cache period.
            hostname = (
                resolve_hostname(device.ip)
                if is_online and device.location == UNKNOWN_LOCATION
                else ""
            )

            return PingResult(
                device=device,
                is_online=is_online,
                avg_ping_ms=avg_ms,
                resolved_hostname=hostname,
                sent=sent,
                received=received,
                local_failure=(not is_online) and getattr(_thread_state, "local_failure", False),
            )

        except subprocess.TimeoutExpired:
            return PingResult(
                device=device,
                is_online=False,
                avg_ping_ms=None,
                error_message="Timeout expired",
            )
        except (OSError, ValueError) as exc:
            return PingResult(
                device=device,
                is_online=False,
                avg_ping_ms=None,
                error_message=str(exc),
            )

    def watch_many(
        self,
        devices: List[Device],
        seconds: float,
        stop_event: Optional[threading.Event] = None,
    ) -> List[PingResult]:
        """"ping -t" watch for MANY devices at once (one shared job).

        In rounds of about one second: one echo request to every device that
        has not answered yet, in parallel but never more than ``max_workers``
        ping processes at a time. A device that answers once is ONLINE and is
        not pinged again; whoever is still silent when ``seconds`` are up is
        OFFLINE. Never raises.

        Why: when a whole subnet drops, starting one watch per device meant
        hundreds of threads each starting ping.exe every second - enough to
        freeze the PC. This keeps the load the same as a normal scan.
        """
        pending: Dict[str, Device] = {d.ip: d for d in devices}
        answered: Dict[str, PingResult] = {}
        deadline = time.monotonic() + seconds
        while pending:
            started = time.monotonic()
            batch = list(pending.values())
            workers = max(1, min(self._max_workers, len(batch)))
            with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="Watch") as pool:
                futures = {pool.submit(self._try_once, d): d for d in batch}
                for future in as_completed(futures):
                    device = futures[future]
                    ok, ms = future.result()
                    if ok:
                        answered[device.ip] = PingResult(device=device, is_online=True, avg_ping_ms=ms)
                        pending.pop(device.ip, None)
            now = time.monotonic()
            if not pending or now >= deadline or (stop_event is not None and stop_event.is_set()):
                break
            pause = min(1.0 - (now - started), deadline - now)
            if pause > 0:
                if stop_event is not None:
                    stop_event.wait(pause)
                else:
                    time.sleep(pause)
        return list(answered.values()) + [
            PingResult(device=d, is_online=False, avg_ping_ms=None) for d in pending.values()
        ]

    def _try_once(self, device: Device) -> Tuple[bool, Optional[float]]:
        try:
            ok, ms, _received = self._run_ping(device.ip, 1)
            return ok, ms
        except (subprocess.TimeoutExpired, OSError, ValueError):
            return False, None

    def watch_device(
        self,
        device: Device,
        seconds: float,
        stop_event: Optional[threading.Event] = None,
    ) -> PingResult:
        """Ping a device about once a second (like ``ping -t``) for ``seconds``.

        Stops as soon as ONE reply arrives (-> ONLINE). If no reply comes
        during the whole period the device is OFFLINE. Each attempt is a
        single echo request with the normal timeout; a fast failure (e.g.
        "Destination host unreachable") is followed by a short pause so
        the pace stays at ~1 ping per second. Never raises.

        Args:
            device: Device to watch.
            seconds: How long to keep trying.
            stop_event: If set (app closing), stop early -> OFFLINE result.
        """
        deadline = time.monotonic() + seconds
        last_error = ""
        while True:
            started = time.monotonic()
            try:
                is_online, avg_ms, _received = self._run_ping(device.ip, 1)
            except (subprocess.TimeoutExpired, OSError, ValueError) as exc:
                is_online, avg_ms, last_error = False, None, str(exc)
            if is_online:
                return PingResult(device=device, is_online=True, avg_ping_ms=avg_ms)
            if time.monotonic() >= deadline or (stop_event is not None and stop_event.is_set()):
                return PingResult(
                    device=device, is_online=False, avg_ping_ms=None, error_message=last_error
                )
            pause = 1.0 - (time.monotonic() - started)
            if pause > 0:
                if stop_event is not None:
                    stop_event.wait(min(pause, max(0.0, deadline - time.monotonic())))
                else:
                    time.sleep(min(pause, max(0.0, deadline - time.monotonic())))

    def quality_test(
        self, device: Device, precheck_count: int, total_count: int
    ) -> Optional[QualityResult]:
        """Packet-loss test for a device that looked unstable.

        First ``precheck_count`` echo requests are sent:
          * all answered  -> the device is stable, stop here;
          * none answered -> the device is simply down (the normal outage
            alert handles that), stop here;
          * some lost     -> send the rest up to ``total_count`` and count
            the losses over the whole run.

        Windows ``ping`` sends one request per second, so a full test of
        100 takes about 100 seconds. Call from a worker thread only.

        Returns:
            The result, or None if ``ping`` itself could not be run.
        """
        try:
            received, times = self._run_ping_counted(device.ip, precheck_count)
            sent = precheck_count
            if 0 < received < precheck_count and total_count > precheck_count:
                more_received, more_times = self._run_ping_counted(
                    device.ip, total_count - precheck_count
                )
                sent = total_count
                received += more_received
                times += more_times
        except (subprocess.TimeoutExpired, OSError, ValueError):
            return None
        return QualityResult(
            device=device,
            sent=sent,
            received=received,
            avg_ms=(sum(times) / len(times)) if times else None,
            max_ms=max(times) if times else None,
        )

    def check_all(
        self,
        devices: List[Device],
        on_result: Optional[Callable[[PingResult], None]] = None,
    ) -> List[PingResult]:
        """Ping every device concurrently using a thread pool.

        Args:
            devices: Devices to check.
            on_result: Optional callback invoked (from a worker thread)
                as soon as each individual device result is ready. This
                lets the GUI update incrementally instead of waiting for
                every device to finish.

        Returns:
            All :class:`PingResult` objects, in completion order.
        """
        results: List[PingResult] = []
        if not devices:
            return results

        worker_count = min(self._max_workers, len(devices))
        with ThreadPoolExecutor(max_workers=worker_count, thread_name_prefix="Ping") as pool:
            future_map = {pool.submit(self.ping_device, dev): dev for dev in devices}
            for future in as_completed(future_map):
                device = future_map[future]
                try:
                    result = future.result()
                except Exception as exc:  # noqa: BLE001 - isolate a single thread's failure
                    result = PingResult(
                        device=device,
                        is_online=False,
                        avg_ping_ms=None,
                        error_message=str(exc),
                    )
                results.append(result)
                if on_result is not None:
                    try:
                        on_result(result)
                    except Exception:  # noqa: BLE001 - a bad callback must not kill the pool
                        pass
        return results

    def _run_ping(self, ip: str, count: int) -> Tuple[bool, Optional[float], int]:
        """Run one ``ping`` command with ``count`` echo requests.

        Returns:
            ``(is_online, average_ms, replies_received)``.

        Raises:
            subprocess.TimeoutExpired, OSError, ValueError - handled by
            :meth:`ping_device`.
        """
        command = self._build_ping_command(ip, count)
        creation_flags = subprocess.CREATE_NO_WINDOW if IS_WINDOWS else 0
        with _PING_SLOTS:
            completed = subprocess.run(
                command,
                capture_output=True,
                timeout=(count * self._timeout_ms / 1000.0) + 5,
                creationflags=creation_flags,
            )
        output = self._decode_output(completed.stdout or b"")
        is_online = self._did_any_ping_succeed(output, completed.returncode)
        avg_ms = self._parse_average(output) if is_online else None
        received = self._count_replies(output) if is_online else 0
        lowered = output.lower()
        if any(marker in lowered for marker in _LOCAL_FAILURE_MARKERS):
            _thread_state.local_failure = True
        return is_online, avg_ms, received

    def _run_ping_counted(self, ip: str, count: int) -> Tuple[int, List[float]]:
        """Run ``ping`` with ``count`` requests; return (replies, reply times in ms).

        Generous timeout: a lost request costs up to timeout + ~1 s.
        """
        command = self._build_ping_command(ip, count)
        creation_flags = subprocess.CREATE_NO_WINDOW if IS_WINDOWS else 0
        completed = subprocess.run(
            command,
            capture_output=True,
            timeout=count * (self._timeout_ms / 1000.0 + 1.0) + 5,
            creationflags=creation_flags,
        )
        output = self._decode_output(completed.stdout or b"")
        return self._count_replies(output), self._reply_times(output)

    @staticmethod
    def _count_replies(output: str) -> int:
        """Number of echo replies in ``ping`` output (any display language)."""
        lowered = output.lower()
        if IS_WINDOWS:
            return sum(1 for line in lowered.splitlines() if "ttl=" in line)
        match = re.search(r"(\d+)\s+received", lowered)
        if match:
            return int(match.group(1))
        return sum(1 for line in lowered.splitlines() if "ttl=" in line)

    @staticmethod
    def _reply_times(output: str) -> List[float]:
        """Round-trip time (ms) of every reply line."""
        times: List[float] = []
        for line in output.splitlines():
            if IS_WINDOWS:
                match = _WINDOWS_TIME_RE.search(line)
                if match:
                    times.append(0.0 if match.group(1) == "<" else float(match.group(2)))
            else:
                match = _UNIX_TIME_RE.search(line)
                if match:
                    times.append(float(match.group(1)))
        return times

    @staticmethod
    def _decode_output(raw: bytes) -> str:
        """Decode ping output without ever failing.

        Windows console programs write in the "OEM" code page (e.g. 437
        or 866), not the code page Python assumes by default; decoding
        with the wrong one could raise and turn an online device red.
        """
        if IS_WINDOWS:
            try:
                return raw.decode("oem", errors="replace")
            except LookupError:
                pass
        return raw.decode("utf-8", errors="replace")

    def _build_ping_command(self, ip: str, count: int) -> List[str]:
        """Build the OS-appropriate ``ping`` command."""
        if IS_WINDOWS:
            return ["ping", "-n", str(count), "-w", str(self._timeout_ms), ip]
        timeout_s = max(1, self._timeout_ms // 1000)
        return ["ping", "-c", str(count), "-W", str(timeout_s), ip]

    @staticmethod
    def _did_any_ping_succeed(output: str, return_code: int) -> bool:
        """Determine whether at least one of the pings received a reply."""
        lowered = output.lower()
        if IS_WINDOWS:
            # Only a real echo reply line contains "TTL=" - in every
            # Windows display language. Lines like "Destination host
            # unreachable." or "TTL expired in transit." (no "=") must
            # NOT count. The exit code is useless here: Windows returns
            # 0 even for "Destination host unreachable".
            return any("ttl=" in line for line in lowered.splitlines())
        match = re.search(r"(\d+)\s+received", lowered)
        if match:
            return int(match.group(1)) > 0
        return return_code == 0

    @staticmethod
    def _parse_average(output: str) -> Optional[float]:
        """Average round-trip time (ms) from ``ping`` output, or None."""
        if IS_WINDOWS:
            # Computed from the reply lines themselves, because the
            # "Average = 2ms" summary line is translated per language.
            times: List[float] = []
            for line in output.splitlines():
                match = _WINDOWS_TIME_RE.search(line)
                if match:
                    times.append(0.0 if match.group(1) == "<" else float(match.group(2)))
            return sum(times) / len(times) if times else None

        match = _UNIX_AVG_RE.search(output)
        if match:
            try:
                return float(match.group(1))
            except ValueError:
                return None
        return None
