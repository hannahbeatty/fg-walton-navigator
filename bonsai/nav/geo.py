"""Small geodesy helpers (spherical earth is plenty for display/QC)."""
from __future__ import annotations

import math

EARTH_RADIUS_M = 6_371_008.8
M_PER_NM = 1852.0


def distance_m(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = p2 - p1
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * EARTH_RADIUS_M * math.asin(min(1.0, math.sqrt(a)))


def bearing_deg(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dl = math.radians(lon2 - lon1)
    x = math.sin(dl) * math.cos(p2)
    y = math.cos(p1) * math.sin(p2) - math.sin(p1) * math.cos(p2) * math.cos(dl)
    return (math.degrees(math.atan2(x, y)) + 360.0) % 360.0


def format_ddm(value: float, is_lat: bool) -> str:
    """25.205761 -> 25°12.346'N  (degrees + decimal minutes, the marine norm)."""
    if value is None or math.isnan(value):
        return "—"
    hemi = ("N" if value >= 0 else "S") if is_lat else ("E" if value >= 0 else "W")
    v = abs(value)
    deg = int(v)
    minutes = (v - deg) * 60.0
    if minutes >= 59.9995:
        deg, minutes = deg + 1, 0.0
    width = 2 if is_lat else 3
    return f"{deg:0{width}d}°{minutes:06.3f}'{hemi}"
