"""
ui_table.py
===========
A fast, fully custom-drawn table (tk.Canvas) for the v3.0 dashboard.

Why not ttk.Treeview (used up to v2.9): a Treeview can only colour WHOLE
rows. The v3.0 design needs a neutral row with only the status text, a
small dot, a left edge line and the 30-cell stability strip coloured -
that is only possible by drawing the cells ourselves.

Features: virtual rendering (only the visible rows are drawn, so 250+ or
1000+ devices stay smooth), fixed header while scrolling, click a header to
sort (the owner decides the order), drag a header border to resize a column,
right-click the header to show/hide columns, checkbox column, row focus,
double-click and right-click callbacks, hover tooltips for history cells,
mouse-wheel and horizontal scrolling. Redraws are coalesced (at most one per
~60 ms) however many updates arrive.

The table never owns data: the owner gives it the ordered row keys
(``set_keys``) and a ``get_row(key)`` function returning the cells.

Cell formats returned by ``get_row`` (dict keyed by column key):
  text     "str"  or  ("str", "#color")
  check    True / False
  status   ("label", "#color")         -> coloured dot + coloured label
  history  ["G", "R", "Y", None, ...]  -> coloured cells, oldest first
  "_bar"   "#color" or None            -> 3 px line on the row's left edge
  "_muted" True                        -> grey text (e.g. deactivated device)
"""

from __future__ import annotations

import sys
import tkinter as tk
import tkinter.font as tkfont
from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Optional, Sequence

import customtkinter as ctk


@dataclass
class Column:
    key: str
    title: str
    width: int
    kind: str = "text"          # text | check | status | history
    anchor: str = "w"           # w | center | e
    min_width: int = 40
    sortable: bool = True
    hideable: bool = True
    visible: bool = True


def pick_font_family(root: tk.Misc, candidates: Sequence[str]) -> str:
    try:
        available = {f.lower(): f for f in tkfont.families(root)}
    except tk.TclError:
        return "TkDefaultFont"
    for name in candidates:
        if name.lower() in available:
            return available[name.lower()]
    return "TkDefaultFont"


class _Tooltip:
    def __init__(self, master: tk.Misc, bg: str, fg: str, font: tkfont.Font) -> None:
        self._master = master
        self._bg, self._fg, self._font = bg, fg, font
        self._win: Optional[tk.Toplevel] = None
        self._text = ""

    def show(self, text: str, x_root: int, y_root: int) -> None:
        if not text:
            self.hide()
            return
        if self._win is None:
            self._win = tk.Toplevel(self._master)
            self._win.wm_overrideredirect(True)
            try:
                self._win.attributes("-topmost", True)
            except tk.TclError:
                pass
            self._label = tk.Label(
                self._win, text=text, bg=self._bg, fg=self._fg, font=self._font,
                justify="left", padx=8, pady=5, relief="solid", borderwidth=1,
            )
            self._label.pack()
        elif text != self._text:
            self._label.configure(text=text)
        self._text = text
        self._win.wm_geometry(f"+{x_root + 14}+{y_root + 14}")

    def hide(self) -> None:
        if self._win is not None:
            try:
                self._win.destroy()
            except tk.TclError:
                pass
            self._win = None
            self._text = ""


class DataTable(ctk.CTkFrame):
    """Custom-drawn table; see module docstring."""

    _RESIZE_GRIP = 5
    _LAYOUT_VERSION = 2

    def __init__(
        self,
        master: Any,
        columns: List[Column],
        get_row: Callable[[str], Dict[str, Any]],
        *,
        colors: Dict[str, str],
        scale: float = 1.0,
        font_family: str = "TkDefaultFont",
        row_height: int = 34,
        empty_text: str = "",
        on_sort: Optional[Callable[[str], None]] = None,
        on_toggle: Optional[Callable[[str], None]] = None,
        on_toggle_all: Optional[Callable[[], None]] = None,
        on_select: Optional[Callable[[str], None]] = None,
        on_double: Optional[Callable[[str], None]] = None,
        on_context: Optional[Callable[[str, int, int], None]] = None,
        tooltip: Optional[Callable[[str, str, int], str]] = None,
        on_layout_changed: Optional[Callable[[], None]] = None,
        fit_width: bool = False,
    ) -> None:
        super().__init__(master, fg_color=colors["bg"], corner_radius=8,
                         border_width=1, border_color=colors["border"])
        self.columns = columns
        self._get_row = get_row
        self._c = colors
        self._scale = scale
        self._rh = max(20, int(row_height * scale))
        self._hh = max(22, int(34 * scale))
        self._empty_text = empty_text
        self._on_sort, self._on_toggle, self._on_toggle_all = on_sort, on_toggle, on_toggle_all
        self._on_select, self._on_double, self._on_context = on_select, on_double, on_context
        self._tooltip_fn, self._on_layout_changed = tooltip, on_layout_changed
        #: Shrink all columns proportionally when they don't fit (no
        #: horizontal scrolling) - used by the small dashboard tables.
        self._fit_width = fit_width
        self._fit_factor = 1.0

        self._font = tkfont.Font(root=self, family=font_family, size=-max(10, int(13 * scale)))
        self._font_bold = tkfont.Font(root=self, family=font_family, size=-max(10, int(12 * scale)), weight="bold")
        self._font_small = tkfont.Font(root=self, family=font_family, size=-max(9, int(12 * scale)))
        self._fit_cache: Dict[tuple, str] = {}

        self._keys: List[str] = []
        self.focused: Optional[str] = None
        self._sort_key: Optional[str] = None
        self._sort_reverse = False
        self._redraw_job: Optional[str] = None
        self._resizing: Optional[tuple] = None
        self._tip = _Tooltip(self, colors["tooltip_bg"], colors["text"], self._font_small)

        self.header = tk.Canvas(self, height=self._hh, bg=colors["header_bg"], highlightthickness=0, bd=0)
        self.body = tk.Canvas(self, bg=colors["bg"], highlightthickness=0, bd=0,
                              yscrollincrement=self._rh)
        self.vbar = ctk.CTkScrollbar(self, orientation="vertical", command=self._yview)
        self.hbar = ctk.CTkScrollbar(self, orientation="horizontal", command=self._xview)
        self.body.configure(yscrollcommand=self.vbar.set, xscrollcommand=self._on_xscroll)
        self.header.configure(xscrollcommand=lambda *a: None)

        self.header.grid(row=0, column=0, sticky="ew", padx=(1, 0), pady=(1, 0))
        self.body.grid(row=1, column=0, sticky="nsew", padx=(1, 0))
        self.vbar.grid(row=0, column=1, rowspan=2, sticky="ns", pady=2)
        self.hbar.grid(row=2, column=0, sticky="ew", padx=2)
        self.grid_rowconfigure(1, weight=1)
        self.grid_columnconfigure(0, weight=1)

        self.body.bind("<Configure>", lambda e: self.refresh())
        self.body.bind("<Button-1>", self._on_click)
        self.body.bind("<Double-Button-1>", self._on_double_click)
        self.body.bind("<Button-3>", self._on_right_click)
        self.body.bind("<Motion>", self._on_motion)
        self.body.bind("<Leave>", lambda e: self._tip.hide())
        for widget in (self.body, self.header):
            if sys.platform.startswith("linux"):
                widget.bind("<Button-4>", lambda e: self._scroll(-3))
                widget.bind("<Button-5>", lambda e: self._scroll(3))
            widget.bind("<MouseWheel>", self._on_wheel)
            widget.bind("<Shift-MouseWheel>", self._on_shift_wheel)
        self.header.bind("<Motion>", self._on_header_motion)
        self.header.bind("<Button-1>", self._on_header_press)
        self.header.bind("<B1-Motion>", self._on_header_drag)
        self.header.bind("<ButtonRelease-1>", self._on_header_release)
        self.header.bind("<Button-3>", self._on_header_menu)
        self.header.bind("<Leave>", lambda e: self.header.configure(cursor=""))

    # ------------------------------------------------------------------ #
    # Public API
    # ------------------------------------------------------------------ #
    def set_keys(self, keys: List[str]) -> None:
        self._keys = list(keys)
        if self.focused is not None and self.focused not in set(self._keys):
            self.focused = None
        self.refresh()

    @property
    def keys(self) -> List[str]:
        return list(self._keys)

    def set_sort_indicator(self, key: Optional[str], reverse: bool) -> None:
        self._sort_key, self._sort_reverse = key, reverse
        self._draw_header()

    def set_focus(self, key: Optional[str]) -> None:
        self.focused = key
        self.refresh()

    def refresh(self) -> None:
        """Schedule a redraw (coalesced)."""
        if self._redraw_job is None:
            try:
                self._redraw_job = self.after(60, self.redraw_now)
            except tk.TclError:
                pass

    def redraw_now(self) -> None:
        self._redraw_job = None
        try:
            self._update_fit()
            self._draw_header()
            self._draw_body()
        except tk.TclError:
            pass

    def get_layout(self) -> Dict[str, Any]:
        # Column.width is already independent of the display scale (_px applies
        # it), so it is saved as is. Up to v3.3 it was divided by the scale on
        # every save: on a 125% / 150% display the columns shrank each start.
        return {
            "version": self._LAYOUT_VERSION,
            "widths": {c.key: int(c.width) for c in self.columns},
            "hidden": [c.key for c in self.columns if not c.visible],
        }

    def apply_layout(self, layout: Dict[str, Any]) -> None:
        widths = layout.get("widths", {}) if isinstance(layout, dict) else {}
        if isinstance(layout, dict) and layout.get("version") != self._LAYOUT_VERSION:
            widths = {}   # shrunk by an older version (see get_layout): start from the defaults
        hidden = set(layout.get("hidden", [])) if isinstance(layout, dict) else set()
        for col in self.columns:
            w = widths.get(col.key)
            if isinstance(w, (int, float)) and w > 0:
                col.width = max(col.min_width, int(w))
            if col.hideable:
                col.visible = col.key not in hidden
        self.refresh()

    def see(self, key: str) -> None:
        if key not in self._keys:
            return
        index = self._keys.index(key)
        top = self.body.canvasy(0)
        height = self.body.winfo_height()
        y = index * self._rh
        total = max(1, len(self._keys) * self._rh)
        if y < top:
            self.body.yview_moveto(y / total)
        elif y + self._rh > top + height:
            self.body.yview_moveto(max(0, (y + self._rh - height)) / total)
        self.refresh()

    # ------------------------------------------------------------------ #
    # Geometry helpers
    # ------------------------------------------------------------------ #
    def _visible_columns(self) -> List[Column]:
        return [c for c in self.columns if c.visible]

    def _px(self, col: Column) -> int:
        return int(col.width * self._scale * self._fit_factor)

    def _total_width(self) -> int:
        return sum(self._px(c) for c in self._visible_columns())

    def _update_fit(self) -> None:
        if not self._fit_width:
            self._fit_factor = 1.0
            return
        natural = sum(int(c.width * self._scale) for c in self._visible_columns())
        available = self.body.winfo_width()
        self._fit_factor = min(1.0, available / natural) if natural and available > 50 else 1.0

    def _col_at(self, x: float) -> Optional[tuple]:
        left = 0
        for col in self._visible_columns():
            w = self._px(col)
            if left <= x < left + w:
                return col, left
            left += w
        return None

    def _row_at(self, y_canvas: float) -> Optional[str]:
        index = int(y_canvas // self._rh)
        if 0 <= index < len(self._keys):
            return self._keys[index]
        return None

    def _fit(self, text: str, width: int, font: tkfont.Font) -> str:
        if width <= 4:
            return ""
        key = (text, width, str(font))
        cached = self._fit_cache.get(key)
        if cached is not None:
            return cached
        if font.measure(text) <= width:
            result = text
        else:
            lo, hi = 0, len(text)
            while lo < hi:
                mid = (lo + hi + 1) // 2
                if font.measure(text[:mid] + "…") <= width:
                    lo = mid
                else:
                    hi = mid - 1
            result = text[:lo] + "…" if lo > 0 else ""
        if len(self._fit_cache) > 20000:
            self._fit_cache.clear()
        self._fit_cache[key] = result
        return result

    # ------------------------------------------------------------------ #
    # Drawing
    # ------------------------------------------------------------------ #
    def _draw_header(self) -> None:
        h = self.header
        h.delete("all")
        total = max(self._total_width(), self.body.winfo_width())
        h.configure(scrollregion=(0, 0, total, self._hh))
        h.create_rectangle(0, 0, total, self._hh, fill=self._c["header_bg"], width=0)
        x = 0
        pad = int(10 * self._scale)
        for col in self._visible_columns():
            w = self._px(col)
            title = col.title
            if col.key == self._sort_key:
                title += " ▼" if self._sort_reverse else " ▲"
            if col.kind == "check":
                title = "☐"
            text = self._fit(title, w - 2 * pad, self._font_bold)
            if col.anchor == "center" or col.kind == "check":
                h.create_text(x + w / 2, self._hh / 2, text=text, fill=self._c["header_text"],
                              font=self._font_bold, anchor="center")
            else:
                h.create_text(x + pad, self._hh / 2, text=text, fill=self._c["header_text"],
                              font=self._font_bold, anchor="w")
            h.create_line(x + w - 1, 6, x + w - 1, self._hh - 6, fill=self._c["border"])
            x += w
        h.create_line(0, self._hh - 1, total, self._hh - 1, fill=self._c["border"])
        h.xview_moveto(self.body.xview()[0])

    def _draw_body(self) -> None:
        c = self.body
        c.delete("all")
        width = max(self._total_width(), c.winfo_width())
        height = max(len(self._keys) * self._rh, c.winfo_height())
        c.configure(scrollregion=(0, 0, width, height))
        if not self._keys:
            if self._empty_text:
                c.create_text(c.winfo_width() / 2, 60, text=self._empty_text,
                              fill=self._c["muted"], font=self._font, anchor="center")
            return
        top = c.canvasy(0)
        first = max(0, int(top // self._rh))
        last = min(len(self._keys), int((top + c.winfo_height()) // self._rh) + 2)
        cols = self._visible_columns()
        pad = int(10 * self._scale)
        for index in range(first, last):
            key = self._keys[index]
            y = index * self._rh
            if key == self.focused:
                bg = self._c["select"]
            else:
                bg = self._c["alt"] if index % 2 else self._c["bg"]
            c.create_rectangle(0, y, width, y + self._rh, fill=bg, width=0)
            try:
                row = self._get_row(key)
            except Exception:  # noqa: BLE001 - a bad row must not break drawing
                row = {}
            muted = row.get("_muted", False)
            x = 0
            for col in cols:
                w = self._px(col)
                self._draw_cell(c, col, row.get(col.key), x, y, w, pad, muted)
                x += w
            bar = row.get("_bar")
            if bar:
                c.create_rectangle(0, y, max(3, int(3 * self._scale)), y + self._rh, fill=bar, width=0)
            c.create_line(0, y + self._rh - 1, width, y + self._rh - 1, fill=self._c["grid"])

    def _draw_cell(self, c: tk.Canvas, col: Column, value: Any, x: int, y: int, w: int,
                   pad: int, muted: bool) -> None:
        mid = y + self._rh / 2
        text_color = self._c["muted"] if muted else self._c["text"]
        if col.kind == "check":
            size = int(14 * self._scale)
            x0, y0 = x + (w - size) / 2, mid - size / 2
            if value:
                c.create_rectangle(x0, y0, x0 + size, y0 + size, fill=self._c["primary"],
                                   outline=self._c["primary"])
                c.create_line(x0 + size * .22, y0 + size * .52, x0 + size * .42, y0 + size * .72,
                              x0 + size * .78, y0 + size * .3, fill="#ffffff", width=max(2, int(2 * self._scale)))
            else:
                c.create_rectangle(x0, y0, x0 + size, y0 + size, outline=self._c["muted"])
            return
        if col.kind == "status":
            label, color = value if isinstance(value, tuple) else (str(value or ""), text_color)
            r = max(3, int(4 * self._scale))
            c.create_oval(x + pad, mid - r, x + pad + 2 * r, mid + r, fill=color, width=0)
            text = self._fit(label, w - 3 * pad - 2 * r, self._font)
            c.create_text(x + pad + 2 * r + int(7 * self._scale), mid, text=text, fill=color,
                          font=self._font, anchor="w")
            return
        if col.kind == "history":
            cells = value or []
            cw = max(3, int(5 * self._scale))
            gap = max(1, int(1 * self._scale))
            ch = int(self._rh * 0.42)
            n = len(cells)
            cx = x + pad
            for code in cells:
                color = self._c.get("hist_" + (code or "none"), self._c["hist_none"])
                c.create_rectangle(cx, mid - ch / 2, cx + cw, mid + ch / 2, fill=color, width=0)
                cx += cw + gap
                if cx > x + w - pad:
                    break
            return
        if isinstance(value, tuple):
            text, color = value[0], (value[1] or text_color)
        else:
            text, color = ("" if value is None else str(value)), text_color
        if muted:
            color = self._c["muted"]
        text = self._fit(text, w - 2 * pad, self._font)
        if col.anchor == "center":
            c.create_text(x + w / 2, mid, text=text, fill=color, font=self._font, anchor="center")
        elif col.anchor == "e":
            c.create_text(x + w - pad, mid, text=text, fill=color, font=self._font, anchor="e")
        else:
            c.create_text(x + pad, mid, text=text, fill=color, font=self._font, anchor="w")

    # ------------------------------------------------------------------ #
    # Scrolling
    # ------------------------------------------------------------------ #
    def _yview(self, *args: Any) -> None:
        self.body.yview(*args)
        self.redraw_now()

    def _xview(self, *args: Any) -> None:
        self.body.xview(*args)
        self.header.xview(*args)

    def _on_xscroll(self, first: str, last: str) -> None:
        self.hbar.set(first, last)
        self.header.xview_moveto(float(first))

    def _scroll(self, units: int) -> None:
        self.body.yview_scroll(units, "units")
        self._tip.hide()
        self.redraw_now()

    def _on_wheel(self, event: tk.Event) -> None:
        step = -1 if event.delta > 0 else 1
        self._scroll(step * 3)

    def _on_shift_wheel(self, event: tk.Event) -> None:
        self._xview("scroll", -1 if event.delta > 0 else 1, "units")

    # ------------------------------------------------------------------ #
    # Mouse - body
    # ------------------------------------------------------------------ #
    def _hit(self, event: tk.Event):
        key = self._row_at(self.body.canvasy(event.y))
        hit = self._col_at(self.body.canvasx(event.x))
        return key, hit

    def _on_click(self, event: tk.Event) -> None:
        self.body.focus_set()
        key, hit = self._hit(event)
        if key is None:
            return
        if hit is not None and hit[0].kind == "check":
            if self._on_toggle:
                self._on_toggle(key)
            return
        self.focused = key
        self.refresh()
        if self._on_select:
            self._on_select(key)

    def _on_double_click(self, event: tk.Event) -> None:
        key, hit = self._hit(event)
        if key is None or (hit is not None and hit[0].kind == "check"):
            return
        if self._on_double:
            self._on_double(key)

    def _on_right_click(self, event: tk.Event) -> None:
        key, _hit = self._hit(event)
        if key is None:
            return
        self.focused = key
        self.redraw_now()
        if self._on_context:
            self._on_context(key, event.x_root, event.y_root)

    def _on_motion(self, event: tk.Event) -> None:
        if self._tooltip_fn is None:
            return
        key, hit = self._hit(event)
        if key is None or hit is None:
            self._tip.hide()
            return
        col, left = hit
        index = -1
        if col.kind == "history":
            cw = max(3, int(5 * self._scale)) + max(1, int(1 * self._scale))
            index = int((self.body.canvasx(event.x) - left - int(10 * self._scale)) // cw)
        text = self._tooltip_fn(key, col.key, index)
        if text:
            self._tip.show(text, event.x_root, event.y_root)
        else:
            self._tip.hide()

    # ------------------------------------------------------------------ #
    # Mouse - header (sort, resize, column menu)
    # ------------------------------------------------------------------ #
    def _border_at(self, x: float) -> Optional[Column]:
        left = 0
        for col in self._visible_columns():
            left += self._px(col)
            if abs(x - left) <= self._RESIZE_GRIP:
                return col
        return None

    def _on_header_motion(self, event: tk.Event) -> None:
        x = self.header.canvasx(event.x)
        self.header.configure(cursor="sb_h_double_arrow" if self._border_at(x) else "")

    def _on_header_press(self, event: tk.Event) -> None:
        x = self.header.canvasx(event.x)
        col = self._border_at(x)
        if col is not None:
            self._resizing = (col, x, col.width)
            return
        self._resizing = None
        hit = self._col_at(x)
        if hit is None:
            return
        col = hit[0]
        if col.kind == "check":
            if self._on_toggle_all:
                self._on_toggle_all()
        elif col.sortable and self._on_sort:
            self._on_sort(col.key)

    def _on_header_drag(self, event: tk.Event) -> None:
        if self._resizing is None:
            return
        col, start_x, start_w = self._resizing
        dx = (self.header.canvasx(event.x) - start_x) / self._scale
        col.width = max(col.min_width, int(start_w + dx))
        self.redraw_now()

    def _on_header_release(self, event: tk.Event) -> None:
        if self._resizing is not None:
            self._resizing = None
            if self._on_layout_changed:
                self._on_layout_changed()

    def _on_header_menu(self, event: tk.Event) -> None:
        menu = tk.Menu(self, tearoff=0)
        for col in self.columns:
            if not col.hideable:
                continue
            var = tk.BooleanVar(value=col.visible)
            menu.add_checkbutton(
                label=col.title, variable=var,
                command=lambda c=col, v=var: self._set_visible(c, v.get()),
            )
            menu._vars = getattr(menu, "_vars", []) + [var]  # keep references
        try:
            menu.tk_popup(event.x_root, event.y_root)
        finally:
            menu.grab_release()

    def _set_visible(self, col: Column, visible: bool) -> None:
        col.visible = visible
        self.redraw_now()
        if self._on_layout_changed:
            self._on_layout_changed()
