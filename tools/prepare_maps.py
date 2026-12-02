"""
Prepare Bonsai's offline maps.  Run this IN PORT (needs internet) before a cruise;
at sea the app serves the results locally and downloads nothing.

    python tools/prepare_maps.py                          # overview + Florida Straits detail
    python tools/prepare_maps.py --area bahamas           # add detail for another preset area
    python tools/prepare_maps.py --bbox -82.5 24 -80 26 --name keys     # add detail for any box
    python tools/prepare_maps.py --input gmrt.tif --name cruise-area    # use a grid you brought
    python tools/prepare_maps.py --charts florida-straits # also cache NOAA charts (optional)
    python tools/prepare_maps.py --list                   # show presets and what is downloaded
    python tools/prepare_maps.py --render-only            # just rebuild the map tiles

What it does
  1. Downloads depth grids into tiles/grids/: NOAA ETOPO 2022 (15 arc-seconds ~ 460 m)
     for the overview and Florida Straits, and the NOAA Coastal Relief Model (3 arc-seconds
     ~ 90 m) around Miami, the Keys and the western Bahama banks, and a ~10 m NOAA coastal
     elevation model of Miami harbour and Biscayne Bay for close zoom in port.
     Grids already downloaded are reused, so re-running only fetches what is new.
  2. Renders every grid into one map layer, tiles/bathymetry.mbtiles (standard blue
     depth colours, hillshade, coastline), as WebP images, only down to the zoom where
     map pixels match the grid cells (the app draws closer zooms on request).  Depth
     contours are not baked in: the app draws them as sharp vector lines from the same
     grids, which also give the depth readout under the cursor.
  3. Optionally caches NOAA chart images (US waters) into tiles/noaa_charts_<area>.mbtiles.

Bring your own grid (--input)
  Any lat/lon grid in NetCDF, GeoTIFF, ESRI ASCII or gridded XYZ, e.g. from GMRT MapTool
  (gmrt.org/GMRTMapTool), NOAA BlueTopo, GEBCO or the ship's earlier multibeam surveys.
  Finer grids win where they overlap.  The tool prints how big the new map area will be
  before building it.  See tools/grid_readers.py for format details.

Seafloor depth does not change, so a downloaded area is good for every future trip;
only add an area when a cruise goes somewhere new.
"""
from __future__ import annotations

import argparse
import io
import math
import os
import random
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from bonsai.bathy import NODATA, TILE_FORMATS, Grid, load_grids, native_maxzoom, render_tile  # noqa: E402
from bonsai.config import load_settings  # noqa: E402
from bonsai.tiles import MBTilesWriter, count_tiles, lonlat_to_tile, tiles_in_bbox  # noqa: E402
from grid_readers import GridFormatError, read_grid_file  # noqa: E402

USER_AGENT = "bonsai-offline-maps/1.0 (research vessel offline map cache)"
MINZOOM = 2
CONFIRM_MB = 50                  # ask before building a new area bigger than this
MAX_GRID_CELLS = 30_000_000      # larger input grids are thinned (--stride) to keep the app light

# Public NOAA ERDDAP grids (variable "z", metres, latitude/longitude ascending).
DATASETS = {
    "etopo": ("https://coastwatch.pfeg.noaa.gov/erddap/griddap/ETOPO_2022_v1_15s.nc",
              "NOAA NCEI ETOPO 2022 (15 arc-second)"),
    "crm": ("https://upwell.pfeg.noaa.gov/erddap/griddap/noaa_ngdc_e25f_55f5_89af.nc",
            "NOAA NGDC U.S. Coastal Relief Model vol. 3 (3 arc-second)"),   # 24-35N, 87-78W
    "sofla": ("https://upwell.pfeg.noaa.gov/erddap/griddap/noaa_ngdc_312d_5513_b0c2.nc",
              "NOAA NCEI Southern Florida coastal DEM (1/3 arc-second, 2018)"),  # 24.4-26.16N, 82.13-80.01W
}

# Depth-grid areas.  stride = take every n-th cell of the dataset.  Tiles are
# pre-rendered down to the zoom that matches each grid's cell size (native_maxzoom).
AREAS = {
    "region": dict(dataset="etopo", bbox=None, stride=2,
                   about="whole operating region (region_bbox in bonsai.toml), ~900 m, overview zooms"),
    "florida-straits": dict(dataset="etopo", bbox=(-83.5, 23.0, -77.0, 28.5), stride=1,
                            about="Florida Straits, Keys and western Bahama banks, ~460 m"),
    "florida-coast": dict(dataset="crm", bbox=(-82.5, 24.3, -79.0, 27.5), stride=1,
                          about="Miami, Keys, Straits and Bimini at ~90 m, for harbour-scale zoom"),
    "miami-harbor": dict(dataset="sofla", bbox=(-80.30, 25.55, -80.01, 25.92), stride=1,
                         about="Miami harbour, Virginia Key, Biscayne Bay at ~10 m, for close zoom in port"),
    "bahamas": dict(dataset="etopo", bbox=(-80.5, 20.5, -72.5, 27.5), stride=1,
                    about="Bahamas, ~460 m"),
}
DEFAULT_AREAS = ("region", "florida-straits", "florida-coast", "miami-harbor")

CHART_SERVICE = ("https://gis.charttools.noaa.gov/arcgis/rest/services/MCS/NOAAChartDisplay/"
                 "MapServer/exts/MaritimeChartService/MapServer/export")
CHART_AREAS = {
    "gulf-coast": dict(bbox=(-98.0, 24.0, -79.0, 31.0), minzoom=6, maxzoom=11),
    "florida-straits": dict(bbox=(-83.0, 24.2, -79.5, 27.5), minzoom=6, maxzoom=12),
    "miami-harbor": dict(bbox=(-80.35, 25.55, -79.95, 25.95), minzoom=12, maxzoom=16),
}


# ── Depth grids ───────────────────────────────────────────────────────────────

def download(dataset: str, bbox, stride: int) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    lon_min, lat_min, lon_max, lat_max = bbox
    query = f"z[({lat_min}):{stride}:({lat_max})][({lon_min}):{stride}:({lon_max})]"
    url = DATASETS[dataset][0] + "?" + urllib.parse.quote(query, safe="():,")
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "grid.nc"
        t0 = time.time()
        with urllib.request.urlopen(req, timeout=600) as r, open(path, "wb") as fh:
            while chunk := r.read(1 << 20):
                fh.write(chunk)
        print(f"  downloaded {path.stat().st_size / 1e6:.1f} MB in {time.time() - t0:.0f} s")
        return read_grid(path, bbox=None)


def read_grid(path: Path, bbox=None, depths_positive: bool = False) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """(lat, lon, elevation) from a grid file, south -> north (see tools/grid_readers.py)."""
    try:
        return read_grid_file(path, bbox, depths_positive)
    except GridFormatError as exc:
        sys.exit(str(exc))


def open_sea_mask(elev: np.ndarray) -> np.ndarray:
    """Water connected to the edge of the grid (or to a no-data gap, usually open
    ocean) = open sea; enclosed water such as Lake Okeechobee = inland water."""
    from scipy import ndimage
    gap = np.isnan(elev)
    labels, _ = ndimage.label((elev < 0) | gap)
    outer = np.concatenate([labels[0], labels[-1], labels[:, 0], labels[:, -1], labels[gap]])
    outer = np.unique(outer)
    return np.isin(labels, outer[outer > 0]) & ~gap


def make_grid(name: str, lat, lon, elev, maxzoom: int | None, source: str) -> Grid:
    """maxzoom=None: pre-render down to the zoom that matches the grid's cell size."""
    z = np.where(np.isnan(elev), NODATA, np.clip(np.round(np.nan_to_num(elev)), -32000, 32000)).astype(np.int16)
    dlat = float((lat[-1] - lat[0]) / (len(lat) - 1))
    dlon = float((lon[-1] - lon[0]) / (len(lon) - 1))
    if maxzoom is None:
        maxzoom = native_maxzoom(dlat, dlon, float(np.mean([lat[0], lat[-1]])), lo=MINZOOM)
    return Grid(name=name, z=z, sea=open_sea_mask(elev), lat0=float(lat[0]), lon0=float(lon[0]),
                dlat=dlat, dlon=dlon, maxzoom=maxzoom, source=source)


def tile_maxzoom(g: Grid) -> int:
    """Pre-render no deeper than the grid's own resolution: closer zooms would only
    repeat the same data (the app draws those on request, and draws contours as vectors)."""
    lat_mid = g.lat0 + g.dlat * (g.z.shape[0] - 1) / 2
    return max(MINZOOM, min(g.maxzoom, native_maxzoom(g.dlat, g.dlon, lat_mid, lo=MINZOOM)))


def thin(lat, lon, elev, stride: int | None):
    """Every n-th cell; with stride=None, only if the grid would be too big for the app."""
    if stride is None:
        cells = elev.size
        stride = max(1, math.ceil(math.sqrt(cells / MAX_GRID_CELLS))) if cells > MAX_GRID_CELLS else 1
        if stride > 1:
            print(f"  grid has {cells / 1e6:.0f} M cells; keeping every {stride}th cell "
                  f"(--stride 1 keeps them all)")
    return lat[::stride], lon[::stride], elev[::stride, ::stride]


def describe_grid(g: Grid) -> str:
    cell_m = g.dlat * 111_320
    return (f"{g.name}: {g.z.shape[1]} x {g.z.shape[0]} cells, ~{cell_m:,.0f} m, "
            f"tiles to zoom {tile_maxzoom(g)} ({g.source or 'unknown source'})")


# ── Size estimate for a new area ──────────────────────────────────────────────

def _tile_range(bbox, z):
    x0, y0 = lonlat_to_tile(bbox[0], bbox[3], z)
    x1, y1 = lonlat_to_tile(bbox[2], bbox[1], z)
    return x0, y0, x1, y1


def estimate_area(new: Grid, others: list[Grid], fmt: str, quality: int, samples: int = 24) -> tuple[int, float]:
    """(tiles this area adds, approx MB) - by rendering a few sample tiles."""
    added = 0
    for z in range(MINZOOM, tile_maxzoom(new) + 1):
        x0, y0, x1, y1 = _tile_range(new.bbox, z)
        n = (x1 - x0 + 1) * (y1 - y0 + 1)
        covering = [_tile_range(g.bbox, z) for g in others if g.name != new.name and tile_maxzoom(g) >= z]
        if covering and n <= 400_000:
            have = {(x, y) for a0, b0, a1, b1 in covering for x in range(max(a0, x0), min(a1, x1) + 1)
                    for y in range(max(b0, y0), min(b1, y1) + 1)}
            n -= len(have)
        added += n
    grids = sorted([new] + [g for g in others if g.name != new.name], key=lambda g: g.dlon)
    rng = random.Random(0)
    sizes = []
    top = tile_maxzoom(new)
    for z in sorted({max(MINZOOM, top - 1), top}):
        x0, y0, x1, y1 = _tile_range(new.bbox, z)
        for _ in range(samples // 2):
            b = render_tile(grids, z, rng.randint(x0, x1), rng.randint(y0, y1), fmt, quality)
            if b:
                sizes.append(len(b))
    avg = sum(sizes) / len(sizes) if sizes else 0
    return added, added * avg / 1e6


# ── Bathymetry tiles ──────────────────────────────────────────────────────────

_W: dict = {}


def _worker_init(grid_dir: str, fmt: str, quality: int) -> None:
    _W.update(grids=load_grids(Path(grid_dir)), fmt=fmt, quality=quality)


def _worker_render(zxy):
    z, x, y = zxy
    return zxy, render_tile(_W["grids"], z, x, y, _W["fmt"], _W["quality"])


def default_workers() -> int:
    return max(1, min(4, (os.cpu_count() or 2) - 1))     # each worker holds the grids in memory


def build_tiles(tiles_folder: Path, fmt: str = "webp", quality: int = 90, workers: int | None = None) -> None:
    grid_dir = tiles_folder / "grids"
    grids = load_grids(grid_dir)
    if not grids:
        sys.exit("No depth grids in tiles/grids/ yet - run without --render-only first.")
    jobs = sorted({(z, x, y) for g in grids for z in range(MINZOOM, tile_maxzoom(g) + 1)
                   for x, y in tiles_in_bbox(g.bbox, z)})
    boxes = [g.bbox for g in grids]
    bounds = (min(b[0] for b in boxes), min(b[1] for b in boxes), max(b[2] for b in boxes), max(b[3] for b in boxes))
    sources = sorted({g.source for g in grids if g.source})
    out = tiles_folder / "bathymetry.mbtiles"
    tmp = tiles_folder / "bathymetry.building.mbtiles"
    tmp.unlink(missing_ok=True)
    w = MBTilesWriter(tmp, {
        "name": "Bathymetry", "type": "baselayer", "format": fmt, "version": "3.0",
        "description": "Depth colours, hillshade and coastline from: " + ", ".join(g.name for g in grids)
                       + " (depth contours are drawn live by the app)",
        "attribution": "Depth: " + "; ".join(sources),
        "bounds": ",".join(f"{v:.4f}" for v in bounds),
        "minzoom": str(MINZOOM), "maxzoom": str(max(tile_maxzoom(g) for g in grids)),
    })
    workers = workers or (default_workers() if len(jobs) > 300 else 1)   # small jobs: no pool start-up
    print(f"Rendering {len(jobs):,} {fmt.upper()} tiles from {len(grids)} grid(s) with {workers} worker(s):")
    for g in grids:
        print("  " + describe_grid(g))
    t0 = time.time()
    written = 0

    def store(i, zxy, data):
        nonlocal written
        if data:
            w.put(*zxy, data)
            written += 1
        if i % 500 == 0:
            w.commit()
            rate = i / (time.time() - t0)
            print(f"  {i:,}/{len(jobs):,} tiles (~{(len(jobs) - i) / rate:.0f} s left)", flush=True)

    if workers == 1:
        _worker_init(str(grid_dir), fmt, quality)
        for i, zxy in enumerate(jobs, 1):
            store(i, *_worker_render(zxy))
    else:
        with ProcessPoolExecutor(max_workers=workers, initializer=_worker_init,
                                 initargs=(str(grid_dir), fmt, quality)) as ex:
            for i, (zxy, data) in enumerate(ex.map(_worker_render, jobs, chunksize=16), 1):
                store(i, zxy, data)
    w.close()
    try:
        tmp.replace(out)
    except PermissionError:
        sys.exit(f"Tiles were built but {out.name} is locked (is Bonsai running from an old copy?). "
                 f"Close it, then rename\n  {tmp}\nto\n  {out}")
    grid_mb = sum(p.stat().st_size for p in grid_dir.glob("*.npz")) / 1e6
    print(f"Done: {written:,} tiles -> {out} ({out.stat().st_size / 1e6:.1f} MB) in {time.time() - t0:.0f} s; "
          f"depth grids {grid_mb:.1f} MB")


# ── NOAA charts (optional) ────────────────────────────────────────────────────

HALF = 20037508.342789244


def _fetch_chart(z: int, x: int, y: int, retries: int = 4) -> bytes | None:
    size = 2 * HALF / (1 << z)
    minx, maxy = -HALF + x * size, HALF - y * size
    url = (f"{CHART_SERVICE}?bbox={minx:.3f},{maxy - size:.3f},{minx + size:.3f},{maxy:.3f}"
           "&bboxSR=3857&imageSR=3857&size=256,256&format=png32&transparent=true&dpi=96&f=image")
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    for attempt in range(retries):
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                data = r.read()
                if not r.headers.get("Content-Type", "").startswith("image/"):
                    raise ValueError(f"unexpected response: {data[:120]!r}")
                return data
        except (urllib.error.URLError, TimeoutError, ValueError, ConnectionError) as exc:
            if attempt == retries - 1:
                print(f"  ! z{z}/{x}/{y} failed: {exc}", flush=True)
                return None
            time.sleep(2 ** attempt * 2)
    return None


def _transparent(png: bytes) -> bool:
    from PIL import Image
    img = Image.open(io.BytesIO(png))
    return img.mode == "RGBA" and img.getchannel("A").getextrema()[1] == 0


def fetch_charts(name: str, tiles_folder: Path, rate: float = 5.0, workers: int = 4, yes: bool = False) -> None:
    p = CHART_AREAS[name]
    total = count_tiles(p["bbox"], p["minzoom"], p["maxzoom"])
    out = tiles_folder / f"noaa_charts_{name.replace('-', '_')}.mbtiles"
    print(f"NOAA charts '{name}': {total:,} tiles (zoom {p['minzoom']}-{p['maxzoom']}), "
          f"~{total / min(rate, workers * 2) / 60:.0f} min -> {out.name}")
    if not yes and input("Continue? [y/N] ").strip().lower() != "y":
        return
    w = MBTilesWriter(out, {
        "name": f"NOAA charts - {name}", "type": "baselayer", "format": "png", "version": "1.0",
        "description": "NOAA ENC chart display, cached for offline use. Not for navigation.",
        "attribution": "Charts: NOAA Office of Coast Survey (not for navigation)",
        "bounds": ",".join(f"{v:.4f}" for v in p["bbox"]),
        "minzoom": str(p["minzoom"]), "maxzoom": str(p["maxzoom"]),
    })
    todo = [(z, x, y) for z in range(p["minzoom"], p["maxzoom"] + 1)
            for x, y in tiles_in_bbox(p["bbox"], z) if not w.has(z, x, y)]
    print(f"  {total - len(todo):,} already cached, {len(todo):,} to download")
    lock = threading.Lock()
    next_at = [time.monotonic()]
    stats = {"done": 0, "stored": 0, "failed": 0}

    def job(zxy):
        with lock:                                # polite rate limit: shared public service
            wait = next_at[0] - time.monotonic()
            next_at[0] = max(time.monotonic(), next_at[0]) + 1.0 / rate
        if wait > 0:
            time.sleep(wait)
        data = _fetch_chart(*zxy)
        with lock:
            stats["done"] += 1
            if data is None:
                stats["failed"] += 1
            elif not _transparent(data):          # transparent = outside chart coverage
                w.put(*zxy, data)
                stats["stored"] += 1
            if stats["done"] % 100 == 0:
                w.commit()
                print(f"  {stats['done']:,}/{len(todo):,} (stored {stats['stored']:,}, failed {stats['failed']})", flush=True)

    try:
        with ThreadPoolExecutor(max_workers=workers) as ex:
            list(ex.map(job, todo))
    except KeyboardInterrupt:
        print("\nInterrupted - progress saved; run the same command again to resume.")
    finally:
        w.close()
    print(f"  done: stored {stats['stored']:,}, failed {stats['failed']} -> {out}")
    if stats["failed"]:
        print("  Some tiles failed; run the same command again to retry them.")


# ── CLI ───────────────────────────────────────────────────────────────────────

def _confirm(question: str, yes: bool) -> bool:
    if yes:
        return True
    try:
        return input(question + " [y/N] ").strip().lower() == "y"
    except EOFError:
        return False


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--area", action="append", choices=sorted(AREAS), help="preset depth area (repeatable)")
    ap.add_argument("--bbox", nargs=4, type=float, metavar=("LON_MIN", "LAT_MIN", "LON_MAX", "LAT_MAX"),
                    help="download ETOPO for this box, or clip --input to it")
    ap.add_argument("--name", help="name for --bbox / --input areas")
    ap.add_argument("--input", type=Path,
                    help="your own lat/lon grid: NetCDF, GeoTIFF, ESRI ASCII or gridded XYZ (e.g. from GMRT)")
    ap.add_argument("--source", help="where --input came from, shown as map attribution (e.g. 'GMRT v4.3')")
    ap.add_argument("--depths-positive", action="store_true",
                    help="--input values are depths (positive down) rather than elevations")
    ap.add_argument("--stride", type=int, help="keep every n-th cell of --input (default: only if huge)")
    ap.add_argument("--maxzoom", type=int, help="lower the highest pre-rendered zoom for --bbox / --input "
                                                 "to save space (default and maximum: matched to the "
                                                 "grid's cell size)")
    ap.add_argument("--format", choices=TILE_FORMATS, default="webp",
                    help="tile image format (default webp, ~6x smaller; png only for very old browsers)")
    ap.add_argument("--quality", type=int, default=90, help="WebP quality 1-100 (default 90)")
    ap.add_argument("--workers", type=int, help=f"parallel render processes (default {default_workers()})")
    ap.add_argument("--refresh", action="store_true", help="download grids again even if present")
    ap.add_argument("--render-only", action="store_true", help="just re-render tiles from downloaded grids")
    ap.add_argument("--charts", action="append", choices=sorted(CHART_AREAS), help="also cache NOAA charts")
    ap.add_argument("--list", action="store_true")
    ap.add_argument("--yes", action="store_true", help="don't ask before big builds or chart downloads")
    ap.add_argument("--config", help="bonsai.toml to read tiles_folder / region_bbox from")
    a = ap.parse_args()

    settings = load_settings(a.config)
    tiles = settings.tiles_folder
    grid_dir = tiles / "grids"

    if a.list:
        for k, v in AREAS.items():
            print(f"  --area {k:16s} {v['about']}")
        for k in CHART_AREAS:
            print(f"  --charts {k}")
        have = load_grids(grid_dir)
        print("Depth grids in", grid_dir)
        for g in have:
            print("  " + describe_grid(g))
        if not have:
            print("  none yet")
        mb = tiles / "bathymetry.mbtiles"
        if mb.exists():
            print(f"Map tiles: {mb.name} {mb.stat().st_size / 1e6:.1f} MB")
        return

    if (a.bbox or a.input) and not a.name:
        ap.error("--bbox and --input need --name")
    if a.name and a.name in AREAS and not a.area:
        ap.error(f"--name {a.name!r} is a preset area name; pick another")
    areas = list(a.area or [])
    if not (areas or a.bbox or a.input or a.charts or a.render_only):
        areas = list(DEFAULT_AREAS)

    changed = False
    for name in areas:
        p = AREAS[name]
        bbox = tuple(p["bbox"] or settings.region_bbox)
        path = grid_dir / f"{name}.npz"
        if path.exists() and not a.refresh:
            print(f"{name}: already downloaded ({path.name})")
            continue
        source = DATASETS[p["dataset"]][1]
        print(f"{name}: downloading {source}, box {bbox}, every {p['stride']} cell(s)...")
        make_grid(name, *download(p["dataset"], bbox, p["stride"]), None, source).save(path)
        changed = True

    new = None
    if a.input:
        print(f"{a.name}: reading {a.input.name}...")
        lat, lon, elev = read_grid(a.input, a.bbox, a.depths_positive)
        finite = elev[np.isfinite(elev)]
        if finite.size and not a.depths_positive and (finite > 0).mean() > 0.9:
            print("  ! most values are above sea level. If the file holds depths (positive down),\n"
                  "    run again with --depths-positive.")
        new = make_grid(a.name, *thin(lat, lon, elev, a.stride), a.maxzoom, a.source or a.input.name)
    elif a.bbox:
        source = DATASETS["etopo"][1]
        print(f"{a.name}: downloading {source}, box {tuple(a.bbox)}...")
        new = make_grid(a.name, *download("etopo", tuple(a.bbox), 1), a.maxzoom, source)
    if new is not None:
        print("  " + describe_grid(new))
        n_tiles, mb = estimate_area(new, load_grids(grid_dir), a.format, a.quality)
        print(f"  adds about {n_tiles:,} map tiles, ~{mb:.1f} MB")
        if mb > CONFIRM_MB and not _confirm(f"  That is more than {CONFIRM_MB} MB. Build it?", a.yes):
            print("  Not built. Try a smaller --bbox, a coarser --stride, or a lower --maxzoom.")
            return
        new.save(grid_dir / f"{a.name}.npz")
        changed = True

    if changed or a.render_only:
        build_tiles(tiles, a.format, a.quality, a.workers)
    for name in a.charts or []:
        fetch_charts(name, tiles, yes=a.yes)


if __name__ == "__main__":
    main()
