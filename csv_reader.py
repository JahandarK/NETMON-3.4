"""
csv_reader.py
=============
Reads and validates the ``Devices.csv`` file that feeds the ping engine.

The CSV is semicolon-delimited and looks like this::

    IP;YER
    192.168.30.22;ANBAR-AP-1
    192.168.30.16;ANBAR-AP-2
    192.168.30.30;OFIS-AP-1

``YER`` is the "location" column (kept as used by the engineering team).

Since v3.2 the app saves the file grouped by category, with a title row
(empty IP cell) above each group - such rows are skipped here. Rows whose
TIP is "Rezerv" / "Boş IP" are reserved/free addresses, not devices: they
are returned separately in :attr:`CSVReader.last_placeholders`.
"""

from __future__ import annotations

import csv
import ipaddress
from dataclasses import dataclass
from pathlib import Path
from typing import FrozenSet, List, Optional

from config import (
    CSV_ACTIVE_COLUMN,
    CSV_CATEGORY_COLUMN,
    CSV_DELIMITER,
    CSV_IP_COLUMN,
    CSV_LOCATION_COLUMN,
    DEFAULT_CATEGORY,
    INACTIVE_MARKERS,
    KNOWN_CATEGORIES,
    PLACEHOLDER_CATEGORIES,
    UNKNOWN_LOCATION,
)

#: Lower-cased TIP text -> canonical placeholder category name.
_PLACEHOLDER_BY_LOWER = {name.lower(): name for name in PLACEHOLDER_CATEGORIES}


def placeholder_category(text: str) -> str:
    """Return "Rezerv" / "Boş IP" if ``text`` names a placeholder category, else ""."""
    return _PLACEHOLDER_BY_LOWER.get((text or "").strip().lower(), "")


@dataclass(frozen=True, slots=True)
class Device:
    """A single network device to be monitored (Access Point, camera, etc.)."""

    ip: str
    location: str

    #: The RAW text typed in the "TIP" column (e.g. "Switch", "Router",
    #: "Access Point"). This is what gets displayed in the table's
    #: "Kateqoriya" column - the user's own wording is always preserved.
    category: str = DEFAULT_CATEGORY

    #: The NORMALIZED group used for filtering (toolbar buttons). This is
    #: always one of KNOWN_CATEGORIES, or DEFAULT_CATEGORY for anything
    #: else (blank cell, "Switch", "Router", a typo, etc.). The "Other"
    #: filter button matches on this field, not on `category`.
    category_group: str = DEFAULT_CATEGORY

    #: False if the CSV's AKTIV column marks this device as temporarily
    #: disabled (e.g. "Xeyr"). Inactive devices are skipped by automatic
    #: pinging (regular Check, Auto Refresh rules) but still show up in
    #: the category preview so they can be found and re-activated later.
    #: Defaults to True - missing/blank AKTIV column, or an old CSV file
    #: without that column at all, means every device stays active.
    is_active: bool = True

    def is_valid_ip(self) -> bool:
        """Return ``True`` if :attr:`ip` is a syntactically valid IP address."""
        try:
            ipaddress.ip_address(self.ip)
            return True
        except ValueError:
            return False


class CSVReadError(Exception):
    """Raised when the devices CSV file cannot be found, read or parsed."""


class CSVReader:
    """Reads a list of :class:`Device` objects from a semicolon-delimited CSV."""

    def __init__(
        self,
        delimiter: str = CSV_DELIMITER,
        known_categories: Optional[FrozenSet[str]] = None,
    ) -> None:
        self._delimiter = delimiter
        #: Category names treated as "recognized" for filter grouping.
        #: Defaults to the built-ins in config.py, but the GUI passes in
        #: a merged set (built-ins + user-added custom categories) so
        #: newly-added categories are grouped correctly too, not dumped
        #: into "Other".
        self._known_categories: FrozenSet[str] = (
            known_categories if known_categories is not None else KNOWN_CATEGORIES
        )
        #: IPs that appeared on more than one row in the last read. Only
        #: the FIRST row of each is used; the GUI warns the user about
        #: the rest (the app identifies devices by IP everywhere, so a
        #: duplicate would otherwise mix up alerts and table rows).
        self.last_duplicate_ips: List[str] = []
        #: Reserved / free IP rows from the last read (TIP = "Rezerv" or
        #: "Boş IP"). They are NOT in the list read_devices() returns, so
        #: the monitoring engine never sees or pings them.
        self.last_placeholders: List[Device] = []

    def read_devices(self, csv_path: Path) -> List[Device]:
        """Parse the CSV file into a list of :class:`Device` objects.

        Args:
            csv_path: Path to the ``Devices.csv`` file.

        Returns:
            A list of valid, non-empty device rows found in the file.

        Raises:
            CSVReadError: If the file is missing, empty, malformed, or
                contains no valid rows.
        """
        self.last_duplicate_ips = []
        self.last_placeholders = []
        if not csv_path.exists():
            raise CSVReadError(f"CSV file not found: {csv_path}")

        try:
            with open(csv_path, "r", encoding="utf-8-sig", newline="") as handle:
                reader = csv.DictReader(handle, delimiter=self._delimiter)

                if reader.fieldnames is None:
                    raise CSVReadError("CSV file is empty or has no header row.")

                # Strip stray spaces around column names ("IP ;YER; TIP"
                # from Excel). Assigning back to reader.fieldnames makes
                # the row dictionaries use the clean names too - checking
                # clean names but reading with the raw ones used to lose
                # every row / every category.
                reader.fieldnames = [name.strip() for name in reader.fieldnames]
                fieldnames = reader.fieldnames
                if CSV_IP_COLUMN not in fieldnames:
                    raise CSVReadError(
                        f"CSV file is missing the required column '{CSV_IP_COLUMN}'."
                    )

                location_column = (
                    CSV_LOCATION_COLUMN if CSV_LOCATION_COLUMN in fieldnames else None
                )
                category_column = (
                    CSV_CATEGORY_COLUMN if CSV_CATEGORY_COLUMN in fieldnames else None
                )
                active_column = (
                    CSV_ACTIVE_COLUMN if CSV_ACTIVE_COLUMN in fieldnames else None
                )

                devices: List[Device] = []
                placeholders: List[Device] = []
                seen_ips: set[str] = set()
                duplicate_ips: List[str] = []
                for row in reader:
                    ip_value = (row.get(CSV_IP_COLUMN) or "").strip()
                    location_value = (
                        (row.get(location_column) or "").strip()
                        if location_column
                        else ""
                    )
                    category_value = (
                        (row.get(category_column) or "").strip()
                        if category_column
                        else ""
                    )
                    active_value = (
                        (row.get(active_column) or "").strip()
                        if active_column
                        else ""
                    )

                    # Ignore completely empty rows.
                    if not ip_value and not location_value:
                        continue
                    if not ip_value:
                        continue
                    if ip_value in seen_ips:
                        if ip_value not in duplicate_ips:
                            duplicate_ips.append(ip_value)
                        continue
                    seen_ips.add(ip_value)

                    # Reserved / free address - listed separately, never pinged.
                    reserved_kind = placeholder_category(category_value)
                    if reserved_kind:
                        placeholders.append(
                            Device(
                                ip=ip_value,
                                location=location_value,
                                category=reserved_kind,
                                category_group=reserved_kind,
                                is_active=False,
                            )
                        )
                        continue

                    # `category` keeps the user's own wording exactly as
                    # typed (e.g. "Switch", "Router"), falling back to
                    # DEFAULT_CATEGORY only if the cell is blank.
                    display_category = category_value or DEFAULT_CATEGORY

                    # `category_group` is what the toolbar filter buttons
                    # match against: any wording that isn't one of the
                    # recognized categories (built-ins + user-added ones)
                    # is grouped under "Other" - the user never has to
                    # type "Other" by hand.
                    filter_group = (
                        category_value
                        if category_value in self._known_categories
                        else DEFAULT_CATEGORY
                    )

                    # A blank cell, "Bəli", or anything not in
                    # INACTIVE_MARKERS means active - only an explicit
                    # marker like "Xeyr" turns a device off.
                    is_active = active_value.strip().lower() not in INACTIVE_MARKERS

                    devices.append(
                        Device(
                            ip=ip_value,
                            location=location_value or UNKNOWN_LOCATION,
                            category=display_category,
                            category_group=filter_group,
                            is_active=is_active,
                        )
                    )

        except CSVReadError:
            raise
        except (OSError, UnicodeDecodeError) as exc:
            raise CSVReadError(f"Failed to read CSV file: {exc}") from exc
        except csv.Error as exc:
            raise CSVReadError(f"Malformed CSV file: {exc}") from exc

        self.last_placeholders = placeholders
        if not devices and not placeholders:
            raise CSVReadError("CSV file contains no valid device rows.")

        self.last_duplicate_ips = duplicate_ips

        return devices
