"""
Map overlays from files: cruise station plans, waypoints, planned tracks, survey boxes.

Put files in the overlays folder (``overlays_folder`` in bonsai.toml, default
``overlays/``) before or during a cruise; each file becomes a layer the crew can
switch on and off on the map.  Files are re-read when they change.

Supported (no extra libraries needed):

    .csv               one point per row.  Columns are found by name:
                       lat / latitude, lon / long / longitude, and optionally
                       name / station / stn / id / label.  Other columns are shown
                       in the point's pop-up.  Coordinates may be decimal degrees
                       (25.5, -80.25) or degrees-minutes(-seconds) with N/S/E/W
                       (25 30.0 N, 80°15.5'W, 25 30 00 N).
    .gpx               waypoints, routes and tracks (e.g. exported from a plotter)
    .kml               placemarks: points, lines and polygons (e.g. Google Earth)
    .geojson / .json   any GeoJSON

The parsed result is plain GeoJSON (a FeatureCollection), which the map draws.
"""
from __future__ import annotations

import csv
import io
import json
import logging
import math
import re
import threading
import xml.etree.ElementTree as ET
from pathlib import Path

log = logging.getLogger(__name__)

SUFFIXES = {".csv", ".gpx", ".kml", ".geojson", ".json"}
MAX_BYTES = 10_000_000            # a station plan is tiny; refuse anything browser-choking

LAT_NAMES = ("lat", "latitude", "lat_dd", "lat_deg", "latitude_dd", "lat (deg)", "lat (dd)", "y")
LON_NAMES = ("lon", "long", "longitude", "lng", "lon_dd", "lon_deg", "longitude_dd", "lon (deg)", "lon (dd)", "x")
NAME_NAMES = ("name", "station", "stn", "station_name", "station name", "id", "label", "waypoint", "site")


# ── coordinates ───────────────────────────────────────────────────────────────

_NUM = re.compile(r"[-+]?\d+(?:\.\d+)?")


def parse_coord(text: str, is_lat: bool) -> float:
    """'25.5', '-80.25', '25 30.0 N', "80°15.5'W", '25 30 00 N', 'N25 30.0' -> degrees (NaN if bad)."""
    s = str(text).strip().upper()
    if not s:
        return math.nan
    hemi = re.findall(r"[NSEW]", s)
    nums = _NUM.findall(s)
    if not nums or len(nums) > 3 or len(hemi) > 1:
        return math.nan
    vals = [float(n) for n in nums]
    neg = vals[0] < 0 or s.lstrip().startswith("-")
    vals[0] = abs(vals[0])
    if len(vals) > 1 and not (0 <= vals[1] < 60 and (len(vals) < 3 or 0 <= vals[2] < 60)):
        return math.nan
    deg = vals[0] + (vals[1] / 60 if len(vals) > 1 else 0) + (vals[2] / 3600 if len(vals) > 2 else 0)
    if hemi:
        if hemi[0] in ("N", "S") and not is_lat or hemi[0] in ("E", "W") and is_lat:
            return math.nan
        neg = hemi[0] in ("S", "W")
    deg = -deg if neg else deg
    return deg if abs(deg) <= (90 if is_lat else 180) else math.nan


def _point(lon: float, lat: float, props: dict) -> dict:
    return {"type": "Feature", "properties": props,
            "geometry": {"type": "Point", "coordinates": [round(lon, 7), round(lat, 7)]}}


def _line(coords: list, props: dict) -> dict:
    return {"type": "Feature", "properties": props,
            "geometry": {"type": "LineString", "coordinates": [[round(a, 7), round(b, 7)] for a, b in coords]}}


# ── readers ───────────────────────────────────────────────────────────────────

def read_csv(text: str) -> list[dict]:
    try:
        dialect = csv.Sniffer().sniff(text[:4096], delimiters=",;\t")
    except csv.Error:
        dialect = csv.excel
    rows = list(csv.reader(io.StringIO(text), dialect))
    rows = [r for r in rows if any(c.strip() for c in r) and not r[0].lstrip().startswith("#")]
    if len(rows) < 2:
        raise ValueError("no data rows")
    header = [h.strip() for h in rows[0]]
    low = [h.lower() for h in header]

    def col(names):
        for n in names:
            if n in low:
                return low.index(n)
        for i, h in enumerate(low):                    # e.g. "Latitude (N)", "lon_decimal"
            if any(h.startswith(n) for n in names if len(n) > 1):
                return i
        return None

    ilat, ilon, iname = col(LAT_NAMES), col(LON_NAMES), col(NAME_NAMES)
    if ilat is None or ilon is None:
        raise ValueError("needs latitude and longitude columns (e.g. 'lat' and 'lon')")
    feats, bad = [], 0
    for r in rows[1:]:
        r = r + [""] * (len(header) - len(r))
        lat, lon = parse_coord(r[ilat], True), parse_coord(r[ilon], False)
        if math.isnan(lat) or math.isnan(lon):
            bad += 1
            continue
        props = {header[i]: r[i].strip() for i in range(len(header)) if i not in (ilat, ilon) and r[i].strip()}
        if iname is not None:
            props["name"] = r[iname].strip()
        feats.append(_point(lon, lat, props))
    if bad:
        log.info("CSV overlay: skipped %d row(s) without a readable position", bad)
    return feats


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _child_text(el, name: str) -> str:
    for c in el:
        if _local(c.tag) == name:
            return (c.text or "").strip()
    return ""


def read_gpx(text: str) -> list[dict]:
    root = ET.fromstring(text)
    feats = []
    for el in root.iter():
        tag = _local(el.tag)
        if tag == "wpt":
            feats.append(_point(float(el.get("lon")), float(el.get("lat")),
                                {"name": _child_text(el, "name"), "desc": _child_text(el, "desc")}))
        elif tag == "rte":
            pts = [c for c in el if _local(c.tag) == "rtept"]
            name = _child_text(el, "name")
            if len(pts) >= 2:
                feats.append(_line([(float(p.get("lon")), float(p.get("lat"))) for p in pts], {"name": name}))
            for p in pts:
                feats.append(_point(float(p.get("lon")), float(p.get("lat")), {"name": _child_text(p, "name")}))
        elif tag == "trkseg":
            pts = [(float(p.get("lon")), float(p.get("lat"))) for p in el if _local(p.tag) == "trkpt"]
            if len(pts) >= 2:
                feats.append(_line(pts, {"name": "track"}))
    for f in feats:
        f["properties"] = {k: v for k, v in f["properties"].items() if v}
    return feats


def _kml_coords(text: str) -> list[tuple[float, float]]:
    out = []
    for tup in (text or "").split():
        parts = tup.split(",")
        if len(parts) >= 2:
            out.append((float(parts[0]), float(parts[1])))
    return out


def read_kml(text: str) -> list[dict]:
    root = ET.fromstring(text)
    feats = []
    for pm in root.iter():
        if _local(pm.tag) != "Placemark":
            continue
        props = {k: v for k, v in (("name", _child_text(pm, "name")),
                                   ("description", _child_text(pm, "description"))) if v}
        for g in pm.iter():
            kind = _local(g.tag)
            coords_el = next((c for c in g.iter() if _local(c.tag) == "coordinates"), None)
            if coords_el is None:
                continue
            pts = _kml_coords(coords_el.text)
            if kind == "Point" and pts:
                feats.append(_point(pts[0][0], pts[0][1], dict(props)))
            elif kind == "LineString" and len(pts) >= 2:
                feats.append(_line(pts, dict(props)))
            elif kind == "LinearRing" and len(pts) >= 3:
                feats.append({"type": "Feature", "properties": dict(props),
                              "geometry": {"type": "Polygon", "coordinates": [[list(p) for p in pts]]}})
    return feats


def read_geojson(text: str) -> list[dict]:
    gj = json.loads(text)
    kind = gj.get("type")
    if kind == "FeatureCollection":
        return [f for f in gj.get("features", []) if isinstance(f, dict) and f.get("geometry")]
    if kind == "Feature":
        return [gj]
    if kind in ("Point", "MultiPoint", "LineString", "MultiLineString", "Polygon", "MultiPolygon", "GeometryCollection"):
        return [{"type": "Feature", "properties": {}, "geometry": gj}]
    raise ValueError("not GeoJSON")


READERS = {".csv": read_csv, ".gpx": read_gpx, ".kml": read_kml, ".geojson": read_geojson, ".json": read_geojson}


def read_overlay(path: Path) -> dict:
    """Any supported file -> GeoJSON FeatureCollection."""
    path = Path(path)
    if path.stat().st_size > MAX_BYTES:
        raise ValueError(f"file is larger than {MAX_BYTES // 1_000_000} MB")
    raw = path.read_bytes()
    text = raw.decode("utf-8-sig", errors="replace")
    feats = READERS[path.suffix.lower()](text)
    if not feats:
        raise ValueError("no points or lines found")
    return {"type": "FeatureCollection", "features": feats}


# ── registry ──────────────────────────────────────────────────────────────────

def _layer_id(p: Path) -> str:
    return re.sub(r"[^a-z0-9_-]+", "-", p.name.lower()).strip("-")


class OverlayRegistry:
    """Overlay files in a folder, parsed once and re-parsed when they change."""

    def __init__(self, folder: Path):
        self.folder = Path(folder)
        self._cache: dict[Path, tuple[tuple, dict | None, str | None]] = {}
        self._lock = threading.Lock()

    def _files(self) -> list[Path]:
        if not self.folder.is_dir():
            return []
        return sorted(p for p in self.folder.iterdir() if p.is_file() and p.suffix.lower() in SUFFIXES
                      and not p.name.startswith((".", "~")))

    def _load(self, p: Path) -> tuple[dict | None, str | None]:
        st = p.stat()
        sig = (st.st_mtime_ns, st.st_size)
        with self._lock:
            hit = self._cache.get(p)
            if hit and hit[0] == sig:
                return hit[1], hit[2]
        try:
            data, err = read_overlay(p), None
        except Exception as exc:
            data, err = None, f"{type(exc).__name__}: {exc}"
            log.warning("Overlay %s not readable: %s", p.name, err)
        with self._lock:
            self._cache[p] = (sig, data, err)
        return data, err

    def layers(self) -> list[dict]:
        out = []
        for p in self._files():
            data, err = self._load(p)
            feats = data["features"] if data else []
            kinds = [f["geometry"]["type"] for f in feats]
            out.append({
                "id": _layer_id(p), "name": p.stem.replace("_", " "), "file": p.name,
                "points": sum(k in ("Point", "MultiPoint") for k in kinds),
                "lines": sum(k not in ("Point", "MultiPoint") for k in kinds),
                "error": err,
                "url": f"/api/overlays/{_layer_id(p)}?v={p.stat().st_mtime_ns // 1_000_000}",
            })
        return out

    def geojson(self, layer_id: str) -> dict | None:
        for p in self._files():
            if _layer_id(p) == layer_id:
                return self._load(p)[0]
        return None
