#!/usr/bin/env python3
"""iostattop - a top(1)-style curses monitor for Linux block-device I/O.

Presents the numbers ``iostat -x`` reports, but live, sortable, filterable to
just the disks, partitions or LVM volumes of interest, and optionally logged to
CSV. Reads ``/proc/diskstats`` and ``/sys/class/block`` directly, so it needs
neither sysstat nor any third-party package.

Run ``iostattop --help`` for the command line, or press ``h`` while it is
running for the key bindings.

Copyright (C) 2026  Scott L. Fields

This program is free software: you can redistribute it and/or modify
it under the terms of the GNU General Public License as published by
the Free Software Foundation, either version 3 of the License, or
(at your option) any later version.

This program is distributed in the hope that it will be useful,
but WITHOUT ANY WARRANTY; without even the implied warranty of
MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
GNU General Public License for more details.

You should have received a copy of the GNU General Public License
along with this program.  If not, see <https://www.gnu.org/licenses/>.
"""

from __future__ import annotations

import argparse
import configparser
import csv as csv_module
import curses
import os
import re
import signal
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime
from fnmatch import fnmatch
from typing import Callable

__version__ = "1.0.0"
__author__ = "Scott L. Fields"
__copyright__ = "Copyright (C) 2026  Scott L. Fields"
__license__ = "GPL-3.0-or-later"

# Shown by --version. The GPL asks that an interactive program make its
# licence and lack of warranty discoverable; this is the usual GNU form.
VERSION_NOTICE = f"""iostattop {__version__}
{__copyright__}
License GPLv3+: GNU GPL version 3 or later <https://gnu.org/licenses/gpl.html>
This is free software: you are free to change and redistribute it.
There is NO WARRANTY, to the extent permitted by law."""


# ---------------------------------------------------------------------------
# Number formatting
#
# Every value has to fit a fixed-width column, so each formatter is a total
# function: it saturates rather than overflowing, whatever it is handed.
# ---------------------------------------------------------------------------

# 1024-based, matching iostat: sysstat's "kB/s" is really sectors/2, i.e. KiB.
_BYTE_UNITS = ("B", "K", "M", "G", "T", "P", "E")
_COUNT_UNITS = ("", "k", "M", "G", "T", "P")

# Once the largest unit is exhausted a value would grow without bound and break
# the column, so saturate instead. Only reachable on nonsense input.
_SATURATED = 10000.0


def _scale(value: float, units: tuple, step: float) -> tuple:
    """Divide down through ``units`` until the value fits the smallest one.

    Returns the scaled value paired with the unit suffix it now carries.
    """
    magnitude = 0
    while abs(value) >= step and magnitude < len(units) - 1:
        value /= step
        magnitude += 1
    return value, units[magnitude]


def _significant(value: float, unit: str) -> str:
    """Render three significant digits, keeping every cell under five chars."""
    if value >= 100:
        return f"{value:.0f}{unit}"
    if value >= 10:
        return f"{value:.1f}{unit}"
    return f"{value:.2f}{unit}"


def format_bytes_rate(value: float) -> str:
    """Format throughput for a table cell: ``0``, ``934K``, ``12.4M``."""
    if value <= 0:
        return "0"
    scaled, unit = _scale(value, _BYTE_UNITS, 1024.0)
    if scaled >= _SATURATED:
        return f">9999{unit}"
    if unit == "B":
        return f"{scaled:.0f}B"
    return _significant(scaled, unit)


def format_throughput(value: float) -> str:
    """Format throughput with its full unit for the roomier header line.

    Produces ``12.4 MB/s`` rather than the terser ``12.4M`` a column gets.
    """
    if value <= 0:
        return "0 B/s"
    scaled, unit = _scale(value, _BYTE_UNITS, 1024.0)
    if scaled >= _SATURATED:
        return f">9999 {unit}B/s"
    if unit == "B":
        return f"{scaled:.0f} B/s"
    return f"{_significant(scaled, '')} {unit}B/s"


def format_ops_rate(value: float) -> str:
    """Format operations per second: ``0``, ``12.4``, ``1.21k``."""
    if value <= 0:
        return "0"
    scaled, unit = _scale(value, _COUNT_UNITS, 1000.0)
    if scaled >= _SATURATED:
        return f">9999{unit}"
    if not unit:
        return f"{scaled:.1f}" if scaled < 100 else f"{scaled:.0f}"
    return _significant(scaled, unit)


def format_millis(value: float) -> str:
    """Format a latency in milliseconds: ``0``, ``0.42``, ``18.7``, ``1240``.

    A wedged device can report an enormous mean service time, so past 100
    seconds this switches to a seconds suffix and finally saturates, rather
    than printing a number too wide for its column.
    """
    if value <= 0:
        return "0"
    if value < 10:
        return f"{value:.2f}"
    if value < 1000:
        return f"{value:.1f}"
    if value < 100000:
        return f"{value:.0f}"
    seconds = value / 1000.0
    return f"{seconds:.0f}s" if seconds < 10000 else ">9999s"


def format_queue(value: float) -> str:
    """Format an average queue depth: ``0``, ``0.03``, ``14.2``."""
    if value <= 0:
        return "0"
    if value < 100:
        return f"{value:.2f}"
    if value < 100000:
        return f"{value:.0f}"
    return ">99999"


# ---------------------------------------------------------------------------
# Block devices
#
# Every name in /proc/diskstats has a matching directory under
# /sys/class/block, which is where we work out whether it is a whole disk, a
# partition, an LVM logical volume, or something else.
# ---------------------------------------------------------------------------

SYS_BLOCK = "/sys/class/block"

# All classes we know how to label, in a sensible display order.
CLASSES = (
    "disk", "part", "lvm", "dm", "md", "loop", "zram", "rom", "other",
)

# What we show unless --type says otherwise: real disks, their partitions, and
# LVM logical volumes.
DEFAULT_CLASSES = ("disk", "part", "lvm")

# Classes representing physical spindles or flash, so they can be summed
# without counting the same bytes again at higher layers of the stack.
PHYSICAL_CLASSES = ("disk",)

# Longest device name we will display. Device-mapper allows 127 characters and
# the kernel barely constrains the content, so cap it rather than let one name
# set the width of every column.
MAX_NAME_LENGTH = 64

# Kernel disk names as the kernel actually forms them. Anything else must not
# be interpolated into a sysfs path: a name holding ".." or "/" would walk us
# out of /sys/class/block. ("!" appears in real names such as cciss!c0d0, where
# the kernel substitutes it for a slash.)
_SAFE_KERNEL_NAME = re.compile(r"\A[A-Za-z0-9][A-Za-z0-9._:@!#+-]*\Z")


def is_safe_kernel_name(name: str) -> bool:
    """Report whether a name may safely be joined into a sysfs path."""
    return _SAFE_KERNEL_NAME.match(name) is not None


def sanitize(name: str) -> str:
    """Make a device name safe to write to a terminal.

    Names reach us from sysfs, set by whoever created the mapping. LVM limits
    its own to ``[a-zA-Z0-9+_.-]``, but device-mapper in general and multipath
    aliases are far more permissive, so a name can carry escape sequences,
    newlines or tabs. curses renders control characters in caret notation, but
    the plain-text ``--list`` output does not, and a newline there would let
    one device forge extra rows. Neutralise them once, here, so every consumer
    receives a printable single-line string.
    """
    cleaned = "".join(c if c.isprintable() else "?" for c in name)
    if len(cleaned) > MAX_NAME_LENGTH:
        cleaned = cleaned[:MAX_NAME_LENGTH - 1] + "~"
    return cleaned


@dataclass(frozen=True)
class Device:
    """One block device, as discovered from /proc/diskstats and sysfs.

    ``kernel_name`` is the name in /proc/diskstats (``dm-0``); ``name`` is the
    sanitised name shown to the user (``OSVG-root``). For everything but
    device-mapper the two are identical.
    """

    kernel_name: str
    name: str
    cls: str

    @property
    def aliases(self) -> tuple:
        """Return the names a glob may be matched against."""
        if self.name == self.kernel_name:
            return (self.name,)
        return (self.name, self.kernel_name)


def _read_sysfs(*parts: str) -> str | None:
    """Read one sysfs attribute, returning None when it is not present."""
    try:
        with open(os.path.join(SYS_BLOCK, *parts)) as handle:
            return handle.read().strip()
    except OSError:
        return None


def classify(kernel_name: str) -> Device:
    """Determine the display name and class of one /proc/diskstats device."""
    if not is_safe_kernel_name(kernel_name):
        # Refuse to build a sysfs path from it; classify blind instead.
        return Device(kernel_name, sanitize(kernel_name), "other")

    dm_name = _read_sysfs(kernel_name, "dm", "name")
    if dm_name:
        # device-mapper: the UUID prefix says who created the mapping.
        uuid = _read_sysfs(kernel_name, "dm", "uuid") or ""
        return Device(
            kernel_name,
            sanitize(dm_name),
            "lvm" if uuid.startswith("LVM-") else "dm",
        )

    base = os.path.join(SYS_BLOCK, kernel_name)
    if os.path.exists(os.path.join(base, "partition")):
        cls = "part"
    elif os.path.isdir(os.path.join(base, "md")):
        cls = "md"
    elif kernel_name.startswith("loop"):
        cls = "loop"
    elif kernel_name.startswith("zram"):
        cls = "zram"
    elif kernel_name.startswith(("sr", "scd")):
        cls = "rom"
    elif os.path.isdir(base):
        cls = "disk"
    else:
        cls = "other"
    return Device(kernel_name, kernel_name, cls)


class Registry:
    """Caches device classification, since sysfs lookups are the slow part.

    Devices come and go at runtime as logical volumes are created and USB
    disks unplugged, so unknown names are classified on first sight and
    remembered afterwards.
    """

    def __init__(self) -> None:
        """Start with an empty cache."""
        self._cache: dict = {}

    def get(self, kernel_name: str) -> Device:
        """Return the Device for a kernel name, classifying it if needed."""
        device = self._cache.get(kernel_name)
        if device is None:
            device = classify(kernel_name)
            self._cache[kernel_name] = device
        return device

    def forget(self, kernel_name: str) -> None:
        """Drop a cached classification, forcing a fresh lookup."""
        self._cache.pop(kernel_name, None)


class Filter:
    """Decides which devices reach the screen or the log.

    A device must be in an allowed class, match at least one ``--include``
    glob when any were given, and match no ``--exclude`` glob. Globs are tried
    against both the display name and the kernel name, so ``-I 'dm-*'`` and
    ``-I 'OSVG-*'`` both work.
    """

    def __init__(
        self,
        classes: tuple = DEFAULT_CLASSES,
        include: tuple = (),
        exclude: tuple = (),
    ) -> None:
        """Store the class list and the include/exclude glob patterns."""
        self.classes = tuple(classes)
        self.include = tuple(include)
        self.exclude = tuple(exclude)

    def __call__(self, device: Device) -> bool:
        """Return True when the device passes every part of the filter."""
        if device.cls not in self.classes:
            return False
        if self.include and not self._any_match(device, self.include):
            return False
        if self.exclude and self._any_match(device, self.exclude):
            return False
        return True

    @staticmethod
    def _any_match(device: Device, patterns: tuple) -> bool:
        """Report whether any pattern matches any of the device's names."""
        return any(
            fnmatch(alias, pattern)
            for pattern in patterns
            for alias in device.aliases
        )

    def describe(self) -> str:
        """Summarise the filter for the status line."""
        bits = [",".join(self.classes)]
        if self.include:
            bits.append("+" + ",".join(self.include))
        if self.exclude:
            bits.append("-" + ",".join(self.exclude))
        return " ".join(bits)


# ---------------------------------------------------------------------------
# Sampling
#
# The kernel exposes monotonically increasing counters; everything iostat -x
# prints is a delta between two readings divided by the elapsed time. The field
# layout is documented in Documentation/admin-guide/iostats.rst. Only the first
# eleven counters are needed here; discard and flush stats live past them.
# ---------------------------------------------------------------------------

DISKSTATS = "/proc/diskstats"

# /proc/diskstats always reports 512-byte sectors regardless of the device's
# real logical block size -- the kernel normalises them.
SECTOR_SIZE = 512

# major, minor, name, then at least the 11 classic counters.
_MIN_FIELDS = 14


@dataclass(frozen=True)
class Counters:
    """Raw cumulative counters for one device, straight from the kernel."""

    reads: int
    reads_merged: int
    sectors_read: int
    ms_reading: int
    writes: int
    writes_merged: int
    sectors_written: int
    ms_writing: int
    in_flight: int
    io_ticks: int
    time_in_queue: int


@dataclass(frozen=True)
class Rates:
    """Per-second rates for one device over one sampling interval."""

    reads_per_s: float
    writes_per_s: float
    read_bytes_per_s: float
    write_bytes_per_s: float
    r_await_ms: float
    w_await_ms: float
    await_ms: float
    queue_len: float
    busy: bool

    @property
    def total_bytes_per_s(self) -> float:
        """Return combined read and write throughput."""
        return self.read_bytes_per_s + self.write_bytes_per_s

    @property
    def iops(self) -> float:
        """Return combined read and write operations per second."""
        return self.reads_per_s + self.writes_per_s


IDLE = Rates(0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, False)


def read_snapshot() -> tuple:
    """Read every device's counters, paired with the clock reading for them."""
    with open(DISKSTATS) as handle:
        raw = handle.read()
    timestamp = time.monotonic()

    snapshot: dict = {}
    for line in raw.splitlines():
        fields = line.split()
        if len(fields) < _MIN_FIELDS:
            continue
        try:
            snapshot[fields[2]] = Counters(
                *(int(value) for value in fields[3:14])
            )
        except ValueError:
            continue
    return timestamp, snapshot


def _rate(delta: int, seconds: float) -> float:
    """Convert a counter delta into a per-second rate."""
    return delta / seconds


def _await_ms(delta_ms: int, delta_ops: int) -> float:
    """Return mean service time per request, as iostat computes r_await.

    This is a mean per request rather than a rate per second, which is why a
    combined figure must be re-derived from the raw totals rather than added
    together from the read and write means.
    """
    return delta_ms / delta_ops if delta_ops else 0.0


def compute(previous: dict, current: dict, seconds: float) -> dict:
    """Difference two snapshots taken ``seconds`` apart into rates."""
    if seconds <= 0:
        return {}

    rates: dict = {}
    for name, now in current.items():
        before = previous.get(name)
        if before is None:
            # Device appeared during this interval; wait for a full window.
            continue

        d_reads = now.reads - before.reads
        d_writes = now.writes - before.writes
        d_read_sectors = now.sectors_read - before.sectors_read
        d_write_sectors = now.sectors_written - before.sectors_written
        d_queue_ms = now.time_in_queue - before.time_in_queue
        d_ms_reading = now.ms_reading - before.ms_reading
        d_ms_writing = now.ms_writing - before.ms_writing

        smallest = min(
            d_reads, d_writes, d_read_sectors, d_write_sectors, d_queue_ms
        )
        if smallest < 0:
            # Counters went backwards: the device was destroyed and recreated
            # under the same name. Report idle until the next clean interval.
            rates[name] = IDLE
            continue

        rates[name] = Rates(
            reads_per_s=_rate(d_reads, seconds),
            writes_per_s=_rate(d_writes, seconds),
            read_bytes_per_s=_rate(d_read_sectors * SECTOR_SIZE, seconds),
            write_bytes_per_s=_rate(d_write_sectors * SECTOR_SIZE, seconds),
            r_await_ms=_await_ms(d_ms_reading, d_reads),
            w_await_ms=_await_ms(d_ms_writing, d_writes),
            # Combined latency is the request-weighted mean over both,
            # matching the plain "await" column sysstat used to print. Summing
            # the read and write means would be meaningless.
            await_ms=_await_ms(
                d_ms_reading + d_ms_writing, d_reads + d_writes
            ),
            # time_in_queue is milliseconds of queue time accumulated across
            # all in-flight requests, so dividing by the wall-clock
            # milliseconds in the interval gives the average queue depth.
            queue_len=d_queue_ms / (seconds * 1000.0),
            busy=bool(d_reads or d_writes),
        )
    return rates


class Sampler:
    """Holds the previous snapshot so callers just ask for the next rates."""

    def __init__(self) -> None:
        """Take the baseline reading the first sample will be measured from."""
        self._timestamp, self._snapshot = read_snapshot()

    @property
    def has_baseline(self) -> bool:
        """Report whether a baseline snapshot was successfully read."""
        return bool(self._snapshot)

    def sample(self) -> tuple:
        """Take a reading, returning the interval length and the rates."""
        timestamp, snapshot = read_snapshot()
        seconds = timestamp - self._timestamp
        rates = compute(self._snapshot, snapshot, seconds)
        self._timestamp, self._snapshot = timestamp, snapshot
        return seconds, rates


# ---------------------------------------------------------------------------
# Configuration
#
# Read from $XDG_CONFIG_HOME/iostattop.cfg, falling back to
# ~/.config/iostattop.cfg. Everything in it is optional; with no file at all
# the program behaves as it does with none of these options given.
# ---------------------------------------------------------------------------

CONFIG_FILENAME = "iostattop.cfg"

# Metric families a threshold can be set on. Each covers a total and the split
# columns beside it, so "latency" colours await, r_await and w_await alike.
FAMILIES = ("latency", "throughput", "iops", "queue")

_LEVELS = {
    "warn": "warn",
    "warning": "warn",
    "crit": "crit",
    "critical": "crit",
}

# Spellings that switch a threshold off, including an inherited one.
_UNSET = frozenset({"", "none", "off", "-", "no"})

_GLOBAL_SECTION = "thresholds"
_TYPE_PREFIX = "thresholds.type."
_GLOB_PREFIX = "thresholds.glob."

# Latency and queue depth were colour-coded before any of this was
# configurable; keeping them as defaults means adding a config file only ever
# adds behaviour. Throughput and IOPS have no defaults -- they stay uncoloured
# until you say what "busy" means for your hardware.
BUILTIN_THRESHOLDS = {
    ("latency", "warn"): 20.0,
    ("latency", "crit"): 100.0,
    ("queue", "warn"): 8.0,
    ("queue", "crit"): 32.0,
}

_BYTE_SUFFIXES = {
    "k": 1024.0,
    "m": 1024.0 ** 2,
    "g": 1024.0 ** 3,
    "t": 1024.0 ** 4,
}
_COUNT_SUFFIXES = {"k": 1e3, "m": 1e6, "g": 1e9}


class ConfigError(Exception):
    """Raised for anything wrong in the config file, with a message."""


def default_config_path() -> str:
    """Return the config path, honouring XDG_CONFIG_HOME when it is set."""
    base = os.environ.get("XDG_CONFIG_HOME") or os.path.join(
        os.path.expanduser("~"), ".config"
    )
    return os.path.join(base, CONFIG_FILENAME)


def _clean(text: str) -> str:
    """Normalise a configured value before parsing it."""
    return text.strip().lower().replace("_", "").replace(",", "")


def _suffixed(text: str, suffixes: dict, where: str) -> float:
    """Parse a number carrying an optional magnitude suffix."""
    body = text
    for tail in ("/s", "ps"):
        if body.endswith(tail):
            body = body[:-len(tail)]
    if body.endswith("b"):
        body = body[:-1]
    multiplier = 1.0
    if body and body[-1] in suffixes:
        multiplier = suffixes[body[-1]]
        body = body[:-1]
    try:
        return float(body) * multiplier
    except ValueError:
        raise ConfigError(f"{where}: {text!r} is not a number") from None


def _parse_latency(text: str, where: str) -> float:
    """Parse a latency in milliseconds, accepting ``ms`` and ``s`` suffixes."""
    if text.endswith("ms"):
        body = text[:-2]
    elif text.endswith("s"):
        try:
            return float(text[:-1]) * 1000.0
        except ValueError:
            raise ConfigError(
                f"{where}: {text!r} is not a number"
            ) from None
    else:
        body = text
    try:
        return float(body)
    except ValueError:
        raise ConfigError(f"{where}: {text!r} is not a number") from None


def _parse_plain(text: str, where: str) -> float:
    """Parse a bare number with no unit suffix."""
    try:
        return float(text)
    except ValueError:
        raise ConfigError(f"{where}: {text!r} is not a number") from None


_PARSERS = {
    "latency": _parse_latency,
    "throughput": lambda text, where: _suffixed(
        text, _BYTE_SUFFIXES, where
    ),
    "iops": lambda text, where: _suffixed(text, _COUNT_SUFFIXES, where),
    "queue": _parse_plain,
}


def parse_value(family: str, text: str, where: str) -> float | None:
    """Turn a configured threshold into a number, or None to switch it off."""
    cleaned = _clean(text)
    if cleaned in _UNSET:
        return None
    value = _PARSERS[family](cleaned, where)
    if value < 0:
        raise ConfigError(f"{where}: {text!r} must not be negative")
    return value


@dataclass(frozen=True)
class Band:
    """Where a metric turns yellow and where it turns red.

    ``configured`` records whether these bounds came from the user's file
    rather than the built-in defaults. Only a metric the user has actually
    given limits for gets a green "measured and under the line" colour; the
    built-in latency and queue bounds still raise a warning, but a normal
    value stays the default colour, as it did before any of this was
    configurable.
    """

    warn: float | None = None
    crit: float | None = None
    configured: bool = False

    def severity(self, value: float) -> int:
        """Grade a value: 0 normal, 1 warning, 2 critical."""
        if self.crit is not None and value >= self.crit:
            return 2
        if self.warn is not None and value >= self.warn:
            return 1
        return 0


@dataclass
class Thresholds:
    """Resolves the colour bands that apply to a given device.

    Scopes merge per key from broadest to narrowest -- global, then type, then
    each matching glob in file order -- so a glob that sets only a warning
    still inherits the critical from above it. Settings map
    ``(family, level)`` to a value, where a present key holding None means
    "explicitly switched off" rather than "not mentioned".
    """

    # The defaults that apply with no config file at all, kept apart from the
    # user's scopes so we can tell which families the user spoke about.
    builtin: dict = field(
        default_factory=lambda: dict(BUILTIN_THRESHOLDS)
    )
    globals_: dict = field(default_factory=dict)
    by_type: dict = field(default_factory=dict)
    by_glob: list = field(default_factory=list)

    def __post_init__(self) -> None:
        """Set up the per-device cache."""
        self._cache: dict = {}

    def _user_scopes(self, device: Device):
        """Yield the user scopes for a device, broadest first."""
        yield self.globals_
        yield self.by_type.get(device.cls, {})
        for pattern, settings in self.by_glob:
            if any(fnmatch(alias, pattern) for alias in device.aliases):
                yield settings

    def for_device(self, device: Device) -> dict:
        """Return the merged bands for a device, keyed by metric family."""
        bands = self._cache.get(device.kernel_name)
        if bands is None:
            merged = dict(self.builtin)
            configured: set = set()
            for settings in self._user_scopes(device):
                merged.update(settings)
                configured.update(family for family, _ in settings)
            bands = self._bands(merged, configured)
            self._cache[device.kernel_name] = bands
        return bands

    @staticmethod
    def _bands(settings: dict, configured: set) -> dict:
        """Fold merged settings into one Band per family that has bounds."""
        bands = {}
        for family in FAMILIES:
            warn = settings.get((family, "warn"))
            crit = settings.get((family, "crit"))
            # Neither bound means this family is simply not colour-coded,
            # which keeps unconfigured columns at their default colour.
            if warn is None and crit is None:
                continue
            bands[family] = Band(warn, crit, family in configured)
        return bands

    @property
    def families(self) -> set:
        """Return the families mentioned anywhere in the user's config."""
        seen = set()
        scopes = [self.globals_, *self.by_type.values()]
        scopes += [settings for _, settings in self.by_glob]
        for settings in scopes:
            seen.update(family for family, _ in settings)
        return seen


def builtin_thresholds() -> Thresholds:
    """Return the thresholds that apply with no config file present."""
    return Thresholds()


@dataclass
class Config:
    """Everything read from the config file: defaults and thresholds."""

    options: dict = field(default_factory=dict)
    thresholds: Thresholds = field(default_factory=builtin_thresholds)
    path: str | None = None


def _parse_settings(parser: configparser.ConfigParser, section: str) -> dict:
    """Parse one ``[thresholds...]`` section into a settings mapping."""
    settings: dict = {}
    for key, raw in parser.items(section):
        where = f"[{section}] {key}"
        family, _, level_text = key.partition(".")
        if family not in FAMILIES:
            raise ConfigError(
                f"{where}: unknown metric {family!r}; "
                f"choose from {', '.join(FAMILIES)}"
            )
        if not level_text:
            raise ConfigError(
                f"{where}: expected {family}.warn or {family}.crit, "
                f"not {key!r}"
            )
        level = _LEVELS.get(level_text)
        if level is None:
            raise ConfigError(
                f"{where}: unknown level {level_text!r}; expected warn or crit"
            )
        settings[(family, level)] = parse_value(family, raw, where)
    return settings


def parse_config(text: str, path: str | None = None) -> Config:
    """Parse configuration text, split from load_config so it is testable."""
    parser = configparser.ConfigParser(
        interpolation=None, inline_comment_prefixes=("#", ";")
    )
    try:
        parser.read_string(text, source=path or "<config>")
    except configparser.Error as error:
        raise ConfigError(str(error)) from None

    config = Config(path=path)
    thresholds = Thresholds()

    for section in parser.sections():
        if section == "options":
            config.options = {
                key: value.strip() for key, value in parser.items(section)
            }
        elif section == _GLOBAL_SECTION:
            thresholds.globals_.update(_parse_settings(parser, section))
        elif section.startswith(_TYPE_PREFIX):
            cls = section[len(_TYPE_PREFIX):]
            if cls not in CLASSES:
                raise ConfigError(
                    f"[{section}]: unknown device type {cls!r}; "
                    f"choose from {', '.join(CLASSES)}"
                )
            thresholds.by_type.setdefault(cls, {}).update(
                _parse_settings(parser, section)
            )
        elif section.startswith(_GLOB_PREFIX):
            pattern = section[len(_GLOB_PREFIX):]
            if not pattern:
                raise ConfigError(
                    f"[{section}]: needs a glob, e.g. [{_GLOB_PREFIX}sd*]"
                )
            thresholds.by_glob.append(
                (pattern, _parse_settings(parser, section))
            )
        else:
            raise ConfigError(
                f"[{section}]: unknown section; expected [options], "
                f"[thresholds], [{_TYPE_PREFIX}<type>] or "
                f"[{_GLOB_PREFIX}<pattern>]"
            )

    config.thresholds = thresholds
    return config


def load_config(path: str | None = None, required: bool = False) -> Config:
    """Load the config file, or return defaults when there is not one."""
    target = path or default_config_path()
    try:
        with open(target, encoding="utf-8") as handle:
            text = handle.read()
    except FileNotFoundError:
        if required:
            raise ConfigError(f"{target}: no such file") from None
        return Config()
    except OSError as error:
        raise ConfigError(f"{target}: {error.strerror}") from None

    try:
        return parse_config(text, target)
    except ConfigError as error:
        # Say which file, so the section and key detail has somewhere to point.
        raise ConfigError(f"{target}: {error}") from None


# ---------------------------------------------------------------------------
# CSV logging
#
# Quoting follows RFC 4180 by way of the standard library's csv module: fields
# are quoted only when they hold a comma, a double quote or a line break, and
# an embedded double quote is escaped by doubling it. Values are raw -- bytes
# per second, operations per second, milliseconds -- with no unit scaling, so
# the file can be arithmetic'd on directly.
# ---------------------------------------------------------------------------

# Column names paired with what they hold. The units live here so the --help
# text and the code can never drift apart.
CSV_COLUMNS = (
    ("timestamp", "ISO 8601 local time with UTC offset"),
    ("scope", "'system' for whole-machine totals, 'device' for one device"),
    ("device", "display name; empty on system rows"),
    ("type",
     "disk, part, lvm, dm, md, loop, zram, rom, other; empty on system rows"),
    ("interval_sec",
     "seconds of wall clock these rates were averaged over"),
    ("iops", "completed read+write operations per second"),
    ("reads_per_sec", "completed read operations per second"),
    ("writes_per_sec", "completed write operations per second"),
    ("total_bytes_per_sec", "bytes per second, read plus write"),
    ("read_bytes_per_sec", "bytes per second read"),
    ("write_bytes_per_sec", "bytes per second written"),
    ("await_ms",
     "mean ms per request over both directions; empty on system rows"),
    ("read_await_ms", "mean ms per read request; empty on system rows"),
    ("write_await_ms", "mean ms per write request; empty on system rows"),
    ("queue_depth", "mean requests in flight; empty on system rows"),
)

CSV_FIELDNAMES = tuple(name for name, _ in CSV_COLUMNS)

# System rows carry throughput but not latency: await and queue depth are
# per-device properties that cannot be meaningfully summed across disks.
SYSTEM_BLANK_FIELDS = (
    "device", "type", "await_ms", "read_await_ms", "write_await_ms",
    "queue_depth",
)


def units_help() -> str:
    """Return the CSV column reference printed by --csv-help."""
    width = max(len(name) for name in CSV_FIELDNAMES)
    lines = ["CSV columns written by --csv:", ""]
    lines += [
        f"  {name.ljust(width)}  {meaning}" for name, meaning in CSV_COLUMNS
    ]
    lines += [
        "",
        "Values are raw and unscaled: bytes per second (not KB/s or MB/s),",
        "operations per second, and milliseconds. Quoting is RFC 4180.",
        "One 'system' row plus one 'device' row per matching device, per"
        " interval.",
    ]
    return "\n".join(lines)


def _number(value: float | None) -> str:
    """Format a value as plain decimal, never scientific notation."""
    if value is None:
        return ""
    text = f"{value:.3f}".rstrip("0").rstrip(".")
    return text or "0"


def csv_timestamp(moment: datetime | None = None) -> str:
    """Return local time with an explicit offset, surviving DST and travel."""
    return (moment or datetime.now().astimezone()).isoformat(
        timespec="seconds"
    )


class CsvLogger:
    """Appends one sample at a time: a system row plus a row per device."""

    # Spelling that means "write to stdout" rather than to a file.
    STDOUT = "-"

    def __init__(self, path: str) -> None:
        """Open the destination and write a header if it is a fresh file."""
        self.path = path
        if path == self.STDOUT:
            # A stream has no existing contents to append to, and is not ours
            # to close.
            self._handle = sys.stdout
            self._owns_handle = False
            needs_header = True
        else:
            # Append so restarts and repeated cron runs build one continuous
            # series; the header goes in only when starting a fresh file.
            needs_header = (
                not os.path.exists(path) or os.path.getsize(path) == 0
            )
            self._handle = open(path, "a", newline="", encoding="utf-8")
            self._owns_handle = True
        self._writer = csv_module.DictWriter(
            self._handle, fieldnames=CSV_FIELDNAMES, lineterminator="\n"
        )
        if needs_header:
            self._writer.writeheader()
            self._handle.flush()

    def write_sample(self, interval_sec: float, totals, rows) -> None:
        """Write one interval: the system totals, then every device row."""
        when = csv_timestamp()
        common = {
            "timestamp": when,
            "interval_sec": _number(interval_sec),
        }

        system = dict.fromkeys(CSV_FIELDNAMES, "")
        system.update(common)
        system.update(
            scope="system",
            iops=_number(totals.iops),
            reads_per_sec=_number(totals.reads_per_s),
            writes_per_sec=_number(totals.writes_per_s),
            total_bytes_per_sec=_number(
                totals.read_bytes_per_s + totals.write_bytes_per_s
            ),
            read_bytes_per_sec=_number(totals.read_bytes_per_s),
            write_bytes_per_sec=_number(totals.write_bytes_per_s),
        )
        self._writer.writerow(system)

        for row in rows:
            rates = row.rates
            record = dict(common)
            record.update(
                scope="device",
                device=row.device.name,
                type=row.device.cls,
                iops=_number(rates.iops),
                reads_per_sec=_number(rates.reads_per_s),
                writes_per_sec=_number(rates.writes_per_s),
                total_bytes_per_sec=_number(rates.total_bytes_per_s),
                read_bytes_per_sec=_number(rates.read_bytes_per_s),
                write_bytes_per_sec=_number(rates.write_bytes_per_s),
                await_ms=_number(rates.await_ms),
                read_await_ms=_number(rates.r_await_ms),
                write_await_ms=_number(rates.w_await_ms),
                queue_depth=_number(rates.queue_len),
            )
            self._writer.writerow(record)

        # Flush every sample so `tail -f` works and a kill loses at most the
        # interval in progress.
        self._handle.flush()

    def close(self) -> None:
        """Close the file, leaving a borrowed stdout stream alone."""
        if self._owns_handle and self._handle and not self._handle.closed:
            self._handle.close()

    def __enter__(self) -> "CsvLogger":
        """Enter a context manager, returning the logger itself."""
        return self

    def __exit__(self, *exc) -> None:
        """Leave a context manager, closing the file."""
        self.close()


# ---------------------------------------------------------------------------
# Display model
# ---------------------------------------------------------------------------

MIN_INTERVAL = 0.1
MAX_INTERVAL = 60.0

GAP = 1
MIN_NAME_WIDTH = 9
MAX_NAME_WIDTH = 28

HEADER_LINES = 3  # summary, status, column titles
FOOTER_LINES = 1


@dataclass(frozen=True)
class Row:
    """One device paired with its rates for the current sample."""

    device: Device
    rates: Rates


@dataclass(frozen=True)
class Totals:
    """Whole-system throughput for the header line.

    Summed over physical disks only, so the same bytes are not counted again
    at the partition and LVM layers above them.
    """

    reads_per_s: float = 0.0
    writes_per_s: float = 0.0
    read_bytes_per_s: float = 0.0
    write_bytes_per_s: float = 0.0

    @property
    def iops(self) -> float:
        """Return combined read and write operations per second."""
        return self.reads_per_s + self.writes_per_s

    def plus(self, rates: Rates) -> "Totals":
        """Return a new Totals with one device's rates added in."""
        return Totals(
            self.reads_per_s + rates.reads_per_s,
            self.writes_per_s + rates.writes_per_s,
            self.read_bytes_per_s + rates.read_bytes_per_s,
            self.write_bytes_per_s + rates.write_bytes_per_s,
        )


@dataclass(frozen=True)
class SampleLimit:
    """When to stop sampling. Both runners share it so they behave alike.

    Only one of the two is ever set -- the command line rejects giving both --
    but the check handles either so callers need no special cases.
    """

    samples: int | None = None
    seconds: float | None = None

    @property
    def unlimited(self) -> bool:
        """Report whether the run is unbounded."""
        return self.samples is None and self.seconds is None

    def reached(self, taken: int, elapsed: float) -> bool:
        """Report whether the run should stop after this many samples."""
        if self.samples is not None and taken >= self.samples:
            return True
        if self.seconds is not None and elapsed >= self.seconds:
            return True
        return False

    def describe(self) -> str:
        """Summarise the limit for the headless startup message."""
        if self.samples is not None:
            plural = "s" if self.samples != 1 else ""
            return f"{self.samples} sample{plural}"
        if self.seconds is not None:
            return f"{self.seconds:g}s"
        return "until interrupted"


class Collector:
    """Turns successive /proc/diskstats readings into rows and totals.

    Shared by the curses display and the headless CSV logger so that both
    report the same numbers from the same code, rather than two similar
    looking loops that can drift apart.
    """

    def __init__(self, device_filter: Filter) -> None:
        """Set up the device registry, filter and sampler."""
        self.registry = Registry()
        self.filter = device_filter
        self.sampler = Sampler()

    def collect(self) -> tuple:
        """Take a sample, returning the interval, system totals and rows.

        Idle devices are included; hiding them is a display choice, and a log
        with gaps in it is worse than one with zeroes.
        """
        seconds, rates = self.sampler.sample()
        rows: list = []
        totals = Totals()
        for kernel_name, rate in rates.items():
            device = self.registry.get(kernel_name)
            if device.cls in PHYSICAL_CLASSES:
                totals = totals.plus(rate)
            if self.filter(device):
                rows.append(Row(device, rate))
        return seconds, totals, rows


@dataclass(frozen=True)
class Column:
    """One table column: how to render it, sort by it and colour it."""

    key: str
    title: str
    width: int
    # Higher priority survives longer as the terminal gets narrower.
    priority: int
    render: Callable
    sort_value: Callable
    # Metric family this column belongs to, for looking up colour thresholds.
    # None means the column is never colour-coded.
    family: str | None = None
    left_align: bool = False
    # Columns sharing a group are dropped together when space runs out, so a
    # read/write pair never appears with one half missing.
    group: str | None = None

    def pad(self, text: str) -> str:
        """Fit text to the column, keeping the significant end on overflow."""
        if self.left_align:
            return text.ljust(self.width)[:self.width]
        return text.rjust(self.width)[-self.width:]


COLUMNS = (
    Column(
        key="type",
        title="TYPE",
        width=4,
        priority=10,
        render=lambda row: row.device.cls[:4],
        sort_value=lambda row: (row.device.cls, row.device.name.lower()),
        left_align=True,
    ),
    Column(
        key="iops",
        title="IOPS",
        width=7,
        priority=65,
        render=lambda row: format_ops_rate(row.rates.iops),
        sort_value=lambda row: row.rates.iops,
        family="iops",
    ),
    Column(
        key="r",
        title="r/s",
        width=7,
        priority=45,
        render=lambda row: format_ops_rate(row.rates.reads_per_s),
        sort_value=lambda row: row.rates.reads_per_s,
        group="rw_ops",
        family="iops",
    ),
    Column(
        key="w",
        title="w/s",
        width=7,
        priority=45,
        render=lambda row: format_ops_rate(row.rates.writes_per_s),
        sort_value=lambda row: row.rates.writes_per_s,
        group="rw_ops",
        family="iops",
    ),
    Column(
        key="total",
        title="TOTAL/s",
        width=8,
        priority=70,
        render=lambda row: format_bytes_rate(row.rates.total_bytes_per_s),
        sort_value=lambda row: row.rates.total_bytes_per_s,
        family="throughput",
    ),
    Column(
        key="rb",
        title="READ/s",
        width=8,
        priority=50,
        render=lambda row: format_bytes_rate(row.rates.read_bytes_per_s),
        sort_value=lambda row: row.rates.read_bytes_per_s,
        group="rw_bytes",
        family="throughput",
    ),
    Column(
        key="wb",
        title="WRITE/s",
        width=8,
        priority=50,
        render=lambda row: format_bytes_rate(row.rates.write_bytes_per_s),
        sort_value=lambda row: row.rates.write_bytes_per_s,
        group="rw_bytes",
        family="throughput",
    ),
    Column(
        key="await",
        title="await",
        width=7,
        priority=60,
        render=lambda row: format_millis(row.rates.await_ms),
        sort_value=lambda row: row.rates.await_ms,
        family="latency",
    ),
    Column(
        key="rawait",
        title="r_await",
        width=7,
        priority=40,
        group="rw_await",
        render=lambda row: format_millis(row.rates.r_await_ms),
        sort_value=lambda row: row.rates.r_await_ms,
        family="latency",
    ),
    Column(
        key="wawait",
        title="w_await",
        width=7,
        priority=40,
        group="rw_await",
        render=lambda row: format_millis(row.rates.w_await_ms),
        sort_value=lambda row: row.rates.w_await_ms,
        family="latency",
    ),
    Column(
        key="aqu",
        title="aqu-sz",
        width=6,
        priority=20,
        render=lambda row: format_queue(row.rates.queue_len),
        sort_value=lambda row: row.rates.queue_len,
        family="queue",
    ),
)

COLUMN_BY_KEY = {column.key: column for column in COLUMNS}

# Sortable keys. Every one is a real, visible column: "name" is the DEVICE
# column, the rest are entries in COLUMNS. Keeping this set equal to what is
# on screen is what lets the header highlight always mean exactly one thing.
SORT_KEYS = ("name",) + tuple(column.key for column in COLUMNS)

SORT_LABELS = {
    "name": "device",
    **{column.key: column.title for column in COLUMNS},
}

# Sorting by name or type reads better smallest-first; rates read better
# busiest-first.
_ASCENDING_BY_DEFAULT = frozenset({"name", "type"})

# Which total each split column rolls up into, used to keep the sort sensible
# when the summary view takes the split columns away.
ROLLS_UP_INTO = {
    "r": "iops",
    "w": "iops",
    "rb": "total",
    "wb": "total",
    "rawait": "await",
    "wawait": "await",
}

# Field widths for the header line, wide enough for the longest string each
# formatter can produce, so the labels sit at fixed columns instead of sliding
# as the numbers change magnitude between refreshes.
_THROUGHPUT_FIELD = 10
_IOPS_FIELD = 6

# Column the header stats begin at, leaving a clear gap after "iostattop".
SUMMARY_COLUMN = 12


def default_descending(key: str) -> bool:
    """Report whether a sort key reads better largest-first."""
    return key not in _ASCENDING_BY_DEFAULT


def sort_value_for(key: str) -> Callable:
    """Return the function extracting a sort key from a row."""
    if key == "name":
        return lambda row: row.device.name.lower()
    return COLUMN_BY_KEY[key].sort_value


def format_system_summary(totals: Totals) -> str:
    """Build the header line, laid out so nothing moves on refresh.

    Every value is right-aligned in a fixed-width field. Without that, "write"
    shifts a character left the moment the read figure crosses from "934 KB/s"
    to "1.09 GB/s", which is distracting once a second.
    """
    read = format_throughput(totals.read_bytes_per_s)
    write = format_throughput(totals.write_bytes_per_s)
    iops = format_ops_rate(totals.iops)
    return (
        f"read: {read:>{_THROUGHPUT_FIELD}}"
        f"   write: {write:>{_THROUGHPUT_FIELD}}"
        f"   IOPS: {iops:>{_IOPS_FIELD}}"
    )


def plan_layout(width: int, summary: bool = False) -> tuple:
    """Fit as many columns as the terminal allows, dropping the least useful.

    In the summary view the read/write breakdown goes entirely, leaving just
    the totals -- the grouped columns are exactly the split ones, so that is
    the whole filter.

    Returns the device-name column width and the surviving columns with their
    starting x positions.
    """
    columns = [c for c in COLUMNS if not (summary and c.group)]
    while columns:
        fixed = sum(column.width + GAP for column in columns)
        if width - fixed >= MIN_NAME_WIDTH:
            break
        victim = min(columns, key=lambda column: column.priority)
        # Grouped columns leave together. Half of a read/write pair on its own
        # invites reading it as the whole story.
        columns = [
            column
            for column in columns
            if column is not victim
            and not (
                victim.group is not None and column.group == victim.group
            )
        ]
    fixed = sum(column.width + GAP for column in columns)

    name_width = max(1, min(MAX_NAME_WIDTH, width - fixed))
    placed: list = []
    x = name_width + GAP
    for column in columns:
        placed.append((column, x))
        x += column.width + GAP
    return name_width, placed


class Application:
    """The curses front end: layout, drawing and the key/refresh loop."""

    def __init__(self, stdscr, options) -> None:
        """Build the display state from the parsed command-line options."""
        self.stdscr = stdscr
        self.collector = Collector(options.filter)
        self.csv = options.csv
        self.filter = options.filter
        self.interval = options.interval
        self.show_idle = options.show_idle
        self.sort_key = options.sort
        self.descending = (
            default_descending(options.sort) != options.reverse
        )
        self.use_color = options.color
        self.summary = options.summary
        if self.summary:
            self.sort_key = ROLLS_UP_INTO.get(self.sort_key, self.sort_key)
        self.thresholds = options.thresholds
        self.limit = options.limit
        self.samples_taken = 0
        self.paused = False
        # Sample limit reached, but held open because the screen is frozen.
        # Sampling and logging have stopped; we await the user.
        self.run_complete = False
        # Newest sample collected but not yet shown, while frozen.
        self._latest = None
        # Set by `space` when nothing newer had arrived to step onto yet.
        self._step_armed = False

        self.rows: list = []
        self.matched: list = []
        self.hidden_idle = 0
        self.system = None
        self.offset = 0
        self.last_interval = 0.0
        self.last_update = None
        self.show_help = False

        self._colors_ready = False
        self._setup()

    # ------------------------------------------------------------- setup

    def _setup(self) -> None:
        """Configure curses: hide the cursor, enable keypad, set up colour."""
        try:
            curses.curs_set(0)
        except curses.error:
            pass
        self.stdscr.keypad(True)
        if self.use_color and curses.has_colors():
            curses.start_color()
            try:
                curses.use_default_colors()
                background = -1
            except curses.error:
                background = curses.COLOR_BLACK
            curses.init_pair(1, curses.COLOR_CYAN, background)
            curses.init_pair(2, curses.COLOR_YELLOW, background)
            curses.init_pair(3, curses.COLOR_RED, background)
            curses.init_pair(4, curses.COLOR_GREEN, background)
            # Solid block for the sorted column title, so it reads as
            # selected against the reverse-video header bar.
            curses.init_pair(5, curses.COLOR_BLACK, curses.COLOR_CYAN)
            self._colors_ready = True

    def _color(self, pair: int) -> int:
        """Return a colour-pair attribute, or plain text without colour."""
        return curses.color_pair(pair) if self._colors_ready else 0

    def _metric_attr(self, column: Column, row: Row) -> int:
        """Choose the colour for one value cell from its thresholds.

        Columns whose family has no thresholds configured keep the default
        colour: green means "measured against a limit you set, and under it",
        not merely "not alarming". The built-in latency and queue bounds still
        warn, but they paint nothing green, so with no config file the display
        looks exactly as it did before thresholds existed.
        """
        if column.family is None:
            return 0
        bands = self.thresholds.for_device(row.device)
        band = bands.get(column.family)
        if band is None:
            return 0
        severity = band.severity(column.sort_value(row))
        if severity >= 2:
            return self._color(3) | curses.A_BOLD
        if severity >= 1:
            return self._color(2)
        return self._color(4) if band.configured else 0

    # -------------------------------------------------------- data model

    def refresh_data(self) -> None:
        """Take a sample, log it, and show it unless the display is frozen.

        Pausing stops the screen, never the sampler. If it stopped the sampler
        the kernel counters would keep accumulating and the first interval
        after resuming would average across the whole pause, smearing away the
        very spike you stopped to look at. It also keeps --csv writing an even
        series while you inspect.
        """
        seconds, totals, matched = self.collector.collect()
        self.samples_taken += 1

        # The log gets every matching device on every sample, paused or not;
        # the screen gets whatever the idle toggle currently allows.
        if self.csv is not None:
            self.csv.write_sample(seconds, totals, matched)

        sample = (time.time(), seconds, totals, matched)
        if self.paused and not self._step_armed:
            self._latest = sample  # held back, ready to step onto
            return
        self._step_armed = False
        self._latest = None
        self._display(sample)

    def _display(self, sample) -> None:
        """Promote a collected sample to the visible frame."""
        (
            self.last_update,
            self.last_interval,
            self.system,
            self.matched,
        ) = sample
        self.apply_idle_filter()

    def apply_idle_filter(self) -> None:
        """Re-derive the visible rows from the last sample.

        Separate from refresh_data so toggling idle devices only re-filters
        what we already have. Resampling there would both shorten the next
        interval and, with --csv, write an extra off-cadence row to the log.
        """
        rows: list = []
        hidden = 0
        for row in self.matched:
            if not self.show_idle and not row.rates.busy:
                hidden += 1
            else:
                rows.append(row)
        self.hidden_idle = hidden
        self.rows = rows
        self.resort()

    def resort(self) -> None:
        """Re-order the visible rows by the current sort column."""
        self.rows.sort(
            key=sort_value_for(self.sort_key), reverse=self.descending
        )
        self._clamp_offset()

    def toggle_pause(self) -> None:
        """Freeze or unfreeze the display, leaving sampling running."""
        self.paused = not self.paused
        if not self.paused:
            # Resume on current data rather than leaving the frozen frame up
            # until the next tick.
            self._show_latest()

    def step(self) -> None:
        """Advance one sample while staying paused."""
        if not self._show_latest():
            # Nothing newer has arrived yet, so show the next one the moment
            # it does rather than appearing to ignore the keypress.
            self._step_armed = True

    def _show_latest(self) -> bool:
        """Show the held sample if there is one; report whether there was."""
        if self._latest is None:
            return False
        self._display(self._latest)
        self._latest = None
        return True

    def conclude(self) -> bool:
        """The sample limit is reached. Report whether to exit now.

        Exiting out from under someone who paused to study a spike defeats the
        point of pausing, so a frozen screen holds the run open instead. The
        sampler and the log stop either way, which keeps --duration 10m
        meaning exactly ten minutes of data however long you then spend
        looking at it.
        """
        if not self.paused:
            return True
        self.run_complete = True
        return False

    def toggle_view(self) -> None:
        """Switch between the detailed breakdown and totals-only summary.

        Sorting on a column the summary view is about to remove would leave no
        header highlighted, so the sort rolls up to the total replacing it.
        """
        self.summary = not self.summary
        if self.summary:
            self.sort_key = ROLLS_UP_INTO.get(self.sort_key, self.sort_key)
            self.resort()

    def _clamp_offset(self) -> None:
        """Keep the scroll offset inside the current row count."""
        highest = max(0, len(self.rows) - self._body_height())
        self.offset = max(0, min(self.offset, highest))

    def _body_height(self) -> int:
        """Return how many device rows fit on screen."""
        height, _ = self.stdscr.getmaxyx()
        return max(1, height - HEADER_LINES - FOOTER_LINES)

    # ----------------------------------------------------------- drawing

    def _put(self, y: int, x: int, text: str, attr: int = 0) -> None:
        """Write text, giving up silently rather than raising at the edge."""
        height, width = self.stdscr.getmaxyx()
        if y < 0 or y >= height or x >= width:
            return
        text = text[:width - x]
        if not text:
            return
        try:
            self.stdscr.addstr(y, x, text, attr)
        except curses.error:
            # Writing the very last cell of the last line always errors.
            pass

    def draw(self) -> None:
        """Redraw the whole screen from the current state."""
        self.stdscr.erase()
        height, width = self.stdscr.getmaxyx()

        self._draw_summary(width)
        name_width, placed = plan_layout(width, self.summary)
        self._draw_column_titles(width, name_width, placed)
        self._draw_rows(height, name_width, placed)
        self._draw_footer(height, width)

        if self.show_help:
            self._draw_help(height, width)
        self.stdscr.noutrefresh()
        curses.doupdate()

    def _draw_summary(self, width: int) -> None:
        """Draw the title, whole-system totals and the status line."""
        accent = self._color(1)
        self._put(0, 0, "iostattop", curses.A_BOLD)
        if self.system is None:
            self._put(
                0, SUMMARY_COLUMN, "collecting first sample...", accent
            )
        else:
            self._put(
                0, SUMMARY_COLUMN, format_system_summary(self.system), accent
            )

        idle_state = (
            "shown" if self.show_idle else f"hidden ({self.hidden_idle})"
        )
        direction = "desc" if self.descending else "asc"
        status = "  ".join(
            [
                f"{len(self.rows)} shown",
                f"filter {self.filter.describe()}",
                "summary" if self.summary else "detailed",
                f"idle {idle_state}",
                f"sort {SORT_LABELS[self.sort_key]} {direction}",
                f"every {self.interval:g}s",
            ]
        )

        # A frozen screen showing quiet devices looks exactly like a quiet
        # machine, so say so loudly, with the age of what is on screen.
        left = 0
        if self.paused:
            age = int(time.time() - (self.last_update or time.time()))
            marker = f" PAUSED {age}s "
            if self.run_complete:
                # Keep this short: the footer already carries the keys, and a
                # long marker pushes the sort and interval off the line.
                marker = f" PAUSED {age}s - COMPLETE "
            self._put(
                1, 0, marker,
                self._color(3) | curses.A_BOLD | curses.A_REVERSE,
            )
            left = len(marker) + 2
        self._put(1, left, status)

        # Right-aligned clock, only when it will not land on the status text.
        clock = time.strftime(
            "%H:%M:%S", time.localtime(self.last_update or time.time())
        )
        if width - len(clock) >= left + len(status) + 2:
            self._put(1, width - len(clock), clock, accent)

    def _sort_header_attr(self) -> int:
        """Return the attribute marking the sorted column's title."""
        if self._colors_ready:
            return curses.color_pair(5) | curses.A_BOLD
        # With no colour available, dropping the reverse video that the rest
        # of the bar carries is what makes the sorted title stand out.
        return curses.A_BOLD | curses.A_UNDERLINE

    def _sorts_by(self, key: str) -> bool:
        """Report whether a column is the one being sorted on.

        Exactly one column matches, always, so exactly one header highlights.
        """
        return key == self.sort_key

    def _draw_column_titles(self, width: int, name_width: int, placed) -> None:
        """Draw the reverse-video header bar with the sort column marked."""
        y = HEADER_LINES - 1
        plain = curses.A_REVERSE
        selected = self._sort_header_attr()

        self._put(y, 0, " " * width, plain)
        self._put(
            y,
            0,
            "DEVICE".ljust(name_width)[:name_width],
            selected if self._sorts_by("name") else plain,
        )
        for column, x in placed:
            attr = selected if self._sorts_by(column.key) else plain
            self._put(y, x, column.pad(column.title), attr)

    def _draw_rows(self, height: int, name_width: int, placed) -> None:
        """Draw the visible slice of device rows, or an explanatory line."""
        top = HEADER_LINES
        body = self._body_height()
        self._clamp_offset()

        if not self.rows:
            if self.system is None:
                message = "collecting first sample..."
            elif self.hidden_idle and not self.show_idle:
                message = (
                    f"all {self.hidden_idle} matching devices are idle "
                    "- press i to show them"
                )
            else:
                message = "no devices match the current filter"
            self._put(top, 0, message, self._color(1))
            return

        for index in range(body):
            row_index = self.offset + index
            if row_index >= len(self.rows):
                break
            row = self.rows[row_index]
            y = top + index
            self._put(
                y, 0,
                row.device.name.ljust(name_width)[:name_width],
                curses.A_BOLD,
            )
            for column, x in placed:
                text = column.pad(column.render(row))
                self._put(y, x, text, self._metric_attr(column, row))

    def _draw_footer(self, height: int, width: int) -> None:
        """Draw the key hints and, when scrolled, the row position."""
        y = height - 1
        if y < HEADER_LINES:
            return
        hints = (
            "q quit  <-/-> sort  R reverse  p pause  v view  i idle"
            "  +- rate  h help"
        )
        if self.run_complete:
            hints = (
                "run complete  p or q to exit  <-/-> sort  v view  i idle"
            )
        elif self.paused:
            hints = (
                "q quit  p resume  space step one sample  <-/-> sort"
                "  v view  i idle"
            )
        if len(self.rows) > self._body_height():
            first = self.offset + 1
            last = min(self.offset + self._body_height(), len(self.rows))
            hints = f"{hints}  [{first}-{last}/{len(self.rows)}]"
        self._put(y, 0, hints.ljust(width)[:width], curses.A_REVERSE)

    def _draw_help(self, height: int, width: int) -> None:
        """Draw the key-binding overlay centred on screen."""
        lines = [
            "iostattop - keys",
            "",
            "  q             quit",
            "  up/down, j/k  scroll one line",
            "  PgUp/PgDn     scroll one page",
            "  Home/End      jump to first/last device",
            "  left/right    move the sort column (highlighted in header)",
            "  , .           same, for keyboards without arrows",
            "  R             reverse sort order",
            "  p             freeze the display; sampling and --csv carry on",
            "  space         refresh now; while frozen, step one sample",
            "  v             summary (totals only) / detailed view",
            "  i             show/hide idle devices",
            "  + -           lengthen/shorten refresh interval",
            "  Ctrl-L        redraw",
            "  h, ?          open/close this help; any key closes it",
            "",
            "  Rates are 1024-based, matching iostat's kB/s.",
            "  Latency is mean service time per request.",
        ]
        box_h = min(len(lines) + 2, height)
        box_w = min(max(len(line) for line in lines) + 4, width)
        top = max(0, (height - box_h) // 2)
        left = max(0, (width - box_w) // 2)

        for index in range(box_h):
            self._put(top + index, left, " " * box_w, curses.A_REVERSE)
        for index, line in enumerate(lines):
            y = top + 1 + index
            if y >= top + box_h - 1:
                break
            attr = curses.A_REVERSE | (curses.A_BOLD if index == 0 else 0)
            self._put(y, left + 2, line[:box_w - 4], attr)

    # ------------------------------------------------------- interaction

    def _sort_order(self) -> list:
        """Return sort keys in the order their columns appear on screen.

        Arrow keys walk this list, so they only ever land on a column the user
        can see highlighted; columns dropped at narrow widths are skipped
        rather than being invisibly selectable.
        """
        _, placed = plan_layout(self.stdscr.getmaxyx()[1], self.summary)
        return ["name"] + [column.key for column, _ in placed]

    def _cycle_sort(self, step: int) -> None:
        """Move the sort column one place left or right."""
        order = self._sort_order()
        if not order:
            return
        try:
            index = order.index(self.sort_key) + step
        except ValueError:
            # The current sort column is hidden at this width; step in from
            # whichever edge the user is heading away from.
            index = 0 if step > 0 else -1
        self.sort_key = order[index % len(order)]
        self.descending = default_descending(self.sort_key)
        self.resort()

    def _scroll(self, delta: int) -> None:
        """Scroll the row list by a number of lines."""
        self.offset += delta
        self._clamp_offset()

    def handle_key(self, key: int) -> bool:
        """Process one keystroke. Returns False when it is time to quit."""
        if key == curses.KEY_RESIZE:
            self._handle_resize()
            return True

        if self.show_help:
            # Any key closes the help overlay; q still quits outright.
            self.show_help = False
            return key not in (ord("q"), ord("Q"))

        # Note: Esc is deliberately not a quit key. ncurses delivers the bytes
        # of any escape sequence it cannot map, so Esc-to-quit turns an
        # unrecognised function key into an accidental exit.
        if key in (ord("q"), ord("Q")):
            return False
        if key in (curses.KEY_DOWN, ord("j")):
            self._scroll(1)
        elif key in (curses.KEY_UP, ord("k")):
            self._scroll(-1)
        elif key == curses.KEY_NPAGE:
            self._scroll(self._body_height())
        elif key == curses.KEY_PPAGE:
            self._scroll(-self._body_height())
        elif key == curses.KEY_HOME:
            self.offset = 0
        elif key == curses.KEY_END:
            self.offset = len(self.rows)
            self._clamp_offset()
        elif key in (curses.KEY_RIGHT, ord(".")):
            self._cycle_sort(1)
        elif key in (curses.KEY_LEFT, ord(",")):
            self._cycle_sort(-1)
        elif key in (ord("R"), ord("r")):
            self.descending = not self.descending
            self.resort()
        elif key == ord("p"):
            if self.run_complete:
                # Nothing live left to resume to, so resuming means "done".
                return False
            self.toggle_pause()
        elif key == ord(" "):
            if self.run_complete:
                pass  # no further samples are coming
            elif self.paused:
                self.step()
            else:
                self.refresh_data()
        elif key == ord("i"):
            self.show_idle = not self.show_idle
            self.apply_idle_filter()
        elif key == ord("v"):
            self.toggle_view()
        elif key in (ord("+"), ord("=")):
            self.interval = min(MAX_INTERVAL, round(self.interval * 2, 3))
        elif key == ord("-"):
            self.interval = max(MIN_INTERVAL, round(self.interval / 2, 3))
        elif key in (ord("h"), ord("?")):
            self.show_help = True
        elif key == 12:  # Ctrl-L
            self.stdscr.clearok(True)
        return True

    def _handle_resize(self) -> None:
        """Re-sync with the new terminal size and force a full repaint.

        curses diffs each frame against what it believes is on screen. After a
        resize that belief is stale, so growing the window leaves fragments of
        the old layout behind unless we tell it to redraw everything.
        """
        try:
            curses.update_lines_cols()
        except (AttributeError, curses.error):
            pass
        self.stdscr.erase()
        self.stdscr.clearok(True)
        self._clamp_offset()

    # ------------------------------------------------------------ runner

    def run(self) -> None:
        """Drive the sample/draw/key loop until the user or a limit ends it."""
        started = time.monotonic()
        next_sample = started + self.interval
        self.draw()

        def finished() -> bool:
            """Report whether the sample limit has been reached."""
            elapsed = time.monotonic() - started
            return self.limit.reached(self.samples_taken, elapsed)

        while True:
            if self.run_complete:
                # Sampling has stopped; serve keys until the user is done, and
                # keep redrawing so the age of the held frame stays honest.
                self.stdscr.timeout(250)
                key = self.stdscr.getch()
                if key != -1 and not self.handle_key(key):
                    return
                self.draw()
                continue

            wait = next_sample - time.monotonic()
            if wait <= 0:
                self.refresh_data()
                next_sample = time.monotonic() + self.interval
                self.draw()
                if finished():
                    if self.conclude():
                        return
                    self.draw()
                continue

            # Never sleep past a duration limit, or a long interval would
            # overshoot it by most of an interval.
            if self.limit.seconds is not None:
                left = self.limit.seconds - (time.monotonic() - started)
                wait = min(wait, max(0.0, left))

            self.stdscr.timeout(max(1, int(wait * 1000)))
            key = self.stdscr.getch()
            if key == -1:
                if finished() and self.conclude():
                    return
                continue  # timed out; loop back around and resample
            if not self.handle_key(key):
                return
            # An interval change should take effect from now, not from the
            # deadline we set under the old one.
            next_sample = min(next_sample, time.monotonic() + self.interval)
            self.draw()
            if finished() and self.conclude():
                return


def run_display(options) -> None:
    """Start the curses display, restoring the terminal on the way out."""
    def _main(stdscr) -> None:
        """Run the application inside the curses wrapper."""
        Application(stdscr, options).run()

    try:
        curses.wrapper(_main)
    except KeyboardInterrupt:
        pass


# ---------------------------------------------------------------------------
# Command line
# ---------------------------------------------------------------------------


@dataclass
class Options:
    """Everything the display and the headless runner need to start."""

    interval: float
    filter: Filter
    show_idle: bool
    sort: str
    reverse: bool
    color: bool
    summary: bool
    thresholds: Thresholds
    csv: CsvLogger | None = None
    limit: SampleLimit = SampleLimit()


def _split(values: list | None) -> tuple:
    """Flatten repeated and comma-separated occurrences of an option."""
    if not values:
        return ()
    out: list = []
    for value in values:
        out.extend(part.strip() for part in value.split(",") if part.strip())
    return tuple(out)


def _classes(value: str) -> tuple:
    """Parse a --type list into validated device classes."""
    if value.strip().lower() == "all":
        return CLASSES
    names = _split([value])
    unknown = [name for name in names if name not in CLASSES]
    if unknown:
        raise argparse.ArgumentTypeError(
            f"unknown device type(s): {', '.join(unknown)}. "
            f"choose from: {', '.join(CLASSES)}, all"
        )
    if not names:
        raise argparse.ArgumentTypeError(
            "--type needs at least one device type"
        )
    return names


def _interval(value: str) -> float:
    """Parse and range-check a refresh interval in seconds."""
    try:
        seconds = float(value)
    except ValueError:
        raise argparse.ArgumentTypeError(f"not a number: {value}") from None
    if not MIN_INTERVAL <= seconds <= MAX_INTERVAL:
        raise argparse.ArgumentTypeError(
            f"interval must be between {MIN_INTERVAL} and "
            f"{MAX_INTERVAL:g} seconds"
        )
    return seconds


_DURATION_UNITS = {"s": 1.0, "m": 60.0, "h": 3600.0, "d": 86400.0}


def _duration(value: str) -> float:
    """Parse 90, 90s, 10m, 2h or 1d into seconds."""
    text = value.strip().lower()
    multiplier = 1.0
    if text and text[-1] in _DURATION_UNITS:
        multiplier = _DURATION_UNITS[text[-1]]
        text = text[:-1]
    try:
        seconds = float(text) * multiplier
    except ValueError:
        raise argparse.ArgumentTypeError(
            f"{value!r} is not a duration; try 30s, 10m, 2h or a bare "
            "number of seconds"
        ) from None
    if seconds <= 0:
        raise argparse.ArgumentTypeError("duration must be positive")
    return seconds


def _samples(value: str) -> int:
    """Parse and validate a positive sample count."""
    try:
        count = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError(
            f"{value!r} is not a whole number"
        ) from None
    if count < 1:
        raise argparse.ArgumentTypeError("sample count must be at least 1")
    return count


def _boolean(value: str, key: str) -> bool:
    """Parse a yes/no config value."""
    lowered = value.strip().lower()
    if lowered in ("1", "yes", "true", "on"):
        return True
    if lowered in ("0", "no", "false", "off"):
        return False
    raise ConfigError(f"[options] {key}: {value!r} is not yes or no")


def _choice(value: str, key: str, allowed) -> str:
    """Validate a config value against a set of allowed spellings."""
    chosen = value.strip()
    if chosen not in allowed:
        raise ConfigError(
            f"[options] {key}: {chosen!r}; choose from {', '.join(allowed)}"
        )
    return chosen


# Config [options] keys mapped to the argparse destination they supply a
# default for. Anything not listed is rejected rather than silently ignored.
_CONFIG_OPTIONS = {
    "interval": ("interval", lambda value, key: _interval(value)),
    "type": ("classes", lambda value, key: _classes(value)),
    "include": ("include", lambda value, key: [value]),
    "exclude": ("exclude", lambda value, key: [value]),
    "sort": ("sort", lambda value, key: _choice(value, key, SORT_KEYS)),
    "view": (
        "view",
        lambda value, key: _choice(value, key, ("summary", "detailed")),
    ),
    "reverse": ("reverse", _boolean),
    "show-idle": ("show_idle", _boolean),
    "show_idle": ("show_idle", _boolean),
    "color": ("color", _boolean),
}


def config_defaults(options: dict) -> dict:
    """Translate a config [options] section into argparse defaults.

    Going through argparse's own defaults gives the precedence we want for
    free: an explicit flag beats the file, the file beats the built-in.
    """
    defaults: dict = {}
    for key, value in options.items():
        entry = _CONFIG_OPTIONS.get(key)
        if entry is None:
            known = sorted(
                name for name in _CONFIG_OPTIONS if "_" not in name
            )
            raise ConfigError(
                f"[options] {key}: unknown option; "
                f"choose from {', '.join(known)}"
            )
        dest, convert = entry
        try:
            defaults[dest] = convert(value, key)
        except argparse.ArgumentTypeError as error:
            raise ConfigError(f"[options] {key}: {error}") from None
    return defaults


def build_parser() -> argparse.ArgumentParser:
    """Construct the argument parser with all options and examples."""
    parser = argparse.ArgumentParser(
        prog="iostattop",
        description="top(1) for iostat -x data: live per-device read/write "
        "throughput, IOPS, latency and queue depth, for disks, partitions "
        "and LVM volumes.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "examples:\n"
            "  iostattop                    disks, partitions, LVM volumes\n"
            "  iostattop -t lvm             only LVM logical volumes\n"
            "  iostattop -t disk -i 2       physical disks, 2s refresh\n"
            "  iostattop -I 'OSVG-*'        only the OSVG volume group\n"
            "  iostattop -o detailed        add the read/write breakdown\n"
            "  iostattop --csv io.csv       watch and log at the same time\n"
            "  iostattop --csv - -n 5       stream 5 samples to stdout\n"
            "  iostattop -t lvm --list      check a filter, then exit\n"
        ),
    )
    parser.add_argument(
        "-i", "--interval",
        type=_interval,
        default=1.0,
        metavar="SECONDS",
        help="refresh interval (default: 1.0; adjustable at runtime with "
        "+ and -)",
    )
    parser.add_argument(
        "-t", "--type",
        dest="classes",
        type=_classes,
        default=DEFAULT_CLASSES,
        metavar="TYPES",
        help="comma-separated device types to show: "
        f"{', '.join(CLASSES)}, or all "
        f"(default: {','.join(DEFAULT_CLASSES)})",
    )
    parser.add_argument(
        "-I", "--include",
        action="append",
        metavar="GLOB",
        help="only show devices matching these globs; repeatable and "
        "comma-separated. matched against both the display name "
        "(OSVG-root) and the kernel name (dm-0)",
    )
    parser.add_argument(
        "-e", "--exclude",
        action="append",
        metavar="GLOB",
        help="hide devices matching these globs; repeatable and "
        "comma-separated",
    )
    parser.add_argument(
        "-a", "--show-idle",
        action="store_true",
        help="also show devices with no I/O in the last interval "
        "(hidden by default)",
    )
    parser.add_argument(
        "-s", "--sort",
        choices=SORT_KEYS,
        default="total",
        help="initial sort column; each name is a real column on screen, "
        "and the one in use is highlighted in the header "
        "(default: total, the TOTAL/s column)",
    )
    parser.add_argument(
        "-o", "--view",
        choices=("summary", "detailed"),
        default="summary",
        help="summary shows totals only (IOPS, TOTAL/s, await); detailed "
        "adds the read/write breakdown beside each total. toggle at "
        "runtime with v (default: summary)",
    )
    # A run is bounded by a count or by wall clock, never both -- they would
    # disagree the moment an interval slipped.
    stop = parser.add_mutually_exclusive_group()
    stop.add_argument(
        "-n", "--samples",
        type=_samples,
        metavar="N",
        help="take N samples then exit, in the display or headless "
        "(default: run until interrupted)",
    )
    stop.add_argument(
        "--duration",
        type=_duration,
        metavar="TIME",
        help="run for this long then exit: 30s, 10m, 2h, or a bare number "
        "of seconds. mutually exclusive with --samples",
    )
    parser.add_argument(
        "--csv",
        metavar="PATH",
        help="also append every sample to PATH as RFC 4180 CSV: one "
        "'system' row of whole-machine totals plus one 'device' row per "
        "matching device, per interval. values are raw and unscaled "
        "(bytes/sec, ops/sec, ms) -- run --csv-help for the column "
        "reference. appends to an existing file. use - to stream to "
        "stdout, which implies --no-tui",
    )
    parser.add_argument(
        "--no-tui",
        action="store_true",
        help="log without the interactive display, for cron and systemd. "
        "implied when stdout is not a terminal",
    )
    parser.add_argument(
        "--csv-help",
        action="store_true",
        help="describe the CSV columns and their units, then exit",
    )
    parser.add_argument(
        "-r", "--reverse",
        action="store_true",
        help="flip the sort direction (rates sort busiest-first by "
        "default, names and types A-Z)",
    )
    parser.add_argument(
        "--no-color",
        dest="color",
        action="store_false",
        help="disable colour output",
    )
    parser.add_argument(
        "-l", "--list",
        action="store_true",
        help="print the devices the filter selects, then exit",
    )
    parser.add_argument(
        "--config",
        metavar="PATH",
        help=f"read settings from PATH instead of {default_config_path()}",
    )
    parser.add_argument(
        "--no-config",
        action="store_true",
        help="ignore the config file entirely",
    )
    parser.add_argument(
        "-V", "--version",
        action="version",
        version=VERSION_NOTICE,
    )
    return parser


def load_startup_config(argv: list | None) -> Config:
    """Find and read the config file before the main argument parse.

    Done separately so --config can point the main parser at a different file
    before that parser's defaults are set.
    """
    pre = argparse.ArgumentParser(add_help=False)
    pre.add_argument("--config")
    pre.add_argument("--no-config", action="store_true")
    known, _ = pre.parse_known_args(argv)

    if known.no_config:
        return Config()
    # An explicitly named file that is missing is an error; the default one
    # simply not existing is not.
    return load_config(known.config, required=known.config is not None)


def list_devices(device_filter: Filter) -> int:
    """Print the devices a filter selects. Returns a process exit code."""
    registry = Registry()
    _, snapshot = read_snapshot()
    devices = sorted(
        (registry.get(name) for name in snapshot),
        key=lambda device: (device.cls, device.name),
    )
    matched = [device for device in devices if device_filter(device)]
    if not matched:
        print(
            f"no devices match filter: {device_filter.describe()}",
            file=sys.stderr,
        )
        return 1

    width = max(len(device.name) for device in matched)
    print(f"{'DEVICE'.ljust(width)}  TYPE  KERNEL NAME")
    for device in matched:
        # device.name is sanitised at classification; the kernel name is kept
        # raw there for matching, so make it printable on the way out.
        print(
            f"{device.name.ljust(width)}  {device.cls:<4}  "
            f"{sanitize(device.kernel_name)}"
        )
    print(
        f"\n{len(matched)} of {len(devices)} devices match: "
        f"{device_filter.describe()}"
    )
    return 0


def run_headless(
    interval: float, device_filter: Filter, logger: CsvLogger, limit
) -> int:
    """Sample and log with no display. Returns the number of samples taken.

    Scheduled off the monotonic clock so a long run does not drift, and it
    stops cleanly on SIGTERM as well as Ctrl-C so systemd can shut it down.
    """
    stopping = False

    def stop(_signum, _frame) -> None:
        """Note that a termination signal arrived."""
        nonlocal stopping
        stopping = True

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)

    collector = Collector(device_filter)
    started = time.monotonic()
    taken = 0

    while not stopping:
        # Schedule against the start, not against the previous sample, so a
        # long run keeps its cadence instead of drifting a little later each
        # time by however long collecting took.
        due = started + interval * (taken + 1)
        pause = due - time.monotonic()
        if pause > 0:
            elapsed = time.monotonic() - started
            if limit.seconds is not None and elapsed >= limit.seconds:
                break  # deadline fell between samples
            # Wake often enough that a signal stops us promptly.
            time.sleep(min(pause, 0.25))
            continue

        seconds, totals, rows = collector.collect()
        logger.write_sample(seconds, totals, rows)
        taken += 1
        # Checked after sampling, as the display does, so a sample due exactly
        # on the deadline is still taken rather than dropped.
        if limit.reached(taken, time.monotonic() - started):
            break
    return taken


def main(argv: list | None = None) -> int:
    """Parse arguments and run. Returns a process exit code."""
    parser = build_parser()

    try:
        config = load_startup_config(argv)
        try:
            parser.set_defaults(**config_defaults(config.options))
        except ConfigError as error:
            raise ConfigError(
                f"{config.path}: {error}" if config.path else str(error)
            ) from None
    except ConfigError as error:
        print(f"iostattop: config error: {error}", file=sys.stderr)
        return 2

    args = parser.parse_args(argv)

    if args.csv_help:
        print(units_help())
        return 0

    if not os.path.exists(DISKSTATS):
        parser.error(f"{DISKSTATS} not found - iostattop needs Linux")

    device_filter = Filter(
        classes=args.classes,
        include=_split(args.include),
        exclude=_split(args.exclude),
    )

    if args.list:
        return list_devices(device_filter)

    # Streaming CSV to stdout and drawing a display on it are mutually
    # exclusive uses of the same stream, so "-" means headless.
    streaming = args.csv == CsvLogger.STDOUT
    headless = args.no_tui or streaming or not sys.stdout.isatty()
    if headless and not args.csv:
        parser.error(
            "no terminal to draw on; give --csv PATH to log instead, "
            "or --list for a one-shot device listing"
        )

    logger = None
    if args.csv:
        try:
            logger = CsvLogger(args.csv)
        except OSError as error:
            print(
                f"iostattop: {args.csv}: {error.strerror}", file=sys.stderr
            )
            return 2

    limit = SampleLimit(samples=args.samples, seconds=args.duration)

    try:
        if headless:
            where = "stdout" if streaming else args.csv
            ending = (
                "Ctrl-C to stop"
                if limit.unlimited
                else f"for {limit.describe()}"
            )
            # Always stderr, so it never contaminates a piped CSV stream.
            print(
                f"iostattop: logging to {where} every {args.interval:g}s "
                f"({ending})",
                file=sys.stderr,
            )
            taken = run_headless(
                args.interval, device_filter, logger, limit
            )
            print(f"iostattop: {taken} samples written", file=sys.stderr)
        else:
            run_display(
                Options(
                    interval=args.interval,
                    filter=device_filter,
                    show_idle=args.show_idle,
                    sort=args.sort,
                    reverse=args.reverse,
                    summary=args.view == "summary",
                    thresholds=config.thresholds,
                    color=args.color,
                    csv=logger,
                    limit=limit,
                )
            )
    except BrokenPipeError:
        # The consumer of a `--csv -` stream went away, as `| head` does.
        # Exit quietly the way a Unix filter should, and point stdout at
        # /dev/null so the interpreter does not report the same broken pipe
        # again while flushing at shutdown.
        os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())
    finally:
        if logger is not None:
            logger.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
