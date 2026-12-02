"""
ADCP figure products made by UHDAS (display only).

Gui Novelli's requested products, per day number:
    [day]_wh600_shallow.png          surface current vectors (WH600)
    [day]_os75nb_latcont.png         OS75 contour vs latitude
    [day]_os75nb_loncont.png         OS75 contour vs longitude
    [day]_os75nb_ddaycont.png        OS75 contour vs time
os75bb is used when the os75nb product is missing.

The day number is the integer part of the UHDAS decimal day (zero-based: day 0 =
1 Jan), e.g. 232 = 21 Aug 2023, as printed on the plots themselves.  UHDAS
rewrites the same file names through the day, so files are matched by mtime too.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path

PATTERN = re.compile(
    r"^(\d+)_(wh600_shallow|os75(?:nb|bb)_(?:latcont|loncont|ddaycont))\.png$", re.I)

SLOTS = [
    ("surface", "Surface currents (WH600)", ["wh600_shallow"]),
    ("latcont", "OS75 contour vs latitude", ["os75nb_latcont", "os75bb_latcont"]),
    ("loncont", "OS75 contour vs longitude", ["os75nb_loncont", "os75bb_loncont"]),
    ("ddaycont", "OS75 contour vs time", ["os75nb_ddaycont", "os75bb_ddaycont"]),
]


@dataclass
class Product:
    slot: str
    title: str
    path: Path | None
    instrument: str | None


def scan(folder: Path) -> dict[int, dict[str, Path]]:
    """{day: {product_key: path}} for every recognised PNG in ``folder``."""
    out: dict[int, dict[str, Path]] = {}
    folder = Path(folder)
    if not folder.is_dir():
        return out
    for p in folder.iterdir():
        m = PATTERN.match(p.name)
        if m:
            out.setdefault(int(m.group(1)), {})[m.group(2).lower()] = p
    return out


def days(folder: Path) -> list[int]:
    return sorted(scan(folder), reverse=True)


def day_date(day: int, year: int) -> date:
    return date(year, 1, 1) + timedelta(days=day)


def day_label(folder: Path, day: int) -> str:
    """'Day 232 · 21 Aug'.  The year (for leap years) comes from the newest file's mtime."""
    files = scan(folder).get(day, {})
    if not files:
        return f"Day {day}"
    year = datetime.fromtimestamp(max(p.stat().st_mtime for p in files.values())).year
    return f"Day {day} · {day_date(day, year):%d %b}"


def products_for_day(folder: Path, day: int | None) -> list[Product]:
    found = scan(folder).get(day, {}) if day is not None else {}
    result = []
    for slot, title, keys in SLOTS:
        key = next((k for k in keys if k in found), None)
        instrument = key.split("_")[0].upper() if key else None
        result.append(Product(slot, title, found.get(key) if key else None, instrument))
    return result


def signature(folder: Path) -> tuple:
    folder = Path(folder)
    if not folder.is_dir():
        return ()
    return tuple(sorted((p.name, p.stat().st_mtime_ns) for p in folder.glob("*.png")))
