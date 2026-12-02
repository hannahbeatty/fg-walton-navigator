"""
Application settings.

Resolution order (later wins):
    1. Defaults in ``Settings`` below
    2. ``bonsai.toml`` in the project root (or the file named by $BONSAI_CONFIG)
    3. Environment variables ``BONSAI_<FIELD_NAME>`` (e.g. BONSAI_PORT=8080)

Relative folder paths are resolved against the directory that holds the config
file (or the project root when there is no config file).
"""
from __future__ import annotations

import json
import logging
import os
import tomllib
from dataclasses import dataclass, field, fields, replace
from pathlib import Path
from typing import Any, get_type_hints

log = logging.getLogger(__name__)

PROJECT_ROOT = Path(__file__).resolve().parent.parent
PATH_FIELDS = {
    "dat_folder", "hbin_folder", "gbin_folder", "ctd_folder",
    "adcp_folder", "tiles_folder", "log_folder", "overlays_folder", "udp_record_folder",
}
NAV_SOURCES = ("dat", "uhdas", "udp")


@dataclass(frozen=True)
class Settings:
    # ── Server ──────────────────────────────────────────────
    host: str = "0.0.0.0"            # 0.0.0.0 = reachable from the ship LAN
    port: int = 7860
    vessel_name: str = "R/V F.G. Walton Smith"

    # ── Navigation source ───────────────────────────────────
    # "dat"   = NMEA logger .dat files (Computer Date/Time + sentence)
    # "uhdas" = UHDAS .gbin (position) + .hbin (heading) binary files
    # "udp"   = NMEA 0183 sentences broadcast on the ship network (UDP datagrams)
    nav_source: str = "dat"
    nav_poll_interval: float = 1.0   # seconds between folder scans
    dat_folder: Path = Path("GPS2")
    hbin_folder: Path = Path("ship_heading")
    gbin_folder: Path = Path("gps_nav")
    # Column names used when a .gbin/.hbin header does not list them.
    gbin_columns: tuple[str, ...] = ("dday", "lon", "lat", "quality", "hdop", "extra")
    hbin_columns: tuple[str, ...] = ("dday", "gyro", "posmv")
    # Which heading series the map uses, first one present wins.
    heading_priority: tuple[str, ...] = ("HDT", "PASHR", "THS", "posmv", "gyro")
    # nav_source = "udp": where to listen, and where the received nav is recorded
    # (same format as the ship's logger files, so the track survives restarts).
    udp_port: int = 10110            # 10110 = the registered NMEA-0183 port
    udp_bind: str = "0.0.0.0"
    udp_record_folder: Path = Path("nav_udp")
    udp_max_rate_hz: float = 1.0     # keep at most this many sentences/s of each type

    # ── Fix quality gates ───────────────────────────────────
    min_fix_quality: int = 1         # GGA quality: 0 invalid, 1 GPS, 2 DGPS, 4/5 RTK
    max_hdop: float = 10.0
    max_speed_kn: float = 40.0       # reject position jumps faster than this
    stale_after_s: float = 30.0      # map warns when no new fix for this long

    # ── Other data streams ──────────────────────────────────
    ctd_folder: Path = Path("ctd")
    adcp_folder: Path = Path("adcp")
    poll_interval: float = 5.0       # Gradio tab refresh (seconds)

    # ── Map ─────────────────────────────────────────────────
    tiles_folder: Path = Path("tiles")   # *.mbtiles + grids/ (made by tools/prepare_maps.py)
    # lon_min, lat_min, lon_max, lat_max: overview area for tools/prepare_maps.py
    region_bbox: tuple[float, float, float, float] = (-98.0, 15.0, -60.0, 31.0)
    map_center: tuple[float, float] = (24.5, -81.0)
    map_zoom: int = 6
    track_max_points: int = 20000    # points sent to the browser per request
    # Station plans, waypoints, planned tracks (CSV / GPX / KML / GeoJSON), shown on the map
    overlays_folder: Path = Path("overlays")

    # ── Logging ─────────────────────────────────────────────
    log_folder: Path = Path("logs")
    log_level: str = "INFO"

    config_file: Path | None = field(default=None, compare=False)

    def public_dict(self) -> dict[str, Any]:
        out = {}
        for f in fields(self):
            v = getattr(self, f.name)
            out[f.name] = str(v) if isinstance(v, Path) else v
        return out


def _coerce(name: str, raw: Any, typ: Any) -> Any:
    """Convert a TOML/env value to the field's declared type."""
    tstr = str(typ)
    if name in PATH_FIELDS or tstr.startswith("pathlib.Path") or typ is Path:
        return Path(str(raw)).expanduser()
    if typ is bool or tstr == "bool":
        if isinstance(raw, str):
            return raw.strip().lower() in {"1", "true", "yes", "on"}
        return bool(raw)
    if typ is int or tstr == "int":
        return int(raw)
    if typ is float or tstr == "float":
        return float(raw)
    if tstr.startswith("tuple"):
        if isinstance(raw, str):
            raw = raw.strip()
            raw = json.loads(raw) if raw.startswith("[") else [s.strip() for s in raw.split(",") if s.strip()]
        items = list(raw)
        if "float" in tstr:
            return tuple(float(x) for x in items)
        return tuple(str(x) for x in items)
    return raw


def load_settings(config_path: str | os.PathLike | None = None, **overrides: Any) -> Settings:
    hints = get_type_hints(Settings)
    values: dict[str, Any] = {}

    path = Path(config_path or os.environ.get("BONSAI_CONFIG") or PROJECT_ROOT / "bonsai.toml")
    base_dir = PROJECT_ROOT
    if path.is_file():
        with open(path, "rb") as fh:
            data = tomllib.load(fh)
        # allow both flat keys and [section] tables
        flat: dict[str, Any] = {}
        for k, v in data.items():
            if isinstance(v, dict):
                flat.update(v)
            else:
                flat[k] = v
        for k, v in flat.items():
            if k not in hints or k == "config_file":
                log.warning("Unknown setting %r in %s (ignored)", k, path)
                continue
            values[k] = _coerce(k, v, hints[k])
        base_dir = path.resolve().parent
        values["config_file"] = path.resolve()

    for f in fields(Settings):
        env = os.environ.get(f"BONSAI_{f.name.upper()}")
        if env is not None and f.name != "config_file":
            values[f.name] = _coerce(f.name, env, hints[f.name])

    for k, v in overrides.items():
        values[k] = _coerce(k, v, hints[k]) if k in hints else v

    settings = Settings(**values)
    resolved = {}
    for name in PATH_FIELDS:
        p = getattr(settings, name)
        resolved[name] = p if p.is_absolute() else (base_dir / p).resolve()
    settings = replace(settings, **resolved)

    if settings.nav_source not in NAV_SOURCES:
        raise ValueError(f"nav_source must be one of {', '.join(NAV_SOURCES)}; got {settings.nav_source!r}")
    return settings
