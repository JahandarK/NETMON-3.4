"""
ui_views.py
===========
The secondary screens of the v3.0 window (the device table itself lives in
gui.py):

* DashboardView   - network overview, per-category counts, problem list,
                    most drops / highest ping, 24 h outage/recovery chart
* EventsView      - status-change history (Hadisələr / Logs) + CSV export
* ReportsView     - 24 h / 7 / 30 day per-device report + monitoring coverage
* ReservedIPsView - reserved / free IP addresses (never pinged) -> "cihaza çevir"
* AutoRefreshView - the per-category Auto Refresh rules (add/edit/toggle/delete)
* SettingsView    - thresholds and times (saved to settings.json)

All data comes from the live status model and the history database - no
sample or mock data is ever shown.
"""

from __future__ import annotations

import csv
import datetime as _dt
import re
import threading
import time
import tkinter as tk
from tkinter import filedialog, messagebox
from typing import Any, Dict, List, Optional

import customtkinter as ctk

import runtime_config as rc
from config import (
    APP_AUTHOR,
    APP_NAME,
    APP_VERSION,
    AUTO_REFRESH_INTERVALS,
    DB_FILE,
    DEFAULT_AUTO_REFRESH_LABEL,
    HISTORY_LENGTH,
    PLACEHOLDER_CATEGORIES,
    V3_BG,
    V3_BORDER,
    V3_INACTIVE,
    V3_LATENCY,
    V3_OFFLINE,
    V3_ONLINE,
    V3_PANEL,
    V3_PRIMARY,
    V3_TABLE,
    V3_TEXT,
    V3_TEXT_MUTED,
    V3_UNCHECKED,
    V3_UNSTABLE,
)
from push_notifier import PushNotifier, generate_topic, is_valid_topic, normalize_topic
from monitor_engine import EV_BLIP, EV_DOWN, EV_UP, EVENT_TYPES, format_duration
from status_model import INACTIVE, OFFLINE, ONLINE, STATUS_LABELS, UNCHECKED, UNSTABLE
from ui_table import Column, DataTable

PERIODS = {"24 saat": 1, "7 gün": 7, "30 gün": 30}
EVENT_COLORS = {
    "Kəsilmə": V3_OFFLINE, "Bərpa": V3_ONLINE, "Qısa kəsilmə": V3_UNSTABLE, "Qeyri-stabil": V3_UNSTABLE,
    "Stabil": V3_ONLINE, "Yüksək ping": V3_UNSTABLE, "Ping normal": V3_ONLINE,
    "Deaktiv edildi": V3_INACTIVE, "Aktiv edildi": V3_TEXT,
    "Monitorinq dayandı": V3_OFFLINE, "Monitorinq bərpa olundu": V3_ONLINE,
}


def _title(parent: Any, app: Any, text: str, sub: str = "") -> None:
    f = app._font_family
    ctk.CTkLabel(parent, text=text, text_color=V3_TEXT, anchor="w",
                 font=ctk.CTkFont(family=f, size=20, weight="bold")).pack(fill="x", padx=18, pady=(14, 0))
    if sub:
        ctk.CTkLabel(parent, text=sub, text_color=V3_TEXT_MUTED, anchor="w", justify="left", wraplength=1000,
                     font=ctk.CTkFont(family=f, size=12)).pack(fill="x", padx=18, pady=(2, 8))


def _btn(parent: Any, text: str, command, width: int = 120, primary: bool = False) -> ctk.CTkButton:
    if primary:
        return ctk.CTkButton(parent, text=text, command=command, width=width, height=32,
                             fg_color=V3_PRIMARY, hover_color="#1D4ED8")
    return ctk.CTkButton(parent, text=text, command=command, width=width, height=32, fg_color="transparent",
                         border_width=1, border_color=V3_BORDER, text_color=V3_TEXT, hover_color=V3_BORDER)


_IP_LIKE = re.compile(r"^\s*(\d{1,3})\.(\d{1,3})\.(\d{1,3})\.(\d{1,3}|x)\s*$")


class _RowsTable(DataTable):
    """DataTable over a plain dict of rows (key -> cells)."""

    def __init__(self, master: Any, app: Any, columns: List[Column], **kw: Any) -> None:
        from gui import TABLE_COLORS

        self.rows: Dict[str, Dict[str, Any]] = {}
        self._sort_state: Optional[tuple] = None
        kw.setdefault("fit_width", True)
        super().__init__(master, columns, lambda k: self.rows.get(k, {}), colors=TABLE_COLORS,
                         scale=app._scale, font_family=app._font_family, row_height=30,
                         on_sort=self._sort_by, **kw)

    def set_rows(self, rows: Dict[str, Dict[str, Any]], order: List[str]) -> None:
        self.rows = rows
        if self._sort_state:
            col, rev = self._sort_state
            order = sorted(order, key=lambda k: self._sort_value(rows[k].get(col)), reverse=rev)
        self.set_keys(order)

    @staticmethod
    def _sort_value(cell: Any) -> Any:
        value = cell[0] if isinstance(cell, tuple) else cell
        if isinstance(value, (int, float)):
            return (0, value, "")
        text = "" if value is None else str(value)
        # IP addresses (and "192.168.25.x" subnets) sort by number:
        # 192.168.25.2 before 192.168.25.10 before 192.168.25.100.
        ip_match = _IP_LIKE.match(text)
        if ip_match:
            parts = [0 if part == "x" else int(part) for part in ip_match.groups()]
            return (-1, (parts[0] << 24) + (parts[1] << 16) + (parts[2] << 8) + parts[3], text)
        match = re.match(r"^\s*(-?\d+(?:\.\d+)?)", text)
        if match:
            return (0, float(match.group(1)), text)
        return (1, 0, text.lower())

    def _sort_by(self, col: str) -> None:
        if self._sort_state and self._sort_state[0] == col:
            self._sort_state = (col, not self._sort_state[1])
        else:
            self._sort_state = (col, False)
        self.set_sort_indicator(*self._sort_state)
        self.set_rows(self.rows, list(self.rows))


# --------------------------------------------------------------------------- #
# Dashboard
# --------------------------------------------------------------------------- #
class DashboardView(ctk.CTkFrame):
    def __init__(self, master: Any, app: Any) -> None:
        super().__init__(master, fg_color=V3_BG, corner_radius=0)
        self.app = app
        self._ticks = 0
        _title(self, app, "Dashboard", "Bütün şəbəkənin ümumi vəziyyəti (canlı məlumat + son 24 saatın tarixçəsi)")
        f = app._font_family
        self.summary = ctk.CTkLabel(self, text="", anchor="w", justify="left", text_color=V3_TEXT,
                                    font=ctk.CTkFont(family=f, size=14))
        self.summary.pack(fill="x", padx=18, pady=(0, 8))

        grid = ctk.CTkFrame(self, fg_color="transparent")
        grid.pack(fill="both", expand=True, padx=12, pady=(0, 10))
        for i in range(2):
            grid.grid_columnconfigure(i, weight=1, uniform="dash")
        for i in range(3):
            grid.grid_rowconfigure(i, weight=1)

        def box(r: int, c: int, title: str, colspan: int = 1) -> ctk.CTkFrame:
            frame = ctk.CTkFrame(grid, fg_color=V3_PANEL, corner_radius=10)
            frame.grid(row=r, column=c, columnspan=colspan, sticky="nsew", padx=6, pady=6)
            ctk.CTkLabel(frame, text=title, text_color=V3_TEXT_MUTED, anchor="w",
                         font=ctk.CTkFont(family=f, size=12, weight="bold")).pack(fill="x", padx=12, pady=(8, 4))
            return frame

        b = box(0, 0, "Kateqoriyalar üzrə")
        self.cat_table = _RowsTable(b, app, [
            Column("cat", "Kateqoriya", 150), Column("total", "Cəmi", 60, anchor="e"),
            Column("online", "Online", 70, anchor="e"), Column("offline", "Offline", 70, anchor="e"),
            Column("unstable", "Qeyri-stabil", 95, anchor="e"), Column("unchecked", "Yoxl.", 60, anchor="e"),
            Column("inactive", "Deaktiv", 70, anchor="e"),
        ], empty_text="Cihaz yoxdur")
        self.cat_table.pack(fill="both", expand=True, padx=8, pady=(0, 8))

        b = box(0, 1, "Problemli cihazlar (prioritet) - iki dəfə klik: detallar")
        self.problems = _RowsTable(b, app, [
            Column("name", "Cihaz", 150), Column("ip", "IP", 110), Column("status", "Status", 150, kind="status"),
            Column("info", "Məlumat", 200),
        ], empty_text="Problemli cihaz yoxdur ✓", on_double=self._open_device)
        self.problems.pack(fill="both", expand=True, padx=8, pady=(0, 8))

        b = box(1, 0, "Ən çox kəsilən cihazlar (24 saat, hadisələr üzrə)")
        self.drops = _RowsTable(b, app, [
            Column("name", "Cihaz", 160), Column("ip", "IP", 110), Column("downs", "Kəsilmə", 75, anchor="e"),
            Column("blips", "Qısa kəsilmə", 100, anchor="e"), Column("success", "Uğurlu yoxlama", 115, anchor="e"),
        ], empty_text="Son 24 saatda kəsilmə yoxdur", on_double=self._open_device)
        self.drops.pack(fill="both", expand=True, padx=8, pady=(0, 8))

        b = box(1, 1, "Ən yüksək ping / paket itkisi")
        self.slow = _RowsTable(b, app, [
            Column("name", "Cihaz", 160), Column("ip", "IP", 110), Column("ping", "Ping", 80, anchor="e"),
            Column("loss", "Paket itkisi", 130),
        ], empty_text="Məlumat yoxdur", on_double=self._open_device)
        self.slow.pack(fill="both", expand=True, padx=8, pady=(0, 8))

        b = box(2, 0, "Son 24 saat: kəsilmə (qırmızı) və bərpa (yaşıl) hadisələri, saat üzrə", colspan=2)
        self.chart = tk.Canvas(b, height=150, bg=V3_TABLE, highlightthickness=0)
        self.chart.pack(fill="both", expand=True, padx=8, pady=(0, 8))
        self.chart.bind("<Configure>", lambda e: self._draw_chart())
        self._chart_data: Dict = {}

    def _open_device(self, ip: str) -> None:
        if ip in self.app._devices:
            self.app._show_view("devices")
            self.app._open_details(ip)

    def on_show(self) -> None:
        self.refresh()

    def on_tick(self) -> None:
        self._ticks += 1
        if self._ticks % 15 == 0:
            self.refresh()

    def on_data_changed(self) -> None:
        pass  # live parts refresh on the 15 s timer; avoids redrawing on every result

    def refresh(self) -> None:
        app = self.app
        views = {ip: app._view(ip) for ip in app._devices}
        counts = {s: 0 for s in STATUS_LABELS}
        for v in views.values():
            counts[v.status] += 1
        active = len(app._devices) - counts[INACTIVE]
        reachable = counts[ONLINE] + counts[UNSTABLE]
        pct = f"{100 * reachable / active:.0f}%" if active else "—"
        self.summary.configure(text=(
            f"Cəmi {len(app._devices)} cihaz  ·  Online {counts[ONLINE]}  ·  Offline {counts[OFFLINE]}  ·  "
            f"Qeyri-stabil {counts[UNSTABLE]}  ·  Yoxlanılmayıb {counts[UNCHECKED]}  ·  Deaktiv {counts[INACTIVE]}"
            f"\nƏlçatan (Online + Qeyri-stabil): {reachable} / {active} aktiv cihaz ({pct})"))

        cats: Dict[str, Dict[str, int]] = {}
        for ip, d in app._devices.items():
            row = cats.setdefault(d.category_group, {s: 0 for s in STATUS_LABELS} | {"total": 0})
            row["total"] += 1
            row[views[ip].status] += 1
        rows = {}
        from gui import category_icon

        for cat, r in cats.items():
            rows[cat] = {"cat": f"{category_icon(cat)} {cat}", "total": r["total"],
                         "online": (r[ONLINE], V3_ONLINE if r[ONLINE] else V3_TEXT_MUTED),
                         "offline": (r[OFFLINE], V3_OFFLINE if r[OFFLINE] else V3_TEXT_MUTED),
                         "unstable": (r[UNSTABLE], V3_UNSTABLE if r[UNSTABLE] else V3_TEXT_MUTED),
                         "unchecked": r[UNCHECKED], "inactive": r[INACTIVE]}
        order = [c for c in app._all_categories if c in rows] + [c for c in rows if c not in app._all_categories]
        self.cat_table.set_rows(rows, order)

        from gui import STATUS_COLORS

        prob = {}
        for ip, v in views.items():
            if v.status in (OFFLINE, UNSTABLE) or v.high_latency:
                d = app._devices[ip]
                if v.status == OFFLINE:
                    info = f"offline {format_duration(time.time() - v.offline_since)}" if v.offline_since else ""
                elif v.status == UNSTABLE:
                    info = v.unstable_reason
                else:
                    info = f"yüksək ping ({v.last_ok.ms:.0f} ms)" if v.last_ok and v.last_ok.ms else "yüksək ping"
                prob[ip] = {"name": app._display_name(d), "ip": ip,
                            "status": (app._status_text(ip, v), STATUS_COLORS[v.status]), "info": info,
                            "_bar": STATUS_COLORS[v.status] if v.status in (OFFLINE, UNSTABLE) else None}
        from status_model import STATUS_ORDER

        self.problems.set_rows(prob, sorted(prob, key=lambda ip: (STATUS_ORDER[views[ip].status],
                                                                  -(time.time() - (views[ip].offline_since or time.time())))))

        since = time.time() - 86400
        totals = app._store.totals_since(since)
        counts_by_ip: Dict[str, List[int]] = {}
        for ev in app._store.events(since, kinds=[EV_DOWN, EV_BLIP], limit=20000):
            entry = counts_by_ip.setdefault(ev[2], [0, 0])
            entry[0 if ev[5] == EV_DOWN else 1] += 1
        drops = {}
        for ip, (downs, blips) in counts_by_ip.items():
            if ip not in app._devices:
                continue
            t = totals.get(ip)
            drops[ip] = {"name": app._display_name(app._devices[ip]), "ip": ip,
                         "downs": (downs, V3_OFFLINE if downs else V3_TEXT_MUTED),
                         "blips": (blips, V3_UNSTABLE if blips else V3_TEXT_MUTED),
                         "success": f"{100 * t['ok'] / t['checks']:.1f}%" if t and t["checks"] else "—",
                         "_n": downs * 1000 + blips}
        self.drops.set_rows(drops, sorted(drops, key=lambda ip: -drops[ip]["_n"])[:15])

        slow = {}
        for ip, v in views.items():
            if v.last and v.last.ok and v.last.ms is not None:
                loss_text, loss_color = app._loss_cell(ip, v)
                slow[ip] = {"name": app._display_name(app._devices[ip]), "ip": ip,
                            "ping": (f"{v.last.ms:.0f} ms", V3_UNSTABLE if v.high_latency else None),
                            "loss": (loss_text, loss_color), "_ms": v.last.ms}

        def badness(ip: str) -> tuple:
            v = views[ip]
            q = v.quality
            loss = (q.lost / q.sent) if (q and q.sent) else 0
            return (-loss, -slow[ip]["_ms"])

        self.slow.set_rows(slow, sorted(slow, key=badness)[:15])
        self._chart_data = app._store.event_counts_by_hour(time.time() - 86400, [EV_DOWN, EV_UP])
        self._draw_chart()

    def _draw_chart(self) -> None:
        c = self.chart
        c.delete("all")
        w, h = max(100, c.winfo_width()), max(60, c.winfo_height())
        pad_l, pad_b, pad_t = 30, 20, 10
        data = self._chart_data
        top = max([n for n in data.values()] + [1])
        slot = (w - pad_l - 10) / 24
        c.create_line(pad_l, h - pad_b, w - 10, h - pad_b, fill=V3_BORDER)
        c.create_text(pad_l - 6, pad_t, text=str(top), fill=V3_TEXT_MUTED, anchor="e", font=("", 8))
        start = time.time() - 86400
        for hour in range(24):
            x0 = pad_l + hour * slot
            down = data.get((hour, EV_DOWN), 0)
            up = data.get((hour, EV_UP), 0)
            bw = max(2, slot / 2 - 2)
            for i, (n, color) in enumerate(((down, V3_OFFLINE), (up, V3_ONLINE))):
                if n:
                    bh = n / top * (h - pad_b - pad_t)
                    c.create_rectangle(x0 + 1 + i * bw, h - pad_b - bh, x0 + 1 + (i + 1) * bw, h - pad_b,
                                       fill=color, width=0)
            if hour % 3 == 0:
                label = _dt.datetime.fromtimestamp(start + hour * 3600).strftime("%H:00")
                c.create_text(x0, h - 8, text=label, fill=V3_TEXT_MUTED, anchor="w", font=("", 8))
        if not data:
            c.create_text(w / 2, h / 2, text="Son 24 saatda kəsilmə/bərpa hadisəsi yoxdur",
                          fill=V3_TEXT_MUTED)


# --------------------------------------------------------------------------- #
# Events
# --------------------------------------------------------------------------- #
class EventsView(ctk.CTkFrame):
    def __init__(self, master: Any, app: Any) -> None:
        super().__init__(master, fg_color=V3_BG, corner_radius=0)
        self.app = app
        self._ticks = 0
        _title(self, app, "Hadisələr / Logs",
               "Status dəyişiklikləri (hər yoxlamada təkrar yazılmır). Ətraflı ping logları: logs/ qovluğu.")
        bar = ctk.CTkFrame(self, fg_color="transparent")
        bar.pack(fill="x", padx=18, pady=(0, 6))
        self.period = tk.StringVar(value="24 saat")
        ctk.CTkOptionMenu(bar, values=list(PERIODS), variable=self.period, width=110,
                          command=lambda _v: self.refresh()).pack(side="left", padx=(0, 8))
        self.kind = tk.StringVar(value="Bütün hadisələr")
        ctk.CTkOptionMenu(bar, values=["Bütün hadisələr", *EVENT_TYPES], variable=self.kind, width=160,
                          command=lambda _v: self.refresh()).pack(side="left", padx=(0, 8))
        self.search = tk.StringVar(value="")
        self.search.trace_add("write", lambda *a: self.refresh())
        ctk.CTkEntry(bar, textvariable=self.search, placeholder_text="Cihaz, IP axtar...", width=220,
                     fg_color=V3_PANEL, border_color=V3_BORDER).pack(side="left", padx=(0, 8))
        _btn(bar, "Yenilə", self.refresh, 90).pack(side="left")
        _btn(bar, "Export CSV", self._export, 110).pack(side="right")
        self.count = ctk.CTkLabel(bar, text="", text_color=V3_TEXT_MUTED)
        self.count.pack(side="right", padx=10)
        self.table = _RowsTable(self, app, [
            Column("time", "Vaxt", 140), Column("name", "Cihaz", 170), Column("ip", "IP", 120),
            Column("category", "Kateqoriya", 120), Column("kind", "Hadisə", 120),
            Column("old", "Əvvəl", 110), Column("new", "Sonra", 110), Column("detail", "Detal", 260),
        ], empty_text="Seçilmiş müddətdə hadisə yoxdur", on_double=self._open, fit_width=False)
        self.table.pack(fill="both", expand=True, padx=18, pady=(0, 12))
        self._events: List[tuple] = []

    def _open(self, key: str) -> None:
        row = self.table.rows.get(key, {})
        ip = row.get("ip")
        if ip in self.app._devices:
            self.app._show_view("devices")
            self.app._open_details(ip)

    def on_show(self) -> None:
        self.refresh()

    def on_tick(self) -> None:
        self._ticks += 1
        if self._ticks % 10 == 0:
            self.refresh()

    def refresh(self) -> None:
        days = PERIODS.get(self.period.get(), 1)
        kinds = None if self.kind.get() == "Bütün hadisələr" else [self.kind.get()]
        events = self.app._store.events(time.time() - days * 86400, kinds=kinds, limit=5000)
        q = self.search.get().strip().lower()
        if q:
            events = [e for e in events if q in f"{e[2]} {e[3]} {e[4]}".lower()]
        self._events = events
        rows, order = {}, []
        for ev in events:
            key = str(ev[0])
            _id, ts, ip, name, cat, kind, old, new, detail = ev
            rows[key] = {"time": _dt.datetime.fromtimestamp(ts).strftime("%d.%m.%Y %H:%M:%S"),
                         "name": name or "", "ip": ip or "", "category": cat or "",
                         "kind": (kind, EVENT_COLORS.get(kind)), "old": old or "", "new": new or "",
                         "detail": detail or ""}
            order.append(key)
        self.table.set_rows(rows, order)
        self.count.configure(text=f"{len(order)} hadisə")

    def _export(self) -> None:
        if not self._events:
            messagebox.showinfo(APP_NAME, "Export ediləcək hadisə yoxdur.")
            return
        path = filedialog.asksaveasfilename(parent=self, defaultextension=".csv", filetypes=[("CSV", "*.csv")],
                                            initialfile=f"NetMon_hadiseler_{_dt.datetime.now():%Y%m%d_%H%M}.csv")
        if not path:
            return
        try:
            with open(path, "w", encoding="utf-8-sig", newline="") as handle:
                w = csv.writer(handle, delimiter=";")
                w.writerow(["Vaxt", "Cihaz", "IP", "Kateqoriya", "Hadisə", "Əvvəl", "Sonra", "Detal"])
                for _id, ts, ip, name, cat, kind, old, new, detail in self._events:
                    w.writerow([_dt.datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M:%S"),
                                name, ip, cat, kind, old, new, detail])
        except OSError as exc:
            messagebox.showerror(APP_NAME, f"Fayl yazıla bilmədi:\n{exc}")
            return
        self.app.status_label.configure(text=f"{len(self._events)} hadisə export edildi")


# --------------------------------------------------------------------------- #
# Reports
# --------------------------------------------------------------------------- #
class ReportsView(ctk.CTkFrame):
    def __init__(self, master: Any, app: Any) -> None:
        super().__init__(master, fg_color=V3_BG, corner_radius=0)
        self.app = app
        _title(self, app, "Hesabatlar",
               "Cihaz üzrə nəticələr (24 saatlıq xülasə daxil). 'Uğurlu yoxlama faizi' yoxlamalar üzrə "
               "hesablanır; proqramın bağlı olduğu müddət hesablanmır və aşağıda ayrıca göstərilir.")
        bar = ctk.CTkFrame(self, fg_color="transparent")
        bar.pack(fill="x", padx=18, pady=(0, 6))
        self.period = tk.StringVar(value="24 saat")
        ctk.CTkOptionMenu(bar, values=list(PERIODS), variable=self.period, width=110,
                          command=lambda _v: self.refresh()).pack(side="left", padx=(0, 8))
        self.category = tk.StringVar(value="Bütün kateqoriyalar")
        self.cat_menu = ctk.CTkOptionMenu(bar, values=["Bütün kateqoriyalar"], variable=self.category, width=180,
                                          command=lambda _v: self.refresh())
        self.cat_menu.pack(side="left", padx=(0, 8))
        self.problems_only = tk.BooleanVar(value=False)
        ctk.CTkSwitch(bar, text="Yalnız kəsilmə olanlar", variable=self.problems_only,
                      command=self.refresh).pack(side="left", padx=8)
        _btn(bar, "Export CSV", self._export, 110).pack(side="right")
        self.coverage = ctk.CTkLabel(self, text="", text_color=V3_TEXT_MUTED, anchor="w", justify="left",
                                     font=ctk.CTkFont(family=app._font_family, size=12))
        self.coverage.pack(fill="x", padx=18, pady=(0, 6))
        self.table = _RowsTable(self, app, [
            Column("name", "Cihaz", 180), Column("ip", "IP", 120), Column("category", "Kateqoriya", 130),
            Column("status", "Hazırkı status", 140, kind="status"), Column("checks", "Yoxlama", 80, anchor="e"),
            Column("success", "Uğurlu yoxlama %", 130, anchor="e"), Column("avg", "Orta ping", 90, anchor="e"),
            Column("loss", "Paket itkisi %", 110, anchor="e"), Column("drops", "Kəsilmə (OK→xəta)", 130, anchor="e"),
        ], empty_text="Bu müddət üçün məlumat yoxdur", on_double=self._open, fit_width=False)
        self.table.pack(fill="both", expand=True, padx=18, pady=(0, 12))
        self._export_rows: List[list] = []

    def _open(self, ip: str) -> None:
        if ip in self.app._devices:
            self.app._show_view("devices")
            self.app._open_details(ip)

    def on_show(self) -> None:
        self.cat_menu.configure(values=["Bütün kateqoriyalar", *self.app._all_categories])
        self.refresh()

    def refresh(self) -> None:
        from gui import STATUS_COLORS

        app = self.app
        days = PERIODS.get(self.period.get(), 1)
        now = time.time()
        since = now - days * 86400
        totals = app._store.totals_since(since)
        cat = self.category.get()
        rows, order, export = {}, [], []
        for ip, d in app._devices.items():
            if cat != "Bütün kateqoriyalar" and d.category_group != cat and d.category != cat:
                continue
            t = totals.get(ip)
            v = app._view(ip)
            if t and t["checks"]:
                success = 100 * t["ok"] / t["checks"]
                avg = t["ms_sum"] / t["ms_n"] if t["ms_n"] else None
                loss = 100 * (t["sent"] - t["received"]) / t["sent"] if t["sent"] else None
                drops = int(t["drops"])
                checks = int(t["checks"])
            else:
                success = avg = loss = None
                drops = checks = 0
            if self.problems_only.get() and drops == 0:
                continue
            rows[ip] = {
                "name": app._display_name(d), "ip": ip, "category": d.category,
                "status": (STATUS_LABELS[v.status], STATUS_COLORS[v.status]),
                "checks": checks if checks else ("məlumat yoxdur", V3_TEXT_MUTED),
                "success": (f"{success:.1f}%", V3_OFFLINE if success < 95 else None) if success is not None else "—",
                "avg": f"{avg:.0f} ms" if avg is not None else "—",
                "loss": (f"{loss:.1f}%", V3_UNSTABLE if loss else None) if loss is not None else "—",
                "drops": (drops, V3_OFFLINE if drops else V3_TEXT_MUTED),
            }
            order.append(ip)
            export.append([app._display_name(d), ip, d.category, STATUS_LABELS[v.status], checks,
                           f"{success:.1f}" if success is not None else "",
                           f"{avg:.0f}" if avg is not None else "",
                           f"{loss:.1f}" if loss is not None else "", drops])
        order.sort(key=lambda ip: (-(rows[ip]["drops"][0]), rows[ip]["name"].lower()))
        self.table.set_rows(rows, order)
        self._export_rows = export
        covered = app._store.coverage(since, now)
        total = days * 86400
        self.coverage.configure(text=(
            f"Monitorinq əhatəsi: {format_duration(covered)} / {self.period.get()} ({100 * covered / total:.0f}%). "
            f"Qalan {format_duration(total - covered)} ərzində proqram işləmirdi və ya tarixçə hələ toplanmırdı - "
            "o müddət nə 'işləyir', nə də 'sönülü' sayılır."))

    def _export(self) -> None:
        if not self._export_rows:
            messagebox.showinfo(APP_NAME, "Export ediləcək məlumat yoxdur.")
            return
        path = filedialog.asksaveasfilename(
            parent=self, defaultextension=".csv", filetypes=[("CSV", "*.csv")],
            initialfile=f"NetMon_hesabat_{self.period.get().replace(' ', '')}_{_dt.datetime.now():%Y%m%d}.csv")
        if not path:
            return
        try:
            with open(path, "w", encoding="utf-8-sig", newline="") as handle:
                w = csv.writer(handle, delimiter=";")
                w.writerow([f"Müddət: {self.period.get()}", self.coverage.cget("text")])
                w.writerow(["Cihaz", "IP", "Kateqoriya", "Hazırkı status", "Yoxlama sayı",
                            "Uğurlu yoxlama %", "Orta ping (ms)", "Paket itkisi %", "Kəsilmə sayı"])
                w.writerows(self._export_rows)
        except OSError as exc:
            messagebox.showerror(APP_NAME, f"Fayl yazıla bilmədi:\n{exc}")
            return
        self.app.status_label.configure(text="Hesabat export edildi")


# --------------------------------------------------------------------------- #
# Reserved / free IP addresses (v3.2)
# --------------------------------------------------------------------------- #
def _ip_order(ip: str) -> tuple:
    try:
        return (0, tuple(int(part) for part in ip.split(".")))
    except ValueError:
        return (1, (ip,))


class ReservedIPsView(ctk.CTkFrame):
    """IPs kept aside for future equipment ("Rezerv") or known to be unused
    ("Boş IP"). They live in Devices.csv (TIP column) but are never pinged
    automatically, counted or alerted on.

    The user can tick rows and ping them ON DEMAND ("Yoxla") to see which
    addresses are really in use; results stay on this screen only (they
    are not devices, so nothing goes to the history database). Ticked
    rows can then be added to monitoring, moved to Rezerv / Boş IP, or
    deleted - each as ONE save of Devices.csv.
    """

    def __init__(self, master: Any, app: Any) -> None:
        super().__init__(master, fg_color=V3_BG, corner_radius=0)
        self.app = app
        self._shown_version = -1
        self._selected: set = set()
        #: ip -> (answered, avg ms, local network failure, time checked)
        self._results: Dict[str, tuple] = {}
        self._pinging: set = set()
        self._ping_running = False
        _title(self, app, "Rezerv / Boş IP",
               "Bu IP-lərə avtomatik ping atılmır, bildiriş gəlmir və statistikaya düşmür. IP-ləri seçib "
               "'Yoxla' ilə hansının istifadədə olduğunu görün, sonra monitorinqə əlavə edin və ya Rezervə keçirin.")
        bar = ctk.CTkFrame(self, fg_color="transparent")
        bar.pack(fill="x", padx=18, pady=(0, 6))
        self.kind = tk.StringVar(value="Hamısı")
        ctk.CTkOptionMenu(bar, values=["Hamısı", *PLACEHOLDER_CATEGORIES], variable=self.kind, width=130,
                          command=lambda _v: self.refresh()).pack(side="left", padx=(0, 8))
        self.search = tk.StringVar(value="")
        self.search.trace_add("write", lambda *a: self.refresh())
        ctk.CTkEntry(bar, textvariable=self.search, placeholder_text="IP və ya qeyd axtar...", width=200,
                     fg_color=V3_PANEL, border_color=V3_BORDER).pack(side="left", padx=(0, 8))
        self.ping_button = _btn(bar, "Yoxla (ping)", self._ping_clicked, 170, primary=True)
        self.ping_button.pack(side="left", padx=(0, 8))
        _btn(bar, "Cavab verənləri seç", lambda: self._select_by_result(True), 160).pack(side="left", padx=(0, 6))
        _btn(bar, "Cavab verməyənləri seç", lambda: self._select_by_result(False), 180).pack(side="left")
        _btn(bar, "+ IP əlavə et", app._open_add_placeholder_dialog, 120).pack(side="right")

        # Actions for ticked rows (shown only while something is ticked)
        self.actions = ctk.CTkFrame(self, fg_color=V3_PANEL, corner_radius=8)
        self.sel_label = ctk.CTkLabel(self.actions, text="", text_color=V3_TEXT,
                                      font=ctk.CTkFont(family=app._font_family, size=13, weight="bold"))
        self.sel_label.pack(side="left", padx=12, pady=6)
        _btn(self.actions, "Monitorinqə əlavə et", self._add_to_monitoring, 170, primary=True).pack(side="left", padx=4, pady=6)
        _btn(self.actions, "Rezervə keçir", lambda: self._move_to(PLACEHOLDER_CATEGORIES[0]), 130).pack(side="left", padx=4, pady=6)
        _btn(self.actions, "Boş IP-yə keçir", lambda: self._move_to(PLACEHOLDER_CATEGORIES[1]), 130).pack(side="left", padx=4, pady=6)
        _btn(self.actions, "Sil", self._delete_selected, 80).pack(side="left", padx=4, pady=6)
        _btn(self.actions, "Seçimi ləğv et", self._clear_selection, 120).pack(side="right", padx=8, pady=6)

        self.table = _RowsTable(self, app, [
            Column("select", "", 36, kind="check", sortable=False, hideable=False, min_width=34),
            Column("ip", "IP", 125), Column("kind", "Növ", 90), Column("ping", "Ping nəticəsi", 190),
            Column("checked", "Yoxlanılıb", 90), Column("subnet", "Şəbəkə", 105), Column("note", "Qeyd", 300),
        ], empty_text="Rezerv və ya boş IP yoxdur. '+ IP əlavə et' ilə əlavə edin (aralıq da olar: 192.168.24.1-50).",
            on_double=app._convert_placeholder, on_context=self._show_menu,
            on_toggle=self._toggle, on_toggle_all=self._toggle_all, fit_width=False)
        self.count = ctk.CTkLabel(self, text="", text_color=V3_TEXT_MUTED, anchor="w",
                                  font=ctk.CTkFont(family=app._font_family, size=12))
        self.count.pack(side="bottom", fill="x", padx=20, pady=(0, 8))
        self.table.pack(fill="both", expand=True, padx=18, pady=(0, 4))

        menu = tk.Menu(self, tearoff=0)
        menu.add_command(label="Cihaza çevir (monitorinqə əlavə et)", command=lambda: app._convert_placeholder(self._ctx_ip))
        menu.add_command(label="Redaktə et", command=lambda: app._edit_placeholder(self._ctx_ip))
        menu.add_separator()
        menu.add_command(label="IP kopyala", command=lambda: app._copy(self._ctx_ip))
        menu.add_command(label="Ping -t (CMD)", command=lambda: app._launch_cmd(f"ping -t {self._ctx_ip}"))
        menu.add_separator()
        menu.add_command(label="Sil", command=lambda: app._delete_placeholder(self._ctx_ip))
        self._menu = menu
        self._ctx_ip = ""

    # ------------------------------------------------------------------ #
    def _show_menu(self, ip: str, x: int, y: int) -> None:
        if ip not in self.app._placeholders:
            return
        self._ctx_ip = ip
        try:
            self._menu.tk_popup(x, y)
        finally:
            self._menu.grab_release()

    def _toggle(self, ip: str) -> None:
        self._selected ^= {ip}
        self.refresh()

    def _toggle_all(self) -> None:
        shown = set(self.table.keys)
        if shown and shown <= self._selected:
            self._selected -= shown
        else:
            self._selected |= shown
        self.refresh()

    def _clear_selection(self) -> None:
        self._selected.clear()
        self.refresh()

    def _select_by_result(self, answered: bool) -> None:
        """Tick every SHOWN row whose last ping answered (or did not)."""
        shown = [ip for ip in self.table.keys if ip in self._results and not self._results[ip][2]]
        picked = {ip for ip in shown if self._results[ip][0] == answered}
        if not picked:
            messagebox.showinfo(APP_NAME, "Əvvəlcə IP-ləri 'Yoxla (ping)' ilə yoxlayın." if not shown else
                                ("Cavab verən IP yoxdur." if answered else "Cavab verməyən IP yoxdur."))
            return
        self._selected = picked
        self.refresh()

    def _targets(self) -> List[str]:
        """Ticked rows that still exist, in IP order."""
        return sorted((ip for ip in self._selected if ip in self.app._placeholders), key=_ip_order)

    # ------------------------------------------------------------------ #
    # On-demand ping (worker thread; nothing is stored or alerted)
    # ------------------------------------------------------------------ #
    def _ping_clicked(self) -> None:
        if self._ping_running:
            return
        if self.app._net_down:
            messagebox.showwarning(APP_NAME, "Bu kompüterin şəbəkə bağlantısı yoxdur - nəticə yanlış olardı.\n\n"
                                             f"Səbəb: {self.app._net_reason}")
            return
        ips = self._targets() or list(self.table.keys)
        if not ips:
            messagebox.showinfo(APP_NAME, "Yoxlanılacaq IP yoxdur.")
            return
        from csv_reader import Device

        devices = [Device(ip=ip, location=self.app._placeholders[ip].location or "-") for ip in ips]
        self._ping_running = True
        self._pinging = set(ips)
        self.refresh()

        def worker() -> None:
            def handle(result) -> None:
                self.app._safe_after(self._on_result, result.device.ip, result.is_online,
                                     result.avg_ping_ms, bool(getattr(result, "local_failure", False)))
            try:
                self.app._ping_engine.check_all(devices, on_result=handle)
            finally:
                self.app._safe_after(self._on_ping_done)

        threading.Thread(target=worker, daemon=True, name="ReservedPing").start()

    def _on_result(self, ip: str, ok: bool, ms: Optional[float], local_failure: bool) -> None:
        self._results[ip] = (ok, ms, local_failure, time.time())
        self._pinging.discard(ip)
        self.refresh()

    def _on_ping_done(self) -> None:
        self._ping_running = False
        self._pinging.clear()
        self.refresh()
        answered = sum(1 for ip in self.app._placeholders if self._results.get(ip, (False,))[0])
        self.app.status_label.configure(text=f"Rezerv / boş IP yoxlandı: {answered} IP cavab verir")

    # ------------------------------------------------------------------ #
    # Bulk actions on ticked rows (one save each)
    # ------------------------------------------------------------------ #
    def _add_to_monitoring(self) -> None:
        ips = self._targets()
        if not ips:
            return
        note = self.app._placeholders[ips[0]].location if len(ips) == 1 else ""
        self.app._open_bulk_form(ips, note, None, devices=True, on_done=self._after_bulk)

    def _move_to(self, kind: str) -> None:
        ips = self._targets()
        if not ips:
            return
        notes = {self.app._placeholders[ip].location for ip in ips}
        note = notes.pop() if len(notes) == 1 else ""
        self.app._open_bulk_form(ips, note, kind, devices=False, on_done=self._after_bulk)

    def _delete_selected(self) -> None:
        ips = self._targets()
        if ips and self.app._delete_placeholders(ips):
            self._after_bulk()

    def _after_bulk(self) -> None:
        self._selected = {ip for ip in self._selected if ip in self.app._placeholders}
        self.refresh()

    # ------------------------------------------------------------------ #
    def on_show(self) -> None:
        self.refresh()

    def on_data_changed(self) -> None:
        if self._shown_version != self.app._placeholders_version:
            self.refresh()

    def _ping_cell(self, ip: str) -> tuple:
        if ip in self._pinging:
            return ("yoxlanılır…", V3_TEXT_MUTED)
        r = self._results.get(ip)
        if r is None:
            return ("—", V3_TEXT_MUTED)
        ok, ms, local_failure, _ts = r
        if local_failure:
            return ("⚠ bu PC-nin şəbəkə xətası", V3_UNSTABLE)
        if ok:
            return (f"● Cavab verir · {ms:.0f} ms" if ms is not None else "● Cavab verir", V3_ONLINE)
        return ("○ Cavab yoxdur", V3_TEXT_MUTED)

    def refresh(self) -> None:
        self._shown_version = self.app._placeholders_version
        items = self.app._placeholders
        self._selected &= set(items)
        for ip in list(self._results):
            if ip not in items:
                self._results.pop(ip, None)
        kind = self.kind.get()
        q = self.search.get().strip().lower()
        rows: Dict[str, Dict[str, Any]] = {}
        for ip, p in items.items():
            if kind != "Hamısı" and p.category != kind:
                continue
            if q and q not in f"{ip} {p.location}".lower():
                continue
            r = self._results.get(ip)
            rows[ip] = {"select": ip in self._selected, "ip": ip,
                        "kind": (p.category, V3_UNCHECKED if p.category == PLACEHOLDER_CATEGORIES[0] else V3_TEXT_MUTED),
                        "ping": self._ping_cell(ip),
                        "checked": (_dt.datetime.fromtimestamp(r[3]).strftime("%H:%M:%S"), None) if r else ("—", V3_TEXT_MUTED),
                        "subnet": ".".join(ip.split(".")[:3]) + ".x", "note": p.location or ""}
        order = sorted(rows, key=_ip_order)
        self.table.set_rows(rows, order)
        totals = {c: sum(1 for p in items.values() if p.category == c) for c in PLACEHOLDER_CATEGORIES}
        summary = "  ·  ".join(f"{c}: {n}" for c, n in totals.items())
        self.count.configure(text=f"{len(order)} göstərilir  ·  {summary}")

        n_sel = len(self._targets())
        if self._ping_running:
            self.ping_button.configure(text=f"Yoxlanılır… ({len(self._pinging)})", state="disabled")
        else:
            self.ping_button.configure(text=f"Seçilənləri yoxla ({n_sel})" if n_sel else f"Hamısını yoxla ({len(order)})",
                                       state="normal")
        if n_sel:
            self.sel_label.configure(text=f"{n_sel} IP seçilib")
            if not self.actions.winfo_ismapped():
                self.actions.pack(fill="x", padx=18, pady=(0, 6), before=self.table)
        elif self.actions.winfo_ismapped():
            self.actions.pack_forget()


# --------------------------------------------------------------------------- #
# Auto Refresh
# --------------------------------------------------------------------------- #
class AutoRefreshView(ctk.CTkFrame):
    def __init__(self, master: Any, app: Any) -> None:
        super().__init__(master, fg_color=V3_BG, corner_radius=0)
        self.app = app
        _title(self, app, "Auto Refresh",
               "Hər kateqoriya üçün ayrıca qayda və interval. Qaydalar arxa fonda səssiz işləyir: cədvəldə yalnız "
               "nəticələri yeniləyir, seçim/filter/scroll dəyişmir. Eyni anda yalnız bir yoxlama gedir, qalanları "
               "növbə gözləyir.")
        add = ctk.CTkFrame(self, fg_color=V3_PANEL, corner_radius=10)
        add.pack(fill="x", padx=18, pady=(0, 10))
        ctk.CTkLabel(add, text="Yeni qayda:", text_color=V3_TEXT).pack(side="left", padx=(14, 8), pady=10)
        self.new_cat = tk.StringVar(value="")
        self.cat_menu = ctk.CTkOptionMenu(add, values=[""], variable=self.new_cat, width=170)
        self.cat_menu.pack(side="left", padx=(0, 8))
        self.new_interval = tk.StringVar(value=DEFAULT_AUTO_REFRESH_LABEL)
        ctk.CTkOptionMenu(add, values=list(AUTO_REFRESH_INTERVALS), variable=self.new_interval,
                          width=120).pack(side="left", padx=(0, 8))
        _btn(add, "+ Qayda əlavə et", self._add, 150, primary=True).pack(side="left", padx=(0, 8))
        self.list = ctk.CTkScrollableFrame(self, fg_color=V3_PANEL, corner_radius=10)
        self.list.pack(fill="both", expand=True, padx=18, pady=(0, 12))
        self.list.grid_columnconfigure(0, weight=1)
        self._labels: Dict[str, tuple] = {}

    def on_show(self) -> None:
        cats = self.app._all_categories
        self.cat_menu.configure(values=cats)
        if self.new_cat.get() not in cats:
            self.new_cat.set(cats[0] if cats else "")
        self._rebuild()

    def on_data_changed(self) -> None:
        if self.app._rules_dirty:
            self._rebuild()

    def on_tick(self) -> None:
        for rule_id, (status_lbl, next_lbl) in self._labels.items():
            rule = self.app._auto_refresh_rules.get(rule_id)
            if rule is None:
                continue
            next_lbl.configure(text=self._next_text(rule))
            status_lbl.configure(text=self._last_text(rule))

    @staticmethod
    def _next_text(rule) -> str:
        if not rule.enabled:
            return "Növbəti: — (söndürülüb)"
        if rule.running:
            return "Növbəti: indi işləyir…"
        if rule.next_run_at:
            left = max(0, int(rule.next_run_at - time.time()))
            return f"Növbəti: {left // 60:02d}:{left % 60:02d}"
        return "Növbəti: —"

    @staticmethod
    def _last_text(rule) -> str:
        if not rule.last_run:
            return "Son yoxlama: hələ yoxdur"
        status = "✓ problem yoxdur" if rule.last_problem_count == 0 else f"⚠ {rule.last_problem_count} cavab vermədi"
        return f"Son yoxlama: {rule.last_run}  {status}"

    def _rebuild(self) -> None:
        from gui import category_icon

        for child in self.list.winfo_children():
            child.destroy()
        self._labels = {}
        rules = list(self.app._auto_refresh_rules.values())
        if not rules:
            ctk.CTkLabel(self.list, text="Hələ qayda yoxdur. Yuxarıdan kateqoriya və interval seçib əlavə edin.",
                         text_color=V3_TEXT_MUTED).grid(row=0, column=0, padx=14, pady=14, sticky="w")
            return
        labels_by_minutes = {m: label for label, m in AUTO_REFRESH_INTERVALS.items()}
        for i, rule in enumerate(rules):
            row = ctk.CTkFrame(self.list, fg_color=V3_TABLE, corner_radius=8)
            row.grid(row=i, column=0, sticky="ew", padx=6, pady=4)
            row.grid_columnconfigure(1, weight=1)
            ctk.CTkLabel(row, text=f"{category_icon(rule.category)}  {rule.category}", width=170, anchor="w",
                         text_color=V3_TEXT, font=ctk.CTkFont(family=self.app._font_family, size=14, weight="bold")
                         ).grid(row=0, column=0, rowspan=2, padx=12, pady=8, sticky="w")
            info = ctk.CTkFrame(row, fg_color="transparent")
            info.grid(row=0, column=1, rowspan=2, sticky="w")
            status_lbl = ctk.CTkLabel(info, text=self._last_text(rule), text_color=V3_TEXT_MUTED, anchor="w")
            status_lbl.pack(anchor="w")
            next_lbl = ctk.CTkLabel(info, text=self._next_text(rule), text_color=V3_TEXT_MUTED, anchor="w")
            next_lbl.pack(anchor="w")
            self._labels[rule.rule_id] = (status_lbl, next_lbl)
            values = list(AUTO_REFRESH_INTERVALS)
            current = labels_by_minutes.get(rule.interval_minutes, f"{rule.interval_minutes} dəqiqə")
            if current not in values:
                values.append(current)
            var = tk.StringVar(value=current)
            ctk.CTkOptionMenu(row, values=values, variable=var, width=120,
                              command=lambda v, rid=rule.rule_id: self._change_interval(rid, v)).grid(
                row=0, column=2, rowspan=2, padx=8)
            sw_var = tk.BooleanVar(value=rule.enabled)
            ctk.CTkSwitch(row, text="Aktiv", variable=sw_var, onvalue=True, offvalue=False,
                          command=lambda rid=rule.rule_id, v=sw_var: self.app._set_rule_enabled(rid, v.get())).grid(
                row=0, column=3, rowspan=2, padx=8)
            _btn(row, "Sil", lambda rid=rule.rule_id: self._remove(rid), 70).grid(row=0, column=4, rowspan=2, padx=(4, 12))

    def _change_interval(self, rule_id: str, label: str) -> None:
        minutes = AUTO_REFRESH_INTERVALS.get(label)
        if minutes is None:
            match = re.match(r"(\d+)", label)
            minutes = int(match.group(1)) if match else None
        if minutes:
            self.app._set_rule_interval(rule_id, minutes)

    def _remove(self, rule_id: str) -> None:
        rule = self.app._auto_refresh_rules.get(rule_id)
        if rule and messagebox.askyesno(APP_NAME, f"'{rule.category}' Auto Refresh qaydası silinsin?"):
            self.app._remove_rule(rule_id)

    def _add(self) -> None:
        cat = self.new_cat.get()
        minutes = AUTO_REFRESH_INTERVALS.get(self.new_interval.get(), 5)
        if not cat:
            return
        if self.app._add_rule(cat, minutes) is None:
            messagebox.showinfo(APP_NAME, f"'{cat}' üçün artıq qayda var. Intervalı aşağıdakı siyahıdan dəyişin.")


# --------------------------------------------------------------------------- #
# Settings
# --------------------------------------------------------------------------- #
_HHMM = re.compile(r"^([01]?\d|2[0-3]):[0-5]\d$")

SETTINGS_SECTIONS = [
    ("Gecə rejimi", [
        ("QUIET_HOURS_START", "Başlama vaxtı (SS:DD)", "time"),
        ("QUIET_HOURS_END", "Bitmə vaxtı (SS:DD)", "time"),
        ("QUIET_HOURS_ALLOWED_CATEGORIES", "Gecə də bildirişi gələn kateqoriyalar (vergüllə)", "list"),
    ]),
    ("Alertlər", [
        ("ALERT_FAILURE_THRESHOLD", "Alert üçün ardıcıl uğursuz yoxlama sayı", (1, 10)),
        ("ALERT_WATCH_SECONDS", "İlk xətadan sonra 'ping -t' izləmə (saniyə, 0 = söndür)", (0, 120)),
    ]),
    ("Qeyri-stabil", [
        ("UNSTABLE_LOSS_THRESHOLD", "İtki testi: 100 pingdən neçə itki qeyri-stabil sayılsın", (1, 100)),
        ("UNSTABLE_HISTORY_MIN_SAMPLES", f"Tarixçə qaydası: minimum yoxlama sayı (maks {HISTORY_LENGTH})", (2, HISTORY_LENGTH)),
        ("UNSTABLE_HISTORY_MIN_DROPS", "Tarixçə qaydası: son yoxlamalarda minimum kəsilmə sayı", (1, HISTORY_LENGTH)),
        ("UNSTABLE_HISTORY_FAIL_PERCENT", "Tarixçə qaydası: uğursuz yoxlama faizi (≥2 kəsilmə ilə)", (1, 100)),
    ]),
    ("Bu kompüterin şəbəkəsi", [
        ("LOCAL_CHECK_HOSTS", "Yoxlama IP-ləri (vergüllə; boş = avtomatik şlüz)", "list"),
    ]),
    ("Ping və status", [
        ("HIGH_LATENCY_MS", "Yüksək ping həddi (ms)", (1, 10000)),
        ("UNCHECKED_AFTER_MINUTES", "Nəticə neçə dəqiqədən sonra köhnəlsin ('Yoxlanılmayıb')", (1, 1440)),
    ]),
    ("Tarixçə və vaxtlar", [
        ("CHECKS_RETENTION_DAYS", "Hər yoxlamanı saxla (gün)", (1, 30)),
        ("HISTORY_RETENTION_DAYS", "Saatlıq cəmlər və hadisələri saxla (gün)", (1, 365)),
        ("DAILY_REPORT_TIME", "Gündəlik hesabat vaxtı (SS:DD)", "time"),
        ("DAILY_LOSS_SCAN_TIME", "Gündəlik itki yoxlaması vaxtı (SS:DD)", "time"),
    ]),
]


class SettingsView(ctk.CTkFrame):
    def __init__(self, master: Any, app: Any) -> None:
        super().__init__(master, fg_color=V3_BG, corner_radius=0)
        self.app = app
        _title(self, app, "Settings", "Dəyişikliklər settings.json-da saxlanılır; config.py-ni açmağa ehtiyac yoxdur.")
        scroll = ctk.CTkScrollableFrame(self, fg_color="transparent")
        scroll.pack(fill="both", expand=True, padx=12, pady=(0, 6))
        scroll.grid_columnconfigure(1, weight=1)
        self._entries: Dict[str, tuple] = {}
        r = 0
        self.quiet_var = tk.BooleanVar(value=app._quiet_enabled)
        r = self._build_ntfy_section(scroll, r)
        for title, fields in SETTINGS_SECTIONS:
            ctk.CTkLabel(scroll, text=title, text_color=V3_TEXT, anchor="w",
                         font=ctk.CTkFont(family=app._font_family, size=15, weight="bold")).grid(
                row=r, column=0, columnspan=2, sticky="w", padx=8, pady=(14, 4))
            r += 1
            if title == "Gecə rejimi":
                ctk.CTkSwitch(scroll, text="Gecə rejimi aktivdir (gecə yalnız seçilmiş kateqoriyaların bildirişi gəlir)",
                              variable=self.quiet_var, onvalue=True, offvalue=False,
                              command=self._quiet_toggled).grid(row=r, column=0, columnspan=2, sticky="w", padx=8, pady=4)
                r += 1
            for name, label, kind in fields:
                ctk.CTkLabel(scroll, text=label, text_color=V3_TEXT_MUTED, anchor="w").grid(
                    row=r, column=0, sticky="w", padx=8, pady=3)
                entry = ctk.CTkEntry(scroll, width=260, fg_color=V3_PANEL, border_color=V3_BORDER)
                entry.grid(row=r, column=1, sticky="w", padx=8, pady=3)
                self._entries[name] = (entry, kind, label)
                r += 1
        info = ctk.CTkLabel(scroll, text="", text_color=V3_TEXT_MUTED, anchor="w", justify="left")
        info.grid(row=r, column=0, columnspan=2, sticky="w", padx=8, pady=(16, 4))
        self.info = info
        bar = ctk.CTkFrame(self, fg_color="transparent")
        bar.pack(fill="x", padx=18, pady=(0, 12))
        _btn(bar, "Yadda saxla", self._save, 130, primary=True).pack(side="left", padx=(0, 8))
        _btn(bar, "Defolt dəyərlərə qaytar", self._reset, 190).pack(side="left")
        ctk.CTkLabel(bar, text=f"{APP_NAME} v{APP_VERSION}  ·  Müəllif: {APP_AUTHOR}", text_color=V3_TEXT_MUTED,
                     font=ctk.CTkFont(family=app._font_family, size=12)).pack(side="right")

    # ------------------------------------------------------------------ #
    # Phone notifications (ntfy)
    # ------------------------------------------------------------------ #
    def _build_ntfy_section(self, scroll: Any, r: int) -> int:
        f = self.app._font_family
        ctk.CTkLabel(scroll, text="Telefon bildirişləri (ntfy)", text_color=V3_TEXT, anchor="w",
                     font=ctk.CTkFont(family=f, size=15, weight="bold")).grid(
            row=r, column=0, columnspan=2, sticky="w", padx=8, pady=(14, 4))
        self.ntfy_var = tk.BooleanVar(value=rc.get("NTFY_ENABLED"))
        ctk.CTkSwitch(scroll, text="Telefona bildiriş göndər", variable=self.ntfy_var, onvalue=True,
                      offvalue=False).grid(row=r + 1, column=0, columnspan=2, sticky="w", padx=8, pady=4)
        ctk.CTkLabel(scroll, text="Topic (telefondakı ntfy proqramında eyni ad olmalıdır)",
                     text_color=V3_TEXT_MUTED, anchor="w").grid(row=r + 2, column=0, sticky="w", padx=8, pady=3)
        self.topic_entry = ctk.CTkEntry(scroll, width=260, fg_color=V3_PANEL, border_color=V3_BORDER)
        self.topic_entry.grid(row=r + 2, column=1, sticky="w", padx=8, pady=3)
        line = ctk.CTkFrame(scroll, fg_color="transparent")   # own row: fits 1366 px at 125% scaling
        line.grid(row=r + 3, column=1, sticky="w", padx=8, pady=3)
        _btn(line, "Təsadüfi ad yarat", self._generate_topic, 140).pack(side="left", padx=(0, 8))
        self.test_button = _btn(line, "Test bildirişi göndər", self._send_test, 160)
        self.test_button.pack(side="left")
        self.ntfy_info = ctk.CTkLabel(scroll, text="", text_color=V3_TEXT_MUTED, anchor="w", justify="left")
        self.ntfy_info.grid(row=r + 4, column=0, columnspan=2, sticky="w", padx=8, pady=(0, 4))
        return r + 5

    def _ntfy_hint(self) -> None:
        self.ntfy_info.configure(text_color=V3_TEXT_MUTED, text=(
            "Topic-in adını bilən hər kəs bildirişləri oxuya və telefondan əmr göndərə bilər - çətin ad seçin. "
            "Dəyişiklik 'Yadda saxla' ilə tətbiq olunur."))

    def _generate_topic(self) -> None:
        self.topic_entry.delete(0, "end")
        self.topic_entry.insert(0, generate_topic())

    def _read_topic(self) -> Optional[str]:
        """The typed topic ("" is allowed), or None after showing an error."""
        topic = normalize_topic(self.topic_entry.get())
        if topic and not is_valid_topic(topic):
            messagebox.showerror(APP_NAME, "Topic yalnız ingilis hərfləri, rəqəm, '-' və '_' ola bilər "
                                           "(boşluqsuz, maksimum 64 simvol).")
            return None
        return topic

    def _send_test(self) -> None:
        """Send one message to the topic in the box, even if it isn't saved yet."""
        topic = self._read_topic()
        if topic is None:
            return
        if not topic:
            messagebox.showinfo(APP_NAME, "Əvvəlcə topic yazın və ya 'Təsadüfi ad yarat' düyməsinə basın.")
            return
        self.test_button.configure(state="disabled")
        self.ntfy_info.configure(text="Göndərilir…", text_color=V3_TEXT_MUTED)

        def worker() -> None:
            ok = PushNotifier(enabled=True, topic=topic).send_alert(
                f"{APP_NAME} - Test", "✅ Test bildirişi: NetMon bu telefona bildiriş göndərə bilir.",
                priority="default", tags="white_check_mark", queue_on_failure=False)
            self.app._safe_after(self._on_test_done, ok, topic)

        threading.Thread(target=worker, daemon=True, name="NtfyTest").start()

    def _on_test_done(self, ok: bool, topic: str) -> None:
        self.test_button.configure(state="normal")
        if ok:
            self.ntfy_info.configure(text_color=V3_ONLINE, text=(
                f"✓ Göndərildi. Telefona gəlmədisə, ntfy proqramında '{topic}' topic-inə abunə olduğunuzu yoxlayın."))
        else:
            self.ntfy_info.configure(text_color=V3_OFFLINE, text=(
                "✗ Göndərilmədi - internet bağlantısını yoxlayın. Səbəb: logs/push_errors.log"))

    def on_show(self) -> None:
        self.sync_quiet()
        self.ntfy_var.set(rc.get("NTFY_ENABLED"))
        self.topic_entry.delete(0, "end")
        self.topic_entry.insert(0, rc.get("NTFY_TOPIC"))
        self._ntfy_hint()
        for name, (entry, kind, _label) in self._entries.items():
            value = rc.get(name)
            text = ", ".join(value) if isinstance(value, (tuple, list)) else str(value)
            entry.delete(0, "end")
            entry.insert(0, text)
        store = self.app._store
        import netcheck

        gws = ", ".join(netcheck.default_gateways()) or "tapılmadı"
        self.info.configure(text=(
            f"Avtomatik tapılan şlüz: {gws}  (şəbəkə yoxlaması üçün; yuxarıda öz IP-lərinizi də yaza bilərsiniz)\n"
            f"Tarixçə bazası: {DB_FILE}  ({'işləyir' if store.persistent else 'AÇILMADI - yalnız yaddaşda'})\n"
            "Ping sayı, timeout və paralel thread sayı kimi texniki ayarlar config.py-də qalır."))

    def sync_quiet(self) -> None:
        self.quiet_var.set(self.app._quiet_enabled)

    def _quiet_toggled(self) -> None:
        self.app._quiet_var.set(self.quiet_var.get())
        self.app._on_quiet_switch_toggled()

    def _save(self) -> None:
        topic = self._read_topic()
        if topic is None:
            return
        values: Dict[str, Any] = {"NTFY_ENABLED": bool(self.ntfy_var.get()), "NTFY_TOPIC": topic}
        for name, (entry, kind, label) in self._entries.items():
            text = entry.get().strip()
            if kind == "time":
                if not _HHMM.match(text):
                    messagebox.showerror(APP_NAME, f"'{label}': vaxtı SS:DD formatında yazın (məs. 07:00).")
                    return
                h, m = text.split(":")
                values[name] = f"{int(h):02d}:{m}"
            elif kind == "list":
                items = [p.strip() for p in text.split(",") if p.strip()]
                values[name] = tuple(items)
            else:
                lo, hi = kind
                try:
                    number = int(text)
                except ValueError:
                    messagebox.showerror(APP_NAME, f"'{label}': tam ədəd yazın.")
                    return
                if not lo <= number <= hi:
                    messagebox.showerror(APP_NAME, f"'{label}': {lo} ilə {hi} arasında olmalıdır.")
                    return
                values[name] = number
        if not rc.set_many(values):
            messagebox.showerror(APP_NAME, "settings.json yazıla bilmədi.")
            return
        self._applied("Ayarlar yadda saxlanıldı")

    def _reset(self) -> None:
        if not messagebox.askyesno(APP_NAME, "Bütün hədd və vaxtlar defolt dəyərlərə qaytarılsın?\n\n"
                                             "Telefon bildirişləri (topic) dəyişmir."):
            return
        rc.reset_to_defaults()
        self.on_show()
        self._applied("Defolt dəyərlər bərpa edildi")

    def _applied(self, text: str) -> None:
        self.app._alerts._threshold = rc.get("ALERT_FAILURE_THRESHOLD")
        self.app._apply_ntfy_settings()
        self.app._update_quiet_switch_text()
        self.app._mark_dirty()
        self.app.status_label.configure(text=text)
        messagebox.showinfo(APP_NAME, text)
