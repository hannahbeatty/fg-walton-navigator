"""
Readers for UHDAS binary navigation files (``.gbin`` GPS, ``.hbin`` heading).

Layout: an ASCII header, the last header line contains the dtype ``<f8``,
followed by little-endian float64 values written row-major.

Column names are taken from the header when it lists them (any header line
containing a ``dday``-like token); otherwise the configured defaults are used.

Time: UHDAS/CODAS ``dday`` is the decimal day of the year counted from zero,
so Jan 1 00:00 UTC = 0.0  ->  epoch = Jan 1 of the file year + dday days.
"""
from __future__ import annotations

import logging
import re
from calendar import timegm
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

import numpy as np

log = logging.getLogger(__name__)

WS_NAME = re.compile(r"^[a-z]+(\d{4})_(\d{3})_(\d+)", re.IGNORECASE)
TIME_COLUMNS = ("dday", "u_dday", "unix_dday")
_NOT_COLUMNS = {"columns", "column", "names", "name", "fields", "dtype", "f8", "header"}


@dataclass
class BinData:
    path: Path
    year: int
    columns: tuple[str, ...]
    data: np.ndarray            # shape (n, ncols)

    def col(self, name: str) -> np.ndarray | None:
        try:
            return self.data[:, self.columns.index(name)]
        except ValueError:
            return None

    @property
    def time_column(self) -> str:
        for c in TIME_COLUMNS:
            if c in self.columns:
                return c
        return self.columns[0]

    def epoch(self) -> np.ndarray:
        return dday_to_epoch(self.year, self.col(self.time_column))


def parse_ws_filename(name: str) -> datetime | None:
    """``ws2024_286_43200.gbin`` -> 2024-10-12 12:00:00 UTC (year, day-of-year, seconds)."""
    m = WS_NAME.match(Path(name).name)
    if not m:
        return None
    year, doy, secs = int(m.group(1)), int(m.group(2)), int(m.group(3))
    return datetime(year, 1, 1, tzinfo=timezone.utc) + timedelta(days=doy - 1, seconds=secs)


def dday_to_epoch(year: int, dday: np.ndarray) -> np.ndarray:
    return timegm((year, 1, 1, 0, 0, 0)) + np.asarray(dday, dtype=float) * 86400.0


def _columns_from_header(header: str) -> tuple[str, ...] | None:
    for line in header.splitlines():
        tokens = re.findall(r"[A-Za-z_][A-Za-z0-9_]*", line)
        idx = next((i for i, t in enumerate(tokens) if t.lower() in TIME_COLUMNS), None)
        if idx is None:
            continue
        cols = [t for t in tokens[idx:] if t.lower() not in _NOT_COLUMNS]
        if len(cols) >= 2:
            return tuple(cols)
    return None


def read_bin(path: Path, default_columns: tuple[str, ...]) -> BinData | None:
    path = Path(path)
    file_dt = parse_ws_filename(path.name)
    try:
        raw = path.read_bytes()
    except OSError as exc:
        log.warning("Cannot read %s: %s", path, exc)
        return None
    marker = raw.find(b"<f8")
    if marker < 0:
        log.warning("%s: no '<f8' dtype line in header", path.name)
        return None
    nl = raw.find(b"\n", marker)
    if nl < 0:
        return None
    header = raw[: nl + 1].decode("ascii", "replace")
    body = raw[nl + 1:]
    values = np.frombuffer(body[: len(body) // 8 * 8], dtype="<f8")

    columns = _columns_from_header(header)
    if columns is None or len(values) % len(columns):
        if columns is not None:
            log.warning("%s: header columns %s don't divide data; using defaults", path.name, columns)
        columns = tuple(default_columns)
    ncols = len(columns)
    usable = len(values) // ncols * ncols     # a partially written last row is dropped
    if usable == 0:
        return None
    year = file_dt.year if file_dt else datetime.now(timezone.utc).year
    return BinData(path=path, year=year, columns=columns,
                   data=values[:usable].reshape(-1, ncols).copy())


def list_bin_files(folder: Path, suffix: str) -> list[Path]:
    folder = Path(folder)
    if not folder.is_dir():
        return []
    files = [p for p in folder.iterdir() if p.suffix.lower() == suffix and parse_ws_filename(p.name)]
    return sorted(files, key=lambda p: parse_ws_filename(p.name))
