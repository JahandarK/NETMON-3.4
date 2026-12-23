"""
netcheck.py
===========
"Is THIS computer's own network working?" - so that a disconnected cable,
a Wi-Fi drop or a dead gateway on the monitoring PC is not reported as
hundreds of devices being down / losing packets.

Two cheap checks (standard library only):

* ``has_route(ip)``  - asks the operating system whether there is any route
  to ``ip`` (a UDP socket "connect" - sends NO packet). When the cable is
  unplugged or Wi-Fi is off, Windows removes the routes and this fails
  immediately.
* ``default_gateways()`` - the PC's default gateway(s), read from
  ``route print -4`` (Windows) / ``ip route`` (Linux). The table is numeric,
  so it works in every Windows display language.

The engine pings the gateway (or the IPs set in Settings) only when a scan
looks suspicious; see MonitorEngineMixin._local_network_problem.
"""

from __future__ import annotations

import re
import socket
import subprocess
import threading
import time
from typing import List, Tuple

from config import IS_WINDOWS

_ROUTE_RE = re.compile(r"^\s*0\.0\.0\.0\s+0\.0\.0\.0\s+(\d{1,3}(?:\.\d{1,3}){3})\s", re.MULTILINE)
_LINUX_RE = re.compile(r"^default via (\d{1,3}(?:\.\d{1,3}){3})", re.MULTILINE)

_cache_lock = threading.Lock()
_cache: Tuple[float, List[str]] = (0.0, [])
_CACHE_SECONDS = 300


def has_route(ip: str) -> bool:
    """True if the OS has a route to ``ip`` (no packet is sent). Never raises."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.connect((ip, 9))
            return sock.getsockname()[0] not in ("0.0.0.0", "")
    except (OSError, ValueError):
        return False


def source_ip_for(ip: str) -> str:
    """This PC's own IP that the OS would use to reach ``ip`` ("" if none).

    If it changes (e.g. from the Wi-Fi address 192.168.0.37 to a docking
    station's 192.168.1.5), the PC has moved to another network.
    """
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.connect((ip, 9))
            address = sock.getsockname()[0]
            return "" if address in ("0.0.0.0", "") else address
    except (OSError, ValueError):
        return ""


def default_gateways(refresh: bool = False) -> List[str]:
    """Default gateway IPs of this PC (cached 5 minutes; an EMPTY result is
    never cached - right after a reconnect the gateway must be found). Never raises."""
    global _cache
    with _cache_lock:
        if not refresh and _cache[1] and time.monotonic() - _cache[0] < _CACHE_SECONDS:
            return list(_cache[1])
    gateways: List[str] = []
    try:
        if IS_WINDOWS:
            out = subprocess.run(
                ["route", "print", "-4", "0.0.0.0"], capture_output=True, timeout=5,
                creationflags=subprocess.CREATE_NO_WINDOW,
            ).stdout.decode("ascii", errors="replace")
            gateways = _ROUTE_RE.findall(out)
        else:
            out = subprocess.run(["ip", "route", "show", "default"], capture_output=True,
                                 timeout=5).stdout.decode("ascii", errors="replace")
            gateways = _LINUX_RE.findall(out)
    except (OSError, subprocess.TimeoutExpired, ValueError):
        gateways = []
    unique = []
    for g in gateways:
        if g not in unique and g != "0.0.0.0":
            unique.append(g)
    with _cache_lock:
        _cache = (time.monotonic(), unique)
    return unique
