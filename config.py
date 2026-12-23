"""
config.py
=========
Centralized configuration for the NetworkChecker application.

Keeping every constant and path in a single module makes the rest of the
codebase easy to read and, more importantly, easy to extend. Future
features described in the roadmap (Auto Refresh, HTTP Login checks,
Port Scanner, Printer/Camera checks, Excel export, Search box, Dark
Mode, Settings screen) can all read/write their own settings here
without touching business logic in the other modules.
"""

from __future__ import annotations

import platform
import sys
from pathlib import Path

# --------------------------------------------------------------------------- #
# Application metadata
# --------------------------------------------------------------------------- #
APP_NAME: str = "NetMon"
APP_VERSION: str = "3.4.0"
APP_AUTHOR: str = "Jahandar Talibov"   # shown at the bottom of the Settings screen
WINDOW_TITLE: str = f"{APP_NAME} v{APP_VERSION}"
WINDOW_MIN_SIZE: tuple[int, int] = (1000, 620)

# --------------------------------------------------------------------------- #
# Paths
# --------------------------------------------------------------------------- #
# When PyInstaller builds a --onefile executable, the running script is
# extracted into a temporary folder (sys._MEIPASS) and `__file__` no longer
# points next to the real .exe. We detect that "frozen" state and anchor all
# paths to the folder containing the .exe instead, so Devices.csv and the
# logs/ folder are always found next to wherever the user puts the app.
if getattr(sys, "frozen", False):
    BASE_DIR: Path = Path(sys.executable).resolve().parent
else:
    BASE_DIR = Path(__file__).resolve().parent

CSV_FILE_PATH: Path = BASE_DIR / "Devices.csv"
LOGS_DIR: Path = BASE_DIR / "logs"
ASSETS_DIR: Path = BASE_DIR / "assets"

# Scan logs are written to ONE file per day (logs/YYYY-MM-DD.txt); every
# check cycle appends a block to today's file. Daily files older than this
# many days are deleted automatically (also old per-scan files named
# YYYY-MM-DD_HH-MM-SS.txt left over from earlier versions). Does not touch
# email_errors.log / push_errors.log / app_errors.log.
LOG_RETENTION_DAYS: int = 14

# Auto Refresh rules write only the devices that did NOT answer, plus one
# summary line per scan ("48 cihaz: 47 OK, 1 ERROR"). With several 1-minute
# rules, logging every OK device produced ~20 MB per day. Manual checks
# always log every device. Set True to log every device again.
LOG_AUTO_REFRESH_OK_RESULTS: bool = False

# Unexpected program errors (with full traceback) are appended to
# logs/app_errors.log. When it grows past this size it is renamed to
# app_errors.old.log and a fresh file is started, so it can never fill the disk.
APP_ERRORS_LOG_MAX_BYTES: int = 1_000_000

# Before every change the app makes to Devices.csv (add / edit / delete /
# (de)activate), a timestamped copy of the current file is saved here.
# Only the newest MAX_CSV_BACKUPS copies are kept. To undo a mistake,
# close the app and copy the wanted backup back over Devices.csv.
BACKUP_DIR: Path = BASE_DIR / "backups"
MAX_CSV_BACKUPS: int = 20

# --------------------------------------------------------------------------- #
# CSV settings
# --------------------------------------------------------------------------- #
CSV_DELIMITER: str = ";"
CSV_IP_COLUMN: str = "IP"
CSV_LOCATION_COLUMN: str = "YER"  # "Location" column header used in Devices.csv
CSV_CATEGORY_COLUMN: str = "TIP"  # "Category/Type" column header used in Devices.csv
CSV_ACTIVE_COLUMN: str = "AKTIV"  # "Active" column header used in Devices.csv (optional)

# Placeholder location used when the YER cell is blank. Devices with this
# location get their name auto-resolved (reverse DNS / NetBIOS) when online.
UNKNOWN_LOCATION: str = "Unknown"

# Values in the AKTIV column (case-insensitive) that mean "temporarily
# disabled - don't ping this device automatically". Anything else,
# including a blank cell or a missing AKTIV column entirely, means
# active (this keeps old CSV files without an AKTIV column working
# exactly as before - every device stays active by default).
INACTIVE_MARKERS: frozenset[str] = frozenset({"xeyr", "no", "0", "deaktiv", "false", "passiv"})
DEVICE_ACTIVE_VALUE: str = "Bəli"      # written into AKTIV when re-activating a device
DEVICE_INACTIVE_VALUE: str = "Xeyr"    # written into AKTIV when deactivating a device

# --------------------------------------------------------------------------- #
# Device categories
# --------------------------------------------------------------------------- #
# Values must match exactly what appears in the "TIP" column of Devices.csv
# (case-sensitive). Rows with an empty/unrecognized category fall back to
# DEFAULT_CATEGORY. The category FILTER in the GUI is multi-select
# (checkboxes) - there is no "all" category value; leaving every checkbox
# unticked means "no filter" (ping everything).
CATEGORY_ACCESS_POINT: str = "Access Point"
CATEGORY_CAMERA: str = "Camera"
CATEGORY_FINGERPRINT: str = "Fingerprint"
CATEGORY_PRINTER: str = "Printer"
DEFAULT_CATEGORY: str = "Other"

# Order controls the left-to-right order of the category filter checkboxes.
# New categories added from the GUI ("+ Kateqoriya") are appended after
# these and persisted separately in categories.json (see category_store.py);
# DEFAULT_CATEGORY should always stay last.
CATEGORIES: tuple[str, ...] = (
    CATEGORY_ACCESS_POINT,
    CATEGORY_CAMERA,
    CATEGORY_FINGERPRINT,
    CATEGORY_PRINTER,
    DEFAULT_CATEGORY,
)

# The set of "real" category names that a TIP cell must match (exactly) to be
# kept as-is. Anything else typed in the TIP column - "Switch", "Router",
# "Modem", a typo, or a blank cell - is automatically normalized to
# DEFAULT_CATEGORY by csv_reader.py, so the user never has to type "Other"
# by hand for miscellaneous equipment. (The GUI merges this with any
# custom categories from categories.json before building the CSVReader -
# see NetworkCheckerApp._get_known_category_names in gui.py.)
KNOWN_CATEGORIES: frozenset[str] = frozenset(
    {CATEGORY_ACCESS_POINT, CATEGORY_CAMERA, CATEGORY_FINGERPRINT, CATEGORY_PRINTER}
)

# --------------------------------------------------------------------------- #
# Reserved / free IP addresses (v3.2)
# --------------------------------------------------------------------------- #
# Rows whose TIP is one of these are NOT devices: they are IP addresses
# kept aside for future equipment ("Rezerv") or known to be unused
# ("Boş IP"). They are never pinged, never counted in KPIs / reports and
# never alert - the app lists them on the separate "Rezerv / Boş IP"
# screen, from where one click turns an address into a real device.
# Matching is case-insensitive ("rezerv" typed in Excel works too).
CATEGORY_RESERVED: str = "Rezerv"
CATEGORY_FREE_IP: str = "Boş IP"
PLACEHOLDER_CATEGORIES: tuple[str, ...] = (CATEGORY_RESERVED, CATEGORY_FREE_IP)

# --------------------------------------------------------------------------- #
# Devices.csv layout (v3.2)
# --------------------------------------------------------------------------- #
# Every time the app saves Devices.csv it groups the rows by category
# (TIP) and sorts each group by IP, with a title row above each group:
#
#     ;### Camera (130) ###;;
#
# A title row has an EMPTY IP cell, so every NetMon version (old ones too)
# skips it when reading. Groups follow this order; any other category
# comes next (alphabetically), then blank/"Other", reserved/free IPs last.
CSV_GROUP_ORDER: tuple[str, ...] = (
    "Router", "Switch", CATEGORY_ACCESS_POINT, CATEGORY_CAMERA, "NVR",
    CATEGORY_FINGERPRINT, CATEGORY_PRINTER,
)
CSV_GROUP_TITLE: str = "### {category} ({count}) ###"

# "+ Cihaz əlavə et" accepts a range ("192.168.24.1-50" or
# "192.168.24.1-192.168.24.50"); this caps how many IPs one range may add.
MAX_IP_RANGE: int = 256

# --------------------------------------------------------------------------- #
# Ping engine settings
# --------------------------------------------------------------------------- #
# A device is first pinged PING_QUICK_COUNT time(s). If it answers, it is
# ONLINE and we stop there (fast - most devices are online). Only if it
# does NOT answer is it pinged again (PING_COUNT - PING_QUICK_COUNT more
# times) before being declared offline, so one lost packet never causes a
# false ERROR. ALERT_FAILURE_THRESHOLD below adds a second safety net.
PING_COUNT: int = 4                 # Max ICMP echo requests per device per check
PING_QUICK_COUNT: int = 1           # Requests in the first (quick) attempt
PING_TIMEOUT_MS: int = 1000         # Timeout (ms) for each individual echo request
MAX_WORKERS: int = 50               # Max concurrent threads in the ping pool
IS_WINDOWS: bool = platform.system().lower() == "windows"

# Auto-resolved device names (reverse DNS / NetBIOS, only for devices with
# a blank YER) are remembered for this many minutes, so the slow lookup is
# not repeated on every Auto Refresh cycle.
HOSTNAME_CACHE_MINUTES: int = 60

# --------------------------------------------------------------------------- #
# Single-instance guard
# --------------------------------------------------------------------------- #
# Binding this local-only TCP port acts as a simple cross-platform mutex
# (see main.py) so a person double-clicking the app twice doesn't end up
# with two copies both pinging and both sending duplicate alerts. Pick a
# high, unlikely-to-collide port; change it only if it conflicts with
# something else on your network's machines.
SINGLE_INSTANCE_PORT: int = 47234

# --------------------------------------------------------------------------- #
# Auto-update settings (optional, local network only)
# --------------------------------------------------------------------------- #
# Lets every installed copy of NetworkChecker.exe check a shared folder
# on your local network for a newer build and self-update - no internet,
# no dedicated update server needed.
#
# One-time setup, on your side:
#   1. Create a shared folder other computers can read, e.g.
#      \\SERVER\NetworkChecker\
#   2. Every time you publish a new build, put TWO files there:
#      - NetworkChecker.exe  (the new build, matching UPDATE_EXE_NAME)
#      - version.txt         (just the version number, e.g. "1.1" -
#        nothing else in the file, must match the new build's
#        APP_VERSION above)
#   3. Set UPDATE_ENABLED = True and UPDATE_SERVER_PATH below (do this
#      once, in the version you're about to distribute).
#
# From then on, every client checks that folder on startup (and via the
# "Yeniləmələri Yoxla" button) and offers to self-update automatically
# whenever version.txt differs from its own APP_VERSION.
UPDATE_ENABLED: bool = False
UPDATE_SERVER_PATH: str = r""  # e.g. r"\\SERVER\NetworkChecker"
UPDATE_EXE_NAME: str = "NetworkChecker.exe"
UPDATE_VERSION_FILE: str = "version.txt"

# --------------------------------------------------------------------------- #
# Auto Refresh settings
# --------------------------------------------------------------------------- #
# Label -> interval in minutes, shown in the toolbar's interval dropdown.
# 5 minutes is the recommended default: a full scan only takes a few
# seconds (thanks to the parallel ping engine), so 5 minutes adds no
# meaningful network load, while still catching an offline Access Point
# fast enough that IT finds out before too many warehouse staff are
# affected. Adjust freely - 1 minute for tighter monitoring, 30-60 for a
# lighter touch on a stable network.
AUTO_REFRESH_INTERVALS: dict[str, int] = {
    "1 dəqiqə": 1,
    "5 dəqiqə": 5,
    "10 dəqiqə": 10,
    "15 dəqiqə": 15,
    "30 dəqiqə": 30,
    "60 dəqiqə": 60,
}
DEFAULT_AUTO_REFRESH_LABEL: str = "5 dəqiqə"
DEFAULT_AUTO_REFRESH_MINUTES: int = 5

# Auto Refresh rules run SILENTLY in the background: they never add or
# remove table rows, never touch the status bar and never disable buttons,
# so you can keep clicking around while they work. This switch controls
# one extra nicety: when True, rows that are ALREADY on screen get their
# Ping/Status/"Son Yoxlama" values refreshed in place (no flicker, your
# selection/scroll position/right-click target are untouched). When False,
# background scans are completely invisible - they only feed alerts, the
# 24h summary and the log files.
AUTO_REFRESH_UPDATES_VISIBLE_ROWS: bool = True

# --------------------------------------------------------------------------- #
# Alert flapping protection
# --------------------------------------------------------------------------- #
# How many CONSECUTIVE failed checks a device must accumulate before an
# alert (popup/beep/email/push) fires for it. 2 means "don't alert on a
# single blip - only once it fails twice in a row", which filters out
# devices that flap in and out (a weak-signal AP can otherwise generate
# an alert every single minute). Set to 1 to alert immediately on the
# first failure, as before.
ALERT_FAILURE_THRESHOLD: int = 2

# Alerts that arrive within this many seconds are sent as ONE push and
# shown in ONE window (a whole subnet going down = one message, not 200).
ALERT_BATCH_SECONDS: int = 3
# This many (or more) devices confirmed down together = "Kütləvi kəsilmə"
# (probably an uplink / switch / router problem): the message groups the
# devices by subnet, and no packet-loss tests are started for the devices
# that come back afterwards.
MASS_OUTAGE_DEVICES: int = 20
# --- This PC's own network ----------------------------------------------
# When THIS computer loses its network (cable out, Wi-Fi down, gateway dead)
# monitoring PAUSES instead of reporting every device as down / losing
# packets. A scan is suspicious when at least LOCAL_CHECK_MIN_FAILED devices
# and LOCAL_CHECK_FAIL_PERCENT % of it failed; then the reference IPs are
# pinged: LOCAL_CHECK_HOSTS (Settings) or, if empty, the PC's default
# gateway. If none answers, the scan is thrown away (nothing recorded, no
# alerts) and monitoring waits; every NET_PROBE_SECONDS it checks again and
# resumes automatically. The pause is shown as "not monitored" in reports.
LOCAL_NETWORK_CHECK_ENABLED: bool = True
LOCAL_CHECK_HOSTS: tuple[str, ...] = ()
LOCAL_CHECK_MIN_FAILED: int = 5
LOCAL_CHECK_FAIL_PERCENT: int = 50
NET_PROBE_SECONDS: int = 15

# The alert beep sounds at most once per this many seconds.
ALERT_BEEP_MIN_INTERVAL_S: int = 10

# Fast confirmation ("ping -t" watch): as soon as a device FAILS a check
# (but has not reached ALERT_FAILURE_THRESHOLD yet), it is pinged once a
# second, like `ping -t`, for this many seconds:
#   * any reply  -> it was just a blip: no alert, failure count reset;
#   * no reply at all during the whole time -> counts as the next failed
#     check, so with the default threshold of 2 the alert goes out right
#     away instead of waiting for the next scheduled check.
# The watch runs in the background and never delays other scans.
# Set to 0 to turn it off (then the alert waits for the next check).
ALERT_WATCH_SECONDS: int = 10

# Unstable-device detection (packet loss). A device becomes "suspicious" when
#   (A) it answered a check but at least UNSTABLE_TRIGGER_LOST of the pings
#       were lost, or
#   (B) it failed a check and then answered during the "ping -t" watch.
# A suspicious device gets a background loss test: first
# UNSTABLE_PRECHECK_PINGS pings; if all answer (stable) or none answer
# (simply down) the test stops; otherwise it continues up to
# UNSTABLE_TEST_PINGS pings (~1 per second). UNSTABLE_LOSS_THRESHOLD or more
# lost -> "unstable": orange row, loss shown in the "Itki" column.
# The same device is tested at most once per UNSTABLE_TEST_COOLDOWN_MIN.
UNSTABLE_DETECTION_ENABLED: bool = True
UNSTABLE_TRIGGER_LOST: int = 2
UNSTABLE_PRECHECK_PINGS: int = 10
UNSTABLE_TEST_PINGS: int = 100
UNSTABLE_LOSS_THRESHOLD: int = 5
UNSTABLE_TEST_COOLDOWN_MIN: int = 30
UNSTABLE_MAX_PARALLEL_TESTS: int = 20

# v3.2.2: unstable devices are NOT pushed / emailed the moment they are
# found - they are reported once a day, in the morning Daily report
# (DAILY_REPORT_TIME), together with the devices that were unstable during
# the last 24 h. The table, events and logs still show them immediately.
# Set True to get the old instant "Qeyri-stabil" push back.
UNSTABLE_INSTANT_ALERTS: bool = False

# Daily loss scan: once a day, at DAILY_LOSS_SCAN_TIME (24h "HH:MM"), EVERY
# active device gets the same loss test (10 pings; only if some are lost,
# continue to 100) - so devices with light packet loss, which rarely look
# suspicious during normal checks, are found too. Runs in the background.
# Chosen before DAILY_REPORT_TIME so the morning report includes the
# results. If the app starts later that day, it runs 5 minutes after start.
DAILY_LOSS_SCAN_ENABLED: bool = True
DAILY_LOSS_SCAN_TIME: str = "08:30"

# Night quiet hours (this PC's clock, 24h "HH:MM"; may cross midnight).
# Between QUIET_HOURS_START and QUIET_HOURS_END, PHONE notifications (push /
# email) are sent only for devices whose category is in
# QUIET_HOURS_ALLOWED_CATEGORIES. Everything else is held back - not lost:
# right after the quiet hours end, ONE summary push lists what happened at
# night (went offline / came back / unstable) and which of those devices are
# STILL not answering. The on-screen popup and the log are not affected.
# QUIET_HOURS_ENABLED is only the FIRST-RUN default: afterwards the
# "Gecə rejimi" switch in the window turns it on/off and remembers the
# choice in settings.json.
QUIET_HOURS_ENABLED: bool = True
QUIET_HOURS_START: str = "00:00"
QUIET_HOURS_END: str = "07:00"
QUIET_HOURS_ALLOWED_CATEGORIES: tuple[str, ...] = ("Access Point", "Switch")

# --------------------------------------------------------------------------- #
# Device history / summary
# --------------------------------------------------------------------------- #
# Rolling window (hours) used by the "24 saatlıq xülasə" report, and the
# max number of events kept per device so memory stays bounded during
# long unattended runs.
HISTORY_WINDOW_HOURS: int = 24
HISTORY_MAX_EVENTS_PER_DEVICE: int = 500

# --------------------------------------------------------------------------- #
# Email alert settings (optional)
# --------------------------------------------------------------------------- #
# Fill these in to receive an email - and therefore a phone push
# notification via the Gmail app - whenever a device that was online goes
# offline. Leave EMAIL_ENABLED as False to disable email alerts entirely
# (the app still shows the on-screen popup + beep either way).
#
# Gmail setup (one-time):
#   1. Enable 2-Step Verification on the Gmail account:
#      https://myaccount.google.com/security
#   2. Google Account -> Security -> "App passwords" -> create one for
#      "Mail". Google gives you a 16-character password.
#   3. Paste that 16-character password below as EMAIL_APP_PASSWORD -
#      NOT the normal Gmail password, which will NOT work here.
#
# Requires the computer to reach smtp.gmail.com on port 587.
EMAIL_ENABLED: bool = False
EMAIL_SMTP_SERVER: str = "smtp.gmail.com"
EMAIL_SMTP_PORT: int = 587
EMAIL_SENDER_ADDRESS: str = ""            # e.g. "netchecker.alerts@gmail.com"
EMAIL_APP_PASSWORD: str = ""              # 16-character Gmail App Password
EMAIL_RECIPIENTS: tuple[str, ...] = ()    # e.g. ("your.name@gmail.com",)

# --------------------------------------------------------------------------- #
# Push notification settings via ntfy.sh (optional)
# --------------------------------------------------------------------------- #
# ntfy.sh delivers a phone push notification over plain HTTPS (port 443) -
# the same port and traffic pattern as normal web browsing. Use this if
# EMAIL_ENABLED alerts get blocked/reset by a corporate firewall or
# antivirus that specifically inspects and blocks SMTP traffic (as SMTP
# deep-packet-inspection commonly does, even when the SMTP port itself
# shows as "open").
#
# Setup (one-time, no account needed):
#   1. Install the "ntfy" app on your phone (App Store / Google Play).
#   2. Pick a topic name that's hard to guess - anyone who knows the exact
#      topic name can read your alerts, since public ntfy.sh topics are
#      not private/authenticated. Something like:
#      "networkchecker-<yourcompany>-<random letters/numbers>"
#   3. In the ntfy app, tap "+" and subscribe to that exact topic name.
#   4. In NetMon open Settings -> "Telefon bildirişləri (ntfy)", enter the
#      same topic and save. It is stored in settings.json, NOT here, and is
#      applied immediately. NTFY_ENABLED / NTFY_TOPIC below are only the
#      defaults for a fresh installation.
NTFY_ENABLED: bool = True
NTFY_SERVER: str = "https://ntfy.sh"
NTFY_TOPIC: str = ""   # leave empty here - each user sets their own in Settings

# Send a push when a device that was alerted as OFFLINE answers again
# ("back online, was down 12 min").
RECOVERY_PUSH_ENABLED: bool = True

# "Texniki iş" (maintenance) mode - v3.3. While it is on, the covered
# devices send NO alerts, get NO packet-loss tests, and when it ends the
# drops caused during the work are forgotten (so re-plugged devices do not
# show up as "Qeyri-stabil"); the devices are then checked once and a short
# report is pushed to the phone. Start/stop it with the "🛠 Texniki iş"
# button, or from the phone by sending a message to the same ntfy topic
# (see maintenance.py for the commands, e.g. "texniki 30 ANBAR", "bitdi").
# Anyone who knows NTFY_TOPIC can send these commands - keep the topic name
# hard to guess. NTFY_COMMANDS_ENABLED = False turns the phone part off.
NTFY_COMMANDS_ENABLED: bool = True
NTFY_COMMAND_POLL_SECONDS: int = 30
MAINTENANCE_DEFAULT_MINUTES: int = 60
MAINTENANCE_MAX_MINUTES: int = 480

# Once a day, at DAILY_REPORT_TIME (24h "HH:MM", this PC's clock), send a
# short "NetMon is running" summary push. If this message does NOT arrive
# one morning, the app or the PC is not running - silence is no longer
# mistaken for "everything is fine". If the app is started after that time
# and today's report was not sent yet, it is sent ~10 minutes after start.
DAILY_REPORT_ENABLED: bool = True
DAILY_REPORT_TIME: str = "09:00"

# --------------------------------------------------------------------------- #
# GUI colors - dark navy theme
# --------------------------------------------------------------------------- #
# The app now always runs in a single, consistent dark theme (rather than
# following the OS light/dark setting) - this both matches the requested
# look and permanently avoids the "white text on white background" bug
# that happened on machines running Windows in Light mode.
APP_BG: str = "#1a2029"              # Main window background
PANEL_BG: str = "#212936"            # Toolbar / filter-row panels
TABLE_BG: str = "#242c3a"            # Table body background
TABLE_HEADING_BG: str = "#1a2029"    # Table header background
TABLE_TEXT: str = "#e8eaed"          # Default table text
TABLE_HEADING_TEXT: str = "#9aa5b1"  # Table header text
TABLE_SELECT_BG: str = "#2f3a4d"     # Selected-row background

COLOR_OK_BG: str = "#1f3a2a"         # Row background for ONLINE devices
COLOR_ERROR_BG: str = "#3a1f24"      # Row background for OFFLINE devices
COLOR_PREVIEW_BG: str = "#2a313d"    # Row background for un-pinged preview rows
COLOR_INACTIVE_BG: str = "#20242c"   # Row background for temporarily deactivated devices
COLOR_UNSTABLE_BG: str = "#3d3220"   # Row background for UNSTABLE (packet-loss) devices
UNSTABLE_STATUS_TEXT: str = "\U0001F7E0 Qeyri-stabil"  # 🟠 Qeyri-stabil
INACTIVE_STATUS_TEXT: str = "\u23F8 Deaktiv"  # ⏸ Deaktiv
COLOR_OK_TEXT: str = "\U0001F7E2 OK"        # Green circle
COLOR_ERROR_TEXT: str = "\U0001F534 ERROR"  # Red circle

# --------------------------------------------------------------------------- #
# v3.0 monitoring model (statuses, history, latency)
# --------------------------------------------------------------------------- #
# Every check (manual, Auto Refresh, "ping -t" watch) is one sample. The last
# HISTORY_LENGTH samples per device are shown as the "Stabillik" strip and
# drive the statuses below. All thresholds can be changed from Settings
# (saved in settings.json); the values here are the defaults.
HISTORY_LENGTH: int = 30

# History-based "Qeyri-stabil" (in addition to the packet-loss test above):
# the device answers NOW, but within its last HISTORY_LENGTH checks (at least
# UNSTABLE_HISTORY_MIN_SAMPLES of them) it dropped (OK -> failed) at least
# UNSTABLE_HISTORY_MIN_DROPS times - or it dropped at least twice AND at
# least UNSTABLE_HISTORY_FAIL_PERCENT % of the checks failed. (One long
# outage followed by recovery is NOT "unstable" - that is a single drop.)
UNSTABLE_HISTORY_MIN_SAMPLES: int = 10
UNSTABLE_HISTORY_MIN_DROPS: int = 3
UNSTABLE_HISTORY_FAIL_PERCENT: int = 10

# "Yüksək ping" warning: at least HIGH_LATENCY_MIN_HITS of the last
# HIGH_LATENCY_WINDOW successful checks were slower than the threshold.
# It is a WARNING shown next to the ping, not a separate status (so the
# status counts never double-count a device). Per-category thresholds
# override the default, e.g. {"Camera": 150}.
HIGH_LATENCY_MS: int = 100
HIGH_LATENCY_BY_CATEGORY: dict[str, int] = {}
HIGH_LATENCY_MIN_HITS: int = 3
HIGH_LATENCY_WINDOW: int = 5

# A device whose newest check is older than this (or 2x its Auto Refresh
# interval, whichever is longer) is shown as "Yoxlanılmayıb" again - an old
# result is not presented as the current state.
UNCHECKED_AFTER_MINUTES: int = 60

# History database (SQLite, part of Python - nothing to install).
DB_FILE: Path = BASE_DIR / "netmon_history.db"
CHECKS_RETENTION_DAYS: int = 2     # every single check (ping chart, last 30)
HISTORY_RETENTION_DAYS: int = 30   # hourly totals + events (7/30-day reports)

# --------------------------------------------------------------------------- #
# v3.0 design system (dark NOC theme)
# --------------------------------------------------------------------------- #
V3_BG: str = "#0F172A"
V3_PANEL: str = "#1E293B"
V3_TABLE: str = "#111C2C"
V3_TABLE_ALT: str = "#152133"
V3_BORDER: str = "#334155"
V3_PRIMARY: str = "#2563EB"
V3_PRIMARY_HOVER: str = "#1D4ED8"
V3_TEXT: str = "#E2E8F0"
V3_TEXT_MUTED: str = "#94A3B8"
V3_ONLINE: str = "#22C55E"
V3_OFFLINE: str = "#EF4444"
V3_UNSTABLE: str = "#F59E0B"
V3_UNCHECKED: str = "#64748B"
V3_INACTIVE: str = "#475569"
V3_LATENCY: str = "#3B82F6"
V3_SELECT: str = "#1E3A5F"
V3_FONT_CANDIDATES: tuple[str, ...] = ("Segoe UI", "Inter", "DejaVu Sans", "Helvetica", "Arial")

# --------------------------------------------------------------------------- #
# Category icons
# --------------------------------------------------------------------------- #
# Small visual cue shown next to each device's category in the table.
# CATEGORY_ICON_DEFAULT is used for any category without its own entry here
# (including new ones added later via "+ Kateqoriya").
CATEGORY_ICONS: dict[str, str] = {
    "Access Point": "\U0001F4F6",   # 📶
    "Camera": "\U0001F4F7",         # 📷
    "Fingerprint": "\U0001F590",    # 🖐
    "Printer": "\U0001F5A8",        # 🖨
    "Switch": "\U0001F5A7",         # 🖧
    "Other": "\u2699",              # ⚙
    "Rezerv": "\U0001F516",         # 🔖
    "Boş IP": "\u2B1C",             # ⬜
}
CATEGORY_ICON_DEFAULT: str = "\U0001F4E6"  # 📦

# --------------------------------------------------------------------------- #
# CustomTkinter theme
# --------------------------------------------------------------------------- #
CTK_APPEARANCE_MODE: str = "Dark"     # Fixed dark theme - see the color palette above
CTK_COLOR_THEME: str = "blue"
