"""
gui.py
======
NetMon v3.0 main window: a dark "NOC" dashboard.

Layout
------
  ┌ sidebar ───────────┬ main area ──────────────────────────────────────┐
  │ Monitorinq views    │ header: title, [Hamısını yoxla] [+ Cihaz]       │
  │ Kateqoriyalar       │ status line: Auto Refresh · last · next · 🌙    │
  │   (multi-select,    │ KPI cards (click = filter)                     │
  │    counts/problems) │ filters: search · category · status · errors   │
  │ Auto Refresh        │ table (custom drawn, see ui_table.py) + details │
  │ Settings            │ footer                                          │
  └─────────────────────┴─────────────────────────────────────────────────┘

Design rules kept from v2.x
---------------------------
* Network I/O never runs on the GUI thread; worker threads only set a
  "dirty" flag (and use ``after`` for popups) - the GUI redraws at most
  every 300 ms, so hundreds of results never freeze the window.
* Background Auto Refresh scans are silent: they only update existing rows
  (no rebuild, no status-bar text, buttons stay usable). Selection, scroll
  position, sort and filters are never reset by a refresh.
* One scan at a time (``_scan_lock`` in monitor_engine.py).
* Every user-visible name comes from config.APP_NAME.

All scanning/alert logic lives in monitor_engine.py, the status rules in
status_model.py, the history database in monitor_store.py.
"""

from __future__ import annotations

import csv
import datetime as _dt
import ipaddress
import re
import subprocess
import threading
import time
import tkinter as tk
from tkinter import filedialog, messagebox
from typing import Any, Callable, Dict, List, Optional, Set, Tuple

import customtkinter as ctk

try:
    import winsound
except ImportError:  # pragma: no cover - not available on non-Windows
    winsound = None  # type: ignore[assignment]

import category_store
import runtime_config as rc
import settings_store
from config import (
    ALERT_BEEP_MIN_INTERVAL_S,
    APP_NAME,
    CATEGORIES,
    PLACEHOLDER_CATEGORIES,
    CATEGORY_ICON_DEFAULT,
    CATEGORY_ICONS,
    CSV_FILE_PATH,
    DEFAULT_CATEGORY,
    HISTORY_LENGTH,
    IS_WINDOWS,
    MASS_OUTAGE_DEVICES,
    UNKNOWN_LOCATION,
    V3_BG,
    V3_BORDER,
    V3_FONT_CANDIDATES,
    V3_INACTIVE,
    V3_LATENCY,
    V3_OFFLINE,
    V3_ONLINE,
    V3_PANEL,
    V3_PRIMARY,
    V3_PRIMARY_HOVER,
    V3_SELECT,
    V3_TABLE,
    V3_TABLE_ALT,
    V3_TEXT,
    V3_TEXT_MUTED,
    V3_UNCHECKED,
    V3_UNSTABLE,
    WINDOW_MIN_SIZE,
    WINDOW_TITLE,
)
from csv_reader import CSVReadError, CSVReader, Device
from device_writer import (
    DeviceWriteError,
    add_devices,
    delete_device,
    delete_devices,
    expand_ip_input,
    set_device_active,
    update_device,
)
from email_notifier import EmailNotifier
from logger import AppLogger, log_app_error
from monitor_engine import EV_ACTIVE, EV_INACTIVE, MonitorEngineMixin, format_duration
from ping import PingEngine, PingResult
from push_notifier import PushNotifier
from status_model import (
    INACTIVE,
    OFFLINE,
    ONLINE,
    STATUS_LABELS,
    STATUS_ORDER,
    UNCHECKED,
    UNSTABLE,
    DeviceView,
    packet_loss,
    sample_kind,
)
from ui_table import Column, DataTable, pick_font_family

ctk.set_appearance_mode("Dark")
ctk.set_default_color_theme("blue")

STATUS_COLORS: Dict[str, str] = {
    ONLINE: V3_ONLINE,
    OFFLINE: V3_OFFLINE,
    UNSTABLE: V3_UNSTABLE,
    UNCHECKED: V3_UNCHECKED,
    INACTIVE: V3_INACTIVE,
}

TABLE_COLORS: Dict[str, str] = {
    "bg": V3_TABLE,
    "alt": V3_TABLE_ALT,
    "select": V3_SELECT,
    "border": V3_BORDER,
    "grid": "#1B2638",
    "text": V3_TEXT,
    "muted": V3_TEXT_MUTED,
    "header_bg": V3_PANEL,
    "header_text": V3_TEXT_MUTED,
    "primary": V3_PRIMARY,
    "tooltip_bg": "#0B1220",
    "hist_G": V3_ONLINE,
    "hist_R": V3_OFFLINE,
    "hist_Y": V3_UNSTABLE,
    "hist_none": "#2A3648",
}

#: Status filter choices (the KPI cards use the same values).
F_ALL = "Hamısı"
F_LATENCY = "Yüksək ping"
STATUS_FILTERS: List[str] = [
    F_ALL, STATUS_LABELS[ONLINE], STATUS_LABELS[OFFLINE], STATUS_LABELS[UNSTABLE],
    STATUS_LABELS[UNCHECKED], STATUS_LABELS[INACTIVE], F_LATENCY,
]
_FILTER_TO_STATUS = {STATUS_LABELS[s]: s for s in STATUS_LABELS}

NAV_TOP = [
    ("dashboard", "▦", "Dashboard"),
    ("devices", "☰", "Bütün cihazlar"),
    ("unstable", "⚠", "Qeyri-stabil"),
    ("events", "≡", "Hadisələr / Logs"),
    ("reports", "▤", "Hesabatlar"),
    ("reserved", "◇", "Rezerv / Boş IP"),
]
NAV_BOTTOM = [("autorefresh", "⟳", "Auto Refresh"), ("settings", "⚙", "Settings")]


# --------------------------------------------------------------------------- #
# Helpers (unchanged from v2.x)
# --------------------------------------------------------------------------- #
def natural_sort_key(text: str) -> list:
    """'AP-2' before 'AP-10'."""
    return [int(part) if part.isdigit() else part.lower() for part in re.split(r"(\d+)", text)]


def ip_sort_key(text: str) -> tuple:
    """IP addresses numerically; anything else after them, naturally."""
    try:
        address = ipaddress.ip_address(text.strip())
    except ValueError:
        return (1, 0, natural_sort_key(text))
    return (0, address.version, int(address))


_GEOMETRY_RE = re.compile(r"^(\d+)x(\d+)\+(-?\d+)\+(-?\d+)$")
_SIZE_RE = re.compile(r"^(\d+)x(\d+)")


def _virtual_screen_rect(window: tk.Misc) -> Tuple[int, int, int, int]:
    """(left, top, width, height) of the area covered by ALL monitors."""
    if IS_WINDOWS:
        try:
            import ctypes

            metrics = ctypes.windll.user32.GetSystemMetrics
            rect = (metrics(76), metrics(77), metrics(78), metrics(79))
            if rect[2] > 0 and rect[3] > 0:
                return rect
        except Exception:  # noqa: BLE001
            pass
    return (0, 0, window.winfo_screenwidth(), window.winfo_screenheight())


def sanitize_geometry(geometry: str, screen: Tuple[int, int, int, int]) -> str:
    """Drop a saved window POSITION that would put the window off-screen."""
    geometry = geometry.strip()
    size_match = _SIZE_RE.match(geometry)
    if not size_match:
        return ""
    width, height = int(size_match.group(1)), int(size_match.group(2))
    match = _GEOMETRY_RE.match(geometry)
    if not match:
        return f"{width}x{height}"
    x, y = int(match.group(3)), int(match.group(4))
    left, top, screen_w, screen_h = screen
    right, bottom = left + screen_w, top + screen_h
    visible_w = min(x + width, right) - max(x, left)
    if visible_w >= 150 and top <= y <= bottom - 40:
        return geometry
    return f"{width}x{height}"


def category_icon(category: str) -> str:
    return CATEGORY_ICONS.get(category, CATEGORY_ICON_DEFAULT)


def fmt_time(ts: Optional[float]) -> str:
    if ts is None:
        return "—"
    moment = _dt.datetime.fromtimestamp(ts)
    if moment.date() == _dt.date.today():
        return moment.strftime("%H:%M:%S")
    return moment.strftime("%d.%m %H:%M")


# --------------------------------------------------------------------------- #
# Small reusable widgets
# --------------------------------------------------------------------------- #
class KpiCard(ctk.CTkFrame):
    """Clickable statistic card (title + big number)."""

    def __init__(self, master: Any, title: str, accent: str, command: Callable[[], None], font_family: str) -> None:
        super().__init__(master, fg_color=V3_PANEL, corner_radius=10, border_width=2, border_color=V3_PANEL)
        self._accent = accent
        self.grid_columnconfigure(0, weight=1)
        self.title = ctk.CTkLabel(self, text=title, text_color=V3_TEXT_MUTED, anchor="w",
                                  font=ctk.CTkFont(family=font_family, size=12))
        self.title.grid(row=0, column=0, sticky="w", padx=14, pady=(10, 0))
        self.value = ctk.CTkLabel(self, text="0", text_color=accent, anchor="w",
                                  font=ctk.CTkFont(family=font_family, size=24, weight="bold"))
        self.value.grid(row=1, column=0, sticky="w", padx=14, pady=(0, 2))
        self.sub = ctk.CTkLabel(self, text="", text_color=V3_TEXT_MUTED, anchor="w",
                                font=ctk.CTkFont(family=font_family, size=11))
        self.sub.grid(row=2, column=0, sticky="w", padx=14, pady=(0, 8))
        for widget in (self, self.title, self.value, self.sub):
            widget.bind("<Button-1>", lambda e: command())
            widget.configure(cursor="hand2")

    def set(self, value: str, sub: str = "", active: bool = False) -> None:
        if self.value.cget("text") != value:
            self.value.configure(text=value)
        if self.sub.cget("text") != sub:
            self.sub.configure(text=sub)
        self.configure(border_color=self._accent if active else V3_PANEL)


def outline_button(master: Any, text: str, command: Callable[[], None], width: int = 120, **kw: Any) -> ctk.CTkButton:
    return ctk.CTkButton(master, text=text, command=command, width=width, height=32,
                         fg_color="transparent", border_width=1, border_color=V3_BORDER,
                         text_color=V3_TEXT, hover_color=V3_BORDER, **kw)


def primary_button(master: Any, text: str, command: Callable[[], None], width: int = 140, **kw: Any) -> ctk.CTkButton:
    return ctk.CTkButton(master, text=text, command=command, width=width, height=32,
                         fg_color=V3_PRIMARY, hover_color=V3_PRIMARY_HOVER, **kw)


# --------------------------------------------------------------------------- #
# Main window
# --------------------------------------------------------------------------- #
class NetworkCheckerApp(MonitorEngineMixin, ctk.CTk):
    """NetMon main window (class name kept for compatibility with main.py)."""

    def __init__(self) -> None:
        super().__init__()
        self._engine_init()

        # --- collaborators ------------------------------------------------ #
        self._all_categories: List[str] = self._get_all_known_categories()
        self._csv_reader = CSVReader(known_categories=frozenset(self._known_category_names()))
        self._ping_engine = PingEngine()
        self._logger = AppLogger()
        self._email_notifier = EmailNotifier()
        self._push_notifier = PushNotifier(enabled=rc.get("NTFY_ENABLED"), topic=rc.get("NTFY_TOPIC"))

        # --- view state (remembered between runs) ------------------------ #
        state = settings_store.load_ui_state()
        self._ui_state = state
        self._selected: Set[str] = set()
        self._cat_filter: Set[str] = {c for c in state.get("categories", []) if c in self._all_categories}
        sf = state.get("status_filter", F_ALL)
        self._status_filter: str = sf if sf in STATUS_FILTERS else F_ALL
        self._errors_only: bool = bool(state.get("errors_only", False))
        sort = state.get("sort")
        self._sort: Optional[Tuple[str, bool]] = (sort[0], bool(sort[1])) if isinstance(sort, list) and len(sort) == 2 else None
        self._search: str = ""
        self._current_view = "devices"
        self._views_cache: Dict[str, DeviceView] = {}
        self._csv_mtime: Optional[float] = None
        self._csv_error: str = ""
        #: Reserved / free IP rows (TIP = "Rezerv" / "Boş IP") - shown on
        #: their own screen only; never part of self._devices, so the
        #: engine never pings, counts or alerts on them.
        self._placeholders: Dict[str, Device] = {}
        self._placeholders_version = 0
        self._warned_duplicate_ips: Set[str] = set()
        self._last_manual: str = ""
        self._rules_dirty = True
        self._tick = 0

        # --- window ------------------------------------------------------- #
        self.title(WINDOW_TITLE)
        self.minsize(*WINDOW_MIN_SIZE)
        geometry = sanitize_geometry(settings_store.load_window_geometry(), _virtual_screen_rect(self))
        self.geometry(geometry or "1366x768")
        self.configure(fg_color=V3_BG)
        self._scale = ctk.ScalingTracker.get_widget_scaling(self)
        self._font_family = pick_font_family(self, V3_FONT_CANDIDATES)
        collapsed = state.get("sidebar_collapsed")
        if collapsed is None:
            collapsed = self.winfo_screenwidth() <= 1366
        self._sidebar_collapsed: bool = bool(collapsed)

        self.grid_columnconfigure(1, weight=1)
        self.grid_rowconfigure(0, weight=1)
        self._build_sidebar()
        self._main = ctk.CTkFrame(self, fg_color=V3_BG, corner_radius=0)
        self._main.grid(row=0, column=1, sticky="nsew")
        self._views: Dict[str, ctk.CTkFrame] = {}
        self._build_devices_view()

        # Other screens live in ui_views.py (imported here to avoid a cycle).
        from ui_views import AutoRefreshView, DashboardView, EventsView, ReservedIPsView, ReportsView, SettingsView

        self._views["dashboard"] = DashboardView(self._main, self)
        self._views["events"] = EventsView(self._main, self)
        self._views["reports"] = ReportsView(self._main, self)
        self._views["reserved"] = ReservedIPsView(self._main, self)
        self._views["autorefresh"] = AutoRefreshView(self._main, self)
        self._views["settings"] = SettingsView(self._main, self)

        self._reload_devices(force=True)
        self._prime_status_cache()
        self._restore_saved_rules(set(self._all_categories))
        self._show_view("devices")
        self._start_command_poller()

        self.protocol("WM_DELETE_WINDOW", self._on_close)
        self._loop_jobs: Dict[str, str] = {}
        self._loop_jobs["ui"] = self.after(300, self._ui_loop)
        self._loop_jobs["second"] = self.after(1000, self._second_loop)
        self._loop_jobs["minute"] = self.after(60_000, self._minute_loop)

    # ------------------------------------------------------------------ #
    # Error safety net
    # ------------------------------------------------------------------ #
    def report_callback_exception(self, exc_type, exc_value, exc_tb) -> None:  # type: ignore[override]
        log_app_error("Error in a GUI callback", exc_value)
        try:
            self.status_label.configure(text="⚠ Xəta baş verdi - logs/app_errors.log")
        except Exception:  # noqa: BLE001
            pass

    # ------------------------------------------------------------------ #
    # Engine hooks
    # ------------------------------------------------------------------ #
    def _mark_dirty(self) -> None:
        self._dirty = True

    def _on_rules_changed(self) -> None:
        self._rules_dirty = True
        self._dirty = True

    def _on_manual_check_finished(self, elapsed: float) -> None:
        self._last_manual = f"Yoxlama tamamlandı {_dt.datetime.now():%H:%M} ({elapsed:.1f} san)"
        self.status_label.configure(text="Hazırdır")
        self._refresh_now()

    # ------------------------------------------------------------------ #
    # Categories
    # ------------------------------------------------------------------ #
    def _get_all_known_categories(self) -> List[str]:
        base = [c for c in CATEGORIES if c != DEFAULT_CATEGORY]
        custom = [c for c in category_store.load_custom_categories() if c not in base and c != DEFAULT_CATEGORY]
        return base + custom + [DEFAULT_CATEGORY]

    def _known_category_names(self) -> Set[str]:
        return set(self._get_all_known_categories()) - {DEFAULT_CATEGORY}

    # ------------------------------------------------------------------ #
    # Devices.csv
    # ------------------------------------------------------------------ #
    def _reload_devices(self, force: bool = False) -> bool:
        """Re-read Devices.csv if it changed on disk (or ``force``). Main thread."""
        try:
            mtime = CSV_FILE_PATH.stat().st_mtime
        except OSError:
            mtime = None
        if not force and mtime == self._csv_mtime:
            return False
        self._csv_mtime = mtime
        try:
            devices = self._csv_reader.read_devices(CSV_FILE_PATH)
            self._csv_error = ""
        except CSVReadError as exc:
            self._csv_error = str(exc)
            devices = []
        except Exception as exc:  # noqa: BLE001
            log_app_error("Reading Devices.csv failed", exc)
            self._csv_error = str(exc)
            devices = []
        if not devices and self._devices and self._csv_error:
            self._mark_dirty()
            return False  # keep the last good list while the file is broken
        placeholders = {d.ip: d for d in self._csv_reader.last_placeholders}
        if placeholders != self._placeholders:
            self._placeholders = placeholders
            self._placeholders_version += 1
        new = {d.ip: d for d in devices}
        added = [ip for ip in new if ip not in self._devices]
        self._devices = new
        self._selected &= set(new)
        with self._status_lock:
            for ip in list(self._status_cache):
                if ip not in new:
                    self._status_cache.pop(ip, None)
        for ip in added:
            v = self._view(ip)
            with self._status_lock:
                self._status_cache[ip] = (v.status, v.confirming, v.high_latency, v.offline_since)
        self._mark_dirty()
        return True

    def _warn_about_duplicate_ips(self) -> None:
        new = [ip for ip in self._csv_reader.last_duplicate_ips if ip not in self._warned_duplicate_ips]
        if not new:
            return
        self._warned_duplicate_ips.update(new)
        shown = "\n".join(f"• {ip}" for ip in new[:15])
        more = f"\n... və daha {len(new) - 15}" if len(new) > 15 else ""
        messagebox.showwarning(
            APP_NAME,
            f"Devices.csv-də bu IP-lər bir neçə dəfə yazılıb:\n\n{shown}{more}\n\n"
            "Hər IP üçün yalnız BİRİNCİ sətir istifadə olunur. Təkrarlanan sətirləri silin.",
        )

    # ------------------------------------------------------------------ #
    # Sidebar
    # ------------------------------------------------------------------ #
    def _build_sidebar(self) -> None:
        if getattr(self, "_sidebar", None) is not None:
            self._sidebar.destroy()
        width = 64 if self._sidebar_collapsed else 236
        sb = ctk.CTkFrame(self, fg_color=V3_PANEL, corner_radius=0, width=width)
        sb.grid(row=0, column=0, sticky="nsw")
        sb.grid_propagate(False)
        sb.grid_columnconfigure(0, weight=1)
        self._sidebar = sb
        self._nav_buttons: Dict[str, ctk.CTkButton] = {}
        f = self._font_family
        row = 0

        top = ctk.CTkFrame(sb, fg_color="transparent")
        top.grid(row=row, column=0, sticky="ew", padx=10, pady=(14, 8))
        row += 1
        if not self._sidebar_collapsed:
            ctk.CTkLabel(top, text=f"{APP_NAME}", font=ctk.CTkFont(family=f, size=18, weight="bold"),
                         text_color=V3_TEXT, anchor="w").pack(side="left")
            ctk.CTkLabel(top, text=" " + WINDOW_TITLE.split(" ", 1)[-1], text_color=V3_TEXT_MUTED,
                         font=ctk.CTkFont(family=f, size=12)).pack(side="left", pady=(4, 0))
        ctk.CTkButton(top, text="»" if self._sidebar_collapsed else "«", width=30, height=28,
                      fg_color="transparent", hover_color=V3_BORDER, text_color=V3_TEXT_MUTED,
                      command=self._toggle_sidebar).pack(side="right")
        if not self._sidebar_collapsed:
            ctk.CTkLabel(sb, text="Network Monitor", text_color=V3_TEXT_MUTED, anchor="w",
                         font=ctk.CTkFont(family=f, size=11)).grid(row=row, column=0, sticky="w", padx=14)
            row += 1

        def section(title: str) -> None:
            nonlocal row
            if not self._sidebar_collapsed:
                ctk.CTkLabel(sb, text=title, text_color=V3_TEXT_MUTED, anchor="w",
                             font=ctk.CTkFont(family=f, size=11, weight="bold")).grid(
                    row=row, column=0, sticky="w", padx=14, pady=(14, 4))
                row += 1

        def nav(key: str, icon: str, label: str) -> None:
            nonlocal row
            text = icon if self._sidebar_collapsed else f"{icon}   {label}"
            btn = ctk.CTkButton(sb, text=text, anchor="center" if self._sidebar_collapsed else "w",
                                height=34, fg_color="transparent", hover_color=V3_BORDER,
                                text_color=V3_TEXT, font=ctk.CTkFont(family=f, size=13),
                                command=lambda k=key: self._show_view(k))
            btn.grid(row=row, column=0, sticky="ew", padx=8, pady=1)
            self._nav_buttons[key] = btn
            row += 1

        section("MONİTORİNQ")
        for key, icon, label in NAV_TOP:
            nav(key, icon, label)

        self._cat_rows: Dict[str, Tuple[ctk.CTkFrame, ctk.CTkLabel, ctk.CTkLabel]] = {}
        if not self._sidebar_collapsed:
            section("KATEQORİYALAR")
            cats = ctk.CTkScrollableFrame(sb, fg_color="transparent", height=220)
            cats.grid(row=row, column=0, sticky="nsew", padx=4)
            sb.grid_rowconfigure(row, weight=1)
            cats.grid_columnconfigure(0, weight=1)
            row += 1
            self._cat_list = cats
            self._build_category_rows()
            outline_button(sb, "+ Kateqoriya", self._open_add_category_dialog, width=200).grid(
                row=row, column=0, padx=14, pady=(6, 4), sticky="ew")
            row += 1
        else:
            spacer = ctk.CTkFrame(sb, fg_color="transparent", height=10)
            spacer.grid(row=row, column=0, sticky="nsew")
            sb.grid_rowconfigure(row, weight=1)
            row += 1

        ctk.CTkFrame(sb, fg_color=V3_BORDER, height=1).grid(row=row, column=0, sticky="ew", padx=10, pady=6)
        row += 1
        for key, icon, label in NAV_BOTTOM:
            nav(key, icon, label)
        ctk.CTkFrame(sb, fg_color="transparent", height=8).grid(row=row, column=0)
        self._highlight_nav()

    def _build_category_rows(self) -> None:
        for child in self._cat_list.winfo_children():
            child.destroy()
        self._cat_rows = {}
        f = self._font_family
        items = [("__all__", "◉", "Hamısı")] + [(c, category_icon(c), c) for c in self._all_categories]
        for i, (key, icon, name) in enumerate(items):
            frame = ctk.CTkFrame(self._cat_list, fg_color="transparent", corner_radius=6, height=30)
            frame.grid(row=i, column=0, sticky="ew", pady=1)
            frame.grid_columnconfigure(0, weight=1)
            name_lbl = ctk.CTkLabel(frame, text=f"{icon}  {name}", anchor="w", text_color=V3_TEXT,
                                    font=ctk.CTkFont(family=f, size=13))
            name_lbl.grid(row=0, column=0, sticky="w", padx=(8, 4))
            count_lbl = ctk.CTkLabel(frame, text="", text_color=V3_TEXT_MUTED, anchor="e",
                                     font=ctk.CTkFont(family=f, size=12))
            count_lbl.grid(row=0, column=1, sticky="e", padx=(2, 2))
            prob_lbl = ctk.CTkLabel(frame, text="", text_color="#ffffff", fg_color=V3_BG, corner_radius=8,
                                    width=10, font=ctk.CTkFont(family=f, size=11, weight="bold"))
            prob_lbl.grid(row=0, column=2, sticky="e", padx=(2, 8))
            for widget in (frame, name_lbl, count_lbl, prob_lbl):
                widget.bind("<Button-1>", lambda e, k=key: self._on_category_clicked(k))
                widget.configure(cursor="hand2")
            self._cat_rows[key] = (frame, count_lbl, prob_lbl)

    def _toggle_sidebar(self) -> None:
        self._sidebar_collapsed = not self._sidebar_collapsed
        self._build_sidebar()
        self._refresh_now()

    def _highlight_nav(self) -> None:
        active = self._current_view
        if active == "devices" and self._status_filter == STATUS_LABELS[UNSTABLE]:
            active = "unstable"
        for key, btn in self._nav_buttons.items():
            btn.configure(fg_color=V3_SELECT if key == active else "transparent")

    def _on_category_clicked(self, key: str) -> None:
        """Toggle one category in the (multi-select) filter; 'Hamısı' clears it."""
        if key == "__all__":
            self._cat_filter.clear()
        elif key in self._cat_filter:
            self._cat_filter.discard(key)
        else:
            self._cat_filter.add(key)
        if self._current_view != "devices":
            self._show_view("devices")
        self._refresh_now()

    # ------------------------------------------------------------------ #
    # View switching
    # ------------------------------------------------------------------ #
    def _show_view(self, key: str) -> None:
        if key == "unstable":
            self._status_filter = STATUS_LABELS[UNSTABLE]
            self._errors_only = False
            key = "devices"
        elif key == "devices" and self._current_view == "devices" and self._status_filter == STATUS_LABELS[UNSTABLE]:
            self._status_filter = F_ALL
        for name, frame in self._views.items():
            if name != key:
                frame.pack_forget()
        self._current_view = key
        self._views[key].pack(fill="both", expand=True)
        if hasattr(self._views[key], "on_show"):
            self._views[key].on_show()
        self._highlight_nav()
        self._refresh_now()

    # ------------------------------------------------------------------ #
    # Devices view
    # ------------------------------------------------------------------ #
    def _build_devices_view(self) -> None:
        f = self._font_family
        view = ctk.CTkFrame(self._main, fg_color=V3_BG, corner_radius=0)
        self._views["devices"] = view
        view.grid_columnconfigure(0, weight=1)
        view.grid_rowconfigure(5, weight=1)

        # Header: title + main actions
        header = ctk.CTkFrame(view, fg_color="transparent")
        header.grid(row=0, column=0, sticky="ew", padx=18, pady=(14, 0))
        header.grid_columnconfigure(0, weight=1)
        ctk.CTkLabel(header, text="Cihaz monitorinqi", text_color=V3_TEXT, anchor="w",
                     font=ctk.CTkFont(family=f, size=20, weight="bold")).grid(row=0, column=0, sticky="w")
        buttons = ctk.CTkFrame(header, fg_color="transparent")
        buttons.grid(row=0, column=1, sticky="e")
        self.check_filtered_button = outline_button(buttons, "Filtrlənmişləri yoxla", self._on_check_filtered, width=170)
        self.check_button = primary_button(buttons, "Hamısını yoxla", self._on_check_all, width=140)
        self.check_button.pack(side="left", padx=(0, 8))
        outline_button(buttons, "+ Cihaz əlavə et", self._open_add_device_dialog, width=140).pack(side="left")

        # Status line: auto refresh, last/next check, progress, night mode
        line = ctk.CTkFrame(view, fg_color="transparent")
        line.grid(row=1, column=0, sticky="ew", padx=18, pady=(4, 8))
        line.grid_columnconfigure(1, weight=1)
        self.auto_status = ctk.CTkLabel(line, text="", text_color=V3_TEXT_MUTED, anchor="w",
                                        font=ctk.CTkFont(family=f, size=12))
        self.auto_status.grid(row=0, column=0, sticky="w")
        # width/height=1: an EMPTY CTkFrame otherwise asks for 200x200 px
        # and pushes everything below it down until a check starts.
        prog = ctk.CTkFrame(line, fg_color="transparent", width=1, height=1)
        prog.grid(row=0, column=1, sticky="w", padx=16)
        self.progress = ctk.CTkProgressBar(prog, width=160, height=8, progress_color=V3_PRIMARY)
        self.progress_label = ctk.CTkLabel(prog, text="", text_color=V3_TEXT_MUTED, font=ctk.CTkFont(family=f, size=12))
        self._progress_widgets = (self.progress, self.progress_label)
        self._quiet_var = tk.BooleanVar(value=self._quiet_enabled)
        self.quiet_switch = ctk.CTkSwitch(line, text="", variable=self._quiet_var, onvalue=True, offvalue=False,
                                          command=self._on_quiet_switch_toggled, font=ctk.CTkFont(family=f, size=12))
        self.quiet_switch.grid(row=0, column=3, sticky="e")
        self._update_quiet_switch_text()
        self.maint_button = ctk.CTkButton(line, text="🛠 Texniki iş", width=120, height=28,
                                          fg_color="transparent", border_width=1, border_color=V3_BORDER,
                                          text_color=V3_TEXT, hover_color=V3_BORDER,
                                          font=ctk.CTkFont(family=f, size=12), command=self._on_maint_button)
        self.maint_button.grid(row=0, column=2, sticky="e", padx=(0, 12))

        # KPI cards
        kpi = ctk.CTkFrame(view, fg_color="transparent")
        kpi.grid(row=2, column=0, sticky="ew", padx=14)
        specs = [
            ("total", "Ümumi cihazlar", V3_TEXT, F_ALL),
            ("online", "Online", V3_ONLINE, STATUS_LABELS[ONLINE]),
            ("offline", "Offline", V3_OFFLINE, STATUS_LABELS[OFFLINE]),
            ("unstable", "Qeyri-stabil", V3_UNSTABLE, STATUS_LABELS[UNSTABLE]),
            ("unchecked", "Yoxlanılmayıb", V3_UNCHECKED, STATUS_LABELS[UNCHECKED]),
            ("inactive", "Deaktiv", V3_INACTIVE, STATUS_LABELS[INACTIVE]),
            ("ping", "Orta ping", V3_LATENCY, F_LATENCY),
        ]
        self._kpi: Dict[str, Tuple[KpiCard, str]] = {}
        for i, (key, title, color, filt) in enumerate(specs):
            card = KpiCard(kpi, title, color, lambda fl=filt: self._on_kpi_clicked(fl), f)
            card.grid(row=0, column=i, sticky="ew", padx=4)
            kpi.grid_columnconfigure(i, weight=1, uniform="kpi")
            self._kpi[key] = (card, filt)
        self._kpi_caption = ctk.CTkLabel(
            view, text="Kartlar bütün şəbəkəni göstərir (filterlərdən asılı deyil). "
                       "Karta klik cədvəli həmin statusa görə filtrləyir.",
            text_color=V3_TEXT_MUTED, anchor="w", font=ctk.CTkFont(family=f, size=11))
        self._kpi_caption.grid(row=3, column=0, sticky="w", padx=20, pady=(2, 4))

        # Filters
        bar = ctk.CTkFrame(view, fg_color="transparent")
        bar.grid(row=4, column=0, sticky="ew", padx=18, pady=(2, 6))
        bar.grid_columnconfigure(5, weight=1)
        self.search_entry = ctk.CTkEntry(bar, placeholder_text="IP, ad və ya lokasiya axtar...",
                                         width=240, height=32, border_color=V3_BORDER, fg_color=V3_PANEL)
        self.search_entry.grid(row=0, column=0, padx=(0, 8))
        self.search_entry.bind("<KeyRelease>", lambda e: self._on_search_changed())
        self.category_button = outline_button(bar, "Kateqoriya ▾", self._open_category_menu, width=150)
        self.category_button.grid(row=0, column=1, padx=(0, 8))
        self._status_var = tk.StringVar(value=self._status_filter)
        ctk.CTkOptionMenu(bar, values=STATUS_FILTERS, variable=self._status_var, width=150, height=32,
                          fg_color=V3_PANEL, button_color=V3_BORDER, button_hover_color=V3_PRIMARY,
                          command=self._on_status_filter_changed).grid(row=0, column=2, padx=(0, 8))
        self._errors_var = tk.BooleanVar(value=self._errors_only)
        ctk.CTkSwitch(bar, text="Yalnız xətalar", variable=self._errors_var, onvalue=True, offvalue=False,
                      command=self._on_errors_only_changed).grid(row=0, column=3, padx=(4, 8))
        outline_button(bar, "Filterləri sıfırla", self._reset_filters, width=130).grid(row=0, column=4, padx=(0, 8))
        self.export_button = outline_button(bar, "Export ▾", self._open_export_menu, width=100)
        self.export_button.grid(row=0, column=6, sticky="e")

        # Content: selection bar + table + details panel
        content = ctk.CTkFrame(view, fg_color="transparent")
        content.grid(row=5, column=0, sticky="nsew", padx=18)
        content.grid_columnconfigure(0, weight=1)
        content.grid_rowconfigure(1, weight=1)
        self._net_banner = ctk.CTkLabel(
            view, text="", fg_color="#7F1D1D", text_color="#FFFFFF", corner_radius=8, anchor="w", justify="left",
            font=ctk.CTkFont(family=f, size=13, weight="bold"))
        self._selection_bar = ctk.CTkFrame(content, fg_color=V3_SELECT, corner_radius=8)
        self._selection_label = ctk.CTkLabel(self._selection_bar, text="", text_color=V3_TEXT,
                                             font=ctk.CTkFont(family=f, size=13, weight="bold"))
        self._selection_label.pack(side="left", padx=12, pady=6)
        primary_button(self._selection_bar, "Seçilənləri yoxla", self._on_check_selected, width=140).pack(side="left", padx=4, pady=6)
        outline_button(self._selection_bar, "Seçimi ləğv et", self._clear_selection, width=120).pack(side="left", padx=4, pady=6)
        outline_button(self._selection_bar, "Kəsilmələri unut", lambda: self._reset_drops(sorted(self._selected)),
                       width=140).pack(side="left", padx=4, pady=6)

        self.table = DataTable(
            content, self._make_columns(), self._row,
            colors=TABLE_COLORS, scale=self._scale, font_family=f,
            empty_text="Göstəriləcək cihaz yoxdur (filterləri yoxlayın)",
            on_sort=self._on_sort_clicked, on_toggle=self._toggle_selected, on_toggle_all=self._toggle_all_visible,
            on_double=self._open_details, on_context=self._show_context_menu,
            tooltip=self._tooltip, on_layout_changed=self._save_ui_state,
        )
        self.table.apply_layout(self._ui_state.get("table", {}))
        self.table.grid(row=1, column=0, sticky="nsew")
        self._update_sort_indicator()

        from ui_details import DeviceDetailsPanel

        self.details = DeviceDetailsPanel(content, self)

        # Footer
        foot = ctk.CTkFrame(view, fg_color="transparent")
        foot.grid(row=6, column=0, sticky="ew", padx=18, pady=(4, 8))
        foot.grid_columnconfigure(0, weight=1)
        self.footer_label = ctk.CTkLabel(foot, text="", text_color=V3_TEXT_MUTED, anchor="w",
                                         font=ctk.CTkFont(family=f, size=12))
        self.footer_label.grid(row=0, column=0, sticky="w")
        self.status_label = ctk.CTkLabel(foot, text="Hazırdır", text_color=V3_TEXT_MUTED, anchor="e",
                                         font=ctk.CTkFont(family=f, size=12))
        self.status_label.grid(row=0, column=1, sticky="e")
        self._build_context_menu()

    def _make_columns(self) -> List[Column]:
        return [
            Column("select", "", 36, kind="check", sortable=False, hideable=False, min_width=34),
            Column("name", "Cihaz", 165, hideable=False),
            Column("ip", "IP", 112),
            Column("category", "Kateqoriya", 130),
            Column("status", "Status", 185, kind="status"),
            Column("ping", "Ping", 72, anchor="e"),
            Column("loss", "Paket itkisi", 108),
            Column("history", f"Stabillik (son {HISTORY_LENGTH})", 196, kind="history", sortable=False),
            Column("checked", "Son yoxlama", 92),
            Column("downtime", "Offline müddəti", 112),
        ]

    # ------------------------------------------------------------------ #
    # Table data
    # ------------------------------------------------------------------ #
    def _cached_view(self, ip: str) -> DeviceView:
        v = self._views_cache.get(ip)
        if v is None:
            v = self._view(ip)
            self._views_cache[ip] = v
        return v

    def _status_text(self, ip: str, v: DeviceView) -> str:
        text = STATUS_LABELS.get(v.status, v.status)
        if v.status != INACTIVE and self._in_maintenance(self._devices.get(ip)):
            return text + " · 🛠 texniki iş"
        if v.status == OFFLINE:
            if ip in self._watching_ips:
                text += " (yoxlanılır…)"
            elif v.confirming:
                text += " (təsdiq gözlənilir)"
        elif v.status in (ONLINE, UNSTABLE) and self._is_loss_testing(ip):
            text += " · itki testi…"
        elif v.status == ONLINE and v.high_latency:
            text += " · yüksək ping"
        return text

    def _loss_cell(self, ip: str, v: DeviceView) -> Tuple[str, Optional[str]]:
        q = v.quality
        if q is not None and q.sent:
            pct = 100.0 * q.lost / q.sent
            return f"{pct:.0f}% ({q.lost}/{q.sent})", (V3_UNSTABLE if q.unstable else None)
        lost, sent = packet_loss(v.samples)
        if not sent:
            return "—", V3_TEXT_MUTED
        pct = 100.0 * lost / sent
        return f"{pct:.0f}% ({lost}/{sent})", (V3_UNSTABLE if lost else None)

    def _row(self, ip: str) -> Dict[str, Any]:
        d = self._devices.get(ip)
        if d is None:
            return {}
        v = self._cached_view(ip)
        color = STATUS_COLORS.get(v.status, V3_TEXT)
        latency = self._thresholds(d).latency_ms
        if v.last is not None and v.last.ok and v.last.ms is not None:
            ping = (f"⚠ {v.last.ms:.0f} ms", V3_UNSTABLE) if v.high_latency else (f"{v.last.ms:.0f} ms", None)
        elif v.last is not None and not v.last.ok and v.status != UNCHECKED:
            ping = ("Timeout", V3_OFFLINE)
        else:
            ping = ("—", V3_TEXT_MUTED)
        kinds = [sample_kind(s, latency) for s in v.samples[-HISTORY_LENGTH:]]
        history = [None] * (HISTORY_LENGTH - len(kinds)) + kinds
        downtime = ("—", V3_TEXT_MUTED)
        if v.status == OFFLINE and v.offline_since:
            downtime = (format_duration(time.time() - v.offline_since), V3_OFFLINE)
        return {
            "select": ip in self._selected,
            "name": self._display_name(d),
            "ip": d.ip,
            "category": f"{category_icon(d.category)} {d.category}",
            "status": (self._status_text(ip, v), color),
            "ping": ping,
            "loss": self._loss_cell(ip, v),
            "history": history,
            "checked": (fmt_time(v.last.ts) if v.last else "—", None if v.last else V3_TEXT_MUTED),
            "downtime": downtime,
            "_bar": {OFFLINE: V3_OFFLINE, UNSTABLE: V3_UNSTABLE}.get(v.status),
            "_muted": v.status == INACTIVE,
        }

    def _tooltip(self, ip: str, col: str, index: int) -> str:
        if col != "history" or index < 0:
            return ""
        v = self._cached_view(ip)
        samples = v.samples[-HISTORY_LENGTH:]
        offset = HISTORY_LENGTH - len(samples)
        i = index - offset
        if index >= HISTORY_LENGTH:
            return ""
        if i < 0:
            return "Məlumat yoxdur"
        s = samples[i]
        moment = _dt.datetime.fromtimestamp(s.ts).strftime("%d.%m %H:%M:%S")
        result = "Uğurlu" if s.ok else "Uğursuz (cavab yoxdur)"
        ping = f"{s.ms:.0f} ms" if s.ms is not None else "—"
        loss = f"{s.lost}/{s.sent}" if s.sent else "—"
        source = {"auto": "Auto Refresh", "manual": "Əl ilə", "watch": "ping -t izləmə"}.get(s.source, s.source)
        return f"{moment}\nNəticə: {result}\nPing: {ping}\nİtən paket: {loss}\nMənbə: {source}"

    def _passes_filters(self, d: Device, v: DeviceView) -> bool:
        if self._cat_filter and d.category_group not in self._cat_filter and d.category not in self._cat_filter:
            return False
        sf = self._status_filter
        if sf == F_LATENCY:
            if not v.high_latency:
                return False
        elif sf != F_ALL and v.status != _FILTER_TO_STATUS.get(sf):
            return False
        if self._errors_only and not (v.status in (OFFLINE, UNSTABLE) or v.high_latency):
            return False
        q = self._search
        if q:
            hay = f"{d.ip} {self._display_name(d)} {d.location} {d.category}".lower()
            if q not in hay:
                return False
        return True

    def _sort_key_func(self) -> Callable[[str], Any]:
        if self._sort is None:
            return lambda ip: (STATUS_ORDER.get(self._cached_view(ip).status, 9),
                               natural_sort_key(self._display_name(self._devices[ip])))
        col = self._sort[0]

        def key(ip: str) -> Any:
            d, v = self._devices[ip], self._cached_view(ip)
            if col == "name":
                return natural_sort_key(self._display_name(d))
            if col == "ip":
                return ip_sort_key(d.ip)
            if col == "category":
                return natural_sort_key(d.category)
            if col == "status":
                return (STATUS_ORDER.get(v.status, 9), natural_sort_key(self._display_name(d)))
            if col == "ping":
                return v.last.ms if (v.last and v.last.ok and v.last.ms is not None) else float("inf")
            if col == "loss":
                q = v.quality
                if q and q.sent:
                    return q.lost / q.sent
                lost, sent = packet_loss(v.samples)
                return lost / sent if sent else -1.0
            if col == "checked":
                return v.last.ts if v.last else 0.0
            if col == "downtime":
                return (time.time() - v.offline_since) if v.offline_since else -1.0
            return 0
        return key

    def _visible_ips(self) -> List[str]:
        ips = [ip for ip, d in self._devices.items() if self._passes_filters(d, self._cached_view(ip))]
        reverse = bool(self._sort and self._sort[1])
        ips.sort(key=self._sort_key_func(), reverse=reverse)
        return ips

    # ------------------------------------------------------------------ #
    # Refresh
    # ------------------------------------------------------------------ #
    def _ui_loop(self) -> None:
        try:
            if self._dirty:
                self._dirty = False
                self._refresh_now()
            elif self._is_checking:
                self._update_progress()
        except Exception as exc:  # noqa: BLE001 - never stop the loop
            log_app_error("UI refresh failed", exc)
        finally:
            if not self._shutdown_event.is_set():
                try:
                    self._loop_jobs["ui"] = self.after(300, self._ui_loop)
                except tk.TclError:
                    pass

    def _second_loop(self) -> None:
        self._tick += 1
        try:
            self._update_auto_status()
            if self._tick % 5 == 0:
                self._reload_devices()
            if self._tick % 15 == 0:
                self._dirty = True  # durations / stale results move with time
            view = self._views.get(self._current_view)
            if hasattr(view, "on_tick"):
                view.on_tick()
        except Exception as exc:  # noqa: BLE001
            log_app_error("Timer failed", exc)
        finally:
            if not self._shutdown_event.is_set():
                try:
                    self._loop_jobs["second"] = self.after(1000, self._second_loop)
                except tk.TclError:
                    pass

    def _minute_loop(self) -> None:
        try:
            self._minute_tick()
        finally:
            if not self._shutdown_event.is_set():
                try:
                    self._loop_jobs["minute"] = self.after(60_000, self._minute_loop)
                except tk.TclError:
                    pass

    def _refresh_now(self) -> None:
        """Recompute statuses, KPIs, sidebar counts, table order (main thread)."""
        self._views_cache = {ip: self._view(ip) for ip in self._devices}
        self._refresh_kpis()
        self._refresh_category_counts()
        if self._current_view == "devices":
            keys = self._visible_ips()
            self.table.set_keys(keys)
            self._refresh_footer(len(keys))
            self._refresh_selection_bar()
            self.details.refresh()
            filtered = bool(self._cat_filter or self._search or self._errors_only or self._status_filter != F_ALL)
            if filtered:
                self.check_filtered_button.configure(text=f"Filtrlənmişləri yoxla ({len(keys)})")
                if not self.check_filtered_button.winfo_ismapped():
                    self.check_filtered_button.pack(side="left", padx=(0, 8), before=self.check_button)
            elif self.check_filtered_button.winfo_ismapped():
                self.check_filtered_button.pack_forget()
            n = len(self._cat_filter)
            self.category_button.configure(text=f"Kateqoriya ({n}) ▾" if n else "Kateqoriya ▾")
            self._update_progress()
        self._highlight_nav()
        self._update_auto_status()
        self._update_net_banner()
        view = self._views.get(self._current_view)
        if self._current_view != "devices" and hasattr(view, "on_data_changed"):
            view.on_data_changed()
        self._rules_dirty = False

    def _refresh_kpis(self) -> None:
        counts = {s: 0 for s in STATUS_LABELS}
        ms_values: List[float] = []
        latency_n = 0
        for ip in self._devices:
            v = self._views_cache[ip]
            counts[v.status] += 1
            if v.status in (ONLINE, UNSTABLE) and v.last and v.last.ok and v.last.ms is not None:
                ms_values.append(v.last.ms)
            if v.high_latency:
                latency_n += 1
        total = len(self._devices)
        avg = f"{sum(ms_values) / len(ms_values):.0f} ms" if ms_values else "—"
        sf = self._status_filter
        values = {
            "total": (str(total), "bütün şəbəkə"),
            "online": (str(counts[ONLINE]), "stabil, əlçatan"),
            "offline": (str(counts[OFFLINE]), "hazırda cavab yoxdur"),
            "unstable": (str(counts[UNSTABLE]), "əlçatan, amma problemli"),
            "unchecked": (str(counts[UNCHECKED]), "etibarlı nəticə yoxdur"),
            "inactive": (str(counts[INACTIVE]), "texniki iş / dayandırılıb"),
            "ping": (avg, f"yüksək ping: {latency_n}"),
        }
        for key, (card, filt) in self._kpi.items():
            value, sub = values[key]
            card.set(value, sub, active=(sf == filt and key != "total") or (key == "total" and sf == F_ALL and not self._errors_only))

    def _refresh_category_counts(self) -> None:
        if not getattr(self, "_cat_rows", None):
            return
        totals: Dict[str, int] = {}
        problems: Dict[str, int] = {}
        for ip, d in self._devices.items():
            key = d.category_group
            totals[key] = totals.get(key, 0) + 1
            if self._views_cache[ip].status in (OFFLINE, UNSTABLE):
                problems[key] = problems.get(key, 0) + 1
        all_problems = sum(problems.values())
        for key, (frame, count_lbl, prob_lbl) in self._cat_rows.items():
            if key == "__all__":
                total, prob, selected = len(self._devices), all_problems, not self._cat_filter
            else:
                total, prob, selected = totals.get(key, 0), problems.get(key, 0), key in self._cat_filter
            count_lbl.configure(text=str(total))
            prob_lbl.configure(text=f" {prob} " if prob else "", fg_color=V3_OFFLINE if prob else "transparent")
            frame.configure(fg_color=V3_SELECT if selected else "transparent")

    def _refresh_footer(self, shown: int) -> None:
        parts = [f"{len(self._devices)} cihaz", f"{shown} göstərilir", f"{len(self._selected)} seçilib"]
        if self._last_manual:
            parts.append(self._last_manual)
        if self._csv_error:
            parts.append(f"⚠ Devices.csv: {self._csv_error}")
        if not self._store.persistent:
            parts.append("⚠ Tarixçə bazası açılmadı - yalnız bu sessiya üçün yaddaşda saxlanılır")
        self.footer_label.configure(text="   |   ".join(parts))

    def _refresh_selection_bar(self) -> None:
        n = len(self._selected)
        if n:
            self._selection_label.configure(text=f"{n} cihaz seçilib")
            if not self._selection_bar.winfo_ismapped():
                self._selection_bar.grid(row=0, column=0, sticky="ew", pady=(0, 6))
        elif self._selection_bar.winfo_ismapped():
            self._selection_bar.grid_forget()

    def _update_progress(self) -> None:
        if self._is_checking:
            total = max(1, self._progress_total)
            self.progress.set(min(1.0, self._progress_done / total))
            self.progress_label.configure(text=f"Yoxlanılır: {self._progress_done}/{self._progress_total}")
            if not self.progress.winfo_ismapped():
                self.progress.pack(side="left", padx=(0, 8))
                self.progress_label.pack(side="left")
            self.check_button.configure(state="disabled")
        else:
            if self.progress.winfo_ismapped():
                self.progress.pack_forget()
                self.progress_label.pack_forget()
            self.check_button.configure(state="normal")

    def _update_net_banner(self) -> None:
        if self._net_down:
            since = _dt.datetime.fromtimestamp(self._net_down_since or time.time()).strftime("%H:%M")
            self._net_banner.configure(text=(
                f"   ⛔  Bu kompüterin şəbəkə bağlantısı yoxdur - monitorinq {since}-dən DAYANDIRILIB.   "
                f"Səbəb: {self._net_reason}.\n   Bu müddətdə cihazlar xəta / paket itkisi kimi yazılmır. "
                "Bağlantı qayıdan kimi avtomatik davam edəcək."))
            if not self._net_banner.winfo_ismapped():
                self._kpi_caption.grid_remove()
                self._net_banner.grid(row=3, column=0, sticky="ew", padx=18, pady=(4, 6))
        elif self._net_banner.winfo_ismapped():
            self._net_banner.grid_forget()
            self._kpi_caption.grid()

    def _update_auto_status(self) -> None:
        self._update_maint_button()
        if self._net_down:
            self.auto_status.configure(
                text="⛔  Monitorinq dayandırılıb: bu kompüterin şəbəkəsi yoxdur", text_color=V3_OFFLINE)
            return
        rules = [r for r in self._auto_refresh_rules.values() if r.enabled]
        if rules:
            upcoming = [r.next_run_at for r in rules if r.next_run_at]
            running = any(r.running for r in rules)
            if running:
                nxt = "indi işləyir"
            elif upcoming:
                left = max(0, int(min(upcoming) - time.time()))
                nxt = f"{left // 60:02d}:{left % 60:02d}"
            else:
                nxt = "—"
            text = f"●  Auto Refresh aktiv ({len(rules)} qayda)"
            color = V3_ONLINE
        else:
            text, nxt, color = "○  Auto Refresh aktiv deyil", "—", V3_TEXT_MUTED
        last = _dt.datetime.fromtimestamp(self._last_scan_at).strftime("%H:%M") if self._last_scan_at else "—"
        self.auto_status.configure(text=f"{text}   |   Son yoxlama: {last}   |   Növbəti yoxlama: {nxt}",
                                   text_color=color if rules else V3_TEXT_MUTED)

    # ------------------------------------------------------------------ #
    # Filter / sort / selection events
    # ------------------------------------------------------------------ #
    def _on_search_changed(self) -> None:
        text = self.search_entry.get().strip().lower()
        if text != self._search:
            self._search = text
            self._refresh_now()

    def set_search(self, text: str) -> None:
        """Set the search box from code (tests, reset)."""
        self.search_entry.delete(0, "end")
        if text:
            self.search_entry.insert(0, text)
        self._on_search_changed()

    def _on_status_filter_changed(self, value: str) -> None:
        self._status_filter = value
        self._save_ui_state()
        self._refresh_now()

    def _on_errors_only_changed(self) -> None:
        self._errors_only = bool(self._errors_var.get())
        self._save_ui_state()
        self._refresh_now()

    def _on_kpi_clicked(self, filt: str) -> None:
        self._status_filter = filt
        self._status_var.set(filt)
        if filt == F_ALL:
            self._errors_only = False
            self._errors_var.set(False)
        if filt == F_LATENCY:
            self._sort = ("ping", True)
            self._update_sort_indicator()
        if self._current_view != "devices":
            self._show_view("devices")
        self._save_ui_state()
        self._refresh_now()

    def _reset_filters(self) -> None:
        self._cat_filter.clear()
        self._status_filter = F_ALL
        self._status_var.set(F_ALL)
        self._errors_only = False
        self._errors_var.set(False)
        self.search_entry.delete(0, "end")
        self._search = ""
        self.focus_set()  # lets the placeholder text come back
        self._sort = None
        self._update_sort_indicator()
        self._save_ui_state()
        self._refresh_now()

    def _on_sort_clicked(self, col: str) -> None:
        if self._sort and self._sort[0] == col:
            if self._sort[1]:
                self._sort = None  # third click: back to "problems first"
            else:
                self._sort = (col, True)
        else:
            self._sort = (col, False)
        self._update_sort_indicator()
        self._save_ui_state()
        self._refresh_now()

    def _update_sort_indicator(self) -> None:
        if self._sort is None:
            self.table.set_sort_indicator(None, False)
        else:
            self.table.set_sort_indicator(self._sort[0], self._sort[1])

    def _toggle_selected(self, ip: str) -> None:
        if ip in self._selected:
            self._selected.discard(ip)
        else:
            self._selected.add(ip)
        self._refresh_selection_bar()
        self._refresh_footer(len(self.table.keys))
        self.table.refresh()

    def _toggle_all_visible(self) -> None:
        keys = self.table.keys
        if keys and all(k in self._selected for k in keys):
            self._selected.difference_update(keys)
        else:
            self._selected.update(keys)
        self._refresh_selection_bar()
        self._refresh_footer(len(keys))
        self.table.refresh()

    def _clear_selection(self) -> None:
        self._selected.clear()
        self._refresh_selection_bar()
        self._refresh_footer(len(self.table.keys))
        self.table.refresh()
        self.status_label.configure(text="Seçim ləğv edildi")

    def _open_category_menu(self) -> None:
        menu = tk.Menu(self, tearoff=0)
        menu.add_command(label="Hamısı (filtri təmizlə)", command=lambda: self._on_category_clicked("__all__"))
        menu.add_separator()
        menu._vars = []
        for cat in self._all_categories:
            var = tk.BooleanVar(value=cat in self._cat_filter)
            menu._vars.append(var)
            menu.add_checkbutton(label=f"{category_icon(cat)} {cat}", variable=var,
                                 command=lambda c=cat: self._on_category_clicked(c))
        x = self.category_button.winfo_rootx()
        y = self.category_button.winfo_rooty() + self.category_button.winfo_height()
        try:
            menu.tk_popup(x, y)
        finally:
            menu.grab_release()

    # ------------------------------------------------------------------ #
    # Checks
    # ------------------------------------------------------------------ #
    def _start_check(self, devices: List[Device], label: str) -> None:
        if self._net_down:
            messagebox.showwarning(APP_NAME, "Bu kompüterin şəbəkə bağlantısı yoxdur - yoxlama aparılmadı.\n\n"
                                             f"Səbəb: {self._net_reason}\n\nBağlantı qayıdanda monitorinq avtomatik davam edəcək.")
            return
        if self._is_checking:
            self.status_label.configure(text="Yoxlama artıq gedir…")
            return
        if not devices:
            messagebox.showinfo(APP_NAME, "Yoxlanılacaq cihaz yoxdur.")
            return
        self._start_manual_check(devices, label)
        self.status_label.configure(text=f"{len(devices)} cihaz yoxlanılır…")
        self._update_progress()

    def _on_check_all(self) -> None:
        self._reload_devices(force=True)
        self._warn_about_duplicate_ips()
        self._start_check([d for d in self._devices.values() if d.is_active], "Manual - hamisi")

    def _on_check_filtered(self) -> None:
        self._reload_devices()
        devices = [self._devices[ip] for ip in self._visible_ips() if self._devices[ip].is_active]
        self._start_check(devices, "Manual - filtr")

    def _on_check_selected(self) -> None:
        """Ping the ticked devices - also deactivated ones (deliberate choice)."""
        devices = [self._devices[ip] for ip in self._selected if ip in self._devices]
        self._start_check(devices, "Manual - secilmis")

    # ------------------------------------------------------------------ #
    # Context menu & row actions
    # ------------------------------------------------------------------ #
    def _build_context_menu(self) -> None:
        m = tk.Menu(self, tearoff=0)
        m.add_command(label="Detallar", command=lambda: self._open_details(self._ctx_ip))
        m.add_command(label="Ping -t (CMD)", command=lambda: self._launch_cmd(f"ping -t {self._ctx_ip}"))
        m.add_command(label="Traceroute (CMD)", command=lambda: self._launch_cmd(f"tracert -d {self._ctx_ip}"))
        m.add_command(label="CMD aç", command=lambda: self._launch_cmd(None))
        m.add_separator()
        m.add_command(label="IP kopyala", command=lambda: self._copy(self._ctx_ip))
        m.add_command(label="Adı kopyala", command=lambda: self._copy(self._display_name(self._devices[self._ctx_ip])))
        m.add_separator()
        m.add_command(label="Redaktə et", command=lambda: self._edit_device(self._ctx_ip))
        m.add_command(label="Deaktiv et (texniki iş)", command=lambda: self._toggle_device_active(self._ctx_ip))
        self._ctx_toggle_index = m.index("end")
        m.add_command(label="Kəsilmələri unut (qeyri-stabil statusunu sıfırla)",
                      command=lambda: self._reset_drops([self._ctx_ip]))
        m.add_separator()
        m.add_command(label="Sil", command=lambda: self._delete_device(self._ctx_ip))
        self.context_menu = m
        self._ctx_ip = ""

    def _show_context_menu(self, ip: str, x: int, y: int) -> None:
        if ip not in self._devices:
            return
        self._ctx_ip = ip
        label = "Aktiv et" if not self._devices[ip].is_active else "Deaktiv et (texniki iş)"
        self.context_menu.entryconfigure(self._ctx_toggle_index, label=label)
        try:
            self.context_menu.tk_popup(x, y)
        finally:
            self.context_menu.grab_release()

    def _copy(self, text: str) -> None:
        self.clipboard_clear()
        self.clipboard_append(text)
        self.status_label.configure(text=f"Kopyalandı: {text}")

    def _launch_cmd(self, command: Optional[str]) -> None:
        if not IS_WINDOWS:
            messagebox.showinfo(APP_NAME, "CMD pəncərəsi yalnız Windows-da açılır.")
            return
        try:
            args = ["cmd.exe"] if command is None else ["cmd.exe", "/k", command]
            subprocess.Popen(args, creationflags=subprocess.CREATE_NEW_CONSOLE)
        except OSError as exc:
            messagebox.showerror(APP_NAME, f"CMD açıla bilmədi:\n{exc}")

    def _open_details(self, ip: str) -> None:
        if ip in self._devices:
            self.table.set_focus(ip)
            self.details.show(ip)

    # ------------------------------------------------------------------ #
    # Device dialogs (add / edit / delete / (de)activate) - same rules as v2.x
    # ------------------------------------------------------------------ #
    def _device_form(self, title: str, ip: str = "", name: str = "", category: Optional[str] = None,
                     on_save: Optional[Callable[[List[str], str, str, ctk.CTkToplevel], None]] = None,
                     allow_range: bool = False, lock_ip: bool = False,
                     categories: Optional[List[str]] = None, name_label: str = "Ad / Yer (YER):",
                     name_hint: str = "Anbar-AP-1 (boş qalsa ad avtomatik tapılır)",
                     fixed_ips: Optional[List[str]] = None) -> ctk.CTkToplevel:
        """Shared add / edit form. ``on_save`` gets the list of IPs typed
        (one IP, or every IP of a range when ``allow_range``). With
        ``fixed_ips`` the IP box only shows those (read-only) and they are
        what ``on_save`` gets - used for bulk actions on ticked rows."""
        if fixed_ips:
            lock_ip = True
            allow_range = False
            ip = (", ".join(fixed_ips) if len(fixed_ips) <= 3
                  else f"{fixed_ips[0]}, {fixed_ips[1]} … {fixed_ips[-1]}  ({len(fixed_ips)} IP seçilib)")
        dialog = ctk.CTkToplevel(self)
        dialog.title(title)
        dialog.geometry("420x400" if allow_range else "400x350")
        dialog.configure(fg_color=V3_PANEL)
        dialog.attributes("-topmost", True)
        dialog.transient(self)
        try:
            dialog.grab_set()
        except tk.TclError:
            pass
        ip_label = "IP ünvanı və ya aralıq:" if allow_range else "IP ünvanı:"
        ctk.CTkLabel(dialog, text=ip_label, anchor="w").pack(fill="x", padx=20, pady=(20, 4))
        ip_entry = ctk.CTkEntry(dialog, placeholder_text="192.168.24.1-50" if allow_range else "192.168.30.22")
        ip_entry.pack(fill="x", padx=20)
        if ip:
            ip_entry.insert(0, ip)
        if allow_range:
            ctk.CTkLabel(dialog, text="Bir IP: 192.168.24.7   ·   Aralıq: 192.168.24.1-50 (hamısı eyni ad və kateqoriya ilə)",
                         text_color=V3_TEXT_MUTED, anchor="w", font=ctk.CTkFont(size=11)).pack(fill="x", padx=20)
        if lock_ip:
            ip_entry.configure(state="disabled")
        ctk.CTkLabel(dialog, text=name_label, anchor="w").pack(fill="x", padx=20, pady=(14, 4))
        name_entry = ctk.CTkEntry(dialog, placeholder_text=name_hint)
        name_entry.pack(fill="x", padx=20)
        if name and name != UNKNOWN_LOCATION:
            name_entry.insert(0, name)
        (name_entry if lock_ip else ip_entry).focus_set()
        ctk.CTkLabel(dialog, text="Kateqoriya:", anchor="w").pack(fill="x", padx=20, pady=(14, 4))
        values = categories or self._get_all_known_categories()
        cat_var = tk.StringVar(value=category if category in values else values[0])
        ctk.CTkOptionMenu(dialog, values=values, variable=cat_var).pack(fill="x", padx=20)

        def save() -> None:
            if fixed_ips:
                if on_save is not None:
                    on_save(list(fixed_ips), name_entry.get().strip(), cat_var.get().strip(), dialog)
                return
            ip_value = ip if lock_ip else ip_entry.get().strip()
            if allow_range:
                try:
                    ips = expand_ip_input(ip_value)
                except DeviceWriteError as exc:
                    messagebox.showerror(APP_NAME, str(exc), parent=dialog)
                    return
            else:
                try:
                    ipaddress.ip_address(ip_value)
                except ValueError:
                    messagebox.showerror(APP_NAME, "Düzgün IP ünvanı daxil edin.", parent=dialog)
                    return
                ips = [ip_value]
            if on_save is not None:
                on_save(ips, name_entry.get().strip(), cat_var.get().strip(), dialog)

        primary_button(dialog, "Yadda saxla", save).pack(pady=20)
        dialog.bind("<Return>", lambda e: save())
        return dialog

    def _open_add_device_dialog(self) -> None:
        def on_save(ips: List[str], name: str, cat: str, dialog: ctk.CTkToplevel) -> None:
            self._save_ip_entries(ips, name, cat, dialog, what="cihaz")

        self._device_form("Yeni cihaz əlavə et", on_save=on_save, allow_range=True)

    def _save_ip_entries(self, ips: List[str], name: str, cat: str, dialog: ctk.CTkToplevel,
                         what: str) -> bool:
        """Add one IP or a whole range to Devices.csv (shared by devices and reserved IPs).

        Asks first when more than one IP is involved, or when some IPs are
        reserved/free (they get converted) or already devices (skipped).
        Returns True if the file was changed.
        """
        self._reload_devices(force=True)
        existing = [ip for ip in ips if ip in self._devices]
        convert = [ip for ip in ips if ip in self._placeholders]
        new = [ip for ip in ips if ip not in self._devices and ip not in self._placeholders]
        if not new and not convert:
            shown = ", ".join(existing[:10]) + (" ..." if len(existing) > 10 else "")
            messagebox.showerror(APP_NAME, f"Bu IP-lər artıq cihaz kimi var:\n{shown}", parent=dialog)
            return False
        if len(ips) > 1 or convert or existing:
            span = ips[0] if len(ips) == 1 else f"{ips[0]} – {ips[-1]} ({len(ips)} IP)"
            lines = [f"IP: {span}", f"Kateqoriya: {cat}", f"Ad / qeyd: {name or '(boş)'}", ""]
            if new:
                lines.append(f"Yeni əlavə olunacaq: {len(new)}")
            if convert:
                kinds = sorted({self._placeholders[ip].category for ip in convert})
                lines.append(f"{' / '.join(kinds)} siyahısından keçiriləcək: {len(convert)}")
            if existing:
                lines.append(f"Artıq cihaz kimi var - toxunulmayacaq: {len(existing)}")
            if not messagebox.askyesno(APP_NAME, "\n".join(lines) + "\n\nDavam edilsin?", parent=dialog):
                return False
        try:
            added, converted, skipped = add_devices(CSV_FILE_PATH, ips, name, cat)
        except DeviceWriteError as exc:
            messagebox.showerror(APP_NAME, str(exc), parent=dialog)
            return False
        dialog.destroy()
        self._reload_devices(force=True)
        parts = []
        if added:
            parts.append(f"{len(added)} {what} əlavə olundu")
        if converted:
            parts.append(f"{len(converted)} IP {cat} kateqoriyasına keçirildi")
        if skipped:
            parts.append(f"{len(skipped)} IP artıq var idi")
        self.status_label.configure(text=" · ".join(parts) or "Dəyişiklik olmadı")
        return bool(added or converted)

    def _convert_placeholder(self, ip: str) -> None:
        """Turn a reserved / free IP into a real (monitored) device."""
        p = self._placeholders.get(ip)
        if p is None:
            return

        def on_save(ips: List[str], name: str, cat: str, dialog: ctk.CTkToplevel) -> None:
            try:
                add_devices(CSV_FILE_PATH, ips, name, cat)
            except DeviceWriteError as exc:
                messagebox.showerror(APP_NAME, str(exc), parent=dialog)
                return
            dialog.destroy()
            self._reload_devices(force=True)
            self.status_label.configure(text=f"{ip} cihaz kimi əlavə olundu ({cat}) - monitorinq başladı")

        self._device_form(f"{ip} - cihaza çevir", ip, p.location, None, on_save, lock_ip=True)

    def _edit_device(self, ip: str) -> None:
        d = self._devices.get(ip)
        if d is None:
            return

        def on_save(ips: List[str], name: str, cat: str, dialog: ctk.CTkToplevel) -> None:
            new_ip = ips[0]
            try:
                update_device(CSV_FILE_PATH, ip, new_ip, name, cat)
            except DeviceWriteError as exc:
                messagebox.showerror(APP_NAME, str(exc), parent=dialog)
                return
            dialog.destroy()
            if new_ip != ip:
                self._model.rename(ip, new_ip)
                self._store.rename_ip(ip, new_ip)
                if ip in self._selected:
                    self._selected.discard(ip)
                    self._selected.add(new_ip)
                if self.details.ip == ip:
                    self.details.ip = new_ip
            self._reload_devices(force=True)
            self.status_label.configure(text=f"{ip} yeniləndi")

        self._device_form("Cihazı redaktə et", d.ip, d.location, d.category, on_save)

    def _open_add_placeholder_dialog(self) -> None:
        def on_save(ips: List[str], note: str, kind: str, dialog: ctk.CTkToplevel) -> None:
            self._save_ip_entries(ips, note, kind, dialog, what="IP")

        self._device_form("Rezerv / boş IP əlavə et", on_save=on_save, allow_range=True,
                          categories=list(PLACEHOLDER_CATEGORIES), name_label="Qeyd (nə üçün saxlanılır):",
                          name_hint="məs. Yeni anbar kameraları üçün")

    def _edit_placeholder(self, ip: str) -> None:
        p = self._placeholders.get(ip)
        if p is None:
            return

        def on_save(ips: List[str], note: str, kind: str, dialog: ctk.CTkToplevel) -> None:
            new_ip = ips[0]
            if new_ip != ip and (new_ip in self._devices or new_ip in self._placeholders):
                messagebox.showerror(APP_NAME, f"{new_ip} artıq Devices.csv-də var.", parent=dialog)
                return
            try:
                update_device(CSV_FILE_PATH, ip, new_ip, note, kind)
            except DeviceWriteError as exc:
                messagebox.showerror(APP_NAME, str(exc), parent=dialog)
                return
            dialog.destroy()
            self._reload_devices(force=True)
            self.status_label.configure(text=f"{new_ip} yeniləndi")

        self._device_form("Rezerv / boş IP - redaktə", ip, p.location, p.category, on_save,
                          categories=list(PLACEHOLDER_CATEGORIES), name_label="Qeyd (nə üçün saxlanılır):",
                          name_hint="məs. Yeni anbar kameraları üçün")

    def _open_bulk_form(self, ips: List[str], note: str, kind: Optional[str], devices: bool,
                        on_done: Optional[Callable[[], None]] = None) -> None:
        """Ticked reserved / free IPs -> monitored devices (``devices``) or another placeholder kind."""
        def on_save(chosen: List[str], name: str, cat: str, dialog: ctk.CTkToplevel) -> None:
            if self._save_ip_entries(chosen, name, cat, dialog, what="cihaz" if devices else "IP") and on_done:
                on_done()

        if devices:
            self._device_form("Monitorinqə əlavə et", name=note, on_save=on_save, fixed_ips=ips)
        else:
            self._device_form(f"{kind} siyahısına keçir", name=note, category=kind, on_save=on_save, fixed_ips=ips,
                              categories=list(PLACEHOLDER_CATEGORIES), name_label="Qeyd (nə üçün saxlanılır):",
                              name_hint="məs. Yeni anbar kameraları üçün")

    def _delete_placeholders(self, ips: List[str]) -> bool:
        """Delete many reserved / free IPs at once (one save, one backup)."""
        if not ips:
            return False
        shown = ", ".join(ips[:8]) + (" …" if len(ips) > 8 else "")
        if not messagebox.askyesno(APP_NAME, f"{len(ips)} IP siyahıdan silinsin?\n\n{shown}\n\n"
                                             "Faylın ehtiyat nüsxəsi backups/ qovluğunda saxlanılır."):
            return False
        try:
            removed = delete_devices(CSV_FILE_PATH, [ip for ip in ips if ip in self._placeholders])
        except DeviceWriteError as exc:
            messagebox.showerror(APP_NAME, str(exc))
            return False
        self._reload_devices(force=True)
        self.status_label.configure(text=f"{len(removed)} IP siyahıdan silindi")
        return True

    def _delete_placeholder(self, ip: str) -> None:
        p = self._placeholders.get(ip)
        if p is None:
            return
        if not messagebox.askyesno(APP_NAME, f"{ip} ({p.category}) siyahıdan silinsin?\n\n"
                                             "Faylın ehtiyat nüsxəsi backups/ qovluğunda saxlanılır."):
            return
        try:
            delete_device(CSV_FILE_PATH, ip)
        except DeviceWriteError as exc:
            messagebox.showerror(APP_NAME, str(exc))
            return
        self._reload_devices(force=True)
        self.status_label.configure(text=f"{ip} siyahıdan silindi")

    def _delete_device(self, ip: str) -> None:
        d = self._devices.get(ip)
        if d is None:
            return
        if not messagebox.askyesno(APP_NAME, f"{d.ip} ({self._display_name(d)}) Devices.csv-dən silinsin?\n\n"
                                             "Faylın ehtiyat nüsxəsi backups/ qovluğunda saxlanılır."):
            return
        try:
            delete_device(CSV_FILE_PATH, ip)
        except DeviceWriteError as exc:
            messagebox.showerror(APP_NAME, str(exc))
            return
        self._selected.discard(ip)
        if self.details.ip == ip:
            self.details.hide()
        self._reload_devices(force=True)
        self.status_label.configure(text=f"{ip} silindi")

    def _toggle_device_active(self, ip: str) -> None:
        d = self._devices.get(ip)
        if d is None:
            return
        new_state = not d.is_active
        try:
            set_device_active(CSV_FILE_PATH, ip, new_state)
        except DeviceWriteError as exc:
            messagebox.showerror(APP_NAME, str(exc))
            return
        self._event(d, EV_ACTIVE if new_state else EV_INACTIVE)
        self._reload_devices(force=True)
        self.status_label.configure(
            text=f"{ip} yenidən aktivdir" if new_state
            else f"{ip} deaktiv edildi (texniki iş): ping atılmır, bildiriş gəlmir")

    def _open_add_category_dialog(self) -> None:
        dialog = ctk.CTkToplevel(self)
        dialog.title("Yeni kateqoriya")
        dialog.geometry("340x170")
        dialog.configure(fg_color=V3_PANEL)
        dialog.attributes("-topmost", True)
        try:
            dialog.grab_set()
        except tk.TclError:
            pass
        ctk.CTkLabel(dialog, text="Kateqoriya adı:", anchor="w").pack(fill="x", padx=20, pady=(20, 4))
        entry = ctk.CTkEntry(dialog, placeholder_text="məs. Router")
        entry.pack(fill="x", padx=20)
        entry.focus_set()

        def save() -> None:
            name = entry.get().strip()
            if not name:
                messagebox.showerror(APP_NAME, "Kateqoriya adı boş ola bilməz.", parent=dialog)
                return
            if name in self._all_categories:
                messagebox.showerror(APP_NAME, f"'{name}' artıq mövcuddur.", parent=dialog)
                return
            category_store.add_custom_category(name)
            dialog.destroy()
            self._reload_categories()

        primary_button(dialog, "Əlavə et", save).pack(pady=16)
        dialog.bind("<Return>", lambda e: save())

    def _reload_categories(self) -> None:
        self._all_categories = self._get_all_known_categories()
        self._csv_reader = CSVReader(known_categories=frozenset(self._known_category_names()))
        if not self._sidebar_collapsed:
            self._build_category_rows()
        self._reload_devices(force=True)
        self._on_rules_changed()

    # ------------------------------------------------------------------ #
    # Export
    # ------------------------------------------------------------------ #
    def _open_export_menu(self) -> None:
        menu = tk.Menu(self, tearoff=0)
        visible = self.table.keys
        menu.add_command(label=f"Görünən cihazlar - filtr nəticəsi ({len(visible)}) → CSV",
                         command=lambda: self._export(visible, "filtr"))
        menu.add_command(label=f"Bütün cihazlar ({len(self._devices)}) → CSV",
                         command=lambda: self._export(list(self._devices), "hamisi"))
        sel = [ip for ip in self._devices if ip in self._selected]
        menu.add_command(label=f"Seçilən cihazlar ({len(sel)}) → CSV",
                         command=lambda: self._export(sel, "secilmis"),
                         state="normal" if sel else "disabled")
        x = self.export_button.winfo_rootx()
        y = self.export_button.winfo_rooty() + self.export_button.winfo_height()
        try:
            menu.tk_popup(x, y)
        finally:
            menu.grab_release()

    def _export(self, ips: List[str], scope: str) -> None:
        if not ips:
            messagebox.showinfo(APP_NAME, "Export ediləcək cihaz yoxdur.")
            return
        default = f"NetMon_cihazlar_{scope}_{_dt.datetime.now():%Y%m%d_%H%M}.csv"
        path = filedialog.asksaveasfilename(parent=self, defaultextension=".csv", initialfile=default,
                                            filetypes=[("CSV", "*.csv")])
        if not path:
            return
        try:
            self.export_devices_csv(ips, path)
        except OSError as exc:
            messagebox.showerror(APP_NAME, f"Fayl yazıla bilmədi:\n{exc}")
            return
        self.status_label.configure(text=f"{len(ips)} cihaz export edildi: {path}")

    def export_devices_csv(self, ips: List[str], path: str) -> None:
        """Write devices to a ';' separated UTF-8 (BOM) CSV - opens directly in Excel."""
        with open(path, "w", encoding="utf-8-sig", newline="") as handle:
            w = csv.writer(handle, delimiter=";")
            w.writerow(["Cihaz", "IP", "Kateqoriya", "Status", "Ping (ms)", "Paket itkisi",
                        "Uğursuz yoxlama % (son 30)", "Son yoxlama", "Offline müddəti", "Aktiv"])
            for ip in ips:
                d = self._devices.get(ip)
                if d is None:
                    continue
                v = self._view(ip)
                fails = [s for s in v.samples]
                fail_pct = f"{100 * sum(1 for s in fails if not s.ok) / len(fails):.0f}" if fails else ""
                ping = f"{v.last.ms:.0f}" if v.last and v.last.ok and v.last.ms is not None else ""
                down = format_duration(time.time() - v.offline_since) if v.offline_since else ""
                w.writerow([self._display_name(d), d.ip, d.category, self._status_text(ip, v), ping,
                            self._loss_cell(ip, v)[0], fail_pct,
                            _dt.datetime.fromtimestamp(v.last.ts).strftime("%Y-%m-%d %H:%M:%S") if v.last else "",
                            down, "Bəli" if d.is_active else "Xeyr"])

    # ------------------------------------------------------------------ #
    # Night mode switch
    # ------------------------------------------------------------------ #
    # ------------------------------------------------------------------ #
    # "Texniki iş" (maintenance) mode - v3.3
    # ------------------------------------------------------------------ #
    def _update_maint_button(self) -> None:
        window = self._maint
        state = (window.until if window is not None and window.active() else None)
        if state == getattr(self, "_maint_button_state", "unset"):
            return                       # nothing changed - don't redraw every second
        self._maint_button_state = state
        if state is not None:
            until_text = _dt.datetime.fromtimestamp(window.until).strftime("%H:%M")
            self.maint_button.configure(text=f"🛠 Texniki iş: {until_text}-ə qədər · Bitir", width=230,
                                        fg_color=V3_UNSTABLE, text_color="#111111", hover_color="#D97706")
        else:
            self.maint_button.configure(text="🛠 Texniki iş", width=120, fg_color="transparent",
                                        text_color=V3_TEXT, hover_color=V3_BORDER)

    def _on_maint_button(self) -> None:
        window = self._maint
        if window is not None and window.active():
            if messagebox.askyesno(APP_NAME, f"Texniki iş bitirilsin? ({window.describe()})\n\n"
                                             "Cihazlar bir dəfə yoxlanılacaq və nəticə telefona göndəriləcək."):
                self._maint_stop("proqramdan")
                self._update_maint_button()
            return
        self._open_maint_dialog()

    def _open_maint_dialog(self) -> None:
        from maintenance import split_filters

        dialog = ctk.CTkToplevel(self)
        dialog.title("Texniki iş rejimi")
        dialog.geometry("440x330")
        dialog.configure(fg_color=V3_PANEL)
        dialog.attributes("-topmost", True)
        dialog.transient(self)
        try:
            dialog.grab_set()
        except tk.TclError:
            pass
        ctk.CTkLabel(dialog, text="Kabel / avadanlıq işi zamanı həmin cihazlar üçün bildiriş gəlmir,\n"
                                  "iş bitəndə yaranan kəsilmələr 'qeyri-stabil' sayılmır.",
                     justify="left", anchor="w", text_color=V3_TEXT_MUTED).pack(fill="x", padx=20, pady=(16, 8))
        ctk.CTkLabel(dialog, text="Müddət:", anchor="w").pack(fill="x", padx=20, pady=(6, 4))
        durations = {"15 dəqiqə": 15, "30 dəqiqə": 30, "1 saat": 60, "2 saat": 120, "4 saat": 240, "8 saat": 480}
        dur_var = tk.StringVar(value="1 saat")
        ctk.CTkOptionMenu(dialog, values=list(durations), variable=dur_var).pack(fill="x", padx=20)
        ctk.CTkLabel(dialog, text="Hansı cihazlar (boş = hamısı):", anchor="w").pack(fill="x", padx=20, pady=(12, 4))
        entry = ctk.CTkEntry(dialog, placeholder_text="məs. ANBAR  və ya  192.168.30.  (bir neçəsi: vergüllə)")
        entry.pack(fill="x", padx=20)
        if self._selected:
            entry.insert(0, ", ".join(sorted(self._selected, key=ip_sort_key)))

        def start() -> None:
            ok, message = self._maint_start(durations.get(dur_var.get(), 60), split_filters(entry.get()), "proqram")
            if not ok:
                messagebox.showerror(APP_NAME, message, parent=dialog)
                return
            dialog.destroy()
            self._maint_push(message)
            self._update_maint_button()
            self.status_label.configure(text=message.splitlines()[0])

        primary_button(dialog, "Başlat", start).pack(pady=18)
        dialog.bind("<Return>", lambda e: start())

    def _reset_drops(self, ips: List[str]) -> None:
        """Forget all past drops of the given devices (e.g. after unplanned cable work)."""
        ips = [ip for ip in ips if ip in self._devices]
        if not ips:
            return
        shown = ", ".join(ips[:6]) + (" …" if len(ips) > 6 else "")
        if not messagebox.askyesno(APP_NAME, f"{len(ips)} cihazın keçmiş kəsilmələri unudulsun?\n{shown}\n\n"
                                             "Qeyri-stabil statusu və itki testi nəticəsi sıfırlanır. Hazırda "
                                             "cavab verməyən cihazın son kəsilməsi saxlanılır."):
            return
        for ip in ips:
            self._forget_drops(ip, 0.0)
        self._update_statuses(ips)
        self._refresh_now()
        self.status_label.configure(text=f"{len(ips)} cihazın kəsilmələri unuduldu")

    def _update_quiet_switch_text(self) -> None:
        self.quiet_switch.configure(text=f"🌙 Gecə rejimi ({rc.get('QUIET_HOURS_START')}–{rc.get('QUIET_HOURS_END')})")

    def _on_quiet_switch_toggled(self) -> None:
        enabled = bool(self._quiet_var.get())
        try:
            self._set_quiet_enabled(enabled)
        except Exception as exc:  # noqa: BLE001
            log_app_error("Night mode switch failed", exc)
        allowed = " və ".join(rc.get("QUIET_HOURS_ALLOWED_CATEGORIES"))
        if enabled:
            text = (f"🌙 Gecə rejimi açıqdır: {rc.get('QUIET_HOURS_START')}–{rc.get('QUIET_HOURS_END')} arası "
                    f"telefona yalnız {allowed} bildirişləri gəlir")
        else:
            text = "Gecə rejimi bağlıdır: bütün bildirişlər həmişə gəlir"
        self.status_label.configure(text=text)
        settings_view = self._views.get("settings")
        if settings_view is not None and hasattr(settings_view, "sync_quiet"):
            settings_view.sync_quiet()

    # ------------------------------------------------------------------ #
    # Offline popup + beep
    # ------------------------------------------------------------------ #
    def _show_offline_alert(self, devices: List[Device]) -> None:
        """Show newly offline devices in ONE alert window (main thread).

        If the window is already open, the new devices are ADDED to it -
        a whole subnet dropping never opens dozens of windows (that froze
        the PC when 200+ devices dropped at once). Long lists are
        shortened; the full list is always in the table.
        """
        if not devices:
            return
        self._play_alert_sound()
        known = {d.ip: d for d in getattr(self, "_alert_devices", [])}
        popup = getattr(self, "_alert_popup", None)
        try:
            alive = popup is not None and popup.winfo_exists()
        except tk.TclError:
            alive = False
        if not alive:
            known = {}
        for d in devices:
            known[d.ip] = d
        self._alert_devices = list(known.values())

        if not alive:
            popup = ctk.CTkToplevel(self)
            popup.title(f"{APP_NAME} - Xəbərdarlıq")
            try:
                x = self.winfo_rootx() + max(0, (self.winfo_width() - 480) // 2)
                y = self.winfo_rooty() + max(0, (self.winfo_height() - 400) // 3)
                popup.geometry(f"480x400+{x}+{y}")
            except tk.TclError:
                popup.geometry("480x400")
            popup.configure(fg_color=V3_PANEL)
            popup.attributes("-topmost", True)
            self._alert_title = ctk.CTkLabel(popup, text="", anchor="w", justify="left", text_color=V3_OFFLINE,
                                             font=ctk.CTkFont(family=self._font_family, size=16, weight="bold"))
            self._alert_title.pack(padx=16, pady=(16, 6), anchor="w", fill="x")
            self._alert_box = ctk.CTkTextbox(popup, fg_color=V3_TABLE, text_color=V3_TEXT, wrap="none")
            self._alert_box.pack(fill="both", expand=True, padx=16, pady=6)
            buttons = ctk.CTkFrame(popup, fg_color="transparent")
            buttons.pack(pady=12)
            primary_button(buttons, "Offline cihazları göstər", lambda: self._show_offline_in_table(), width=190).pack(side="left", padx=6)
            outline_button(buttons, "Bağla", popup.destroy, width=100).pack(side="left", padx=6)
            self._alert_popup = popup
            self._alert_close_job = None

        all_devices = self._alert_devices
        mass = len(all_devices) >= MASS_OUTAGE_DEVICES
        title = f"⚠ {len(all_devices)} cihaz OFFLINE oldu"
        if mass:
            title = f"⚠ KÜTLƏVİ KƏSİLMƏ: {len(all_devices)} cihaz\nÇox güman şəbəkə (uplink / switch) problemidir"
        self._alert_title.configure(text=title)
        lines: List[str] = []
        if mass:
            lines += self.subnet_summary(all_devices) + [""]
        shown = all_devices[:100]
        lines += [f"•  {d.ip}   {self._display_name(d)}   ({d.category})" for d in shown]
        if len(all_devices) > len(shown):
            lines.append(f"... və daha {len(all_devices) - len(shown)} cihaz (cədvəldə 'Offline' kartına basın)")
        self._alert_box.configure(state="normal")
        self._alert_box.delete("1.0", "end")
        self._alert_box.insert("1.0", "\n".join(lines))
        self._alert_box.configure(state="disabled")
        try:
            popup.lift()
        except tk.TclError:
            pass

        # Auto-close 30 s after the LAST update.
        if getattr(self, "_alert_close_job", None):
            try:
                popup.after_cancel(self._alert_close_job)
            except Exception:  # noqa: BLE001
                pass

        def safe_destroy() -> None:
            try:
                popup.destroy()
            except tk.TclError:
                pass

        self._alert_close_job = popup.after(30_000, safe_destroy)

    def _show_offline_in_table(self) -> None:
        self._show_view("devices")
        self._on_kpi_clicked(STATUS_LABELS[OFFLINE])
        try:
            self._alert_popup.destroy()
        except Exception:  # noqa: BLE001
            pass

    def _play_alert_sound(self) -> None:
        """Beep without blocking the window, at most once per ALERT_BEEP_MIN_INTERVAL_S."""
        now = time.monotonic()
        if now - getattr(self, "_last_beep", -1e9) < ALERT_BEEP_MIN_INTERVAL_S:
            return
        self._last_beep = now
        if winsound is not None:
            def beep() -> None:
                try:
                    winsound.Beep(1000, 400)
                except (RuntimeError, OSError):
                    pass
            threading.Thread(target=beep, daemon=True, name="Beep").start()
            return
        try:
            self.bell()
        except tk.TclError:
            pass

    # ------------------------------------------------------------------ #
    # Persistence & shutdown
    # ------------------------------------------------------------------ #
    def _save_ui_state(self) -> None:
        state = {
            "categories": sorted(self._cat_filter),
            "status_filter": self._status_filter,
            "errors_only": self._errors_only,
            "sort": list(self._sort) if self._sort else None,
            "sidebar_collapsed": self._sidebar_collapsed,
            "table": self.table.get_layout() if hasattr(self, "table") else {},
        }
        self._ui_state = state
        settings_store.save_ui_state(state)

    def _on_close(self) -> None:
        try:
            settings_store.save_window_geometry(self.geometry())
        except tk.TclError:
            pass
        try:
            self._save_ui_state()
        except Exception as exc:  # noqa: BLE001
            log_app_error("Saving view settings failed", exc)
        self._engine_shutdown()
        for job in list(getattr(self, "_loop_jobs", {}).values()):
            try:
                self.after_cancel(job)
            except Exception:  # noqa: BLE001
                pass
        if self.table._redraw_job is not None:
            try:
                self.table.after_cancel(self.table._redraw_job)
            except Exception:  # noqa: BLE001
                pass
        try:
            self._logger.close_session()
        finally:
            self.destroy()
