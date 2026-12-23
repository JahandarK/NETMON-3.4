"""
hostname_resolver.py
=====================
Resolves a device's network name from its IP address - the same way
tools like "Advanced IP Scanner" show a name next to each IP - via
reverse DNS first, falling back to a NetBIOS query (Windows-only) for
local devices that don't have a DNS record but do answer NetBIOS.

This is a best-effort convenience lookup: it NEVER raises. A device
with no resolvable name simply keeps whatever the user already typed
in the CSV's YER (Location) column.

Lookups are slow (``nbtstat`` alone can take several seconds), so every
answer - including "no name found" - is cached for
``HOSTNAME_CACHE_MINUTES``. A device's name rarely changes, and without
the cache every Auto Refresh cycle would repeat the same slow lookups.
"""

from __future__ import annotations

import re
import socket
import subprocess
import threading
import time
from typing import Dict, Tuple

from config import HOSTNAME_CACHE_MINUTES, IS_WINDOWS

# Matches the NetBIOS name in `nbtstat -A <ip>` output, e.g.:
#   MYDEVICE       <00>  UNIQUE      Registered
_NBTSTAT_NAME_RE = re.compile(r"^\s*(\S+)\s+<00>\s+UNIQUE", re.MULTILINE)

#: ip -> (resolved name or "", time.monotonic() when it was looked up)
_cache: Dict[str, Tuple[str, float]] = {}
_cache_lock = threading.Lock()


def resolve_hostname(ip: str, timeout: float = 1.5) -> str:
    """Best-effort resolve a device's network name from its IP (cached).

    Tries reverse DNS first (works on any OS, needs a DNS/hosts record
    for that IP), then falls back to a NetBIOS query on Windows.

    Args:
        ip: The device's IP address.
        timeout: Max seconds to wait for the NetBIOS lookup.

    Returns:
        The resolved short hostname, or "" if nothing could be resolved.
        Never raises.
    """
    ttl_s = HOSTNAME_CACHE_MINUTES * 60
    with _cache_lock:
        cached = _cache.get(ip)
    if cached is not None and time.monotonic() - cached[1] < ttl_s:
        return cached[0]

    name = _resolve_via_dns(ip)
    if not name and IS_WINDOWS:
        name = _resolve_via_netbios(ip, timeout)

    with _cache_lock:
        _cache[ip] = (name, time.monotonic())
    return name


def clear_hostname_cache() -> None:
    """Forget every cached name (the next lookup goes to the network)."""
    with _cache_lock:
        _cache.clear()


def _resolve_via_dns(ip: str) -> str:
    """Reverse-DNS lookup, e.g. 10.0.0.5 -> 'ap-warehouse-1'.

    Note: ``socket.setdefaulttimeout`` has no effect on this call (it is
    a blocking OS resolver call), so it is not used - changing that
    global from 50 ping threads at once was only a source of races.
    """
    try:
        hostname, _aliases, _addrs = socket.gethostbyaddr(ip)
        # Keep just the short name (strip ".local"/".corp.internal"/etc.),
        # matching what IP-scanner tools typically display.
        return hostname.split(".")[0].strip()
    except (socket.herror, socket.gaierror, OSError, UnicodeError):
        return ""


def _resolve_via_netbios(ip: str, timeout: float) -> str:
    """NetBIOS name query via the Windows `nbtstat` command."""
    try:
        completed = subprocess.run(
            ["nbtstat", "-A", ip],
            capture_output=True,
            text=True,
            errors="replace",
            timeout=timeout + 2,
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
    except (OSError, subprocess.TimeoutExpired, ValueError):
        return ""

    match = _NBTSTAT_NAME_RE.search(completed.stdout or "")
    return match.group(1).strip() if match else ""
