"""
CTD cast reader (Seabird SBE Data Processing CSV exports).

Salinity priority:
  1. A practical-salinity column already in the file (computed by Seabird)
  2. PSS-78 from conductivity, temperature (ITS-90) and pressure (below)

The old app divided conductivity in S/m by 42.914 (a mS/cm constant) and
skipped the temperature/pressure terms, giving ~3 PSU instead of ~36.
"""
from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from pathlib import Path

import numpy as np
import pandas as pd

from .filecache import FileCache

log = logging.getLogger(__name__)

# ── PSS-78 (UNESCO 1983, Lewis & Perkin 1981) ─────────────────────────────────
_A = (0.0080, -0.1692, 25.3851, 14.0941, -7.0261, 2.7081)
_B = (0.0005, -0.0056, -0.0066, -0.0375, 0.0636, -0.0144)
_C = (0.6766097, 2.00564e-2, 1.104259e-4, -6.9698e-7, 1.0031e-9)
_D = (3.426e-2, 4.464e-4, 4.215e-1, -3.107e-3)
_E = (2.070e-5, -6.370e-10, 3.989e-15)
_K = 0.0162
C_35_15_0 = 42.914          # mS/cm, conductivity of S=35 seawater at 15 °C (IPTS-68), 0 dbar


def pss78_salinity(cond_mScm, t90_c, p_dbar) -> np.ndarray:
    """Practical salinity from conductivity [mS/cm], temperature [ITS-90 °C], pressure [dbar]."""
    C = np.asarray(cond_mScm, dtype=float)
    T = 1.00024 * np.asarray(t90_c, dtype=float)        # ITS-90 -> IPTS-68
    P = np.asarray(p_dbar, dtype=float)
    R = C / C_35_15_0
    rt = _C[0] + T * (_C[1] + T * (_C[2] + T * (_C[3] + T * _C[4])))
    Rp = 1 + P * (_E[0] + P * (_E[1] + P * _E[2])) / (1 + _D[0] * T + _D[1] * T * T + (_D[2] + _D[3] * T) * R)
    with np.errstate(invalid="ignore"):
        Rt = R / (Rp * rt)
        sq = np.sqrt(np.clip(Rt, 0, None))
    dT = T - 15.0
    S = sum(a * sq ** i for i, a in enumerate(_A))
    S = S + dT / (1 + _K * dT) * sum(b * sq ** i for i, b in enumerate(_B))
    return np.where(C > 0, S, np.nan)


# ── Column discovery ──────────────────────────────────────────────────────────
_SECONDARY = re.compile(r"(_1\b|_2\b|,\s*2\b|\b2\s*\[|secondary)", re.I)


def _find(columns, include: str, primary: bool | None = True, prefer: str | None = None) -> str | None:
    rx = re.compile(include, re.I)
    hits = [c for c in columns if rx.search(c)]
    if primary is True:
        hits = [c for c in hits if not _SECONDARY.search(c)]
    elif primary is False:
        hits = [c for c in hits if _SECONDARY.search(c)]
    if prefer:
        pr = re.compile(prefer, re.I)
        hits.sort(key=lambda c: 0 if pr.search(c) else 1)
    return hits[0] if hits else None


def _cond_to_mScm(series: pd.Series, colname: str) -> np.ndarray:
    v = series.to_numpy(dtype=float)
    name = colname.lower()
    if "ms/cm" in name:
        return v
    if "us/cm" in name or "µs/cm" in name:
        return v / 1000.0
    if "s/m" in name:
        return v * 10.0
    # unknown unit: seawater is ~3-7 S/m or ~30-70 mS/cm
    return v * 10.0 if np.nanmedian(v) < 10 else v


@dataclass
class Cast:
    name: str
    n: int
    pressure: np.ndarray
    temperature: np.ndarray
    salinity: np.ndarray
    salinity_source: str
    oxygen: np.ndarray | None
    oxygen_label: str
    temperature2: np.ndarray | None
    salinity2: np.ndarray | None
    time: np.ndarray
    time_label: str
    lat: float | None
    lon: float | None

    def position_text(self) -> str:
        if self.lat is None or self.lon is None:
            return ""
        ns = "N" if self.lat >= 0 else "S"
        ew = "E" if self.lon >= 0 else "W"
        return f"{abs(self.lat):.4f}°{ns}, {abs(self.lon):.4f}°{ew}"


def load_cast(path: Path) -> Cast:
    path = Path(path)
    df = pd.read_csv(path)
    df.columns = [str(c).strip() for c in df.columns]
    cols = list(df.columns)

    p_col = _find(cols, r"pressure|^prdm|^prsm", prefer="digiquartz") or _find(cols, r"depth", primary=None)
    t_col = _find(cols, r"temperature|^t090|^t068", prefer="its-90")
    c_col = _find(cols, r"conductivity|^c0", prefer="s/m")
    if not (p_col and t_col):
        raise ValueError(f"{path.name}: need pressure and temperature columns, found {cols}")
    pressure = df[p_col].to_numpy(dtype=float)
    temperature = df[t_col].to_numpy(dtype=float)

    s_col = _find(cols, r"salinity", prefer=r"practical|psu")
    if s_col:
        salinity, sal_src = df[s_col].to_numpy(dtype=float), f"file column '{s_col}'"
    elif c_col:
        salinity = pss78_salinity(_cond_to_mScm(df[c_col], c_col), temperature, pressure)
        sal_src = "PSS-78 from conductivity"
    else:
        salinity, sal_src = np.full(len(df), np.nan), "unavailable"

    o_col = _find(cols, r"oxygen", primary=None, prefer=r"ml/l")
    t2_col = _find(cols, r"temperature|^t190", primary=False)
    c2_col = _find(cols, r"conductivity|^c1", primary=False)
    s2_col = _find(cols, r"salinity", primary=False)
    t2 = df[t2_col].to_numpy(dtype=float) if t2_col else None
    s2 = None
    if s2_col:
        s2 = df[s2_col].to_numpy(dtype=float)
    elif t2 is not None and c2_col:
        s2 = pss78_salinity(_cond_to_mScm(df[c2_col], c2_col), t2, pressure)

    tm_col = _find(cols, r"elapsed|time", primary=None)
    if tm_col and pd.api.types.is_numeric_dtype(df[tm_col]):
        tvals, tlabel = df[tm_col].to_numpy(dtype=float), "Elapsed time (s)"
    else:
        tvals, tlabel = np.arange(len(df), dtype=float), "Scan index"

    lat_col, lon_col = _find(cols, r"latitude", primary=None), _find(cols, r"longitude", primary=None)
    lat = float(df[lat_col].median()) if lat_col else None
    lon = float(df[lon_col].median()) if lon_col else None

    return Cast(name=path.name, n=len(df), pressure=pressure, temperature=temperature,
                salinity=salinity, salinity_source=sal_src,
                oxygen=df[o_col].to_numpy(dtype=float) if o_col else None,
                oxygen_label=o_col or "", temperature2=t2, salinity2=s2,
                time=tvals, time_label=tlabel, lat=lat, lon=lon)


_cache = FileCache(load_cast)


def list_casts(folder: Path) -> list[str]:
    folder = Path(folder)
    if not folder.is_dir():
        return []
    return sorted((p.name for p in folder.glob("*.csv")), reverse=True)   # newest name first


def get_cast(folder: Path, name: str) -> Cast:
    return _cache.get(Path(folder) / name)
