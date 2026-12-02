"""
Bathymetry for the offline map: depth grids -> map tiles, depth contours, and the
depth under the cursor.

Grids are made in port by ``tools/prepare_maps.py`` and stored as
``tiles/grids/<name>.npz``:

    z          int16  elevation in metres (negative below sea level), rows south -> north;
                      -32768 = no data (a coarser grid shows through there)
    sea        bool   open sea (False = land, or inland water such as Lake Okeechobee)
    lat0, lon0 float  centre of the south-west cell (degrees)
    dlat, dlon float  cell size (degrees)
    maxzoom    int    highest map zoom pre-rendered from this grid (finer zooms are
                      drawn by the server on request; see native_maxzoom)
    source     str    where the data came from (attribution)

The colour layer (depth bands + hillshade + coastline) is pre-rendered into map
tiles down to each grid's own resolution; closer zooms are drawn on request
(``DepthService.render``) with the coast and band edges traced on a smooth surface,
so they stay sharp instead of turning into enlarged pixels.  Depth contours are NOT
baked into those images: the server draws them on
request as vector lines from the same grids (``contour_tile``), so they stay sharp
at every zoom and on high-DPI screens, and cost no disk space.

Colours are a standard bathymetric palette: pale blue on the shelf, getting darker
with depth, light tan land, with extra bands on the shelf and slope (0-1000 m)
where the Walton Smith works.
"""
from __future__ import annotations

import hashlib
import io
import logging
import math
import threading
import warnings
from collections import OrderedDict
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np

log = logging.getLogger(__name__)

# (shallowest m, deepest m or None, RGB): standard bathymetric blues, pale on the
# shelf and darker with depth, with finer steps over the shelf and slope.
DEPTH_BANDS: list[tuple[int, int | None, tuple[int, int, int]]] = [
    (0, 10, (214, 238, 248)),
    (10, 20, (198, 230, 245)),
    (20, 50, (180, 220, 240)),
    (50, 100, (160, 208, 235)),
    (100, 200, (138, 194, 229)),
    (200, 400, (115, 178, 221)),
    (400, 600, (95, 162, 212)),
    (600, 800, (78, 146, 202)),
    (800, 1000, (64, 131, 192)),
    (1000, 2000, (50, 113, 178)),
    (2000, 3000, (38, 95, 160)),
    (3000, 4000, (28, 78, 142)),
    (4000, 5000, (20, 62, 122)),
    (5000, None, (12, 46, 100)),
]
LAND_RGB = (232, 224, 200)
INLAND_WATER_RGB = (176, 214, 234)
COAST_RGB = (110, 100, 80)
# Contours at every band edge; the shallow shelf ones only once zoomed in.
CONTOUR_MIN_ZOOM = {10: 9, 20: 8, 50: 7}
DEFAULT_CONTOUR_ZOOM = 5

NODATA = -32768
# Grids hold whole metres, so "at least 10 m deep" == "deeper than 9.5 m".  Band edges
# and contours sit half a metre shallow of their label: on flat banks that puts lines
# between whole-metre cells instead of exactly on them (which draws staircases).
HALF_M = 0.5
_EDGES = np.array([b[1] for b in DEPTH_BANDS[:-1]], dtype=float)
_COLORS = np.array([b[2] for b in DEPTH_BANDS], dtype=float)
EARTH_CIRC = 40_075_016.686
M_PER_DEG = EARTH_CIRC / 360.0
TILE_FORMATS = ("webp", "png")


def legend() -> list[dict]:
    """Depth bands for the map legend."""
    out = [{"label": f"{a}–{b} m" if b else f"> {a} m", "color": "#%02x%02x%02x" % c}
           for a, b, c in DEPTH_BANDS]
    out.append({"label": "Land", "color": "#%02x%02x%02x" % LAND_RGB})
    return out


def native_maxzoom(dlat: float, dlon: float, lat: float, lo: int = 2, hi: int = 16) -> int:
    """Lowest map zoom whose pixels are at least as fine as the grid cells.

    Storing finer zooms would only repeat the same data, so stored tiles stop here and
    the server draws closer zooms on request (sharp coast, smooth shading).
    ETOPO 15" -> 9, CRM 3" -> 11, 1/3" coastal DEM -> 14 (near 25 N).
    """
    coslat = max(math.cos(math.radians(lat)), 0.01)
    cell_m = min(abs(dlat) * M_PER_DEG, abs(dlon) * M_PER_DEG * coslat)
    native = math.log2(EARTH_CIRC * coslat / (256 * max(cell_m, 1e-3)))
    return int(min(max(math.ceil(native - 1e-6), lo), hi))


# ── Grids ─────────────────────────────────────────────────────────────────────

@dataclass
class Grid:
    name: str
    z: np.ndarray                  # int16 (lat, lon), south -> north
    sea: np.ndarray                # bool  (lat, lon)
    lat0: float
    lon0: float
    dlat: float
    dlon: float
    maxzoom: int
    source: str = ""
    _levels: dict = field(default_factory=dict, repr=False, compare=False)
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False, compare=False)

    @classmethod
    def load(cls, path: Path) -> "Grid":
        with np.load(path, allow_pickle=False) as d:
            return cls(name=Path(path).stem, z=d["z"], sea=d["sea"],
                       lat0=float(d["lat0"]), lon0=float(d["lon0"]),
                       dlat=float(d["dlat"]), dlon=float(d["dlon"]),
                       maxzoom=int(d["maxzoom"]), source=str(d["source"]))

    def save(self, path: Path) -> None:
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.stem + ".tmp.npz")
        np.savez_compressed(tmp, z=self.z.astype(np.int16), sea=self.sea, lat0=self.lat0, lon0=self.lon0,
                            dlat=self.dlat, dlon=self.dlon, maxzoom=self.maxzoom, source=self.source)
        tmp.replace(path)

    @property
    def bbox(self) -> tuple[float, float, float, float]:
        """(lon_min, lat_min, lon_max, lat_max) of the cell edges."""
        h, w = self.z.shape
        return (self.lon0 - self.dlon / 2, self.lat0 - self.dlat / 2,
                self.lon0 + (w - 0.5) * self.dlon, self.lat0 + (h - 0.5) * self.dlat)

    def _level(self, f: int) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
        """The grid averaged over f x f cells: (elevation int16 with NODATA,
        open-sea fraction 0-255, inland-water fraction 0-255).

        Built in row chunks and stored compactly (4 bytes/cell), so a long-running
        server never holds full-size float copies of the big coastal grids.
        """
        with self._lock:
            if f in self._levels:
                return self._levels[f]
            h, w = self.z.shape[0] // f * f, self.z.shape[1] // f * f
            out_z = np.empty((h // f, w // f), np.int16)
            out_s = np.empty((h // f, w // f), np.uint8)
            out_l = np.empty((h // f, w // f), np.uint8)
            step = max(1, 1024 // f) * f
            for r0 in range(0, h, step):
                r1 = min(r0 + step, h)                # h is a whole number of f-row blocks
                zz = self.z[r0:r1, :w]
                sea = self.sea[r0:r1, :w]
                nd = zz == NODATA
                n = zz.shape[0] // f

                def blocks(a):
                    return a.reshape(n, f, w // f, f)

                with warnings.catch_warnings():
                    warnings.simplefilter("ignore", RuntimeWarning)          # all-no-data blocks
                    m = np.nanmean(blocks(np.where(nd, np.nan, zz).astype(np.float32)), axis=(1, 3))
                out_z[r0 // f:r0 // f + n] = np.where(np.isnan(m), NODATA, np.round(m)).astype(np.int16)
                out_s[r0 // f:r0 // f + n] = np.round(blocks(sea).mean(axis=(1, 3)) * 255)
                lake = ~sea & ~nd & (zz < 0)                                  # 0 m = shoreline, land
                out_l[r0 // f:r0 // f + n] = np.round(blocks(lake).mean(axis=(1, 3)) * 255)
            self._levels[f] = (out_z, out_s, out_l)
            return self._levels[f]

    def sample(self, lats: np.ndarray, lons: np.ndarray, f: int = 1) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
        """Bilinear elevation (NaN outside the grid or next to no-data), and the open-sea
        and inland-water fractions (0-1) of the surrounding cells, from the grid averaged
        over f x f cells."""
        if f > 1:
            z, sea, lake = self._level(f)
            scale = 255.0
        else:
            z, sea, lake, scale = self.z, self.sea, None, 1.0
        fy = (lats - self.lat0) / (self.dlat * f) - (f - 1) / (2 * f)
        fx = (lons - self.lon0) / (self.dlon * f) - (f - 1) / (2 * f)
        h, w = z.shape
        valid = (fy >= -0.5) & (fy <= h - 0.5) & (fx >= -0.5) & (fx <= w - 0.5)
        y0 = np.clip(np.floor(fy).astype(int), 0, max(h - 2, 0))
        x0 = np.clip(np.floor(fx).astype(int), 0, max(w - 2, 0))
        ty, tx = np.clip(fy - y0, 0, 1), np.clip(fx - x0, 0, 1)
        y1, x1 = np.minimum(y0 + 1, h - 1), np.minimum(x0 + 1, w - 1)

        elev = np.zeros(np.shape(lats), np.float32)
        seaw = np.zeros(np.shape(lats), np.float32)
        lakew = np.zeros(np.shape(lats), np.float32)
        nodata = np.zeros(np.shape(lats), bool)
        for yy, xx, wt in ((y0, x0, (1 - ty) * (1 - tx)), (y0, x1, (1 - ty) * tx),
                           (y1, x0, ty * (1 - tx)), (y1, x1, ty * tx)):
            zc = z[yy, xx]
            nd = zc == NODATA
            nodata |= nd
            elev += zc * wt
            sc = sea[yy, xx]
            seaw += sc * wt
            lakew += (lake[yy, xx] if lake is not None else (~sc & ~nd & (zc < 0))) * wt
        elev[nodata] = np.nan
        return (np.where(valid, elev, np.nan), np.where(valid, seaw / scale, 0.0),
                np.where(valid, lakew / scale, 0.0))

    def intersects(self, bbox: tuple[float, float, float, float]) -> bool:
        lon_min, lat_min, lon_max, lat_max = self.bbox
        return not (bbox[2] < lon_min or bbox[0] > lon_max or bbox[3] < lat_min or bbox[1] > lat_max)

    def at(self, lat: float, lon: float) -> tuple[float, str] | None:
        """(elevation m, "sea" | "inland water" | "land") at one point, or None outside/no data.

        Reads the 2x2 neighbouring cells directly, so a lookup costs no extra memory.
        """
        fy, fx = (lat - self.lat0) / self.dlat, (lon - self.lon0) / self.dlon
        h, w = self.z.shape
        if not (-0.5 <= fy <= h - 0.5 and -0.5 <= fx <= w - 0.5):
            return None
        y0, x0 = min(max(int(math.floor(fy)), 0), h - 2), min(max(int(math.floor(fx)), 0), w - 2)
        ty, tx = min(max(fy - y0, 0.0), 1.0), min(max(fx - x0, 0.0), 1.0)
        z = self.z[y0:y0 + 2, x0:x0 + 2].astype(float)
        if (z == NODATA).any():
            return None
        wts = np.array([[(1 - ty) * (1 - tx), (1 - ty) * tx], [ty * (1 - tx), ty * tx]])
        sea = self.sea[y0:y0 + 2, x0:x0 + 2]
        elev = float((z * wts).sum())
        if (sea * wts).sum() >= 0.5:
            return elev, "sea"
        return elev, ("inland water" if ((~sea & (z < 0)) * wts).sum() >= 0.5 else "land")


def load_grids(folder: Path) -> list[Grid]:
    """All grids in ``folder``, finest first."""
    grids = []
    for p in sorted(Path(folder).glob("*.npz")):
        if p.name.endswith(".tmp.npz"):
            continue
        try:
            grids.append(Grid.load(p))
        except Exception as exc:
            log.warning("Skipping depth grid %s: %s", p.name, exc)
    return sorted(grids, key=lambda g: g.dlon)


# ── Sampling a tile ───────────────────────────────────────────────────────────

def _tile_samples(grids: list[Grid], z: int, x: int, y: int, px: np.ndarray, info: dict | None = None,
                  py: np.ndarray | None = None):
    """Elevation and open-sea / inland-water fractions at tile-pixel positions ``px``
    (0..256 across the tile; may extend past it), from the finest grid that covers
    each point.  Returns (LAT, elevation, sea, lake) arrays, rows top -> bottom.
    ``info`` (optional dict) receives "cell_px": the finest used grid's cell size in pixels.
    ``py``: row positions, if different from the column positions ``px``."""
    n = 1 << z
    py = px if py is None else py
    lons = (x + px / 256.0) / n * 360.0 - 180.0
    lats = np.degrees(np.arctan(np.sinh(math.pi * (1 - 2 * (y + py / 256.0) / n))))
    LON, LAT = np.meshgrid(lons, lats)
    pix_deg = 360.0 / (256 * n)

    e = np.full(LON.shape, np.nan)
    sea = np.zeros(LON.shape)
    lake = np.zeros(LON.shape)
    tile_box = (lons[0], lats[-1], lons[-1], lats[0])
    for i, g in enumerate(grids):                 # finest first: coarser grids only fill gaps
        if not g.intersects(tile_box):
            continue
        # average f x f cells per pixel, but always keep at least 2 x 2 cells (small grids)
        f = max(1, min(int(pix_deg / g.dlon), min(g.z.shape) // 2))
        if f > 8 and any(h.intersects(tile_box) for h in grids[i + 1:]):
            continue                              # far finer than a pixel: leave it to a coarser grid
        v, s, k = g.sample(LAT, LON, f)
        fill = np.isnan(e) & ~np.isnan(v)
        if info is not None and fill.any() and "cell_px" not in info:
            info["cell_px"] = g.dlon * f / pix_deg
        e[fill], sea[fill], lake[fill] = v[fill], s[fill], k[fill]
    return LAT, e, sea, lake


def _classify(e: np.ndarray, sea_frac: np.ndarray, lake_frac: np.ndarray):
    """(open sea, inland water) pixels.  Land vs water comes from the interpolated
    elevation, so the coastline is a smooth curve at any zoom rather than the outline
    of whole grid cells; the cell flags only decide sea vs inland water.  The split is
    at -0.5 m: grids hold whole metres, so this is "1 m or more below sea level", and it
    falls between 0 m and -1 m cells instead of running along the centres of 0 m cells
    (which drew stepped shores around flat low-lying land, canals and ponds)."""
    water = ~np.isnan(e) & (e < -HALF_M)
    lake = water & (lake_frac > sea_frac)
    return water & ~lake, lake


# ── Colour tiles (pre-rendered by tools/prepare_maps.py) ──────────────────────

def _band_rgb(depth_m: np.ndarray) -> np.ndarray:
    return _COLORS[np.digitize(np.clip(depth_m, 0, None) + HALF_M, _EDGES)]


def _edges(a: np.ndarray) -> np.ndarray:
    """Pixels where the (integer/bool) field changes value against a neighbour."""
    e = np.zeros(a.shape, bool)
    e[:, 1:] |= a[:, 1:] != a[:, :-1]
    e[1:, :] |= a[1:, :] != a[:-1, :]
    return e


def encode_image(img, fmt: str = "webp", quality: int = 90) -> bytes:
    """PIL image -> tile bytes.  WebP (lossy, alpha kept lossless) is ~6x smaller
    than PNG for these shaded tiles; PNG is kept for very old browsers."""
    buf = io.BytesIO()
    if fmt == "webp":
        img.save(buf, "WEBP", quality=quality, method=6)
    else:
        img.save(buf, "PNG", compress_level=6)
    return buf.getvalue()


def _coarse(grids: list[Grid], z: int, x: int, y: int, px: np.ndarray, step: float):
    """For zooms past the data: sample at the data's own spacing (``step`` pixels) around
    the evenly spaced positions ``px``, plus a function that interpolates such a coarse
    field smoothly (bicubic) back onto ``px``.  Smooth interpolation keeps coastlines,
    depth-band edges and shading free of the facets and scallops that straight-line
    interpolation leaves at every grid cell."""
    from PIL import Image
    d = float(px[1] - px[0])
    m = int(np.ceil((px[-1] - px[0] + 4 * step) / step)) + 2

    def lattice(t: int) -> np.ndarray:
        # sample points on one map-wide lattice, so neighbouring tiles use the very
        # same samples and their shading and coastlines join without a seam
        start = np.floor((t * 256 + px[0] - 2 * step) / step)
        return (start + np.arange(m)) * step - t * 256

    pcx, pcy = lattice(x), lattice(y)
    LATc, ec, _, _ = _tile_samples(grids, z, x, y, pcx, py=pcy)
    ec = _soften(ec)
    bx0, by0 = ((px[0] - d / 2 - c[0]) / step + 0.5 for c in (pcx, pcy))   # px extent in
    bx1, by1 = ((px[-1] + d / 2 - c[0]) / step + 0.5 for c in (pcx, pcy))  # coarse-image coords
    n = len(px)

    def up(a: np.ndarray) -> np.ndarray:
        img = Image.fromarray(np.asarray(a, np.float32), "F")
        return np.asarray(img.resize((n, n), Image.BICUBIC, box=(bx0, by0, bx1, by1)), dtype=float)

    return LATc, ec, up


def _soften(a: np.ndarray) -> np.ndarray:
    """3x3 binomial blur (1-2-1), ignoring no-data.  Applied to samples one grid cell
    apart, it turns a staircase of whole cells into the straight or curved edge it
    approximates; nothing finer than a cell is real data anyway."""
    valid = ~np.isnan(a)
    v = np.where(valid, a, 0.0)
    w = valid.astype(float)
    for axis in (0, 1):
        pv, pw = (np.pad(t, [(1, 1) if ax == axis else (0, 0) for ax in (0, 1)], mode="edge") for t in (v, w))
        sl = [slice(None), slice(None)]

        def shift(t, k):
            sl[axis] = slice(k, k + a.shape[axis])
            return t[tuple(sl)]

        v = shift(pv, 0) + 2 * shift(pv, 1) + shift(pv, 2)
        w = shift(pw, 0) + 2 * shift(pw, 1) + shift(pw, 2)
    with np.errstate(invalid="ignore", divide="ignore"):
        return np.where(valid, v / w, np.nan)


def _smooth_elevation(e: np.ndarray, ec: np.ndarray, up) -> np.ndarray:
    """Bicubic version of ``e`` from the coarse samples ``ec`` (same no-data mask as e)."""
    valid = ~np.isnan(ec)
    if not valid.any():
        return e
    es = up(np.where(valid, ec, ec[valid].mean()))
    return np.where(np.isnan(e), np.nan, es)


def _hillshade(e: np.ndarray, LAT: np.ndarray, z: int, step_px: float) -> np.ndarray:
    """Hillshade (0-1) of elevations sampled every ``step_px`` tile pixels; seafloor
    relief exaggerated so slopes and canyons read clearly."""
    m_per_px = EARTH_CIRC * np.cos(np.radians(LAT)) / (256 * (1 << z)) * step_px
    ez = np.nan_to_num(np.where(e < 0, e * 6.0, e * 2.0))
    dzdx = np.gradient(ez, axis=1) / m_per_px
    dzdy = -np.gradient(ez, axis=0) / m_per_px
    slope = np.arctan(np.hypot(dzdx, dzdy))
    aspect = np.arctan2(dzdy, -dzdx)
    az, alt = np.radians(315.0), np.radians(45.0)
    return np.clip(np.sin(alt) * np.cos(slope) + np.cos(alt) * np.sin(slope) * np.cos(az - np.pi / 2 - aspect), 0, 1)


def render_tile(grids: list[Grid], z: int, x: int, y: int, fmt: str = "webp", quality: int = 90) -> bytes | None:
    """One 256x256 web-mercator colour tile (depth bands, hillshade, coastline), or
    None if no grid covers it.  Depth contours are drawn separately (contour_tile).
    Works at any zoom: past a grid's own detail the coast and depth bands stay sharp
    (traced from the interpolated depths) and the shading stays smooth."""
    from PIL import Image

    px = np.arange(-1, 257) + 0.5                 # 1-pixel border for seamless shading
    info: dict = {}
    LAT, e, sea_f, lake_f = _tile_samples(grids, z, x, y, px, info)
    inside = ~np.isnan(e)
    if not inside[1:-1, 1:-1].any():
        return None

    cell_px = info.get("cell_px", 1.0)
    if cell_px <= 1.5:
        hs = _hillshade(e, LAT, z, 1.0)
    else:
        # zoomed in past the data: shade and trace edges on a smooth (bicubic) surface
        LATc, ec, up = _coarse(grids, z, x, y, px, cell_px)
        hs = np.clip(up(_hillshade(ec, LATc, z, cell_px)), 0, 1)
        e = _smooth_elevation(e, ec, up)
    sea, lake = _classify(e, sea_f, lake_f)

    depth = np.where(sea, -e, 0.0)
    water = sea | lake
    rgb = np.where(sea[..., None], _band_rgb(depth),
                   np.where(water[..., None], np.array(INLAND_WATER_RGB, float), np.array(LAND_RGB, float)))
    rgb *= (0.72 + 0.40 * hs)[..., None]          # flat ground (hs~0.71) keeps the true colour
    rgb[_edges(water) & inside] = COAST_RGB       # coastline

    rgb = np.clip(rgb[1:-1, 1:-1], 0, 255).astype(np.uint8)
    alpha = np.where(inside[1:-1, 1:-1], 255, 0).astype(np.uint8)
    img = Image.fromarray(np.dstack([rgb, alpha]), "RGBA")
    if alpha.min() == 255:
        img = img.convert("RGB")
    return encode_image(img, fmt, quality)


# ── Depth contours (vector, drawn on request by the server) ───────────────────

CONTOUR_STEP_PX = 2          # sample spacing; lines are smooth to well under a pixel
CONTOUR_MARGIN_PX = 8        # lines run a little past the tile edge so neighbours join up
CONTOUR_SIMPLIFY_PX = 0.35   # Douglas-Peucker tolerance
COORD_SCALE = 4              # coordinates sent as integers in 1/4 pixel


def contour_levels(z: int) -> list[int]:
    """Depths (m) contoured at map zoom z: every band edge, shallow ones only when zoomed in."""
    return [int(d) for d in _EDGES if z >= CONTOUR_MIN_ZOOM.get(int(d), DEFAULT_CONTOUR_ZOOM)]


def _simplify(pts: np.ndarray, tol: float) -> np.ndarray:
    """Douglas-Peucker (iterative), keeps the end points."""
    n = len(pts)
    if n < 3:
        return pts
    keep = np.zeros(n, bool)
    keep[0] = keep[-1] = True
    stack = [(0, n - 1)]
    while stack:
        a, b = stack.pop()
        if b - a < 2:
            continue
        seg = pts[b] - pts[a]
        rel = pts[a + 1:b] - pts[a]
        length = math.hypot(seg[0], seg[1])
        if length == 0:
            d = np.hypot(rel[:, 0], rel[:, 1])
        else:
            d = np.abs(seg[0] * rel[:, 1] - seg[1] * rel[:, 0]) / length
        i = int(np.argmax(d))
        if d[i] > tol:
            m = a + 1 + i
            keep[m] = True
            stack += [(a, m), (m, b)]
    return pts[keep]


def contour_tile(grids: list[Grid], z: int, x: int, y: int) -> dict | None:
    """Depth contours crossing one web-mercator tile, or None if no grid covers it.

    {"lines": [[depth_m, [x0, y0, x1, y1, ...]], ...]} with coordinates in 1/4 tile
    pixels (0-1024 across the tile, a little beyond at the edges).  Contours come from
    the same sampled depths as the colour tiles, so lines sit on the colour steps.
    """
    import contourpy

    levels = contour_levels(z)
    px = np.arange(-CONTOUR_MARGIN_PX, 256 + CONTOUR_MARGIN_PX + 1, CONTOUR_STEP_PX, dtype=float)
    info: dict = {}
    _, e, sea_f, lake_f = _tile_samples(grids, z, x, y, px, info)
    if np.isnan(e).all():
        return None
    if not levels:
        return {"lines": []}
    if info.get("cell_px", 1.0) > 2 * CONTOUR_STEP_PX:     # zoomed past the data: smooth curves
        _, ec, up = _coarse(grids, z, x, y, px, info["cell_px"])
        e = _smooth_elevation(e, ec, up)
    sea, _ = _classify(e, sea_f, lake_f)
    # land and inland water sit "above" every depth contour; outside all grids = masked
    depth = np.where(sea, -e, -1.0)
    field_ = np.ma.masked_invalid(np.where(np.isnan(e), np.nan, depth))
    if field_.count() == 0 or float(field_.max()) < levels[0] - HALF_M:
        return {"lines": []}                      # all land / shallower than the first contour
    gen = contourpy.contour_generator(z=field_, line_type=contourpy.LineType.Separate)
    lines = []
    for d in levels:
        for ln in gen.lines(d - HALF_M):
            if len(ln) < 2:
                continue
            pts = px[0] + ln * CONTOUR_STEP_PX    # grid index -> tile pixels (x = col, y = row)
            if len(pts) < 6 and np.allclose(pts[0], pts[-1]):
                continue                          # speck: a tiny closed loop
            pts = _simplify(pts, CONTOUR_SIMPLIFY_PX)
            q = np.round(pts * COORD_SCALE).astype(int).ravel().tolist()
            lines.append([d, q])
    return {"lines": lines}


# ── Server-side access to the grids (depth readout + contours) ────────────────

class DepthService:
    """Depth at a point and contour tiles from the grids in ``folder``.

    Grids are loaded once and reloaded when the folder changes.  Contour tiles are
    cached (least recently used), so panning back over an area costs nothing.
    """

    CACHE_TILES = 3000
    CACHE_IMAGES = 1500           # rendered colour tiles (~5 kB each)

    def __init__(self, folder: Path):
        self.folder = Path(folder)
        self._grids: list[Grid] = []
        self._sig: tuple | None = None
        self._lock = threading.Lock()
        self._cache: OrderedDict = OrderedDict()
        self._images: OrderedDict = OrderedDict()
        self._cache_lock = threading.Lock()

    def _files(self) -> list[Path]:
        if not self.folder.is_dir():
            return []
        return [p for p in sorted(self.folder.glob("*.npz")) if not p.name.endswith(".tmp.npz")]

    def _signature(self) -> tuple:
        return tuple((p.name, p.stat().st_mtime_ns) for p in self._files())

    def _refresh(self) -> list[Grid]:
        sig = self._signature()
        with self._lock:
            if sig != self._sig:
                self._grids, self._sig = load_grids(self.folder), sig
            return self._grids

    def available(self) -> bool:
        """Cheap check (no loading): are there any depth grids?"""
        return bool(self._files())

    def version(self) -> str:
        """Changes whenever the grids change (used to bust browser caches)."""
        return hashlib.sha1(repr(self._signature()).encode()).hexdigest()[:10]

    def lookup(self, lat: float, lon: float, wait: bool = True) -> dict | None:
        """Depth at a point.  With wait=False, returns None while the grids are still
        loading (the first call starts loading them in the background) instead of blocking."""
        if not wait and not self._lock.acquire(blocking=False):
            return None                           # grids being (re)loaded right now
        if not wait:
            self._lock.release()
            sig = self._signature()
            if sig != self._sig:
                threading.Thread(target=self._refresh, name="depth-grids", daemon=True).start()
                return None
        for g in self._refresh():
            hit = g.at(lat, lon)
            if hit is None:
                continue
            elev, kind = hit
            return {"elevation_m": round(elev), "depth_m": max(0, round(-elev)) if kind == "sea" else None,
                    "kind": kind, "grid": g.name, "source": g.source}
        return None

    def render(self, z: int, x: int, y: int, fmt: str = "webp") -> bytes | None:
        """A colour tile drawn now, for zooms finer than the stored tiles (cached)."""
        grids = self._refresh()
        key = (self._sig, z, x, y, fmt)
        with self._cache_lock:
            if key in self._images:
                self._images.move_to_end(key)
                return self._images[key]
        out = render_tile(grids, z, x, y, fmt if fmt in TILE_FORMATS else "png", quality=88) if grids else None
        with self._cache_lock:
            self._images[key] = out
            while len(self._images) > self.CACHE_IMAGES:
                self._images.popitem(last=False)
        return out

    def contours(self, z: int, x: int, y: int) -> dict | None:
        grids = self._refresh()
        key = (self._sig, z, x, y)
        with self._cache_lock:
            if key in self._cache:
                self._cache.move_to_end(key)
                return self._cache[key]
        out = contour_tile(grids, z, x, y) if grids else None
        with self._cache_lock:
            self._cache[key] = out
            while len(self._cache) > self.CACHE_TILES:
                self._cache.popitem(last=False)
        return out
