"""
device_writer.py
=================
Appends, edits, and deletes device rows in ``Devices.csv`` directly from
the GUI, so the IT engineer never has to open the CSV in Excel/Notepad
by hand for everyday device-list maintenance.

Every change:
  * refuses to create a second row with an IP that already exists
    (the app identifies devices by IP everywhere);
  * first saves a timestamped copy of the current file into ``backups/``;
  * writes the new file atomically (see safe_io.py), so a crash or power
    cut mid-save can never leave a half-written Devices.csv behind;
  * (v3.2) saves the rows grouped by category and sorted by IP, with a
    "### Camera (130) ###" title row above each group (empty IP cell, so
    every reader skips it) - easy to read in Excel / Notepad.

v3.2 also adds IP ranges ("192.168.24.1-50") and reserved / free IP rows
(TIP = "Rezerv" / "Boş IP") that can later be turned into real devices.
"""

from __future__ import annotations

import csv
import io
import ipaddress
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

from config import (
    BACKUP_DIR,
    CSV_ACTIVE_COLUMN,
    CSV_CATEGORY_COLUMN,
    CSV_DELIMITER,
    CSV_GROUP_ORDER,
    CSV_GROUP_TITLE,
    CSV_IP_COLUMN,
    CSV_LOCATION_COLUMN,
    DEFAULT_CATEGORY,
    DEVICE_ACTIVE_VALUE,
    DEVICE_INACTIVE_VALUE,
    INACTIVE_MARKERS,
    MAX_CSV_BACKUPS,
    MAX_IP_RANGE,
    PLACEHOLDER_CATEGORIES,
)
from csv_reader import placeholder_category
from safe_io import atomic_write_text, backup_file


class DeviceWriteError(Exception):
    """Raised when a device row cannot be added, edited, or removed."""


def append_device(csv_path: Path, ip: str, location: str, category: str) -> None:
    """Append one device row to ``csv_path``.

    If the file already exists, the new row is written using the SAME
    column order as the file's own header (so it still works even if
    someone reordered the columns by hand). If the file doesn't exist
    yet, it's created with the standard IP;YER;TIP header.

    Raises:
        DeviceWriteError: If the IP is empty, a device with this IP
            already exists, or the file can't be read/written (e.g.
            it's open in Excel and locked).
    """
    ip = ip.strip()
    location = location.strip()
    category = category.strip()

    if not ip:
        raise DeviceWriteError("IP ünvanı boş ola bilməz.")

    if not csv_path.exists():
        header = [CSV_IP_COLUMN, CSV_LOCATION_COLUMN, CSV_CATEGORY_COLUMN]
        _write_csv_rows(csv_path, header, [[ip, location, category]])
        return

    header, data_rows = _read_csv_rows(csv_path, allow_empty=True)
    if header is None:
        # File exists but is empty - write the standard header too.
        header = [CSV_IP_COLUMN, CSV_LOCATION_COLUMN, CSV_CATEGORY_COLUMN]
    else:
        _ensure_ip_not_used(header, data_rows, ip)

    field_map = {
        CSV_IP_COLUMN: ip,
        CSV_LOCATION_COLUMN: location,
        CSV_CATEGORY_COLUMN: category,
    }
    data_rows.append([field_map.get(col, "") for col in header])
    _write_csv_rows(csv_path, header, data_rows)


def expand_ip_input(text: str, max_count: int = MAX_IP_RANGE) -> List[str]:
    """Turn what the user typed in the IP box into a list of IP addresses.

    Accepted forms (spaces around "-" are fine)::

        192.168.24.7                  -> one IP
        192.168.24.1-50               -> 192.168.24.1 ... 192.168.24.50
        192.168.24.1-192.168.24.50      -> same, end written in full

    Raises:
        DeviceWriteError: with a user-facing message if the text is not a
            valid IP / range, the range is reversed, or it has more than
            ``max_count`` addresses.
    """
    text = (text or "").strip()
    if not text:
        raise DeviceWriteError("IP ünvanı boş ola bilməz.")
    if "-" not in text:
        try:
            return [str(ipaddress.IPv4Address(text))]
        except ValueError:
            raise DeviceWriteError("Düzgün IP ünvanı daxil edin (məs. 192.168.24.7 və ya 192.168.24.1-50).") from None

    start_text, _, end_text = (part.strip() for part in text.partition("-"))
    try:
        start = ipaddress.IPv4Address(start_text)
    except ValueError:
        raise DeviceWriteError(f"Aralığın başlanğıcı düzgün IP deyil: '{start_text}'") from None
    try:
        if end_text.isdigit():
            last_octet = int(end_text)
            if not 0 <= last_octet <= 255:
                raise ValueError
            end = ipaddress.IPv4Address(".".join(start_text.split(".")[:3] + [str(last_octet)]))
        else:
            end = ipaddress.IPv4Address(end_text)
    except ValueError:
        raise DeviceWriteError(f"Aralığın sonu düzgün deyil: '{end_text}' (məs. 192.168.24.1-50)") from None

    if int(end) < int(start):
        raise DeviceWriteError(f"Aralıq tərsdir: {start} > {end}.")
    count = int(end) - int(start) + 1
    if count > max_count:
        raise DeviceWriteError(f"Aralıq çox böyükdür: {count} IP (bir dəfəyə maksimum {max_count}).")
    return [str(ipaddress.IPv4Address(int(start) + i)) for i in range(count)]


def add_devices(
    csv_path: Path, ips: Sequence[str], location: str, category: str
) -> Tuple[List[str], List[str], List[str]]:
    """Add many IPs at once with the same location and category (one save, one backup).

    * an IP not in the file yet        -> new row;
    * an IP that is a reserved / free row ("Rezerv" / "Boş IP")
                                       -> that row is turned into the new
                                          entry (category and location are
                                          replaced) and made active;
    * an IP that is already a device   -> left alone (skipped).

    Returns:
        ``(added, converted, skipped)`` - lists of IPs.

    Raises:
        DeviceWriteError: If no IP was given or the file can't be read/written.
    """
    location = location.strip()
    category = category.strip()
    ips = [ip.strip() for ip in ips if ip and ip.strip()]
    if not ips:
        raise DeviceWriteError("IP ünvanı boş ola bilməz.")

    if csv_path.exists():
        header, data_rows = _read_csv_rows(csv_path, allow_empty=True)
    else:
        header, data_rows = None, []
    if header is None:
        header = [CSV_IP_COLUMN, CSV_LOCATION_COLUMN, CSV_CATEGORY_COLUMN]
    if CSV_CATEGORY_COLUMN not in header:
        header.append(CSV_CATEGORY_COLUMN)
        for row in data_rows:
            row.append("")
    if CSV_LOCATION_COLUMN not in header:
        header.append(CSV_LOCATION_COLUMN)
        for row in data_rows:
            row.append("")

    ip_index = header.index(CSV_IP_COLUMN)
    cat_index = header.index(CSV_CATEGORY_COLUMN)
    loc_index = header.index(CSV_LOCATION_COLUMN)
    active_index = header.index(CSV_ACTIVE_COLUMN) if CSV_ACTIVE_COLUMN in header else None

    rows_by_ip: Dict[str, List[str]] = {}
    for row in data_rows:
        if len(row) > ip_index and row[ip_index].strip():
            rows_by_ip.setdefault(row[ip_index].strip(), row)

    added: List[str] = []
    converted: List[str] = []
    skipped: List[str] = []
    for ip in dict.fromkeys(ips):  # keep order, drop repeats
        row = rows_by_ip.get(ip)
        if row is None:
            field_map = {CSV_IP_COLUMN: ip, CSV_LOCATION_COLUMN: location, CSV_CATEGORY_COLUMN: category}
            new_row = [field_map.get(col, "") for col in header]
            data_rows.append(new_row)
            rows_by_ip[ip] = new_row
            added.append(ip)
            continue
        while len(row) < len(header):
            row.append("")
        if not placeholder_category(row[cat_index]):
            skipped.append(ip)
            continue
        row[cat_index] = category
        row[loc_index] = location
        if active_index is not None and row[active_index].strip().lower() in INACTIVE_MARKERS:
            row[active_index] = DEVICE_ACTIVE_VALUE
        converted.append(ip)

    if added or converted:
        _write_csv_rows(csv_path, header, data_rows)
    return added, converted, skipped


def update_device(csv_path: Path, original_ip: str, ip: str, location: str, category: str) -> None:
    """Update the device row whose IP is ``original_ip`` with new values.

    ``original_ip`` identifies which row to change (the IP the device
    HAD before editing); ``ip`` is the new value to write - this lets
    the user change the IP itself, not just Location/Category.

    Raises:
        DeviceWriteError: If the IP is empty, the file/row can't be
            found, the new IP is already used by another device, or the
            file can't be read/written.
    """
    ip = ip.strip()
    location = location.strip()
    category = category.strip()
    if not ip:
        raise DeviceWriteError("IP ünvanı boş ola bilməz.")

    header, data_rows = _read_csv_rows(csv_path)
    ip_index = header.index(CSV_IP_COLUMN)
    if ip != original_ip:
        _ensure_ip_not_used(header, data_rows, ip)
    field_map = {
        CSV_IP_COLUMN: ip,
        CSV_LOCATION_COLUMN: location,
        CSV_CATEGORY_COLUMN: category,
    }

    found = False
    for row in data_rows:
        if len(row) > ip_index and row[ip_index].strip() == original_ip:
            for col_index, col_name in enumerate(header):
                if col_name in field_map:
                    while len(row) <= col_index:
                        row.append("")
                    row[col_index] = field_map[col_name]
            found = True
            break

    if not found:
        raise DeviceWriteError(f"{original_ip} Devices.csv-də tapılmadı.")

    _write_csv_rows(csv_path, header, data_rows)


def delete_device(csv_path: Path, ip: str) -> None:
    """Remove the device row whose IP is ``ip`` from ``csv_path``.

    Raises:
        DeviceWriteError: If the file/row can't be found, or the file
            can't be read/written.
    """
    header, data_rows = _read_csv_rows(csv_path)
    ip_index = header.index(CSV_IP_COLUMN)

    remaining_rows = [
        row for row in data_rows if not (len(row) > ip_index and row[ip_index].strip() == ip)
    ]

    if len(remaining_rows) == len(data_rows):
        raise DeviceWriteError(f"{ip} Devices.csv-də tapılmadı.")

    _write_csv_rows(csv_path, header, remaining_rows)


def delete_devices(csv_path: Path, ips: Sequence[str]) -> List[str]:
    """Remove every row whose IP is in ``ips`` - one save, one backup.

    Returns the IPs that were actually found and removed.

    Raises:
        DeviceWriteError: If none of the IPs is in the file, or the file
            can't be read/written.
    """
    wanted = {ip.strip() for ip in ips if ip and ip.strip()}
    header, data_rows = _read_csv_rows(csv_path)
    ip_index = header.index(CSV_IP_COLUMN)
    removed: List[str] = []
    remaining: List[List[str]] = []
    for row in data_rows:
        ip = row[ip_index].strip() if len(row) > ip_index else ""
        if ip and ip in wanted:
            removed.append(ip)
        else:
            remaining.append(row)
    if not removed:
        raise DeviceWriteError("Seçilən IP-lər Devices.csv-də tapılmadı.")
    _write_csv_rows(csv_path, header, remaining)
    return removed


def set_device_active(csv_path: Path, ip: str, active: bool) -> None:
    """Set the device whose IP is ``ip`` active or temporarily inactive.

    An inactive device is skipped by automatic pinging (regular Check,
    Auto Refresh rules) but still shows up in the category preview so
    it can be found and re-activated later - see `csv_reader.Device.is_active`.

    If the CSV doesn't have an AKTIV column yet, it's added (every
    OTHER existing device is explicitly marked active, so nothing else
    changes behavior).

    Raises:
        DeviceWriteError: If the file/row can't be found, or the file
            can't be read/written.
    """
    header, data_rows = _read_csv_rows(csv_path)
    ip_index = header.index(CSV_IP_COLUMN)

    if CSV_ACTIVE_COLUMN not in header:
        header.append(CSV_ACTIVE_COLUMN)
        for row in data_rows:
            row.append(DEVICE_ACTIVE_VALUE)

    active_index = header.index(CSV_ACTIVE_COLUMN)
    new_value = DEVICE_ACTIVE_VALUE if active else DEVICE_INACTIVE_VALUE

    found = False
    for row in data_rows:
        if len(row) > ip_index and row[ip_index].strip() == ip:
            while len(row) <= active_index:
                row.append(DEVICE_ACTIVE_VALUE)
            row[active_index] = new_value
            found = True
            break

    if not found:
        raise DeviceWriteError(f"{ip} Devices.csv-də tapılmadı.")

    _write_csv_rows(csv_path, header, data_rows)


def _ensure_ip_not_used(header: List[str], data_rows: List[List[str]], ip: str) -> None:
    """Raise DeviceWriteError if some row already has this IP."""
    ip_index = header.index(CSV_IP_COLUMN)
    location_index = header.index(CSV_LOCATION_COLUMN) if CSV_LOCATION_COLUMN in header else None
    for row in data_rows:
        if len(row) > ip_index and row[ip_index].strip() == ip:
            location = (
                row[location_index].strip()
                if location_index is not None and len(row) > location_index
                else ""
            )
            suffix = f" ({location})" if location else ""
            raise DeviceWriteError(f"{ip}{suffix} artıq Devices.csv-də var.")


def _read_csv_rows(
    csv_path: Path, allow_empty: bool = False
) -> Tuple[Optional[List[str]], List[List[str]]]:
    """Read csv_path, returning (header, data_rows) - both as plain lists.

    With ``allow_empty`` an empty file returns ``(None, [])`` instead of
    raising, so append_device can write a fresh header into it.
    """
    if not csv_path.exists():
        raise DeviceWriteError(f"Fayl tapılmadı: {csv_path}")
    try:
        with open(csv_path, "r", encoding="utf-8-sig", newline="") as handle:
            rows = list(csv.reader(handle, delimiter=CSV_DELIMITER))
    except (OSError, UnicodeDecodeError, csv.Error) as exc:
        raise DeviceWriteError(f"Fayl oxuna bilmədi: {exc}") from exc

    if not rows:
        if allow_empty:
            return None, []
        raise DeviceWriteError("Fayl boşdur.")

    header = [col.strip() for col in rows[0]]
    if CSV_IP_COLUMN not in header:
        raise DeviceWriteError(f"'{CSV_IP_COLUMN}' sütunu tapılmadı.")

    return header, rows[1:]


def _ip_sort_key(ip: str) -> Tuple[int, int, str]:
    """Numeric order for valid IPs (10.0.0.2 before 10.0.0.10); anything else last."""
    try:
        return (0, int(ipaddress.ip_address(ip.strip())), "")
    except ValueError:
        return (1, 0, ip.strip().lower())


def _group_rank(name: str) -> Tuple[int, str]:
    """Position of a category group in the saved file (see config.CSV_GROUP_ORDER)."""
    lowered = name.lower()
    for i, known in enumerate(CSV_GROUP_ORDER):
        if lowered == known.lower():
            return (0, f"{i:03d}")
    for i, placeholder in enumerate(PLACEHOLDER_CATEGORIES):
        if lowered == placeholder.lower():
            return (3, f"{i:03d}")
    if not name or lowered == DEFAULT_CATEGORY.lower():
        return (2, "")
    return (1, lowered)


def organize_rows(header: List[str], data_rows: List[List[str]]) -> List[List[str]]:
    """Group rows by category, sort each group by IP, put a title row above each group.

    Old title rows and blank rows are dropped first (they are rebuilt),
    so calling this again on its own output gives the same result. Extra
    columns are kept untouched - whole rows are moved. Without a TIP or
    YER column the rows are only cleaned of blanks, not regrouped.
    """
    ip_index = header.index(CSV_IP_COLUMN)
    rows = [row for row in data_rows if len(row) > ip_index and row[ip_index].strip()]
    if CSV_CATEGORY_COLUMN not in header or CSV_LOCATION_COLUMN not in header:
        return rows
    cat_index = header.index(CSV_CATEGORY_COLUMN)
    loc_index = header.index(CSV_LOCATION_COLUMN)

    groups: Dict[str, List[List[str]]] = {}
    titles: Dict[str, str] = {}
    for row in rows:
        raw = row[cat_index].strip() if len(row) > cat_index else ""
        name = placeholder_category(raw) or raw or DEFAULT_CATEGORY
        key = name.lower()
        groups.setdefault(key, []).append(row)
        titles.setdefault(key, name)

    width = len(header)
    out: List[List[str]] = []
    for key in sorted(groups, key=lambda k: _group_rank(titles[k])):
        members = sorted(groups[key], key=lambda r: _ip_sort_key(r[ip_index]))
        if out:
            out.append([""] * width)
        title_row = [""] * width
        title_row[loc_index] = CSV_GROUP_TITLE.format(category=titles[key], count=len(members))
        out.append(title_row)
        out.extend(members)
    return out


def _write_csv_rows(csv_path: Path, header: List[str], data_rows: List[List[str]]) -> None:
    """Back up the current file, then replace it atomically with header + grouped rows."""
    buffer = io.StringIO()
    writer = csv.writer(buffer, delimiter=CSV_DELIMITER)
    writer.writerow(header)
    writer.writerows(organize_rows(header, data_rows))

    backup_file(csv_path, BACKUP_DIR, MAX_CSV_BACKUPS)
    try:
        atomic_write_text(csv_path, buffer.getvalue(), encoding="utf-8-sig")
    except PermissionError as exc:
        raise DeviceWriteError(
            "Fayl yazıla bilmədi - Devices.csv Excel-də və ya başqa proqramda "
            f"açıq ola bilər. Bağlayıb yenidən cəhd edin.\n\n{exc}"
        ) from exc
    except OSError as exc:
        raise DeviceWriteError(f"Fayl yazıla bilmədi: {exc}") from exc
