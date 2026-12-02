"""
Read a depth / elevation grid file for tools/prepare_maps.py ("bring your own grid").

    lat, lon, elev = read_grid_file(path, bbox=None, depths_positive=False)

returns cell-centre latitudes (south -> north), longitudes (west -> east, -180..180)
and float32 elevation in metres (negative below sea level, NaN = no data).

Formats, all in geographic latitude/longitude (WGS84 / NAD83):

    NetCDF    .nc .grd .netcdf .coards    COARDS/CF 2-D grids (GEBCO, ETOPO, ERDDAP,
                                          GMRT "COARDS") and old GMT 1-D grids (GMRT "netCDF")
    GeoTIFF   .tif .tiff .geotiff         single band (GMRT "GeoTIFF", gdal_translate output)
    ArcASCII  .asc .esriascii             ESRI ASCII grid (GMRT "ESRI ASCII")
    XYZ       .xyz .csv .txt              "lon lat z" rows that lie on a regular grid

Where to get a grid for a cruise area: GMRT MapTool (gmrt.org/GMRTMapTool, any of
the formats above), NOAA BlueTopo (US waters), GEBCO, NOAA NCEI DEMs, or the ship's
own multibeam grids from earlier cruises.

Projected grids (UTM, Mercator in metres) and multi-band GeoTIFFs are refused with a
GDAL command that converts them, rather than guessed at.
"""
from __future__ import annotations

import io
import math
from pathlib import Path

import numpy as np


class GridFormatError(ValueError):
    pass


GDAL_HINT = ("Convert it to a single-band lat/lon GeoTIFF first, e.g. with GDAL (QGIS includes it):\n"
             "    gdalwarp -t_srs EPSG:4326 -b 1 -ot Float32 input.tif depth_latlon.tif")


def read_grid_file(path: Path, bbox=None, depths_positive: bool = False):
    path = Path(path)
    with open(path, "rb") as fh:
        head = fh.read(8)
    if head[:4] in (b"II*\x00", b"MM\x00*"):
        lat, lon, elev = _read_geotiff(path)
    elif head[:4] in (b"II+\x00", b"MM\x00+"):
        raise GridFormatError(f"{path.name} is a BigTIFF, which can't be read without GDAL.\n" + GDAL_HINT)
    elif head[:3] == b"CDF" or head[:4] == b"\x89HDF":
        lat, lon, elev = _read_netcdf(path)
    else:
        first = _first_line(path).lower()
        if first.startswith("ncols") or first.startswith("nrows"):
            lat, lon, elev = _read_arcascii(path)
        else:
            lat, lon, elev = _read_xyz(path)
    return _finish(path, lat, lon, elev, bbox, depths_positive)


def _first_line(path: Path) -> str:
    with open(path, "r", encoding="latin-1", errors="replace") as fh:
        for line in fh:
            if line.strip():
                return line.strip()
    return ""


def _finish(path, lat, lon, elev, bbox, depths_positive):
    lat = np.asarray(lat, float)
    lon = np.asarray(lon, float)
    elev = np.asarray(elev, np.float32)
    if elev.shape != (len(lat), len(lon)):
        raise GridFormatError(f"{path.name}: grid shape {elev.shape} doesn't match its coordinates")
    if len(lat) < 2 or len(lon) < 2:
        raise GridFormatError(f"{path.name}: grid is smaller than 2 x 2 cells")
    if np.abs(lat).max() > 90.5 or np.abs(lon).max() > 360.5:
        raise GridFormatError(f"{path.name} looks projected (coordinates like {lon[0]:.0f}, {lat[0]:.0f} "
                              f"are not degrees).\n" + GDAL_HINT)
    if lon.max() > 180:                            # 0..360 -> -180..180
        lon = np.where(lon > 180, lon - 360, lon)
        order = np.argsort(lon, kind="stable")
        lon, elev = lon[order], elev[:, order]
    if lat[0] > lat[-1]:
        lat, elev = lat[::-1], elev[::-1]
    if lon[0] > lon[-1]:
        lon, elev = lon[::-1], elev[:, ::-1]
    if bbox:
        lo, la, hi, ha = bbox
        rows = (lat >= la) & (lat <= ha)
        cols = (lon >= lo) & (lon <= hi)
        lat, lon, elev = lat[rows], lon[cols], elev[np.ix_(rows, cols)]
        if elev.size == 0:
            raise GridFormatError("The requested box is outside the grid in the input file.")
    if depths_positive:
        elev = -elev
    return lat, lon, elev


# ── GeoTIFF (via Pillow, already a Bonsai dependency) ─────────────────────────

def _geokeys(tags) -> dict[int, int]:
    d = tags.get(34735)
    if not d or len(d) < 4:
        return {}
    out = {}
    for k in range(int(d[3])):
        key, loc, _count, val = d[4 + 4 * k: 8 + 4 * k]
        if loc == 0:
            out[int(key)] = int(val)
        else:
            out[int(key)] = -1                     # stored elsewhere; presence is what matters
    return out


def _read_geotiff(path: Path):
    from PIL import Image
    old = Image.MAX_IMAGE_PIXELS
    Image.MAX_IMAGE_PIXELS = None                  # big grids are fine here
    try:
        im = Image.open(path)
        im.load()
    except Exception as exc:
        raise GridFormatError(f"Can't read {path.name} as a single-band GeoTIFF ({exc}).\n" + GDAL_HINT)
    finally:
        Image.MAX_IMAGE_PIXELS = old
    if im.mode not in ("F", "I", "I;16", "I;16S", "I;16B", "I;16L", "L"):
        raise GridFormatError(f"{path.name} has {len(im.getbands())} band(s) of type {im.mode}; "
                              "a single elevation band is needed.\n" + GDAL_HINT)
    tags = im.tag_v2
    keys = _geokeys(tags)
    if keys.get(1024) == 1 or 3072 in keys:
        raise GridFormatError(f"{path.name} is in a projected coordinate system (e.g. UTM).\n" + GDAL_HINT)
    w, h = im.size
    point = keys.get(1025) == 2                    # PixelIsPoint: tie point is a cell centre
    off = 0.0 if point else 0.5
    if 33550 in tags and 33922 in tags:
        sx, sy = float(tags[33550][0]), float(tags[33550][1])
        i, j, _, X, Y = (float(v) for v in tags[33922][:5])
    elif 34264 in tags:
        m = [float(v) for v in tags[34264]]
        if abs(m[1]) > 1e-12 or abs(m[4]) > 1e-12:
            raise GridFormatError(f"{path.name} is rotated.\n" + GDAL_HINT)
        sx, sy, i, j, X, Y = m[0], -m[5], 0.0, 0.0, m[3], m[7]
    else:
        raise GridFormatError(f"{path.name} has no georeferencing (not a GeoTIFF?).\n" + GDAL_HINT)
    elev = np.array(im, dtype=np.float32)
    nodata = tags.get(42113)
    if nodata is not None:
        try:
            nd = float(str(nodata).strip("\x00 "))
            elev[elev == np.float32(nd)] = np.nan
        except ValueError:
            pass
    lon = X + (np.arange(w) - i + off) * sx
    lat = Y - (np.arange(h) - j + off) * sy
    return lat, lon, elev


# ── NetCDF (xarray + netCDF4, as for the NOAA downloads) ──────────────────────

def _read_netcdf(path: Path):
    import xarray as xr
    with xr.open_dataset(path, decode_cf=False) as raw:
        legacy = {"x_range", "y_range", "dimension", "z"} <= set(raw.variables)
        if legacy:
            return _read_gmt_legacy(raw)
    with xr.open_dataset(path) as ds:
        var = (next((v for v in ("z", "elevation", "altitude", "Band1", "depth") if v in ds and ds[v].ndim == 2), None)
               or next((v for v in ds.data_vars if ds[v].ndim == 2), None))
        if var is None:
            raise GridFormatError(f"{path.name}: no 2-D grid variable found")
        da = ds[var]
        try:
            lat_name = next(n for n in da.dims if n.lower().startswith("lat") or n.lower() == "y")
            lon_name = next(n for n in da.dims if n.lower().startswith("lon") or n.lower() == "x")
        except StopIteration:
            raise GridFormatError(f"{path.name}: grid dimensions {da.dims} aren't latitude/longitude")
        elev = da.transpose(lat_name, lon_name).values.astype(np.float32)
        lat = da[lat_name].values.astype(float)
        lon = da[lon_name].values.astype(float)
        if var == "depth" or str(da.attrs.get("positive", "")).lower() == "down":
            elev = -elev
    return lat, lon, elev


def _read_gmt_legacy(ds):
    """GMT 3/4 'native' netCDF: z flattened, top (north) row first."""
    nx, ny = (int(v) for v in ds["dimension"].values)
    x0, x1 = (float(v) for v in ds["x_range"].values)
    y0, y1 = (float(v) for v in ds["y_range"].values)
    zv = ds["z"]
    z = zv.values.astype(np.float64)
    a = zv.attrs
    fill = a.get("_FillValue", a.get("fill_value"))
    if fill is not None and not (isinstance(fill, float) and math.isnan(fill)):
        z[z == float(fill)] = np.nan
    z = z * float(a.get("scale_factor", 1.0)) + float(a.get("add_offset", 0.0))
    if int(a.get("node_offset", 0)) == 1:          # pixel registration: ranges are cell edges
        dx, dy = (x1 - x0) / nx, (y1 - y0) / ny
        lon = x0 + (np.arange(nx) + 0.5) * dx
        lat = y1 - (np.arange(ny) + 0.5) * dy
    else:
        lon = np.linspace(x0, x1, nx)
        lat = np.linspace(y1, y0, ny)
    return lat, lon, z.reshape(ny, nx).astype(np.float32)


# ── ESRI ASCII grid ───────────────────────────────────────────────────────────

ASC_KEYS = {"ncols", "nrows", "xllcorner", "yllcorner", "xllcenter", "yllcenter",
            "cellsize", "dx", "dy", "nodata_value"}


def _read_arcascii(path: Path):
    text = path.read_text(encoding="latin-1")
    hdr, pos = {}, 0
    lines = text.splitlines(keepends=True)
    for line in lines:
        parts = line.split()
        if len(parts) == 2 and parts[0].lower() in ASC_KEYS:
            hdr[parts[0].lower()] = float(parts[1])
            pos += len(line)
        elif not parts:
            pos += len(line)
        else:
            break
    try:
        nc, nr = int(hdr["ncols"]), int(hdr["nrows"])
        dx = hdr.get("dx", hdr.get("cellsize"))
        dy = hdr.get("dy", hdr.get("cellsize"))
        if "xllcenter" in hdr:
            x0 = hdr["xllcenter"]
        else:
            x0 = hdr["xllcorner"] + dx / 2
        if "yllcenter" in hdr:
            y0 = hdr["yllcenter"]
        else:
            y0 = hdr["yllcorner"] + dy / 2
    except (KeyError, TypeError):
        raise GridFormatError(f"{path.name}: incomplete ESRI ASCII header {sorted(hdr)}")
    vals = np.array(text[pos:].split(), dtype=np.float32)
    if vals.size != nc * nr:
        raise GridFormatError(f"{path.name}: expected {nc} x {nr} values, found {vals.size}")
    elev = vals.reshape(nr, nc)                    # first row = north
    if "nodata_value" in hdr:
        elev[elev == np.float32(hdr["nodata_value"])] = np.nan
    lon = x0 + np.arange(nc) * dx
    lat = y0 + (nr - 1 - np.arange(nr)) * dy
    return lat, lon, elev


# ── gridded XYZ ───────────────────────────────────────────────────────────────

def _read_xyz(path: Path):
    text = path.read_text(encoding="latin-1")
    lines = text.splitlines()
    skip = 0
    for line in lines[:20]:
        tok = line.replace(",", " ").replace(";", " ").split()
        try:
            [float(t) for t in tok[:3]]
            if len(tok) >= 3:
                break
        except ValueError:
            pass
        skip += 1
    if skip >= len(lines):
        raise GridFormatError(f"{path.name}: no 'lon lat z' rows found")
    sample = lines[skip]
    delim = "," if "," in sample else (";" if ";" in sample else None)
    try:
        a = np.loadtxt(io.StringIO("\n".join(lines[skip:])), delimiter=delim, usecols=(0, 1, 2),
                       comments="#", dtype=float, ndmin=2)
    except ValueError as exc:
        raise GridFormatError(f"{path.name}: not readable as 'lon lat z' rows ({exc})")
    x, y, z = np.round(a[:, 0], 8), np.round(a[:, 1], 8), a[:, 2]
    ux, uy = np.unique(x), np.unique(y)
    if len(ux) < 2 or len(uy) < 2 or len(ux) * len(uy) > 1.5 * len(a) + 16:
        raise GridFormatError(f"{path.name}: the points are not on a regular grid. Grid them first "
                              "(e.g. GMT 'surface', QGIS or gdal_grid), then try again.")
    for u in (ux, uy):
        d = np.diff(u)
        if d.max() - d.min() > 0.01 * np.median(d):
            raise GridFormatError(f"{path.name}: grid spacing is not uniform; resample it to a regular grid.")
    elev = np.full((len(uy), len(ux)), np.nan, np.float32)
    elev[np.searchsorted(uy, y), np.searchsorted(ux, x)] = z
    return uy, ux, elev
