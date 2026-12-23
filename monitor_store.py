"""
monitor_store.py
================
Persistent monitoring history in a local SQLite database
(``netmon_history.db`` next to the app).

Why SQLite: it is part of Python's standard library (nothing to install,
fully readable source - important for the security team), it keeps the
history across restarts, and it answers the report queries (24 h / 7 /
30 days) quickly. The old files (Devices.csv, settings.json, logs/) are not
touched; if the database is missing it is simply created.

Tables:
  checks    every single check (kept CHECKS_RETENTION_DAYS) - last-30 strip,
            24 h ping chart
  hourly    per device per hour totals (kept HISTORY_RETENTION_DAYS) -
            7/30-day reports without storing every check for a month
  events    status changes: Kəsilmə, Bərpa, Qeyri-stabil, ... (same retention)
  sessions  when the app was running - so reports can show the periods
            that were NOT monitored instead of counting them as up or down
  quality   latest packet-loss test per device

Robustness: every public method catches database errors, writes them to
logs/app_errors.log and returns an empty/neutral value - a storage problem
never crashes the UI. A damaged database file is renamed (*.corrupt-...)
and a fresh one is started; if even that fails, an in-memory database is
used for this session (``persistent`` becomes False).
"""

from __future__ import annotations

import datetime as _dt
import sqlite3
import threading
import time
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Sequence, Tuple

from logger import log_app_error
from status_model import CheckSample, QualityInfo

SCHEMA_VERSION = 1

_SCHEMA = """
CREATE TABLE IF NOT EXISTS checks(
    ts REAL NOT NULL, ip TEXT NOT NULL, ok INTEGER NOT NULL, ms REAL,
    sent INTEGER, received INTEGER, source TEXT);
CREATE INDEX IF NOT EXISTS idx_checks_ip_ts ON checks(ip, ts);
CREATE INDEX IF NOT EXISTS idx_checks_ts ON checks(ts);
CREATE TABLE IF NOT EXISTS hourly(
    hour REAL NOT NULL, ip TEXT NOT NULL, checks INTEGER NOT NULL DEFAULT 0,
    ok INTEGER NOT NULL DEFAULT 0, ms_sum REAL NOT NULL DEFAULT 0,
    ms_n INTEGER NOT NULL DEFAULT 0, sent INTEGER NOT NULL DEFAULT 0,
    received INTEGER NOT NULL DEFAULT 0, drops INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY(hour, ip));
CREATE TABLE IF NOT EXISTS events(
    id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL NOT NULL, ip TEXT, name TEXT,
    category TEXT, type TEXT, old TEXT, new TEXT, detail TEXT);
CREATE INDEX IF NOT EXISTS idx_events_ts ON events(ts);
CREATE INDEX IF NOT EXISTS idx_events_ip ON events(ip, ts);
CREATE TABLE IF NOT EXISTS sessions(
    id INTEGER PRIMARY KEY AUTOINCREMENT, start REAL NOT NULL, last REAL NOT NULL);
CREATE TABLE IF NOT EXISTS quality(
    ip TEXT PRIMARY KEY, ts REAL, sent INTEGER, received INTEGER,
    avg_ms REAL, max_ms REAL, unstable INTEGER);
CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT);
"""


class EventRow(tuple):
    """(id, ts, ip, name, category, type, old, new, detail)"""


class MonitorStore:
    """Thread-safe access to the history database."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.persistent = True
        self._lock = threading.RLock()
        self._last_ok: Dict[str, bool] = {}
        self._session_id: Optional[int] = None
        self._conn = self._open()

    # ------------------------------------------------------------------ #
    # Opening / schema
    # ------------------------------------------------------------------ #
    def _connect(self, target: str) -> sqlite3.Connection:
        conn = sqlite3.connect(target, timeout=10, check_same_thread=False)
        if target != ":memory:":
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=NORMAL")
        conn.executescript(_SCHEMA)
        conn.execute(
            "INSERT OR REPLACE INTO meta(key, value) VALUES('schema_version', ?)",
            (str(SCHEMA_VERSION),),
        )
        conn.commit()
        conn.execute("SELECT COUNT(*) FROM checks").fetchone()  # detects corruption early
        return conn

    def _open(self) -> sqlite3.Connection:
        try:
            return self._connect(str(self.path))
        except sqlite3.OperationalError as exc:
            # Cannot open/write (no permission, locked, path is a folder...):
            # NOT a damaged file - never rename anything, just run in memory.
            log_app_error(f"History database cannot be opened ({self.path}); using memory this session", exc)
        except sqlite3.DatabaseError as exc:
            # The file exists but is not a valid database (damaged): move it
            # aside (kept for inspection) and start a fresh one.
            log_app_error(f"History database unusable ({self.path.name}); starting a new one", exc)
            stamp = _dt.datetime.now().strftime("%Y%m%d-%H%M%S")
            for suffix in ("", "-wal", "-shm"):
                old = Path(str(self.path) + suffix)
                if old.exists():
                    try:
                        old.rename(Path(f"{self.path}{suffix}.corrupt-{stamp}"))
                    except OSError:
                        pass
            try:
                return self._connect(str(self.path))
            except sqlite3.Error as exc2:
                log_app_error("History database: falling back to memory for this session", exc2)
        except (sqlite3.Error, OSError) as exc:
            log_app_error("History database: falling back to memory for this session", exc)
        self.persistent = False
        return self._connect(":memory:")

    def close(self) -> None:
        with self._lock:
            try:
                self._conn.close()
            except sqlite3.Error:
                pass

    # ------------------------------------------------------------------ #
    # Writing
    # ------------------------------------------------------------------ #
    def add_checks(self, records: Sequence[Tuple[str, CheckSample]]) -> None:
        """Store a batch of checks (one transaction) and update hourly totals."""
        if not records:
            return
        with self._lock:
            try:
                with self._conn:
                    self._conn.executemany(
                        "INSERT INTO checks(ts, ip, ok, ms, sent, received, source) "
                        "VALUES(?,?,?,?,?,?,?)",
                        [
                            (s.ts, ip, int(s.ok), s.ms, s.sent, s.received, s.source)
                            for ip, s in records
                        ],
                    )
                    for ip, s in sorted(records, key=lambda r: r[1].ts):
                        prev_ok = self._last_ok.get(ip)
                        if prev_ok is None:
                            prev_ok = self._query_last_ok(ip, s.ts)
                        drop = 1 if (prev_ok and not s.ok) else 0
                        self._last_ok[ip] = s.ok
                        hour = s.ts - (s.ts % 3600)
                        self._conn.execute(
                            "INSERT INTO hourly(hour, ip, checks, ok, ms_sum, ms_n, sent, received, drops) "
                            "VALUES(?,?,1,?,?,?,?,?,?) "
                            "ON CONFLICT(hour, ip) DO UPDATE SET checks=checks+1, ok=ok+excluded.ok, "
                            "ms_sum=ms_sum+excluded.ms_sum, ms_n=ms_n+excluded.ms_n, "
                            "sent=sent+excluded.sent, received=received+excluded.received, "
                            "drops=drops+excluded.drops",
                            (
                                hour, ip, int(s.ok),
                                s.ms if (s.ok and s.ms is not None) else 0.0,
                                1 if (s.ok and s.ms is not None) else 0,
                                s.sent, s.received, drop,
                            ),
                        )
            except sqlite3.Error as exc:
                log_app_error("History database: saving checks failed", exc)

    def _query_last_ok(self, ip: str, before_ts: float) -> Optional[bool]:
        row = self._conn.execute(
            "SELECT ok FROM checks WHERE ip=? AND ts<? ORDER BY ts DESC LIMIT 1", (ip, before_ts)
        ).fetchone()
        return bool(row[0]) if row else None

    def add_event(
        self, ip: str, name: str, category: str, kind: str,
        old: str = "", new: str = "", detail: str = "", ts: Optional[float] = None,
    ) -> None:
        with self._lock:
            try:
                with self._conn:
                    self._conn.execute(
                        "INSERT INTO events(ts, ip, name, category, type, old, new, detail) "
                        "VALUES(?,?,?,?,?,?,?,?)",
                        (ts if ts is not None else time.time(), ip, name, category, kind, old, new, detail),
                    )
            except sqlite3.Error as exc:
                log_app_error("History database: saving an event failed", exc)

    def save_quality(self, ip: str, q: QualityInfo) -> None:
        with self._lock:
            try:
                with self._conn:
                    self._conn.execute(
                        "INSERT OR REPLACE INTO quality(ip, ts, sent, received, avg_ms, max_ms, unstable) "
                        "VALUES(?,?,?,?,?,?,?)",
                        (ip, q.ts, q.sent, q.received, q.avg_ms, q.max_ms, int(q.unstable)),
                    )
            except sqlite3.Error as exc:
                log_app_error("History database: saving a loss test failed", exc)

    def forget_failures(self, ip: str, start_ts: float, end_ts: float) -> None:
        """Delete failed checks of ``ip`` in [start_ts, end_ts) and clear a
        loss-test "unstable" flag set since start_ts - used after
        maintenance, so a restart doesn't bring the planned drops back.
        Hourly totals (reports) keep counting them: they did happen."""
        with self._lock:
            try:
                with self._conn:
                    self._conn.execute(
                        "DELETE FROM checks WHERE ip=? AND ok=0 AND ts>=? AND ts<?", (ip, start_ts, end_ts))
                    self._conn.execute(
                        "UPDATE quality SET unstable=0 WHERE ip=? AND ts>=?", (ip, start_ts))
            except sqlite3.Error as exc:
                log_app_error("History database: forgetting maintenance drops failed", exc)

    def rename_ip(self, old_ip: str, new_ip: str) -> None:
        """Keep a device's history when its IP is edited."""
        with self._lock:
            try:
                with self._conn:
                    for table in ("checks", "hourly", "events"):
                        self._conn.execute(f"UPDATE {table} SET ip=? WHERE ip=?", (new_ip, old_ip))
                    self._conn.execute("DELETE FROM quality WHERE ip=?", (new_ip,))
                    self._conn.execute("UPDATE quality SET ip=? WHERE ip=?", (new_ip, old_ip))
                if old_ip in self._last_ok:
                    self._last_ok[new_ip] = self._last_ok.pop(old_ip)
            except sqlite3.Error as exc:
                log_app_error("History database: renaming an IP failed", exc)

    # ------------------------------------------------------------------ #
    # Sessions (monitoring coverage)
    # ------------------------------------------------------------------ #
    def start_session(self) -> None:
        now = time.time()
        with self._lock:
            try:
                with self._conn:
                    cur = self._conn.execute(
                        "INSERT INTO sessions(start, last) VALUES(?, ?)", (now, now)
                    )
                    self._session_id = cur.lastrowid
            except sqlite3.Error as exc:
                log_app_error("History database: session start failed", exc)

    def end_session(self) -> None:
        """Stop counting time as monitored (e.g. this PC lost its network)."""
        self.heartbeat()
        self._session_id = None

    def heartbeat(self) -> None:
        """Called every minute while the app runs."""
        if self._session_id is None:
            return
        with self._lock:
            try:
                with self._conn:
                    self._conn.execute(
                        "UPDATE sessions SET last=? WHERE id=?", (time.time(), self._session_id)
                    )
            except sqlite3.Error as exc:
                log_app_error("History database: heartbeat failed", exc)

    def coverage(self, since: float, until: float) -> float:
        """Seconds within [since, until] during which the app was running."""
        with self._lock:
            try:
                rows = self._conn.execute(
                    "SELECT start, last FROM sessions WHERE last>=? AND start<=?", (since, until)
                ).fetchall()
            except sqlite3.Error as exc:
                log_app_error("History database: coverage query failed", exc)
                return 0.0
        # Merge overlapping sessions so nothing is counted twice; a session
        # counts until its last heartbeat (+1 minute, the heartbeat period).
        spans = sorted((max(s, since), min(l + 60, until)) for s, l in rows)
        total = 0.0
        cur_start = cur_end = None
        for s, e in spans:
            if e <= s:
                continue
            if cur_end is None or s > cur_end:
                if cur_end is not None:
                    total += cur_end - cur_start
                cur_start, cur_end = s, e
            else:
                cur_end = max(cur_end, e)
        if cur_end is not None:
            total += cur_end - cur_start
        return total

    # ------------------------------------------------------------------ #
    # Reading
    # ------------------------------------------------------------------ #
    @staticmethod
    def _sample(row: Sequence) -> CheckSample:
        ts, ok, ms, sent, received, source = row
        return CheckSample(
            ts=ts, ok=bool(ok), ms=ms, sent=sent or 0, received=received or 0, source=source or ""
        )

    def recent_samples(self, per_device: int, since: float) -> Dict[str, List[CheckSample]]:
        """The newest ``per_device`` checks of every device (oldest first)."""
        with self._lock:
            try:
                rows = self._conn.execute(
                    "SELECT ip, ts, ok, ms, sent, received, source FROM ("
                    " SELECT *, ROW_NUMBER() OVER (PARTITION BY ip ORDER BY ts DESC) AS rn"
                    " FROM checks WHERE ts>=?) WHERE rn<=? ORDER BY ip, ts",
                    (since, per_device),
                ).fetchall()
            except sqlite3.Error as exc:
                log_app_error("History database: loading recent checks failed", exc)
                return {}
        result: Dict[str, List[CheckSample]] = {}
        for row in rows:
            result.setdefault(row[0], []).append(self._sample(row[1:]))
        for ip, items in result.items():
            self._last_ok.setdefault(ip, items[-1].ok)
        return result

    def samples_since(self, ip: str, since: float) -> List[CheckSample]:
        with self._lock:
            try:
                rows = self._conn.execute(
                    "SELECT ts, ok, ms, sent, received, source FROM checks "
                    "WHERE ip=? AND ts>=? ORDER BY ts",
                    (ip, since),
                ).fetchall()
            except sqlite3.Error as exc:
                log_app_error("History database: loading checks failed", exc)
                return []
        return [self._sample(r) for r in rows]

    def events(
        self, since: float, ip: Optional[str] = None, kinds: Optional[Iterable[str]] = None,
        limit: int = 5000,
    ) -> List[tuple]:
        """Events newest first: (id, ts, ip, name, category, type, old, new, detail)."""
        sql = "SELECT id, ts, ip, name, category, type, old, new, detail FROM events WHERE ts>=?"
        params: list = [since]
        if ip is not None:
            sql += " AND ip=?"
            params.append(ip)
        kinds = list(kinds) if kinds else []
        if kinds:
            sql += " AND type IN (%s)" % ",".join("?" * len(kinds))
            params.extend(kinds)
        sql += " ORDER BY ts DESC LIMIT ?"
        params.append(limit)
        with self._lock:
            try:
                return self._conn.execute(sql, params).fetchall()
            except sqlite3.Error as exc:
                log_app_error("History database: loading events failed", exc)
                return []

    def event_counts_by_hour(self, since: float, kinds: Iterable[str]) -> Dict[Tuple[int, str], int]:
        """{(hour index since ``since``, type): count} for the dashboard chart."""
        kinds = list(kinds)
        if not kinds:
            return {}
        with self._lock:
            try:
                rows = self._conn.execute(
                    "SELECT CAST((ts-?)/3600 AS INTEGER) AS h, type, COUNT(*) FROM events "
                    "WHERE ts>=? AND type IN (%s) GROUP BY h, type" % ",".join("?" * len(kinds)),
                    [since, since, *kinds],
                ).fetchall()
            except sqlite3.Error as exc:
                log_app_error("History database: event chart query failed", exc)
                return {}
        return {(int(h), t): n for h, t, n in rows}

    def totals_since(self, since: float) -> Dict[str, Dict[str, float]]:
        """Per device totals from the hourly table (whole hours since ``since``)."""
        hour = since - (since % 3600)
        with self._lock:
            try:
                rows = self._conn.execute(
                    "SELECT ip, SUM(checks), SUM(ok), SUM(ms_sum), SUM(ms_n), SUM(sent), "
                    "SUM(received), SUM(drops) FROM hourly WHERE hour>=? GROUP BY ip",
                    (hour,),
                ).fetchall()
            except sqlite3.Error as exc:
                log_app_error("History database: report query failed", exc)
                return {}
        keys = ("checks", "ok", "ms_sum", "ms_n", "sent", "received", "drops")
        return {r[0]: dict(zip(keys, (v or 0 for v in r[1:]))) for r in rows}

    def load_quality(self, since: float) -> Dict[str, QualityInfo]:
        with self._lock:
            try:
                rows = self._conn.execute(
                    "SELECT ip, ts, sent, received, avg_ms, max_ms, unstable FROM quality WHERE ts>=?",
                    (since,),
                ).fetchall()
            except sqlite3.Error as exc:
                log_app_error("History database: loading loss tests failed", exc)
                return {}
        return {
            ip: QualityInfo(ts=ts, sent=sent or 0, received=rec or 0, avg_ms=avg, max_ms=mx, unstable=bool(un))
            for ip, ts, sent, rec, avg, mx, un in rows
        }

    # ------------------------------------------------------------------ #
    # Retention
    # ------------------------------------------------------------------ #
    def cleanup(self, checks_days: int, history_days: int) -> None:
        """Delete data older than the retention periods."""
        now = time.time()
        with self._lock:
            try:
                with self._conn:
                    self._conn.execute("DELETE FROM checks WHERE ts<?", (now - checks_days * 86400,))
                    cutoff = now - history_days * 86400
                    self._conn.execute("DELETE FROM hourly WHERE hour<?", (cutoff,))
                    self._conn.execute("DELETE FROM events WHERE ts<?", (cutoff,))
                    self._conn.execute("DELETE FROM sessions WHERE last<?", (cutoff,))
                    self._conn.execute("DELETE FROM quality WHERE ts<?", (cutoff,))
            except sqlite3.Error as exc:
                log_app_error("History database: cleanup failed", exc)
