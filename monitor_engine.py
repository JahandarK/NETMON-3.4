"""
monitor_engine.py
=================
Everything that checks devices and decides about alerts - moved out of
gui.py in v3.0 so the window code only deals with the window. Behaviour is
the same as v2.9:

* Auto Refresh rules (one per category, own interval) run SILENTLY in the
  background; manual checks show progress. One scan at a time (_scan_lock,
  taken on worker threads only - the GUI never blocks).
* Alerts: ALERT_FAILURE_THRESHOLD failures in a row, confirmed quickly by a
  "ping -t" watch after the first failure; AlertTracker prevents repeats.
* Unstable detection: packet-loss test (10 -> 100 pings) + daily loss scan.
* Night quiet hours with a morning summary; daily "I'm alive" report;
  undelivered pushes are retried every minute.

New in v3.0: every check becomes a sample in the status model (last 30 per
device) and in the SQLite history; status changes are written as events
(Kəsilmə, Bərpa, Qısa kəsilmə, Qeyri-stabil, Stabil, Yüksək ping, ...).

The mixin expects the window class to provide a few hooks:
``_mark_dirty()``, ``_show_offline_alert(results)``, ``_on_rules_changed()``,
``_on_manual_check_finished(elapsed)``, ``_reload_devices()`` and
``status_label`` - see gui.py.
"""

from __future__ import annotations

import datetime as _dt
import threading
import time
from dataclasses import dataclass
from typing import Dict, List, Optional, Set, Tuple

import runtime_config as rc
import settings_store
import netcheck
from config import (
    ALERT_BATCH_SECONDS,
    LOCAL_CHECK_FAIL_PERCENT,
    LOCAL_CHECK_MIN_FAILED,
    LOCAL_NETWORK_CHECK_ENABLED,
    NET_PROBE_SECONDS,
    AUTO_REFRESH_INTERVALS,
    LOG_AUTO_REFRESH_OK_RESULTS,
    MASS_OUTAGE_DEVICES,
    CSV_FILE_PATH,
    DAILY_LOSS_SCAN_ENABLED,
    DAILY_REPORT_ENABLED,
    DB_FILE,
    MAINTENANCE_DEFAULT_MINUTES,
    MAINTENANCE_MAX_MINUTES,
    NTFY_COMMAND_POLL_SECONDS,
    NTFY_COMMANDS_ENABLED,
    NTFY_SERVER,
    HIGH_LATENCY_BY_CATEGORY,
    HIGH_LATENCY_MIN_HITS,
    HIGH_LATENCY_WINDOW,
    HISTORY_LENGTH,
    HISTORY_WINDOW_HOURS,
    QUIET_HOURS_ENABLED,
    RECOVERY_PUSH_ENABLED,
    UNKNOWN_LOCATION,
    UNSTABLE_DETECTION_ENABLED,
    UNSTABLE_INSTANT_ALERTS,
    UNSTABLE_MAX_PARALLEL_TESTS,
    UNSTABLE_PRECHECK_PINGS,
    UNSTABLE_TEST_COOLDOWN_MIN,
    UNSTABLE_TEST_PINGS,
    UNSTABLE_TRIGGER_LOST,
    APP_NAME,
)
from csv_reader import Device
from device_history import AlertTracker, CheckOutcome, DeviceHistory
from logger import log_app_error
from maintenance import MaintenanceWindow, NtfyCommandPoller, parse_command
from monitor_store import MonitorStore
from ping import PingResult, QualityResult
from status_model import (
    INACTIVE,
    OFFLINE,
    ONLINE,
    STATUS_LABELS,
    UNCHECKED,
    UNSTABLE,
    CheckSample,
    DeviceView,
    MonitorModel,
    QualityInfo,
    Thresholds,
)

# Event types written to the history database.
EV_DOWN = "Kəsilmə"
EV_UP = "Bərpa"
EV_BLIP = "Qısa kəsilmə"
EV_UNSTABLE = "Qeyri-stabil"
EV_STABLE = "Stabil"
EV_LATENCY = "Yüksək ping"
EV_LATENCY_OK = "Ping normal"
EV_INACTIVE = "Deaktiv edildi"
EV_ACTIVE = "Aktiv edildi"
EV_PAUSED = "Monitorinq dayandı"
EV_RESUMED = "Monitorinq bərpa olundu"
EV_MAINT_START = "Texniki iş başladı"
EV_MAINT_END = "Texniki iş bitdi"
EVENT_TYPES: Tuple[str, ...] = (
    EV_DOWN, EV_UP, EV_BLIP, EV_UNSTABLE, EV_STABLE, EV_LATENCY, EV_LATENCY_OK, EV_INACTIVE, EV_ACTIVE,
    EV_PAUSED, EV_RESUMED, EV_MAINT_START, EV_MAINT_END,
)
THIS_PC = "Bu kompüter"


@dataclass
class AutoRefreshRule:
    """One independent per-category Auto Refresh schedule."""

    rule_id: str
    category: str
    interval_minutes: int
    enabled: bool = True
    last_run: str = ""
    last_problem_count: int = 0
    next_run_at: Optional[float] = None   # time.time() of the next run
    running: bool = False


def parse_hhmm(text: str, default: Tuple[int, int]) -> Tuple[int, int]:
    try:
        hour, minute = (int(part) for part in str(text).split(":"))
        if 0 <= hour <= 23 and 0 <= minute <= 59:
            return hour, minute
    except ValueError:
        pass
    return default


def in_quiet_window(start: str, end: str, now: Optional[_dt.datetime] = None) -> bool:
    """Is ``now`` inside start..end (24h "HH:MM", may cross midnight)?"""
    now = now or _dt.datetime.now()
    s = parse_hhmm(start, (0, 0))
    e = parse_hhmm(end, (7, 0))
    cur = (now.hour, now.minute)
    if s == e:
        return False
    if s < e:
        return s <= cur < e
    return cur >= s or cur < e


def format_duration(seconds: Optional[float]) -> str:
    if seconds is None:
        return "—"
    minutes = max(0, int(seconds // 60))
    if minutes < 1:
        return f"{max(0, int(seconds))} san"
    hours, minutes = divmod(minutes, 60)
    if hours >= 24:
        days, hours = divmod(hours, 24)
        return f"{days} gün {hours} saat"
    if hours:
        return f"{hours} saat {minutes} dəq"
    return f"{minutes} dəq"


class MonitorEngineMixin:
    """Scanning, alerting and history - mixed into NetworkCheckerApp."""

    # ------------------------------------------------------------------ #
    # Setup / teardown
    # ------------------------------------------------------------------ #
    def _engine_init(self) -> None:
        rc.load()
        self._devices: Dict[str, Device] = {}
        self._history = DeviceHistory()
        self._alerts = AlertTracker(self._history, failure_threshold=rc.get("ALERT_FAILURE_THRESHOLD"))
        self._scan_lock = threading.Lock()
        self._shutdown_event = threading.Event()
        self._dirty = True
        self._is_checking = False
        self._progress_done = 0
        self._progress_total = 0
        self._last_scan_at: Optional[float] = None
        self._resolved_names: Dict[str, str] = {}

        self._model = MonitorModel(HISTORY_LENGTH)
        self._store = MonitorStore(DB_FILE)
        now = time.time()
        self._model.load(
            self._store.recent_samples(HISTORY_LENGTH, now - rc.get("CHECKS_RETENTION_DAYS") * 86400)
        )
        self._model.load_quality(self._store.load_quality(now - 86400))
        self._store.start_session()
        self._store.cleanup(rc.get("CHECKS_RETENTION_DAYS"), rc.get("HISTORY_RETENTION_DAYS"))
        self._last_cleanup_date = _dt.date.today()

        #: ip -> (status, confirming, high_latency, offline_since) last seen,
        #: to turn status CHANGES into events (never on every refresh).
        self._status_cache: Dict[str, tuple] = {}
        self._status_lock = threading.Lock()
        #: Status a device had right BEFORE its current failure streak, so a
        #: "Kəsilmə" event can say e.g. "Online -> Offline".
        self._pre_offline: Dict[str, str] = {}

        self._auto_refresh_rules: Dict[str, AutoRefreshRule] = {}
        self._auto_refresh_jobs: Dict[str, str] = {}
        self._rule_counter = 0

        self._watching_ips: Set[str] = set()
        self._watch_lock = threading.Lock()

        #: Notifications collected for ALERT_BATCH_SECONDS and then sent as
        #: one push per kind + one popup (see _notify / _flush_notifications).
        self._notify_lock = threading.Lock()
        self._notify_pending: Dict[str, List[Tuple[Device, str]]] = {"offline": [], "online": [], "unstable": []}
        self._popup_pending: List[Device] = []
        self._notify_timer: Optional[threading.Timer] = None

        self._quality_lock = threading.Lock()
        self._quality_testing: Set[str] = set()
        self._quality_last_start: Dict[str, float] = {}
        self._quality_slots = threading.Semaphore(max(1, UNSTABLE_MAX_PARALLEL_TESTS))

        self._night_lock = threading.Lock()
        self._night_held: List[Tuple[_dt.datetime, str, Device, str]] = []
        self._quiet_enabled: bool = settings_store.load_quiet_hours_enabled(QUIET_HOURS_ENABLED)

        #: This PC's own network (see netcheck.py / _local_network_problem).
        self._net_down = False
        self._net_down_since: Optional[float] = None
        self._net_reason = ""
        self._net_lock = threading.Lock()
        self._net_probe_running = False
        #: Learned while monitoring WORKS: the gateway(s) that answered and
        #: this PC's own IP towards the devices. Checked when things fail -
        #: the gateway at failure time may belong to a different network.
        learned = settings_store.load_local_network()
        self._learned_gateways: List[str] = [g for g in learned.get("gateways", []) if isinstance(g, str)]
        self._learned_source_ip: str = str(learned.get("source_ip", "") or "")
        self._last_learn = -1e9   # "never" (monotonic() can be small right after boot)

        #: "Texniki iş" window (maintenance.py) - replaced atomically, read
        #: from worker threads. Survives a restart via settings.json.
        self._maint: Optional[MaintenanceWindow] = MaintenanceWindow.from_dict(
            settings_store.load_settings().get("maintenance"))

        #: Stops the CURRENT phone-command poller (replaced when the topic changes).
        self._poller_stop: Optional[threading.Event] = None

        self._started_at = time.monotonic()
        self._daily_report_sending = False
        self._daily_report_next_try = 0.0
        self._daily_report_last_date = settings_store.load_daily_report_date()
        self._loss_scan_last_date = settings_store.load_daily_loss_scan_date()

    def _engine_shutdown(self) -> None:
        self._shutdown_event.set()
        if self._poller_stop is not None:
            self._poller_stop.set()
        for rule_id in list(self._auto_refresh_jobs):
            self._cancel_rule_job(rule_id)
        try:
            self._store.heartbeat()
            self._store.close()
        except Exception:  # noqa: BLE001
            pass

    def _safe_after(self, callback, *args) -> None:
        """``self.after(0, ...)`` for worker threads; never raises."""
        try:
            self.after(0, callback, *args)
        except (RuntimeError, Exception):  # noqa: BLE001 - main loop may be gone
            pass

    # ------------------------------------------------------------------ #
    # Thresholds / views
    # ------------------------------------------------------------------ #
    def _rule_interval_for(self, device: Device) -> Optional[int]:
        for rule in self._auto_refresh_rules.values():
            if rule.enabled and rule.category == device.category_group:
                return rule.interval_minutes
        return None

    def _thresholds(self, device: Optional[Device] = None) -> Thresholds:
        latency = rc.get("HIGH_LATENCY_MS")
        stale = rc.get("UNCHECKED_AFTER_MINUTES") * 60
        if device is not None:
            latency = HIGH_LATENCY_BY_CATEGORY.get(
                device.category_group, HIGH_LATENCY_BY_CATEGORY.get(device.category, latency)
            )
            interval = self._rule_interval_for(device)
            if interval:
                stale = max(stale, 2 * interval * 60 + 60)
        return Thresholds(
            alert_failures=rc.get("ALERT_FAILURE_THRESHOLD"),
            unstable_min_samples=rc.get("UNSTABLE_HISTORY_MIN_SAMPLES"),
            unstable_min_drops=rc.get("UNSTABLE_HISTORY_MIN_DROPS"),
            unstable_fail_percent=rc.get("UNSTABLE_HISTORY_FAIL_PERCENT"),
            latency_ms=latency,
            latency_min_hits=HIGH_LATENCY_MIN_HITS,
            latency_window=HIGH_LATENCY_WINDOW,
            stale_after_s=stale,
        )

    def _view(self, ip: str) -> DeviceView:
        device = self._devices.get(ip)
        if device is None:
            return DeviceView(status=UNCHECKED)
        return self._model.view(ip, device.is_active, self._thresholds(device))

    def _display_name(self, device: Device) -> str:
        if device.location and device.location != UNKNOWN_LOCATION:
            return device.location
        return self._resolved_names.get(device.ip) or "—"

    def _prime_status_cache(self) -> None:
        """Remember the current status of every device without logging events."""
        with self._status_lock:
            for ip in self._devices:
                v = self._view(ip)
                self._status_cache[ip] = (v.status, v.confirming, v.high_latency, v.offline_since)

    # ------------------------------------------------------------------ #
    # Recording results
    # ------------------------------------------------------------------ #
    def _record(self, result: PingResult, source: str) -> Tuple[str, CheckSample]:
        sample = CheckSample(
            ts=time.time(),
            ok=result.is_online,
            ms=result.avg_ping_ms if result.is_online else None,
            sent=result.sent,
            received=result.received,
            source=source,
        )
        self._model.add_sample(result.device.ip, sample)
        if result.resolved_hostname:
            self._resolved_names[result.device.ip] = result.resolved_hostname
        self._mark_dirty()
        return result.device.ip, sample

    def _scan(self, devices: List[Device], source: str, label: str, on_progress=None) -> List[PingResult]:
        """Ping ``devices`` (worker thread), log, record samples. One scan at a time.

        If THIS PC's network turns out to be down, the whole scan is thrown
        away (returns []): no samples, no ERRORs, no alerts, nothing in the
        history - and monitoring pauses until the network is back.
        """
        if self._net_down or not devices:
            return []
        if not self._has_route_to(devices):
            self._enter_net_down("şəbəkə kabeli / Wi-Fi qoşulmayıb (kompüterdə marşrut yoxdur)")
            return []
        buffered: List[PingResult] = []
        with self._scan_lock:
            try:
                self._logger.start_session(label)
            except PermissionError as exc:
                log_app_error("Scan log could not be opened", exc)

            log_all = source != "auto" or LOG_AUTO_REFRESH_OK_RESULTS

            def handle(result: PingResult) -> None:
                try:
                    buffered.append(result)
                    if log_all or not result.is_online:
                        self._logger.log_result(
                            ip=result.device.ip,
                            location=self._display_name(result.device),
                            category=result.device.category,
                            status=result.status_text,
                            ping_ms=result.ping_display,
                        )
                    if on_progress is not None:
                        on_progress()
                except Exception as exc:  # noqa: BLE001
                    log_app_error("Handling a ping result failed", exc)

            results: List[PingResult] = []
            try:
                results = self._ping_engine.check_all(devices, on_result=handle)
            finally:
                ok = sum(1 for r in results if r.is_online)
                reason = self._local_network_problem(results)
                if reason:
                    self._logger.log_note(
                        f"{len(results)} cihaz: {ok} OK, {len(results) - ok} ERROR - NƏTİCƏLƏR ATILDI: "
                        f"bu kompüterin şəbəkəsi işləmir ({reason})")
                else:
                    self._logger.log_note(f"{len(results)} cihaz: {ok} OK, {len(results) - ok} ERROR")
                self._logger.close_session()
        if reason:
            self._enter_net_down(reason)
            return []
        self._learn_network(results)
        records = [self._record(r, source) for r in buffered]
        self._store.add_checks(records)
        self._last_scan_at = time.time()
        return results

    def _after_scan(self, results: List[PingResult], notify_recovery: bool) -> None:
        """Alerts + status-change events for a finished scan (worker thread)."""
        if not results:
            return
        # Statuses FIRST: _process_offline_state may start a "ping -t" watch,
        # and the watch's own status update must come after this one (or a
        # short outage would never be logged as such).
        self._update_statuses([r.device.ip for r in results])
        self._process_offline_state(results, notify_recovery=notify_recovery)

    # ------------------------------------------------------------------ #
    # This PC's own network
    # ------------------------------------------------------------------ #
    @staticmethod
    def _has_route_to(devices: List[Device]) -> bool:
        if not LOCAL_NETWORK_CHECK_ENABLED:
            return True
        return any(netcheck.has_route(d.ip) for d in devices[:3])

    def _reference_hosts(self) -> List[str]:
        """IPs that prove THIS PC's network works: Settings > learned while
        healthy > current default gateway."""
        hosts = [h for h in rc.get("LOCAL_CHECK_HOSTS") if h]
        return hosts or list(self._learned_gateways) or netcheck.default_gateways(refresh=True)

    def _learn_network(self, results: List[PingResult]) -> None:
        """After a HEALTHY scan (most devices answered), remember which gateway
        answers and which own IP this PC uses - at most every 10 minutes."""
        ok = [r for r in results if r.is_online]
        if not ok or 2 * len(ok) < len(results) or time.monotonic() - self._last_learn < 600:
            return
        self._last_learn = time.monotonic()
        try:
            source = netcheck.source_ip_for(ok[0].device.ip)
            good = []
            for gw in netcheck.default_gateways(refresh=True):
                if netcheck.source_ip_for(gw) == source and self._ping_engine._try_once(Device(gw, "gateway"))[0]:
                    good.append(gw)
            if not source:
                return
            if good != self._learned_gateways or source != self._learned_source_ip:
                self._learned_gateways = good or self._learned_gateways
                self._learned_source_ip = source
                settings_store.save_local_network({"gateways": self._learned_gateways, "source_ip": source})
        except Exception as exc:  # noqa: BLE001
            log_app_error("Learning the local network failed", exc)

    def _local_network_problem(self, results: Optional[List[PingResult]], force: bool = False) -> str:
        """Reason text if THIS PC's network looks down, else "" (worker thread).

        Only checked when a scan looks suspicious (many failures) or when
        ``force``. If there is no reference IP to ask (no gateway found and
        none set in Settings), a mass failure is treated as a real outage.
        """
        if not LOCAL_NETWORK_CHECK_ENABLED:
            return ""
        probe_ip = ""
        if results is not None and not force:
            failed = [r for r in results if not r.is_online]
            if len(failed) < LOCAL_CHECK_MIN_FAILED or 100 * len(failed) < LOCAL_CHECK_FAIL_PERCENT * len(results):
                return ""
            if not self._has_route_to([r.device for r in failed]):
                return "şəbəkə kabeli / Wi-Fi qoşulmayıb (kompüterdə marşrut yoxdur)"
            if 2 * sum(1 for r in failed if r.local_failure) >= len(failed):
                return "ping 'General failure' verir - kompüterin şəbəkə adapteri işləmir"
            probe_ip = failed[0].device.ip
        elif self._devices:
            probe_ip = next(iter(self._devices))
        refs = self._reference_hosts()
        if not refs:
            return "kompüterdə şlüz tapılmadı - şəbəkə bağlantısı yoxdur"
        for host in refs:
            if not netcheck.has_route(host):
                continue
            try:
                ok, _ms, _rec = self._ping_engine._run_ping(host, 2)
            except Exception:  # noqa: BLE001
                ok = False
            if ok:
                return ""   # the network this PC works on answers -> real outage
        # Nobody answered. Say WHY if we can: did the PC move to another network?
        current = netcheck.source_ip_for(probe_ip) if probe_ip else ""
        if current and self._learned_source_ip and current != self._learned_source_ip:
            return (f"kompüter başqa şəbəkəyə keçib (indiki IP {current}, işləyəndə "
                    f"{self._learned_source_ip} idi) və şlüz ({', '.join(refs)}) cavab vermir")
        return f"şlüz / yoxlama IP-ləri cavab vermir ({', '.join(refs)})"

    def _enter_net_down(self, reason: str) -> None:
        with self._net_lock:
            if self._net_down:
                return
            self._net_down = True
            self._net_down_since = time.time()
            self._net_reason = reason
        log_app_error(f"This PC's network is down - monitoring paused: {reason}")
        self._store.add_event("", THIS_PC, "", EV_PAUSED, "", "", f"bu kompüterin şəbəkəsi yoxdur: {reason}")
        self._store.end_session()
        self._mark_dirty()
        self._start_net_probe()

    def _start_net_probe(self) -> None:
        with self._net_lock:
            if self._net_probe_running:
                return
            self._net_probe_running = True
        threading.Thread(target=self._net_probe_loop, daemon=True, name="NetProbe").start()

    def _net_probe_loop(self) -> None:
        """Every NET_PROBE_SECONDS: is the network back? Then resume."""
        try:
            while not self._shutdown_event.wait(NET_PROBE_SECONDS):
                if self._network_is_back():
                    self._leave_net_down()
                    return
        finally:
            with self._net_lock:
                self._net_probe_running = False

    def _network_is_back(self) -> bool:
        """Back when the reference IPs answer again - or when devices answer
        (e.g. the PC was moved to a network from which they ARE reachable)."""
        active = [d for d in self._devices.values() if d.is_active]
        if not active or not self._has_route_to(active):
            return False
        if not self._local_network_problem(None, force=True):
            return True
        sample = active[:: max(1, len(active) // 6)][:6]
        answered = sum(1 for d in sample if self._ping_engine._try_once(d)[0])
        if sample and 2 * answered >= len(sample):
            self._last_learn = -1e9   # re-learn gateway / own IP on the next healthy scan
            return True
        return False

    def _leave_net_down(self) -> None:
        with self._net_lock:
            if not self._net_down:
                return
            since = self._net_down_since or time.time()
            self._net_down = False
            self._net_down_since = None
        duration = format_duration(time.time() - since)
        start, end = _dt.datetime.fromtimestamp(since), _dt.datetime.now()
        self._store.start_session()
        self._store.add_event("", THIS_PC, "", EV_RESUMED, "", "", f"fasilə: {duration}")
        log_app_error(f"This PC's network is back - monitoring resumed after {duration}")
        self._push_notifier.send_alert(
            f"{APP_NAME} - monitoring paused",
            f"⛔ Bu kompüterin şəbəkəsi {start:%H:%M}–{end:%H:%M} arası ({duration}) yox idi.\n"
            f"Səbəb: {self._net_reason}\n\nO müddətdə cihazlar yoxlanılmadı; heç bir cihaz xəta kimi yazılmadı. "
            "Monitorinq avtomatik davam edir.",
            priority="default", tags="warning",
        )
        self._mark_dirty()

    # ------------------------------------------------------------------ #
    # Status changes -> events
    # ------------------------------------------------------------------ #
    def _event(self, device: Device, kind: str, old: str = "", new: str = "", detail: str = "") -> None:
        self._store.add_event(device.ip, self._display_name(device), device.category, kind, old, new, detail)

    def _update_statuses(self, ips: List[str]) -> None:
        """Compare each device's status with the last known one; log changes."""
        start_tests: List[Device] = []
        for ip in ips:
            device = self._devices.get(ip)
            if device is None:
                continue
            v = self._view(ip)
            new = (v.status, v.confirming, v.high_latency, v.offline_since)
            with self._status_lock:
                old = self._status_cache.get(ip)
                self._status_cache[ip] = new
            if old is None:
                continue
            old_status, old_confirming, old_latency, old_since = old
            label_old, label_new = STATUS_LABELS.get(old_status, old_status), STATUS_LABELS.get(v.status, v.status)
            in_maint = self._in_maintenance(device)
            if v.status == OFFLINE and old_status != OFFLINE:
                self._pre_offline[ip] = old_status

            if v.status == OFFLINE and not v.confirming and not (old_status == OFFLINE and not old_confirming):
                before = self._pre_offline.get(ip, old_status)
                self._event(device, EV_DOWN, STATUS_LABELS.get(before, before), label_new,
                            "texniki iş zamanı" if in_maint else "")
            if old_status == OFFLINE and v.status in (ONLINE, UNSTABLE):
                if not old_confirming:
                    since = old_since or (v.last.ts if v.last else None)
                    down = (v.last.ts - since) if (since and v.last) else None
                    self._event(device, EV_UP, label_old, label_new, f"{format_duration(down)} sönülü idi")
                else:
                    self._event(device, EV_BLIP, label_old, label_new, "təsdiqlənmədən bərpa olundu")
            if v.status == UNSTABLE and old_status != UNSTABLE and not in_maint:
                self._event(device, EV_UNSTABLE, label_old, label_new, v.unstable_reason)
                if not (v.quality and v.quality.unstable):
                    start_tests.append(device)   # history says unstable: measure loss
            if old_status == UNSTABLE and v.status == ONLINE:
                self._event(device, EV_STABLE, label_old, label_new)
            if v.high_latency and not old_latency:
                ms = v.last_ok.ms if v.last_ok and v.last_ok.ms is not None else None
                self._event(device, EV_LATENCY, label_old, label_new, f"{ms:.0f} ms" if ms is not None else "")
            if old_latency and not v.high_latency and v.status in (ONLINE, UNSTABLE):
                self._event(device, EV_LATENCY_OK, label_old, label_new)
        if start_tests:
            self._start_quality_tests(start_tests)
        self._mark_dirty()

    # ------------------------------------------------------------------ #
    # Alerts
    # ------------------------------------------------------------------ #
    def _process_offline_state(self, results: List[PingResult], notify_recovery: bool = True) -> None:
        """Feed results into AlertTracker; send alerts; start watches/tests."""
        if not results:
            return
        self._alerts._threshold = rc.get("ALERT_FAILURE_THRESHOLD")
        newly_offline_ips, recovered = self._alerts.process(
            [
                CheckOutcome(ip=r.device.ip, location=self._display_name(r.device),
                             category=r.device.category, is_online=r.is_online)
                for r in results
            ]
        )
        # Devices under "Texniki iş": statuses/events still update, but no
        # alert, no recovery push, no ping -t watch (see _maint_stop for the
        # report sent when the work ends).
        newly_offline = [r for r in results if r.device.ip in newly_offline_ips
                         and not self._in_maintenance(r.device)]
        recovered = {ip: down for ip, down in recovered.items()
                     if not self._in_maintenance(self._devices.get(ip))}

        self._start_watches(
            [
                r.device for r in results
                if not r.is_online
                and 0 < self._history.consecutive_failures(r.device.ip) < self._alerts.threshold
                and not self._in_maintenance(r.device)
            ]
        )
        self._start_quality_tests(
            [r.device for r in results if r.is_online and r.lost >= UNSTABLE_TRIGGER_LOST]
        )

        if newly_offline:
            to_alert = self._pass_quiet_hours([(r.device, "") for r in newly_offline], kind="offline")
            self._notify("offline", to_alert, popup=[r.device for r in newly_offline])
        if recovered and RECOVERY_PUSH_ENABLED:
            to_recover = self._pass_quiet_hours(
                [
                    (r.device, self._format_downtime(recovered[r.device.ip]))
                    for r in results if r.device.ip in recovered
                ],
                kind="online",
            )
            self._notify("online", to_recover)
        if notify_recovery and recovered:
            self._safe_after(
                lambda n=len(recovered): self.status_label.configure(
                    text=f"{n} cihaz yenidən ONLINE oldu ✅"
                )
            )

    # ------------------------------------------------------------------ #
    # Batched notifications
    # ------------------------------------------------------------------ #
    def _notify(self, kind: str, items: List[Tuple[Device, str]], popup: Optional[List[Device]] = None) -> None:
        """Queue phone notifications (and popup devices); sent together after
        ALERT_BATCH_SECONDS - so 200 devices dropping at once = 1 message."""
        if not items and not popup:
            return
        with self._notify_lock:
            self._notify_pending.setdefault(kind, []).extend(items)
            if popup:
                self._popup_pending.extend(popup)
            if self._notify_timer is None and not self._shutdown_event.is_set():
                self._notify_timer = threading.Timer(ALERT_BATCH_SECONDS, self._flush_notifications)
                self._notify_timer.daemon = True
                self._notify_timer.start()

    @staticmethod
    def _dedupe(items: List[Tuple[Device, str]]) -> List[Tuple[Device, str]]:
        seen: Dict[str, Tuple[Device, str]] = {}
        for device, detail in items:
            seen[device.ip] = (device, detail)
        return list(seen.values())

    @staticmethod
    def subnet_summary(devices: List[Device]) -> List[str]:
        """['192.168.25.x: 174 cihaz', ...] - largest groups first."""
        groups: Dict[str, int] = {}
        for d in devices:
            key = d.ip.rsplit(".", 1)[0] + ".x" if d.ip.count(".") == 3 else d.ip
            groups[key] = groups.get(key, 0) + 1
        return [f"{net}: {n} cihaz" for net, n in sorted(groups.items(), key=lambda kv: -kv[1])]

    def _device_lines(self, items: List[Tuple[Device, str]], limit: int = 30) -> List[str]:
        lines = [
            f"{d.ip}  |  {self._display_name(d)}  |  {d.category}" + (f"  |  {detail}" if detail else "")
            for d, detail in items[:limit]
        ]
        if len(items) > limit:
            lines.append(f"... və daha {len(items) - limit} cihaz (tam siyahı proqramda)")
        return lines

    def _flush_notifications(self) -> None:
        """Timer thread: send what was collected - one message per kind."""
        with self._notify_lock:
            pending = self._notify_pending
            popup = self._popup_pending
            self._notify_pending = {"offline": [], "online": [], "unstable": []}
            self._popup_pending = []
            self._notify_timer = None
        if self._shutdown_event.is_set():
            return
        if popup:
            unique = list({d.ip: d for d in popup}.values())
            self._safe_after(self._show_offline_alert, unique)
        try:
            offline = self._dedupe(pending.get("offline", []))
            if offline:
                mass = len(offline) >= MASS_OUTAGE_DEVICES
                if mass:
                    head = [f"⚠ KÜTLƏVİ KƏSİLMƏ: {len(offline)} cihaz eyni anda cavab vermir.",
                            "Çox güman şəbəkə (uplink / switch / router) problemidir.", "",
                            *self.subnet_summary([d for d, _ in offline]), ""]
                    subject = f"[{APP_NAME}] KÜTLƏVİ KƏSİLMƏ: {len(offline)} cihaz"
                else:
                    head = ["Aşağıdakı cihazlar cavab vermir:", ""]
                    subject = f"[{APP_NAME}] {len(offline)} cihaz OFFLINE oldu"
                body = "\n".join(head + self._device_lines(offline))
                self._email_notifier.send_alert(subject, body)
                self._push_notifier.send_alert(f"{APP_NAME} Alert", body, priority="urgent" if mass else "high")
            online = self._dedupe(pending.get("online", []))
            if online:
                head = ["Bu cihazlar yenidən cavab verir:", ""]
                if len(online) >= MASS_OUTAGE_DEVICES:
                    head = [f"✅ {len(online)} cihaz yenidən cavab verir.", "",
                            *self.subnet_summary([d for d, _ in online]), ""]
                body = "\n".join(head + self._device_lines(online))
                self._email_notifier.send_alert(f"[{APP_NAME}] {len(online)} cihaz yenidən ONLINE", body)
                self._push_notifier.send_alert(f"{APP_NAME} OK", body, priority="default", tags="white_check_mark")
            unstable = self._dedupe(pending.get("unstable", []))
            if unstable:
                body = "\n".join([f"🟠 Qeyri-stabil cihaz: {len(unstable)}", ""] + self._device_lines(unstable))
                self._email_notifier.send_alert(f"[{APP_NAME}] Qeyri-stabil cihaz: {len(unstable)}", body)
                self._push_notifier.send_alert(f"{APP_NAME} - Qeyri-stabil", body, priority="default",
                                               tags="orange_circle")
        except Exception as exc:  # noqa: BLE001
            log_app_error("Sending notifications failed", exc)

    @staticmethod
    def _format_downtime(downtime: Optional[_dt.timedelta]) -> str:
        if downtime is None:
            return "müddət məlum deyil"
        minutes = max(1, round(downtime.total_seconds() / 60))
        hours, minutes = divmod(minutes, 60)
        if hours:
            return f"{hours} saat {minutes} dəq sönülü idi"
        return f"{minutes} dəq sönülü idi"

    # ------------------------------------------------------------------ #
    # "ping -t" watch after a first failure
    # ------------------------------------------------------------------ #
    def _start_watches(self, devices: List[Device]) -> None:
        """Start ONE shared "ping -t" watch for all the given devices."""
        if not devices or rc.get("ALERT_WATCH_SECONDS") <= 0 or self._shutdown_event.is_set():
            return
        batch: List[Device] = []
        with self._watch_lock:
            for device in devices:
                if device.ip not in self._watching_ips:
                    self._watching_ips.add(device.ip)
                    batch.append(device)
        if not batch:
            return
        try:
            threading.Thread(target=self._watch_worker, args=(batch,), daemon=True,
                             name=f"Watch-{len(batch)}").start()
        except RuntimeError as exc:
            with self._watch_lock:
                self._watching_ips.difference_update(d.ip for d in batch)
            log_app_error("Watch: cannot start", exc)

    def _watch_worker(self, devices: List[Device]) -> None:
        """Worker: watch a batch, then feed ALL results in as one check."""
        seconds = rc.get("ALERT_WATCH_SECONDS")
        results: Optional[List[PingResult]] = None
        try:
            results = self._ping_engine.watch_many(devices, seconds, self._shutdown_event)
        except Exception as exc:  # noqa: BLE001
            log_app_error("Watch failed", exc)
        finally:
            with self._watch_lock:
                self._watching_ips.difference_update(d.ip for d in devices)
        if not results or self._shutdown_event.is_set() or self._net_down:
            return
        reason = self._local_network_problem(results)
        if reason:
            self._enter_net_down(reason)
            return
        try:
            records = [self._record(r, "watch") for r in results]
            self._store.add_checks(records)
            with self._scan_lock:
                try:
                    self._logger.start_session(f"Izleme (ping -t, {seconds} san) - {len(results)} cihaz")
                    for r in results:
                        self._logger.log_result(ip=r.device.ip, location=self._display_name(r.device),
                                                category=r.device.category, status=r.status_text,
                                                ping_ms=r.ping_display)
                except PermissionError:
                    pass
                finally:
                    self._logger.close_session()
            self._update_statuses([r.device.ip for r in results])
            self._process_offline_state(results, notify_recovery=False)
            back = [r.device for r in results if r.is_online]
            # Many devices coming back together = a network blip, not
            # instability of each device: no 100-ping test for all of them.
            if back and len(back) < MASS_OUTAGE_DEVICES:
                self._start_quality_tests(back)
        except Exception as exc:  # noqa: BLE001
            log_app_error("Watch: processing failed", exc)

    def _log_single(self, label: str, device: Device, status: str, ping_ms: str) -> None:
        with self._scan_lock:
            try:
                self._logger.start_session(label)
            except PermissionError:
                return
            try:
                self._logger.log_result(ip=device.ip, location=self._display_name(device),
                                        category=device.category, status=status, ping_ms=ping_ms)
            finally:
                self._logger.close_session()

    # ------------------------------------------------------------------ #
    # Packet-loss tests (unstable detection)
    # ------------------------------------------------------------------ #
    def _start_quality_tests(self, devices: List[Device], ignore_cooldown: bool = False) -> int:
        if not UNSTABLE_DETECTION_ENABLED or self._shutdown_event.is_set() or self._net_down:
            return 0
        devices = [d for d in devices if not self._in_maintenance(d)]   # being re-cabled: no loss test
        now = time.monotonic()
        cooldown_s = UNSTABLE_TEST_COOLDOWN_MIN * 60
        started = 0
        for device in devices:
            with self._quality_lock:
                if device.ip in self._quality_testing:
                    continue
                last = self._quality_last_start.get(device.ip)
                if not ignore_cooldown and last is not None and now - last < cooldown_s:
                    continue
                self._quality_testing.add(device.ip)
                self._quality_last_start[device.ip] = now
            try:
                threading.Thread(target=self._quality_worker, args=(device,), daemon=True,
                                 name=f"Quality-{device.ip}").start()
                started += 1
            except RuntimeError as exc:
                with self._quality_lock:
                    self._quality_testing.discard(device.ip)
                log_app_error(f"Loss test {device.ip}: cannot start", exc)
        if started:
            self._mark_dirty()
        return started

    def _quality_worker(self, device: Device) -> None:
        result: Optional[QualityResult] = None
        try:
            with self._quality_slots:
                if not self._shutdown_event.is_set():
                    result = self._ping_engine.quality_test(device, UNSTABLE_PRECHECK_PINGS, UNSTABLE_TEST_PINGS)
        except Exception as exc:  # noqa: BLE001
            log_app_error(f"Loss test {device.ip}: failed", exc)
        finally:
            with self._quality_lock:
                self._quality_testing.discard(device.ip)
            self._mark_dirty()
        if result is None or self._shutdown_event.is_set() or result.received == 0 or self._net_down:
            return  # not run / app closing / simply down (outage alert's job) / PC offline
        if result.lost > 0 and self._local_network_problem(None, force=True):
            return  # the loss was on THIS PC's side - not the device's fault
        try:
            unstable = result.lost >= rc.get("UNSTABLE_LOSS_THRESHOLD")
            previous = self._model.quality(device.ip)
            was_unstable = bool(previous and previous.unstable)
            info = QualityInfo(ts=time.time(), sent=result.sent, received=result.received,
                               avg_ms=result.avg_ms, max_ms=result.max_ms, unstable=unstable)
            self._model.set_quality(device.ip, info)
            self._store.save_quality(device.ip, info)
            avg = f"{result.avg_ms:.0f} ms" if result.avg_ms is not None else "-"
            self._log_single(f"Itki testi - {device.ip}", device, f"{result.lost}/{result.sent} itki", avg)
            self._update_statuses([device.ip])
            if unstable and not was_unstable:
                self._send_unstable_push(result)
        except Exception as exc:  # noqa: BLE001
            log_app_error(f"Loss test {device.ip}: processing failed", exc)

    def _send_unstable_push(self, result: QualityResult) -> None:
        if not UNSTABLE_INSTANT_ALERTS:
            return  # reported in the morning Daily report instead (v3.2.2)
        d = result.device
        percent = round(100 * result.lost / result.sent) if result.sent else 0
        detail = f"{result.sent} pingdən itən: {result.lost} ({percent}%)"
        if result.avg_ms is not None and result.max_ms is not None:
            detail += f", orta {result.avg_ms:.0f} ms, maks {result.max_ms:.0f} ms"
        self._notify("unstable", self._pass_quiet_hours([(d, detail)], kind="unstable"))

    def _is_loss_testing(self, ip: str) -> bool:
        with self._quality_lock:
            return ip in self._quality_testing

    # ------------------------------------------------------------------ #
    # "Texniki iş" (maintenance) mode + phone commands  (v3.3)
    # ------------------------------------------------------------------ #
    def _device_haystack(self, device: Device) -> str:
        return f"{device.ip} {self._display_name(device)} {device.location} {device.category}"

    def _in_maintenance(self, device: Optional[Device]) -> bool:
        """True if ``device`` is covered by an ACTIVE maintenance window (any thread)."""
        window = self._maint
        if device is None or window is None or not window.active():
            return False
        return window.matches(self._device_haystack(device))

    def _maint_devices(self, window: MaintenanceWindow) -> List[Device]:
        return [d for d in self._devices.values() if d.is_active and window.matches(self._device_haystack(d))]

    def _maint_push(self, body: str, priority: str = "default", tags: str = "hammer_and_wrench") -> None:
        """Reply / report to the phone without blocking the GUI thread."""
        threading.Thread(
            target=lambda: self._push_notifier.send_alert(f"{APP_NAME} - Texniki iş", body,
                                                          priority=priority, tags=tags),
            daemon=True, name="MaintPush",
        ).start()

    def _maint_start(self, minutes: int, filters: Tuple[str, ...], source: str) -> Tuple[bool, str]:
        """Start (or replace) the maintenance window. Main thread.

        Returns (ok, message) - the message is shown in the app / sent back
        to the phone.
        """
        minutes = max(5, min(MAINTENANCE_MAX_MINUTES, int(minutes)))
        now = time.time()
        previous = self._maint if (self._maint and self._maint.active()) else None
        window = MaintenanceWindow(
            started=previous.started if previous else now,   # keep the whole work period covered
            until=now + minutes * 60,
            filters=tuple(filters),
            source=source,
        )
        devices = self._maint_devices(window)
        if not devices:
            return False, (f"'{window.describe()}' heç bir aktiv cihaza uyğun gəlmir - texniki iş başlamadı.\n"
                           "IP-nin bir hissəsini (192.168.30.), adı (ANBAR) və ya kateqoriyanı yazın.")
        self._maint = window
        settings_store.update_setting("maintenance", window.to_dict())
        until_text = _dt.datetime.fromtimestamp(window.until).strftime("%H:%M")
        self._store.add_event("", THIS_PC, "", EV_MAINT_START, "", "",
                              f"{window.describe()} · {len(devices)} cihaz · {until_text}-ə qədər · {source}")
        names = ", ".join(self._display_name(d) for d in devices[:8]) + (" …" if len(devices) > 8 else "")
        message = (f"🛠 Texniki iş rejimi {'uzadıldı' if previous else 'başladı'}: {minutes} dəq "
                   f"({until_text}-ə qədər)\nCihazlar: {window.describe()} - {len(devices)} cihaz\n{names}\n\n"
                   "Bu müddətdə həmin cihazlar üçün bildiriş gəlməyəcək. Bitirmək üçün: bitdi")
        self._mark_dirty()
        return True, message

    def _maint_stop(self, reason: str) -> bool:
        """End maintenance: forget the drops it caused, check the devices once,
        push a short report. Main thread. Returns False if none was active."""
        window = self._maint
        if window is None:
            return False
        self._maint = None
        settings_store.update_setting("maintenance", None)
        devices = self._maint_devices(window)
        for d in devices:
            self._forget_drops(d.ip, window.started)
        self._update_statuses([d.ip for d in devices])
        minutes = max(1, round((time.time() - window.started) / 60))
        self._store.add_event("", THIS_PC, "", EV_MAINT_END, "", "",
                              f"{window.describe()} · {len(devices)} cihaz · {minutes} dəq · {reason}")
        self._mark_dirty()
        threading.Thread(target=self._maint_final_check, args=(window, devices, reason, minutes),
                         daemon=True, name="MaintCheck").start()
        return True

    def _maint_final_check(self, window: MaintenanceWindow, devices: List[Device], reason: str,
                           minutes: int) -> None:
        """Worker: one check of the maintained devices, then the phone report."""
        try:
            head = f"✅ Texniki iş bitdi ({reason}, {minutes} dəq) - {window.describe()}"
            if self._net_down or not devices:
                self._maint_push(f"{head}\nCihazlar yoxlanıla bilmədi (bu kompüterin şəbəkəsi yoxdur).",
                                 priority="default", tags="warning")
                return
            results = self._scan(devices, "manual", f"Texniki is sonu - {len(devices)} cihaz")
            if not results:
                self._maint_push(f"{head}\nYoxlama aparıla bilmədi (bu kompüterin şəbəkəsi?).", tags="warning")
                return
            self._after_scan(results, notify_recovery=False)
            down = [r.device for r in results if not r.is_online]
            lines = [head, f"Yoxlanıldı: {len(results)} cihaz  |  cavab verir: {len(results) - len(down)}  |  "
                           f"cavab vermir: {len(down)}"]
            if down:
                lines += ["", "🔴 Hələ cavab verməyənlər:"] + [
                    f"  • {d.ip}  |  {self._display_name(d)}  |  {d.category}" for d in down[:20]]
                if len(down) > 20:
                    lines.append(f"  ... və daha {len(down) - 20}")
                lines.append("(Yenicə taxılıbsa, açılması 1-2 dəqiqə çəkə bilər - qayıdanda bildiriş gələcək.)")
            else:
                lines.append("Hamısı qaydasındadır 👍")
            self._maint_push("\n".join(lines), priority="high" if down else "default",
                             tags="warning" if down else "white_check_mark")
        except Exception as exc:  # noqa: BLE001
            log_app_error("Maintenance: final check failed", exc)

    def _maint_check_expiry(self) -> None:
        window = self._maint
        if window is not None and not window.active():
            self._maint_stop("vaxt bitdi")

    def _forget_drops(self, ip: str, since: float) -> None:
        """Forget failed checks from ``since`` up to the device's last SUCCESSFUL
        check - a device that is still down keeps its current failure streak."""
        last_ok = next((s for s in reversed(self._model.samples(ip)) if s.ok), None)
        if last_ok is None or last_ok.ts <= since:
            return
        self._model.forget_failures(ip, since, last_ok.ts)
        self._store.forget_failures(ip, since, last_ok.ts)

    def _maint_status_text(self) -> str:
        lines = []
        window = self._maint
        if window is not None and window.active():
            until_text = _dt.datetime.fromtimestamp(window.until).strftime("%H:%M")
            lines.append(f"🛠 Texniki iş: aktiv, {until_text}-ə qədər - {window.describe()} "
                         f"({len(self._maint_devices(window))} cihaz)")
        else:
            lines.append("🛠 Texniki iş: aktiv deyil")
        offline = [d for ip, d in self._devices.items() if self._view(ip).status == OFFLINE]
        unstable = [d for ip, d in self._devices.items() if self._view(ip).status == UNSTABLE]
        lines.append(f"Cihaz: {len(self._devices)}  |  Offline: {len(offline)}  |  Qeyri-stabil: {len(unstable)}")
        for d in offline[:10]:
            lines.append(f"  🔴 {d.ip}  |  {self._display_name(d)}")
        if self._net_down:
            lines.append(f"⚠ Monitorinq dayanıb: {self._net_reason}")
        return "\n".join(lines)

    def _start_command_poller(self) -> None:
        """Listen for phone commands on the ntfy topic (see maintenance.py).

        Called again after the topic is changed in Settings: the previous
        poller is stopped first, and a command it was still reading from the
        old topic is ignored.
        """
        if self._poller_stop is not None:
            self._poller_stop.set()
            self._poller_stop = None
        topic = rc.get("NTFY_TOPIC")
        if not (NTFY_COMMANDS_ENABLED and rc.get("NTFY_ENABLED") and topic):
            return
        from push_notifier import PushNotifier

        stop = threading.Event()
        self._poller_stop = stop

        def on_command(command: tuple) -> None:
            if not stop.is_set():
                self._safe_after(self._on_phone_command, command)


        NtfyCommandPoller(
            NTFY_SERVER, topic, NTFY_COMMAND_POLL_SECONDS,
            parse=lambda text: parse_command(text, MAINTENANCE_DEFAULT_MINUTES, MAINTENANCE_MAX_MINUTES),
            on_command=on_command,
            stop_event=stop,
            own_title_prefix=APP_NAME,
            report_failure=PushNotifier._report_failure,
        ).start()

    def _apply_ntfy_settings(self) -> None:
        """Use the topic / switch just saved in Settings - no restart needed."""
        self._push_notifier.configure(rc.get("NTFY_ENABLED"), rc.get("NTFY_TOPIC"))
        self._start_command_poller()

    def _on_phone_command(self, command: tuple) -> None:
        """Main thread: run a parsed phone command and answer on the phone."""
        action, minutes, filters = command
        try:
            if action == "start":
                ok, message = self._maint_start(minutes, filters, "telefon")
                self._maint_push(message, tags="hammer_and_wrench" if ok else "warning")
                self.status_label.configure(text=message.splitlines()[0])
            elif action == "stop":
                if not self._maint_stop("telefondan"):
                    self._maint_push("Texniki iş rejimi onsuz da aktiv deyildi.\n\n" + self._maint_status_text())
            elif action == "status":
                self._maint_push(self._maint_status_text(), tags="information_source")
        except Exception as exc:  # noqa: BLE001
            log_app_error(f"Phone command {action} failed", exc)

    # ------------------------------------------------------------------ #
    # Night quiet hours
    # ------------------------------------------------------------------ #
    def _in_quiet_hours(self) -> bool:
        return self._quiet_enabled and in_quiet_window(rc.get("QUIET_HOURS_START"), rc.get("QUIET_HOURS_END"))

    @staticmethod
    def _allowed_at_night(device: Device) -> bool:
        allowed = {c.strip().lower() for c in rc.get("QUIET_HOURS_ALLOWED_CATEGORIES")}
        return device.category_group.strip().lower() in allowed or device.category.strip().lower() in allowed

    def _pass_quiet_hours(self, items: List[Tuple[Device, str]], kind: str) -> List[Tuple[Device, str]]:
        if not items or not self._in_quiet_hours():
            return items
        now = _dt.datetime.now()
        send_now: List[Tuple[Device, str]] = []
        with self._night_lock:
            for device, detail in items:
                if self._allowed_at_night(device):
                    send_now.append((device, detail))
                else:
                    self._night_held.append((now, kind, device, detail))
        return send_now

    def _set_quiet_enabled(self, enabled: bool) -> None:
        self._quiet_enabled = bool(enabled)
        settings_store.save_quiet_hours_enabled(self._quiet_enabled)
        if not self._quiet_enabled:
            self._flush_night_summary()

    def _flush_night_summary(self) -> None:
        if self._in_quiet_hours():
            return
        with self._night_lock:
            held, self._night_held = self._night_held, []
        if not held:
            return
        body = self._build_night_summary(held)
        threading.Thread(
            target=lambda: self._push_notifier.send_alert(
                f"{APP_NAME} - Night summary", body, priority="default", tags="crescent_moon"),
            daemon=True, name="NightSummary",
        ).start()

    def _build_night_summary(self, held: List[Tuple[_dt.datetime, str, Device, str]]) -> str:
        icons = {"offline": "🔴", "online": "✅", "unstable": "🟠"}
        words = {"offline": "OFFLINE", "online": "yenidən online", "unstable": "qeyri-stabil"}
        start, end = rc.get("QUIET_HOURS_START"), rc.get("QUIET_HOURS_END")
        lines = [f"🌙 Gecə susdurulmuş bildirişlər ({start}–{end}): {len(held)}", ""]
        for when, kind, device, detail in held[:30]:
            text = (f"{icons.get(kind, '•')} {when:%H:%M} {words.get(kind, kind)}: "
                    f"{device.ip} | {self._display_name(device)} | {device.category}")
            if detail:
                text += f" | {detail}"
            lines.append(text)
        if len(held) > 30:
            lines.append(f"... və daha {len(held) - 30}")
        still_down, seen = [], set()
        for _w, _k, device, _d in held:
            if device.ip in seen:
                continue
            seen.add(device.ip)
            if self._history.offline_since(device.ip) is not None:
                still_down.append(device)
        lines.append("")
        if still_down:
            lines.append(f"Hələ də cavab verməyən: {len(still_down)}")
            lines.extend(f"  • {d.ip} | {self._display_name(d)} | {d.category}" for d in still_down[:20])
            if len(still_down) > 20:
                lines.append(f"  ... və daha {len(still_down) - 20}")
        else:
            lines.append("Hazırda bu cihazların hamısı cavab verir ✅")
        return "\n".join(lines)

    # ------------------------------------------------------------------ #
    # Auto Refresh rules
    # ------------------------------------------------------------------ #
    def _add_rule(self, category: str, minutes: int, enabled: bool = True, save: bool = True) -> Optional[str]:
        if any(r.category == category for r in self._auto_refresh_rules.values()):
            return None
        self._rule_counter += 1
        rule_id = f"rule_{self._rule_counter}"
        self._auto_refresh_rules[rule_id] = AutoRefreshRule(rule_id, category, minutes, enabled)
        if enabled:
            self._schedule_rule(rule_id)
        if save:
            self._save_rules()
        self._on_rules_changed()
        return rule_id

    def _set_rule_enabled(self, rule_id: str, enabled: bool) -> None:
        rule = self._auto_refresh_rules.get(rule_id)
        if rule is None:
            return
        rule.enabled = enabled
        if enabled:
            self._schedule_rule(rule_id)
        else:
            self._cancel_rule_job(rule_id)
            rule.next_run_at = None
        self._save_rules()
        self._on_rules_changed()

    def _set_rule_interval(self, rule_id: str, minutes: int) -> None:
        rule = self._auto_refresh_rules.get(rule_id)
        if rule is None or minutes <= 0:
            return
        rule.interval_minutes = minutes
        if rule.enabled and not rule.running:
            self._schedule_rule(rule_id)
        self._save_rules()
        self._on_rules_changed()

    def _remove_rule(self, rule_id: str) -> None:
        self._cancel_rule_job(rule_id)
        self._auto_refresh_rules.pop(rule_id, None)
        self._save_rules()
        self._on_rules_changed()

    def _save_rules(self) -> None:
        settings_store.save_auto_refresh_rules([
            {"category": r.category, "interval_minutes": r.interval_minutes, "enabled": r.enabled}
            for r in self._auto_refresh_rules.values()
        ])

    def _restore_saved_rules(self, valid_categories: Set[str]) -> None:
        for saved in settings_store.load_auto_refresh_rules():
            if saved["category"] in valid_categories:
                self._add_rule(saved["category"], saved["interval_minutes"], saved["enabled"], save=False)

    def _schedule_rule(self, rule_id: str) -> None:
        self._cancel_rule_job(rule_id)
        rule = self._auto_refresh_rules.get(rule_id)
        if rule is None or not rule.enabled:
            return
        delay_ms = rule.interval_minutes * 60_000
        rule.next_run_at = time.time() + delay_ms / 1000
        self._auto_refresh_jobs[rule_id] = self.after(delay_ms, self._run_rule, rule_id)

    def _cancel_rule_job(self, rule_id: str) -> None:
        job = self._auto_refresh_jobs.pop(rule_id, None)
        if job is not None:
            try:
                self.after_cancel(job)
            except Exception:  # noqa: BLE001
                pass

    def _run_rule(self, rule_id: str) -> None:
        """Timer callback (main thread): start one rule's background scan."""
        self._auto_refresh_jobs.pop(rule_id, None)
        rule = self._auto_refresh_rules.get(rule_id)
        if rule is None or not rule.enabled:
            return
        try:
            self._reload_devices()
        except Exception as exc:  # noqa: BLE001
            log_app_error(f"Auto Refresh '{rule.category}': cannot read Devices.csv", exc)
        devices = [d for d in self._devices.values() if d.category_group == rule.category and d.is_active]
        if not devices or self._net_down:
            self._schedule_rule(rule_id)   # paused while this PC is offline
            self._on_rules_changed()
            return
        rule.running = True
        rule.next_run_at = None
        try:
            threading.Thread(target=self._run_background_check, args=(rule_id, rule.category, devices),
                             daemon=True, name=f"AutoRefresh-{rule.category}").start()
        except RuntimeError as exc:
            rule.running = False
            log_app_error(f"Auto Refresh '{rule.category}': cannot start scan", exc)
            self._schedule_rule(rule_id)
        self._on_rules_changed()

    def _run_background_check(self, rule_id: str, category: str, devices: List[Device]) -> None:
        problem_count = 0
        try:
            results = self._scan(devices, "auto", f"{category} (Auto Refresh)")
            problem_count = sum(1 for r in results if not r.is_online)
            self._after_scan(results, notify_recovery=False)
        except Exception as exc:  # noqa: BLE001
            log_app_error(f"Auto Refresh '{category}': scan failed", exc)
        finally:
            self._safe_after(self._on_background_check_finished, rule_id, problem_count)

    def _on_background_check_finished(self, rule_id: str, problem_count: int) -> None:
        rule = self._auto_refresh_rules.get(rule_id)
        if rule is None:
            return
        try:
            rule.running = False
            rule.last_run = _dt.datetime.now().strftime("%H:%M")
            rule.last_problem_count = problem_count
        finally:
            self._schedule_rule(rule_id)
            self._on_rules_changed()

    # ------------------------------------------------------------------ #
    # Manual checks
    # ------------------------------------------------------------------ #
    def _start_manual_check(self, devices: List[Device], label: str) -> bool:
        if self._is_checking or not devices:
            return False
        self._is_checking = True
        self._progress_done = 0
        self._progress_total = len(devices)
        self._mark_dirty()
        threading.Thread(target=self._manual_check_worker, args=(devices, label), daemon=True,
                         name="ManualCheck").start()
        return True

    def _manual_check_worker(self, devices: List[Device], label: str) -> None:
        start = time.perf_counter()
        elapsed = 0.0

        def tick() -> None:
            self._progress_done += 1

        try:
            results = self._scan(devices, "manual", label, on_progress=tick)
            elapsed = time.perf_counter() - start
            self._after_scan(results, notify_recovery=True)
        except Exception as exc:  # noqa: BLE001
            log_app_error("Manual check failed", exc)
        finally:
            self._safe_after(self._finish_manual_check, elapsed)

    def _finish_manual_check(self, elapsed: float) -> None:
        self._is_checking = False
        self._mark_dirty()
        self._on_manual_check_finished(elapsed)

    # ------------------------------------------------------------------ #
    # Minute timer: push retry, night summary, loss scan, daily report
    # ------------------------------------------------------------------ #
    def _minute_tick(self) -> None:
        try:
            if self._push_notifier.has_pending():
                threading.Thread(target=self._push_notifier.flush_pending, daemon=True, name="PushRetry").start()
        except Exception as exc:  # noqa: BLE001
            log_app_error("Push retry failed to start", exc)
        for name, func in (
            ("Maintenance expiry", self._maint_check_expiry),
            ("History heartbeat", self._store.heartbeat),
            ("Night summary", self._flush_night_summary),
            ("Daily cleanup", self._daily_cleanup),
        ):
            try:
                func()
            except Exception as exc:  # noqa: BLE001
                log_app_error(f"{name} failed", exc)
        try:
            if self._daily_loss_scan_due():
                self._run_daily_loss_scan()
        except Exception as exc:  # noqa: BLE001
            log_app_error("Daily loss scan failed to start", exc)
        try:
            if self._daily_report_due():
                self._daily_report_sending = True
                body = self._build_daily_report()
                threading.Thread(target=self._send_daily_report, args=(body, _dt.date.today().isoformat()),
                                 daemon=True, name="DailyReport").start()
        except Exception as exc:  # noqa: BLE001
            self._daily_report_sending = False
            log_app_error("Daily report failed", exc)

    def _daily_cleanup(self) -> None:
        today = _dt.date.today()
        if today != self._last_cleanup_date:
            self._last_cleanup_date = today
            threading.Thread(
                target=self._store.cleanup,
                args=(rc.get("CHECKS_RETENTION_DAYS"), rc.get("HISTORY_RETENTION_DAYS")),
                daemon=True, name="HistoryCleanup",
            ).start()

    def _daily_loss_scan_due(self) -> bool:
        if not (DAILY_LOSS_SCAN_ENABLED and UNSTABLE_DETECTION_ENABLED) or self._net_down:
            return False
        now = _dt.datetime.now()
        if self._loss_scan_last_date == now.date().isoformat():
            return False
        if (now.hour, now.minute) < parse_hhmm(rc.get("DAILY_LOSS_SCAN_TIME"), (8, 30)):
            return False
        return time.monotonic() - self._started_at >= 300

    def _run_daily_loss_scan(self) -> None:
        today = _dt.date.today().isoformat()
        self._loss_scan_last_date = today
        settings_store.save_daily_loss_scan_date(today)
        devices = [d for d in self._devices.values() if d.is_active]
        if not devices:
            return

        def worker() -> None:
            try:
                with self._scan_lock:
                    try:
                        self._logger.start_session(f"Gundelik itki yoxlamasi - {len(devices)} cihaz")
                    except PermissionError:
                        pass
                    finally:
                        self._logger.close_session()
                self._start_quality_tests(devices)
            except Exception as exc:  # noqa: BLE001
                log_app_error("Daily loss scan failed", exc)

        threading.Thread(target=worker, daemon=True, name="LossScan").start()

    def _daily_report_due(self) -> bool:
        if not DAILY_REPORT_ENABLED or self._daily_report_sending:
            return False
        if not (self._push_notifier.enabled and self._push_notifier.is_configured()):
            return False
        now = _dt.datetime.now()
        if self._daily_report_last_date == now.date().isoformat():
            return False
        if (now.hour, now.minute) < parse_hhmm(rc.get("DAILY_REPORT_TIME"), (9, 0)):
            return False
        if time.monotonic() - self._started_at < 600:
            return False
        return time.monotonic() >= self._daily_report_next_try

    def _build_daily_report(self) -> str:
        counts = {s: 0 for s in STATUS_LABELS}
        offline_now, unstable_now = [], []
        for ip, device in self._devices.items():
            v = self._view(ip)
            counts[v.status] = counts.get(v.status, 0) + 1
            if v.status == OFFLINE:
                offline_now.append(device)
            elif v.status == UNSTABLE:
                unstable_now.append((device, v.unstable_reason))
        active_rules = [f"{r.category} ({r.interval_minutes} dəq)"
                        for r in self._auto_refresh_rules.values() if r.enabled]
        since = time.time() - HISTORY_WINDOW_HOURS * 3600
        downs = len(self._store.events(since, kinds=[EV_DOWN]))
        today = _dt.date.today()
        tested_today = 0
        for ip in self._devices:
            q = self._model.quality(ip)
            if q is not None and _dt.date.fromtimestamp(q.ts) == today:
                tested_today += 1

        lines = [f"✅ {APP_NAME} işləyir."]
        lines.append("Auto Refresh: " + (", ".join(active_rules) if active_rules else "⚠ aktiv qayda YOXDUR"))
        lines.append(
            f"Cihaz: {len(self._devices)}  |  Online: {counts[ONLINE]}  |  Offline: {counts[OFFLINE]}  |  "
            f"Qeyri-stabil: {counts[UNSTABLE]}  |  Yoxlanılmayıb: {counts[UNCHECKED]}  |  Deaktiv: {counts[INACTIVE]}"
        )
        lines.append(f"Hazırda cavab verməyən: {len(offline_now)}")
        for d in offline_now[:15]:
            lines.append(f"  • {d.ip}  |  {self._display_name(d)}")
        if len(offline_now) > 15:
            lines.append(f"  ... və daha {len(offline_now) - 15}")
        lines.append(f"Son {HISTORY_WINDOW_HOURS} saatda kəsilmə: {downs}")
        lines.append(f"Bu gün itki testindən keçən cihaz: {tested_today}")
        lines.extend(self._daily_unstable_lines(unstable_now, since))
        return "\n".join(lines)

    def _daily_unstable_lines(self, unstable_now: List[Tuple[Device, str]], since: float) -> List[str]:
        """Unstable section of the Daily report - the ONLY place unstable devices
        are notified about (see config.UNSTABLE_INSTANT_ALERTS):

        * devices unstable right now, worst packet loss first;
        * devices that were unstable in the last HISTORY_WINDOW_HOURS but are
          fine now (from the events table), so a problem in the afternoon is
          not lost by the next morning.
        """
        def loss_of(device: Device) -> float:
            q = self._model.quality(device.ip)
            return q.lost / q.sent if (q is not None and q.unstable and q.sent) else -1.0

        lines = ["", f"🟠 Qeyri-stabil cihaz (hazırda): {len(unstable_now)}"]
        ordered = sorted(unstable_now, key=lambda item: loss_of(item[0]), reverse=True)
        for d, reason in ordered[:20]:
            lines.append(f"  • {d.ip}  |  {self._display_name(d)}  |  {d.category}  |  {reason}")
        if len(ordered) > 20:
            lines.append(f"  ... və daha {len(ordered) - 20}")

        now_ips = {d.ip for d, _r in unstable_now}
        recent: Dict[str, int] = {}
        for _id, _ts, ip, _name, _cat, _kind, _old, _new, _detail in self._store.events(since, kinds=[EV_UNSTABLE]):
            if ip in self._devices and ip not in now_ips:
                recent[ip] = recent.get(ip, 0) + 1
        if recent:
            lines.append(f"Son {HISTORY_WINDOW_HOURS} saatda qeyri-stabil olub, indi stabil: {len(recent)}")
            for ip in sorted(recent, key=lambda i: recent[i], reverse=True)[:10]:
                d = self._devices[ip]
                times = f"  |  {recent[ip]} dəfə" if recent[ip] > 1 else ""
                lines.append(f"  • {ip}  |  {self._display_name(d)}  |  {d.category}{times}")
            if len(recent) > 10:
                lines.append(f"  ... və daha {len(recent) - 10}")
        return lines

    def _send_daily_report(self, body: str, date_text: str) -> None:
        ok = False
        try:
            ok = self._push_notifier.send_alert(f"{APP_NAME} - Daily report", body, priority="low",
                                                tags="white_check_mark", queue_on_failure=False)
        except Exception as exc:  # noqa: BLE001
            log_app_error("Daily report: sending failed", exc)
        finally:
            self._safe_after(self._on_daily_report_sent, ok, date_text)

    def _on_daily_report_sent(self, ok: bool, date_text: str) -> None:
        self._daily_report_sending = False
        if ok:
            self._daily_report_last_date = date_text
            settings_store.save_daily_report_date(date_text)
        else:
            self._daily_report_next_try = time.monotonic() + 600
