"""
ui_details.py
=============
Device details panel - opens on the right of the device table on
double-click (Cihaz detalları).

Shows: name, IP, category, YER, status; last check / last successful check
/ offline duration; for the last 24 hours (from the history database):
"Uğurlu yoxlama faizi" (successful checks / checks - a SAMPLE-based figure,
deliberately not called uptime), average ping, packet loss %, number of
drops and how much of the 24 h the app was actually running; a ping chart
in which failed checks are NOT drawn as 0 ms (the line breaks and a red
mark is shown at the bottom); recent events; action buttons.
"""

from __future__ import annotations

import time
import tkinter as tk
from typing import Any, List, Optional

import customtkinter as ctk

from config import (
    UNKNOWN_LOCATION,
    V3_BORDER,
    V3_OFFLINE,
    V3_ONLINE,
    V3_PANEL,
    V3_PRIMARY,
    V3_TABLE,
    V3_TEXT,
    V3_TEXT_MUTED,
    V3_UNSTABLE,
)
from monitor_engine import format_duration
from status_model import STATUS_LABELS, CheckSample, count_drops, packet_loss


class DeviceDetailsPanel(ctk.CTkFrame):
    """Right-hand details panel (hidden until ``show(ip)``)."""

    def __init__(self, master: Any, app: Any) -> None:
        super().__init__(master, fg_color=V3_PANEL, corner_radius=10, width=390,
                         border_width=1, border_color=V3_BORDER)
        self.app = app
        self.ip: Optional[str] = None
        self._last_query = 0.0
        f = app._font_family
        self._f = f
        self.grid_propagate(False)
        self.grid_columnconfigure(0, weight=1)
        self.grid_rowconfigure(1, weight=1)

        head = ctk.CTkFrame(self, fg_color="transparent")
        head.grid(row=0, column=0, sticky="ew", padx=14, pady=(12, 4))
        head.grid_columnconfigure(0, weight=1)
        self.title = ctk.CTkLabel(head, text="", anchor="w", text_color=V3_TEXT,
                                  font=ctk.CTkFont(family=f, size=16, weight="bold"))
        self.title.grid(row=0, column=0, sticky="w")
        ctk.CTkButton(head, text="✕", width=28, height=28, fg_color="transparent",
                      hover_color=V3_BORDER, command=self.hide).grid(row=0, column=1)
        self.status = ctk.CTkLabel(head, text="", anchor="w", font=ctk.CTkFont(family=f, size=13, weight="bold"))
        self.status.grid(row=1, column=0, sticky="w")

        body = ctk.CTkScrollableFrame(self, fg_color="transparent")
        body.grid(row=1, column=0, sticky="nsew", padx=6, pady=(0, 6))
        body.grid_columnconfigure(1, weight=1)
        self.body = body
        self._rows: dict = {}
        r = 0
        for key, label in (("ip", "IP"), ("category", "Kateqoriya"), ("location", "YER (CSV)"),
                           ("last", "Son yoxlama"), ("last_ok", "Son uğurlu yoxlama"),
                           ("down", "Offline müddəti"), ("reason", "Qeyd")):
            r = self._info_row(r, key, label)
        r = self._section(r, "Son 24 saat")
        for key, label in (("success", "Uğurlu yoxlama faizi"), ("avg", "Orta ping"),
                           ("loss", "Paket itkisi"), ("drops", "Bağlantı kəsilmə sayı"),
                           ("checks", "Yoxlama sayı"), ("coverage", "Monitorinq əhatəsi")):
            r = self._info_row(r, key, label)
        r = self._section(r, "Ping qrafiki (24 saat)")
        self.chart = tk.Canvas(body, height=150, bg=V3_TABLE, highlightthickness=0)
        self.chart.grid(row=r, column=0, columnspan=2, sticky="ew", padx=8, pady=(0, 2))
        self.chart.bind("<Configure>", lambda e: self._draw_chart())
        r += 1
        ctk.CTkLabel(body, text="Qırmızı xətt = cavab yoxdur (0 ms kimi göstərilmir); boşluq = yoxlama aparılmayıb",
                     text_color=V3_TEXT_MUTED, font=ctk.CTkFont(family=f, size=10), anchor="w",
                     wraplength=330, justify="left").grid(row=r, column=0, columnspan=2, sticky="w", padx=8)
        r += 1
        r = self._section(r, "Son hadisələr")
        self.events_box = ctk.CTkFrame(body, fg_color="transparent", width=1, height=1)
        self.events_box.grid(row=r, column=0, columnspan=2, sticky="ew", padx=6)
        r += 1

        actions = ctk.CTkFrame(self, fg_color="transparent")
        actions.grid(row=2, column=0, sticky="ew", padx=10, pady=(0, 12))
        for i in range(3):
            actions.grid_columnconfigure(i, weight=1)
        specs = [
            ("Ping -t", lambda: self.app._launch_cmd(f"ping -t {self.ip}")),
            ("Traceroute", lambda: self.app._launch_cmd(f"tracert -d {self.ip}")),
            ("IP kopyala", lambda: self.app._copy(self.ip or "")),
            ("Redaktə", lambda: self.app._edit_device(self.ip)),
            ("Deaktiv/Aktiv", lambda: self.app._toggle_device_active(self.ip)),
            ("Bağla", self.hide),
        ]
        for i, (text, cmd) in enumerate(specs):
            ctk.CTkButton(actions, text=text, command=cmd, height=30, fg_color="transparent",
                          border_width=1, border_color=V3_BORDER, hover_color=V3_BORDER,
                          text_color=V3_TEXT).grid(row=i // 3, column=i % 3, sticky="ew", padx=3, pady=3)
        self._chart_samples: List[CheckSample] = []

    # ------------------------------------------------------------------ #
    def _section(self, r: int, title: str) -> int:
        ctk.CTkLabel(self.body, text=title, text_color=V3_TEXT_MUTED, anchor="w",
                     font=ctk.CTkFont(family=self._f, size=12, weight="bold")).grid(
            row=r, column=0, columnspan=2, sticky="w", padx=8, pady=(12, 4))
        return r + 1

    def _info_row(self, r: int, key: str, label: str) -> int:
        ctk.CTkLabel(self.body, text=label, text_color=V3_TEXT_MUTED, anchor="w",
                     font=ctk.CTkFont(family=self._f, size=12)).grid(row=r, column=0, sticky="w", padx=8, pady=1)
        value = ctk.CTkLabel(self.body, text="—", text_color=V3_TEXT, anchor="w", justify="left",
                             wraplength=210, font=ctk.CTkFont(family=self._f, size=12))
        value.grid(row=r, column=1, sticky="w", padx=8, pady=1)
        self._rows[key] = value
        return r + 1

    def _set(self, key: str, text: str, color: Optional[str] = None) -> None:
        self._rows[key].configure(text=text, text_color=color or V3_TEXT)

    # ------------------------------------------------------------------ #
    def show(self, ip: str) -> None:
        self.ip = ip
        self.grid(row=1, column=1, sticky="ns", padx=(10, 0))
        self.refresh(force=True)

    def hide(self) -> None:
        self.ip = None
        self.grid_forget()

    def refresh(self, force: bool = False) -> None:
        if self.ip is None or not self.winfo_ismapped() and not force:
            return
        d = self.app._devices.get(self.ip)
        if d is None:
            self.hide()
            return
        from gui import STATUS_COLORS, fmt_time

        v = self.app._view(self.ip)
        self.title.configure(text=self.app._display_name(d))
        self.status.configure(text="●  " + self.app._status_text(self.ip, v),
                              text_color=STATUS_COLORS.get(v.status, V3_TEXT))
        self._set("ip", d.ip)
        self._set("category", d.category)
        self._set("location", d.location if d.location != UNKNOWN_LOCATION else "boş (ad avtomatik tapılır)")
        self._set("last", fmt_time(v.last.ts) if v.last else "heç yoxlanmayıb")
        self._set("last_ok", fmt_time(v.last_ok.ts) if v.last_ok else "—")
        if v.offline_since:
            self._set("down", format_duration(time.time() - v.offline_since), V3_OFFLINE)
        else:
            self._set("down", "—")
        notes = []
        if v.unstable_reason:
            notes.append(v.unstable_reason)
        if v.high_latency:
            notes.append("yüksək ping")
        if v.quality is not None:
            notes.append(f"son itki testi: {v.quality.lost}/{v.quality.sent} ({fmt_time(v.quality.ts)})")
        self._set("reason", "; ".join(notes) or "—", V3_UNSTABLE if notes else None)

        now = time.time()
        if not force and now - self._last_query < 5:
            return
        self._last_query = now
        since = now - 86400
        samples = self.app._store.samples_since(self.ip, since)
        self._chart_samples = samples
        if samples:
            ok = [s for s in samples if s.ok]
            self._set("success", f"{100 * len(ok) / len(samples):.1f}%  ({len(ok)}/{len(samples)} yoxlama)")
            ms = [s.ms for s in ok if s.ms is not None]
            self._set("avg", f"{sum(ms) / len(ms):.0f} ms" if ms else "—")
            lost, sent = packet_loss(samples)
            self._set("loss", f"{100 * lost / sent:.1f}%  ({lost}/{sent} paket)" if sent else "—",
                      V3_UNSTABLE if lost else None)
            drops = count_drops(samples)
            self._set("drops", str(drops), V3_OFFLINE if drops else None)
            self._set("checks", str(len(samples)))
        else:
            for key in ("success", "avg", "loss", "drops"):
                self._set(key, "məlumat yoxdur", V3_TEXT_MUTED)
            self._set("checks", "0")
        covered = self.app._store.coverage(since, now)
        self._set("coverage", f"{format_duration(covered)} / 24 saat ({100 * covered / 86400:.0f}%)",
                  V3_TEXT_MUTED)
        self._draw_chart()
        self._fill_events()

    def _fill_events(self) -> None:
        for child in self.events_box.winfo_children():
            child.destroy()
        from gui import fmt_time

        events = self.app._store.events(time.time() - 30 * 86400, ip=self.ip, limit=12)
        if not events:
            ctk.CTkLabel(self.events_box, text="Hadisə qeydə alınmayıb", text_color=V3_TEXT_MUTED,
                         anchor="w").pack(fill="x", padx=4)
            return
        colors = {"Kəsilmə": V3_OFFLINE, "Bərpa": V3_ONLINE, "Qısa kəsilmə": V3_UNSTABLE,
                  "Qeyri-stabil": V3_UNSTABLE, "Yüksək ping": V3_UNSTABLE, "Stabil": V3_ONLINE}
        for _id, ts, _ip, _name, _cat, kind, _old, _new, detail in events:
            text = f"{fmt_time(ts)}  {kind}" + (f" - {detail}" if detail else "")
            ctk.CTkLabel(self.events_box, text=text, anchor="w", justify="left", wraplength=340,
                         text_color=colors.get(kind, V3_TEXT),
                         font=ctk.CTkFont(family=self._f, size=12)).pack(fill="x", padx=4, pady=1)

    def _draw_chart(self) -> None:
        c = self.chart
        c.delete("all")
        w, h = max(50, c.winfo_width()), max(50, c.winfo_height())
        pad_l, pad_r, pad_t, pad_b = 40, 8, 10, 22
        now = time.time()
        since = now - 86400
        samples = self._chart_samples
        c.create_line(pad_l, h - pad_b, w - pad_r, h - pad_b, fill=V3_BORDER)
        c.create_text(pad_l, h - 8, text="24 saat əvvəl", fill=V3_TEXT_MUTED, anchor="w", font=("", 8))
        c.create_text(w - pad_r, h - 8, text="indi", fill=V3_TEXT_MUTED, anchor="e", font=("", 8))
        values = [s.ms for s in samples if s.ok and s.ms is not None]
        if not samples:
            c.create_text(w / 2, h / 2, text="Son 24 saat üçün məlumat yoxdur", fill=V3_TEXT_MUTED)
            return
        top = max(values) if values else 1.0
        top = max(top * 1.15, 5.0)
        c.create_text(pad_l - 4, pad_t, text=f"{top:.0f} ms", fill=V3_TEXT_MUTED, anchor="e", font=("", 8))
        c.create_text(pad_l - 4, h - pad_b, text="0", fill=V3_TEXT_MUTED, anchor="e", font=("", 8))

        def xy(s: CheckSample) -> tuple:
            x = pad_l + (s.ts - since) / 86400 * (w - pad_l - pad_r)
            y = (h - pad_b) - (s.ms or 0) / top * (h - pad_b - pad_t)
            return x, y

        # Typical gap between checks: a much larger gap means "not monitored" -> break the line.
        gaps = sorted(b.ts - a.ts for a, b in zip(samples, samples[1:]))
        typical = gaps[len(gaps) // 2] if gaps else 60
        prev: Optional[CheckSample] = None
        for s in samples:
            if s.ts < since:
                continue
            if not s.ok:
                x = xy(s)[0]
                c.create_line(x, h - pad_b - 6, x, h - pad_b + 2, fill=V3_OFFLINE, width=2)
                prev = None
                continue
            if s.ms is None:
                prev = None
                continue
            if prev is not None and s.ts - prev.ts <= max(3 * typical, 180):
                c.create_line(*xy(prev), *xy(s), fill=V3_PRIMARY, width=2)
            else:
                x, y = xy(s)
                c.create_oval(x - 1.5, y - 1.5, x + 1.5, y + 1.5, fill=V3_PRIMARY, outline="")
            prev = s
