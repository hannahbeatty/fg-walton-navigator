import io
import os
import sys
from pathlib import Path

import numpy as np
import pytest
from fastapi.testclient import TestClient
from PIL import Image

from bonsai.nav.store import NavBatch
from bonsai.readers import adcp
from bonsai.server import create_app
from bonsai.tiles import MBTilesWriter, lonlat_to_tile, tile_bounds

ROOT = Path(__file__).resolve().parents[1]


def _png(color=(10, 20, 30)):
    buf = io.BytesIO()
    Image.new("RGB", (256, 256), color).save(buf, "PNG")
    return buf.getvalue()


@pytest.fixture
def client(settings_factory):
    s = settings_factory()
    s.tiles_folder.mkdir()
    w = MBTilesWriter(s.tiles_folder / "test_layer.mbtiles",
                      {"name": "Test layer", "format": "png", "minzoom": "3", "maxzoom": "3", "type": "baselayer"})
    w.put(3, 2, 3, _png())
    w.close()
    app, svc = create_app(s, start=False, with_ui=False)
    svc.store.ingest(NavBatch(positions=[(t, 25 + t * 1e-5, -80.0, 8.0, 0.0, 2, 0.8, 20) for t in range(100)],
                              headings={"PASHR": [(99, 1.5)]}))
    return TestClient(app), svc


def test_latest(client):
    c, _ = client
    d = c.get("/api/nav/latest").json()
    assert d["has_fix"] and d["seq"] == 100 and d["heading"] == 1.5 and d["sog"] == 8.0
    assert d["time"].startswith("1970-01-01T00:01:39")


def test_track(client):
    c, _ = client
    d = c.get("/api/nav/track").json()
    assert d["seq"] == 100 and len(d["points"]) == 100
    d = c.get("/api/nav/track?after_seq=97").json()
    assert len(d["points"]) == 3 and not d["reset"]
    assert c.get("/api/nav/track?after_seq=-1").status_code == 422


def test_tiles(client):
    c, _ = client
    cfg = c.get("/api/map/config").json()
    assert [l["name"] for l in cfg["layers"]] == ["Test layer"]
    r = c.get("/tiles/test_layer/3/2/3.png")
    assert r.status_code == 200 and r.headers["content-type"] == "image/png"
    assert Image.open(io.BytesIO(r.content)).getpixel((0, 0)) == (10, 20, 30)
    r = c.get("/tiles/test_layer/3/1/1")                   # not in file -> transparent tile
    assert r.status_code == 200 and Image.open(io.BytesIO(r.content)).mode == "RGBA"
    assert c.get("/tiles/nope/3/2/3").status_code == 404
    assert c.get("/tiles/test_layer/3/99/3").status_code == 404


def test_tile_file_replaceable_while_serving(client):
    c, svc = client
    assert c.get("/tiles/test_layer/3/2/3").status_code == 200
    folder = svc.settings.tiles_folder
    new = folder / "new.building.mbtiles"                 # building files are not served
    w = MBTilesWriter(new, {"name": "Test layer v2", "format": "png", "type": "baselayer"})
    w.put(3, 2, 3, _png((200, 0, 0)))
    w.close()
    assert [l["name"] for l in c.get("/api/map/config").json()["layers"]] == ["Test layer"]
    new.replace(folder / "test_layer.mbtiles")             # would fail on Windows if held open
    r = c.get("/tiles/test_layer/3/2/3")
    assert Image.open(io.BytesIO(r.content)).getpixel((0, 0)) == (200, 0, 0)


def test_map_page_and_static_assets_are_local(client):
    c, _ = client
    html = c.get("/map").text
    assert "https://" not in html                          # everything served locally (offline)
    for asset in ("/static/map.js", "/static/map.css", "/static/vendor/leaflet/leaflet.js",
                  "/static/vendor/leaflet/leaflet.css", "/static/data/coastline.geojson"):
        assert c.get(asset).status_code == 200, asset


def test_health(client):
    c, _ = client
    h = c.get("/api/health").json()
    assert h["status"] == "ok" and h["nav"]["seq"] == 100


def test_ui_builds(settings_factory):
    s = settings_factory()
    app, svc = create_app(s, start=False, with_ui=True)
    assert TestClient(app).get("/").status_code == 200


def test_tile_math_roundtrip():
    x, y = lonlat_to_tile(-80.16, 25.73, 10)
    lon0, lat0, lon1, lat1 = tile_bounds(10, x, y)
    assert lon0 <= -80.16 <= lon1 and lat0 <= 25.73 <= lat1


def test_adcp_grouping_and_fallback(tmp_path):
    for n in ("287_wh600_shallow.png", "287_os75bb_latcont.png", "287_os75nb_latcont.png",
              "288_os75bb_loncont.png", "notes.png", "287_os75nb_other.png"):
        (tmp_path / n).write_bytes(b"x")
    assert adcp.days(tmp_path) == [288, 287]
    prods = {p.slot: p for p in adcp.products_for_day(tmp_path, 287)}
    assert prods["surface"].instrument == "WH600"
    assert prods["latcont"].instrument == "OS75NB"           # nb preferred over bb
    assert prods["loncont"].path is None
    p288 = {p.slot: p for p in adcp.products_for_day(tmp_path, 288)}
    assert p288["loncont"].instrument == "OS75BB"            # bb fallback


def test_adcp_day_label(tmp_path):
    (tmp_path / "232_wh600_shallow.png").write_bytes(b"x")
    os.utime(tmp_path / "232_wh600_shallow.png", (1692662400, 1692662400))   # Aug 2023
    assert adcp.day_label(tmp_path, 232) == "Day 232 · 21 Aug"               # as printed on Gui's plots
    assert adcp.day_label(tmp_path, 5) == "Day 5"


def test_overzoom_from_parent_tile(client):
    """Zooming past a layer's stored tiles shows the scaled-up parent instead of a blank tile."""
    c, _ = client
    r = c.get("/tiles/test_layer/4/4/6")                    # child of the stored z3 tile (2, 3)
    img = Image.open(io.BytesIO(r.content)).convert("RGB")
    assert img.size == (256, 256) and img.getpixel((128, 128)) == (10, 20, 30)


# ── bathymetry ────────────────────────────────────────────────────────────────

def _synthetic_grid(tmp_path):
    """Land in the west with an enclosed lake, a shelf, then a deep slope to the east."""
    sys.path.insert(0, str(ROOT / "tools"))
    import prepare_maps
    lat = np.linspace(24, 27, 181)
    lon = np.linspace(-81, -78, 181)
    LON, LAT = np.meshgrid(lon, lat)
    elev = np.where(LON < -80.5, 5.0, -10 - 900 * (LON + 80.5)).astype(np.float32)
    elev[(abs(LAT - 25.5) < 0.1) & (abs(LON + 80.8) < 0.1)] = -4.0         # lake inside the land
    g = prepare_maps.make_grid("test", lat, lon, elev, 10, "synthetic")
    g.save(tmp_path / "grids" / "test.npz")
    return g


def test_sea_mask_and_depth_lookup(tmp_path):
    from bonsai.bathy import DepthService
    _synthetic_grid(tmp_path)
    svc = DepthService(tmp_path / "grids")
    assert svc.lookup(25.5, -80.8)["kind"] == "inland water"                # lake is not sea
    assert svc.lookup(25.0, -80.9)["kind"] == "land"
    sea = svc.lookup(25.0, -79.5)
    assert sea["kind"] == "sea" and 890 < sea["depth_m"] < 920
    assert svc.lookup(10.0, -60.0) is None                                  # outside every grid


def test_bathymetry_tile_colours(tmp_path):
    from bonsai import bathy
    g = _synthetic_grid(tmp_path)
    x, y = lonlat_to_tile(-79.0, 25.5, 8)
    img = Image.open(io.BytesIO(bathy.render_tile([g], 8, x, y))).convert("RGB")
    r, gg, b = img.getpixel((128, 128))
    assert b > r                                             # standard blue bathymetry
    assert bathy.render_tile([g], 8, *lonlat_to_tile(-60, 10, 8)) is None   # outside grid
    assert bathy.legend()[-1]["label"] == "Land"


def test_depth_endpoint(settings_factory):
    s = settings_factory()
    _synthetic_grid(s.tiles_folder)
    app, _ = create_app(s, start=False, with_ui=False)
    c = TestClient(app)
    assert c.get("/api/map/config").json()["has_depth"] is True
    import time
    first = c.get("/api/depth?lat=25.0&lon=-79.5").json()            # starts loading grids, never blocks
    assert first["kind"] in (None, "sea")
    for _ in range(100):
        d = c.get("/api/depth?lat=25.0&lon=-79.5").json()
        if d["kind"]:
            break
        time.sleep(0.05)
    assert d["kind"] == "sea"
    assert c.get("/api/depth?lat=95&lon=0").status_code == 422


def test_ruhans_graph_options():
    """Ruhan's five Graphical View options (same names), with per-sensor heading filtering."""
    from bonsai import plots
    assert list(plots.NAV_PLOTS)[:5] == ["Both Headings (Gyro + POSMV)", "Gyro Compass Only",
                                         "POSMV Navigation Only", "Vessel GPS Track",
                                         "GPS Accuracy (HDOP) vs Time"]
    t = np.arange(0, 600.0, 10)
    s = {"t": t, "lat": 25 + t * 1e-5, "lon": -80 + 0 * t, "sog": 8 + 0 * t, "cog": 90 + 0 * t,
         "quality": 2 + 0 * t, "hdop": 0.9 + 0 * t, "nsat": 12 + 0 * t,
         "headings": {"gyro": (t, 90 + 0 * t), "posmv": (t, 91 + 0 * t)}}
    for name, fn in plots.NAV_PLOTS.items():
        fig = fn(s, "last 1 hour")
        assert fig.axes, name
    labels = lambda fig: [l.get_label() for l in fig.axes[0].get_lines()]
    assert labels(plots.NAV_PLOTS["Gyro Compass Only"](s, "x")) == ["Gyro Compass (gyro)"]
    assert labels(plots.NAV_PLOTS["POSMV Navigation Only"](s, "x")) == ["POSMV Navigation (posmv)"]
    s["headings"] = {"PASHR": (t, 91 + 0 * t)}                   # NMEA logs: POS MV only, no gyro
    assert labels(plots.NAV_PLOTS["POSMV Navigation Only"](s, "x")) == ["POSMV Navigation (PASHR)"]
    msg = plots.NAV_PLOTS["Gyro Compass Only"](s, "x").axes[0].texts[0].get_text()
    assert "No Gyro Compass heading" in msg and "PASHR" in msg


def test_updates_bypass_browser_cache(client):
    """Rebuilt tiles and updated map code must not be hidden by the browser cache."""
    c, _ = client
    html = c.get("/map").text
    assert "__V__" not in html and "/static/map.js?v=" in html and "/static/map.css?v=" in html
    url = c.get("/api/map/config").json()["layers"][0]["url"]
    assert "?v=" in url
    tile = url.replace("{z}", "3").replace("{x}", "2").replace("{y}", "3")
    assert c.get(tile).status_code == 200                     # the version query is ignored by the server
