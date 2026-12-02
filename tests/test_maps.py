"""Offline map: WebP tiles, vector depth contours, bring-your-own grids, file overlays."""
import io
import os
import sys
import time
import warnings
from pathlib import Path

import numpy as np
import pytest
from fastapi.testclient import TestClient
from PIL import Image, TiffImagePlugin, TiffTags

from bonsai import bathy
from bonsai.overlays import OverlayRegistry, parse_coord, read_overlay
from bonsai.server import create_app
from bonsai.tiles import MBTilesWriter, lonlat_to_tile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
import grid_readers  # noqa: E402
import prepare_maps  # noqa: E402


def _slope_grid(tmp_path=None, name="test"):
    """Land west of -80.5, then a sea floor deepening eastward to ~2,250 m."""
    lat = np.linspace(24, 27, 181)
    lon = np.linspace(-81, -78, 181)
    LON, LAT = np.meshgrid(lon, lat)
    elev = np.where(LON < -80.5, 5.0, -10 - 900 * (LON + 80.5)).astype(np.float32)
    g = prepare_maps.make_grid(name, lat, lon, elev, None, "synthetic")
    if tmp_path is not None:
        g.save(Path(tmp_path) / "grids" / f"{name}.npz")
    return g


# ── zoom matched to the data ──────────────────────────────────────────────────

def test_native_maxzoom_matches_cell_size():
    assert bathy.native_maxzoom(15 / 3600, 15 / 3600, 25.7) == 9        # ETOPO 15"
    assert bathy.native_maxzoom(3 / 3600, 3 / 3600, 25.9) == 11         # CRM 3"
    assert bathy.native_maxzoom(1 / 10800, 1 / 10800, 25.7) == 14       # 1/3" coastal DEM
    assert bathy.native_maxzoom(30 / 3600, 30 / 3600, 23.0) == 8        # ETOPO every 2nd cell
    assert _slope_grid().maxzoom == 7                                   # 1/60 deg synthetic grid


def test_old_grid_files_are_capped_at_native_zoom():
    g = _slope_grid()
    g.maxzoom = 15                                   # as stored by the old tool
    assert prepare_maps.tile_maxzoom(g) == 7


# ── tiles ─────────────────────────────────────────────────────────────────────

def test_tiles_are_webp_and_have_no_baked_contours(tmp_path):
    g = _slope_grid()
    x, y = lonlat_to_tile(-79.5, 25.5, 7)
    data = bathy.render_tile([g], 7, x, y)
    assert data[:4] == b"RIFF" and data[8:12] == b"WEBP"
    png = bathy.render_tile([g], 7, x, y, fmt="png")
    assert len(data) < len(png)
    img = Image.open(io.BytesIO(png)).convert("RGB")
    # along a north-south line the sea colour is constant: no dark contour pixels baked in
    col = [img.getpixel((200, yy)) for yy in range(20, 236, 8)]
    assert max(c[0] for c in col) - min(c[0] for c in col) < 12


def _diagonal_coast_grid():
    """A coarse grid (0.01 deg cells) with a straight diagonal coastline: land to the west."""
    lat = np.linspace(25.0, 26.0, 101)
    lon = np.linspace(-80.5, -79.5, 101)
    LON, LAT = np.meshgrid(lon, lat)
    elev = np.where((LON + 80.0) - (LAT - 25.5) < 0, 3.0, -20.0).astype(np.float32)   # blocky step
    return prepare_maps.make_grid("diag", lat, lon, elev, None, "test")


def test_coast_is_smooth_when_zoomed_past_the_data():
    """Zoomed in 3 levels past the grid, the coastline follows a smooth diagonal rather
    than the outline of whole grid cells (which would jump ~a cell width every few rows)."""
    g = _diagonal_coast_grid()
    z = g.maxzoom + 3
    x, y = lonlat_to_tile(-80.0, 25.5, z)
    img = np.asarray(Image.open(io.BytesIO(bathy.render_tile([g], z, x, y, fmt="png"))).convert("RGB"), int)
    land = (img[..., 0] > img[..., 2])                       # tan land vs blue water
    first_water = [int(np.argmin(row)) for row in land if row.any() and not row.all()]
    steps = np.abs(np.diff(first_water))
    cell_px = g.dlon / (360 / (256 * (1 << z)))
    assert len(first_water) > 40 and cell_px > 6
    assert steps.max() <= 3                                  # a staircase would jump ~cell_px


def test_bathymetry_tiles_past_stored_zoom_are_drawn_on_request(settings_factory):
    s = settings_factory()
    g = _slope_grid(s.tiles_folder)
    w = MBTilesWriter(s.tiles_folder / "bathymetry.mbtiles", {"name": "Bathymetry", "format": "webp",
                                                              "minzoom": "2", "maxzoom": "7"})
    x7, y7 = lonlat_to_tile(-79.5, 25.5, 7)
    w.put(7, x7, y7, bathy.render_tile([g], 7, x7, y7))
    w.close()
    app, svc = create_app(s, start=False, with_ui=False)
    c = TestClient(app)
    layer = c.get("/api/map/config").json()["layers"][0]
    assert layer["maxzoom"] == 7 and layer["render_to"] == 18   # the map asks the server, not the browser, to zoom
    x, y = lonlat_to_tile(-79.5, 25.5, 11)
    r = c.get(f"/tiles/bathymetry/11/{x}/{y}")
    assert r.status_code == 200 and r.headers["content-type"] == "image/webp"
    assert len(svc.depth._images) == 1                       # drawn now (and cached), not enlarged
    assert c.get(f"/tiles/bathymetry/11/{x}/{y}").content == r.content
    assert len(svc.depth._images) == 1


def test_level_averaging_is_compact_and_matches_full_mean():
    g = _slope_grid()
    g.z[9:12, 21:24] = bathy.NODATA                  # a no-data hole filling block (3, 7)
    z3, sea3, lake3 = g._level(3)
    assert z3.dtype == np.int16 and sea3.dtype == np.uint8
    h, w = g.z.shape[0] // 3 * 3, g.z.shape[1] // 3 * 3
    full = np.where(g.z == bathy.NODATA, np.nan, g.z).astype(np.float32)[:h, :w]
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", RuntimeWarning)          # the all-no-data block
        ref = np.nanmean(full.reshape(h // 3, 3, w // 3, 3), axis=(1, 3))
    assert np.array_equal(z3, np.where(np.isnan(ref), bathy.NODATA, np.round(ref)).astype(np.int16))
    assert z3[3, 7] == bathy.NODATA                  # the hole stays no-data


def test_server_overzoom_keeps_webp(settings_factory):
    s = settings_factory()
    s.tiles_folder.mkdir()
    buf = io.BytesIO()
    Image.new("RGB", (256, 256), (40, 90, 160)).save(buf, "WEBP", quality=90)
    w = MBTilesWriter(s.tiles_folder / "bathy.mbtiles", {"name": "Bathymetry", "format": "webp",
                                                         "minzoom": "3", "maxzoom": "3"})
    w.put(3, 2, 3, buf.getvalue())
    w.close()
    app, _ = create_app(s, start=False, with_ui=False)
    c = TestClient(app)
    r = c.get("/tiles/bathy/3/2/3")
    assert r.headers["content-type"] == "image/webp"
    r = c.get("/tiles/bathy/5/8/12")                 # two levels below the stored tile
    assert r.status_code == 200 and r.headers["content-type"] == "image/webp"
    px = Image.open(io.BytesIO(r.content)).convert("RGB").getpixel((128, 128))
    assert all(abs(a - b) < 8 for a, b in zip(px, (40, 90, 160)))


# ── vector contours ───────────────────────────────────────────────────────────

def test_contour_tile_lines_at_band_edges():
    g = _slope_grid()
    x, y = lonlat_to_tile(-79.5, 25.5, 8)
    d = bathy.contour_tile([g], 8, x, y)
    depths = {line[0] for line in d["lines"]}
    # this tile spans ~-80.16..-78.75 W: depths ~300 m .. ~1,600 m
    assert {400, 600, 800, 1000} <= depths
    assert 10 not in depths and 20 not in depths      # shelf contours hidden at zoom 8
    for depth, coords in d["lines"]:
        assert len(coords) >= 4 and len(coords) % 2 == 0
        assert all(-64 <= v <= 1024 + 64 for v in coords)   # 1/4 px, within the tile + margin
    # the 1000 m line is where -10 - 900*(lon+80.5) = -1000  ->  lon = -79.4
    n = 1 << 8
    line = next(c for dd, c in d["lines"] if dd == 1000)
    lons = [(x + c / 4 / 256) / n * 360 - 180 for c in line[0::2]]
    assert all(abs(lo - (-79.4)) < 0.01 for lo in lons)


def test_small_grid_alone_renders_at_low_zoom():
    """A small survey grid on its own (no overview grid) must not break the overview zooms."""
    lat = np.linspace(25.5, 25.8, 61)
    lon = np.linspace(-80.2, -79.9, 61)
    elev = np.full((61, 61), -300.0, np.float32)
    g = prepare_maps.make_grid("survey", lat, lon, elev, None, "test")
    for z in (2, 5, 8):
        x, y = lonlat_to_tile(-80.05, 25.65, z)
        assert bathy.render_tile([g], z, x, y) is not None
        bathy.contour_tile([g], z, x, y)             # no crash (a speck at zoom 2 has no contours)
    assert bathy.contour_tile([g], 8, *lonlat_to_tile(-80.05, 25.65, 8)) == {"lines": []}


def test_contours_skip_land_and_outside_grids():
    g = _slope_grid()
    assert bathy.contour_tile([g], 8, *lonlat_to_tile(-60, 10, 8)) is None     # no grid here
    assert bathy.contour_tile([g], 4, *lonlat_to_tile(-79.5, 25.5, 4))["lines"] == []   # below zoom 5


def test_contour_endpoint_and_cache(settings_factory):
    s = settings_factory()
    _slope_grid(s.tiles_folder)
    app, svc = create_app(s, start=False, with_ui=False)
    c = TestClient(app)
    cfg = c.get("/api/map/config").json()
    assert cfg["contours"]["url"].startswith("/api/contours/{z}/{x}/{y}?v=")
    x, y = lonlat_to_tile(-79.5, 25.5, 9)
    r = c.get(f"/api/contours/9/{x}/{y}")
    assert r.status_code == 200 and "max-age" in r.headers["cache-control"]
    assert {line[0] for line in r.json()["lines"]} >= {400, 600, 800}     # tile spans -80.16..-79.45 W
    assert len(svc.depth._cache) == 1
    c.get(f"/api/contours/9/{x}/{y}")
    assert len(svc.depth._cache) == 1                # served from the cache
    assert c.get("/api/contours/3/99/0").status_code == 404


# ── bring your own grid ───────────────────────────────────────────────────────

def _expected(lat, lon):
    return np.where(lon[None, :] < -80.5, 5.0, -10 - 900 * (lon[None, :] + 80.5)) + 0 * lat[:, None]


def _write_geotiff(path, elev_north_first, lon0_edge, lat0_edge_north, dx, dy, projected=False, nodata=None):
    ifd = TiffImagePlugin.ImageFileDirectory_v2()
    ifd[33550] = (dx, dy, 0.0)
    ifd.tagtype[33550] = TiffTags.DOUBLE
    ifd[33922] = (0.0, 0.0, 0.0, lon0_edge, lat0_edge_north, 0.0)
    ifd.tagtype[33922] = TiffTags.DOUBLE
    keys = [1, 1, 0, 3, 1024, 0, 1, 1 if projected else 2, 1025, 0, 1, 1, 2048, 0, 1, 4326]
    if projected:
        keys[3] = 3
        keys[12:16] = [3072, 0, 1, 32617]
    ifd[34735] = tuple(keys)
    ifd.tagtype[34735] = TiffTags.SHORT
    if nodata is not None:
        ifd[42113] = str(nodata)
        ifd.tagtype[42113] = TiffTags.ASCII
    Image.fromarray(elev_north_first.astype(np.float32), "F").save(path, tiffinfo=ifd)


def test_read_geotiff(tmp_path):
    lon = np.arange(-81.0, -79.0, 0.05) + 0.025       # cell centres
    lat = np.arange(25.0, 26.0, 0.04) + 0.02
    elev = _expected(lat, lon)
    elev[0, 0] = -9999
    p = tmp_path / "g.tif"
    _write_geotiff(p, elev[::-1], -81.0, 26.0, 0.05, 0.04, nodata=-9999)
    la, lo, ev = grid_readers.read_grid_file(p)
    assert np.allclose(la, lat) and np.allclose(lo, lon)
    assert np.isnan(ev[0, 0]) and np.allclose(ev[1:, 1:], elev[1:, 1:])
    with pytest.raises(grid_readers.GridFormatError, match="projected"):
        _write_geotiff(tmp_path / "utm.tif", elev[::-1], 500000.0, 2800000.0, 30.0, 30.0, projected=True)
        grid_readers.read_grid_file(tmp_path / "utm.tif")


def test_read_arcascii_and_clip(tmp_path):
    lon = -81.0 + 0.1 * np.arange(20) + 0.05
    lat = 25.0 + 0.1 * np.arange(10) + 0.05
    elev = _expected(lat, lon)
    rows = "\n".join(" ".join(f"{v:.2f}" for v in r) for r in elev[::-1])
    p = tmp_path / "g.asc"
    p.write_text(f"ncols 20\nnrows 10\nxllcorner -81.0\nyllcorner 25.0\ncellsize 0.1\nNODATA_value -99999\n{rows}\n")
    la, lo, ev = grid_readers.read_grid_file(p)
    assert np.allclose(la, lat) and np.allclose(lo, lon) and np.allclose(ev, elev, atol=0.01)
    la, lo, ev = grid_readers.read_grid_file(p, bbox=(-80.5, 25.3, -80.0, 25.7))
    assert lo.min() >= -80.5 and lo.max() <= -80.0 and la.min() >= 25.3 and ev.shape == (len(la), len(lo))


def test_read_gridded_xyz_and_depths_positive(tmp_path):
    lon = np.round(-80.0 + 0.01 * np.arange(15), 4)
    lat = np.round(25.0 + 0.01 * np.arange(8), 4)
    LON, LAT = np.meshgrid(lon, lat)
    depth = 100 + 1000 * (LON + 80.0)
    p = tmp_path / "survey.xyz"
    p.write_text("lon,lat,depth\n" + "\n".join(f"{a},{b},{c}" for a, b, c in zip(LON.ravel(), LAT.ravel(), depth.ravel())))
    la, lo, ev = grid_readers.read_grid_file(p, depths_positive=True)
    assert np.allclose(lo, lon) and np.allclose(la, lat) and np.allclose(ev, -depth)
    scattered = tmp_path / "pings.xyz"
    scattered.write_text("\n".join(f"{-80 + np.random.rand()} {25 + np.random.rand()} -50" for _ in range(200)))
    with pytest.raises(grid_readers.GridFormatError, match="regular grid"):
        grid_readers.read_grid_file(scattered)


def test_read_netcdf_coards_and_gmt_legacy(tmp_path):
    import xarray as xr
    lon = np.linspace(-80.2, -79.9, 31)
    lat = np.linspace(25.5, 25.8, 16)
    elev = _expected(lat, lon).astype(np.float32)
    xr.Dataset({"altitude": (("lat", "lon"), elev)}, coords={"lat": lat, "lon": lon}).to_netcdf(tmp_path / "c.nc")
    la, lo, ev = grid_readers.read_grid_file(tmp_path / "c.nc")
    assert np.allclose(ev, elev) and np.allclose(la, lat)
    # GMRT "netCDF" = old GMT format: flat z, north row first, gridline registration
    legacy = xr.Dataset({
        "x_range": ("side", [lon[0], lon[-1]]), "y_range": ("side", [lat[0], lat[-1]]),
        "z_range": ("side", [float(elev.min()), float(elev.max())]),
        "spacing": ("side", [lon[1] - lon[0], lat[1] - lat[0]]),
        "dimension": ("side", np.array([len(lon), len(lat)], np.int32)),
        "z": ("xysize", elev[::-1].ravel().astype(np.float64), {"node_offset": np.int32(0)}),
    })
    legacy.to_netcdf(tmp_path / "gmt.grd")
    la, lo, ev = grid_readers.read_grid_file(tmp_path / "gmt.grd")
    assert np.allclose(lo, lon) and np.allclose(la, lat) and np.allclose(ev, elev)


def test_estimate_area_reports_tiles_and_size():
    g = _slope_grid()
    tiles, mb = prepare_maps.estimate_area(g, [], "webp", 90, samples=6)
    assert tiles == sum(prepare_maps.count_tiles(g.bbox, z, z) for z in range(2, 8))
    assert 0 < mb < 5


# ── overlays (station plans etc.) ─────────────────────────────────────────────

def test_parse_coord_formats():
    assert parse_coord("25.5", True) == 25.5
    assert parse_coord("-80.25", False) == -80.25
    assert abs(parse_coord("25 30.0 N", True) - 25.5) < 1e-9
    assert abs(parse_coord("80°15.5'W", False) + 80.258333) < 1e-5
    assert abs(parse_coord("25 30 36 S", True) + 25.51) < 1e-9
    assert np.isnan(parse_coord("25 30 N", False))           # N/S on a longitude
    assert np.isnan(parse_coord("95.0", True))               # out of range
    assert np.isnan(parse_coord("", True))


def test_overlay_formats(tmp_path):
    (tmp_path / "plan.csv").write_text(
        "Station;Lat;Lon;Type\nFS-01;25 34.0 N;80 05.0 W;CTD\nFS-02;25.5667;-79.95;CTD\nbad;;;\n")
    fc = read_overlay(tmp_path / "plan.csv")
    assert [f["properties"]["name"] for f in fc["features"]] == ["FS-01", "FS-02"]
    assert fc["features"][0]["properties"]["Type"] == "CTD"
    lon, lat = fc["features"][0]["geometry"]["coordinates"]
    assert abs(lat - (25 + 34 / 60)) < 1e-6 and abs(lon + (80 + 5 / 60)) < 1e-6

    (tmp_path / "route.gpx").write_text(
        '<?xml version="1.0"?><gpx xmlns="http://www.topografix.com/GPX/1/1"><wpt lat="25.1" lon="-80.1"><name>A</name></wpt>'
        '<rte><name>R</name><rtept lat="25.0" lon="-80.0"/><rtept lat="25.2" lon="-79.8"><name>B</name></rtept></rte>'
        '<trk><trkseg><trkpt lat="25" lon="-80"/><trkpt lat="25.1" lon="-80.1"/></trkseg></trk></gpx>')
    kinds = [f["geometry"]["type"] for f in read_overlay(tmp_path / "route.gpx")["features"]]
    assert kinds.count("LineString") == 2 and kinds.count("Point") == 3

    (tmp_path / "box.kml").write_text(
        '<kml xmlns="http://www.opengis.net/kml/2.2"><Document><Placemark><name>Box</name><Polygon><outerBoundaryIs>'
        '<LinearRing><coordinates>-80,25,0 -79,25,0 -79,26,0 -80,25,0</coordinates></LinearRing></outerBoundaryIs>'
        '</Polygon></Placemark><Placemark><name>P</name><Point><coordinates>-79.5,25.5</coordinates></Point></Placemark>'
        '</Document></kml>')
    kinds = [f["geometry"]["type"] for f in read_overlay(tmp_path / "box.kml")["features"]]
    assert kinds == ["Polygon", "Point"]


def test_overlay_endpoints(settings_factory):
    s = settings_factory()
    s.overlays_folder.mkdir(parents=True)
    (s.overlays_folder / "Cruise_stations.csv").write_text("name,lat,lon\nS1,25.5,-79.9\n")
    (s.overlays_folder / "broken.csv").write_text("no coordinates here\nx\n")
    (s.overlays_folder / "notes.txt").write_text("ignored")
    app, _ = create_app(s, start=False, with_ui=False)
    c = TestClient(app)
    layers = {o["file"]: o for o in c.get("/api/map/config").json()["overlays"]}
    assert set(layers) == {"Cruise_stations.csv", "broken.csv"}
    assert layers["Cruise_stations.csv"]["points"] == 1 and layers["Cruise_stations.csv"]["name"] == "Cruise stations"
    assert layers["broken.csv"]["error"]
    gj = c.get(layers["Cruise_stations.csv"]["url"]).json()
    assert gj["features"][0]["properties"]["name"] == "S1"
    assert c.get("/api/overlays/broken-csv").status_code == 404
    health = {f["file"]: f for f in c.get("/api/health").json()["overlays"]["files"]}
    assert health["Cruise_stations.csv"]["points"] == 1 and health["broken.csv"]["error"]


def test_overlay_registry_rereads_changed_file(tmp_path):
    reg = OverlayRegistry(tmp_path)
    p = tmp_path / "s.csv"
    p.write_text("name,lat,lon\nA,25,-80\n")
    assert reg.layers()[0]["points"] == 1
    p.write_text("name,lat,lon\nA,25,-80\nB,25.1,-80.1\n")
    os.utime(p, ns=(time.time_ns(), time.time_ns() + 5_000_000_000))
    assert reg.layers()[0]["points"] == 2
