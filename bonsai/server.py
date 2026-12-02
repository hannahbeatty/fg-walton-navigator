"""
HTTP server: FastAPI for the map + JSON API, Gradio mounted at "/" for the tabs.

    /                 Gradio app (Home, Live Map, Graphical View, CTD, ADCP)
    /map              full-screen offline Leaflet map (also embedded in the Live Map tab)
    /api/nav/latest   latest fix, heading, attitude, data age   (JSON)
    /api/nav/track    vessel track, full or incremental          (JSON)
    /api/map/config   map settings, tile layers, depth legend    (JSON)
    /api/depth        depth at ?lat=&lon= from the offline grids (JSON)
    /api/contours/{z}/{x}/{y}   depth contour lines for one map tile (JSON vectors)
    /api/overlays     station plans / waypoints from the overlays folder
    /api/overlays/{id}           one overlay as GeoJSON
    /api/health       health of every data stream                (JSON)
    /tiles/{layer}/{z}/{x}/{y}   tiles from tiles/*.mbtiles
    /static/...       Leaflet, map code, offline coastline
"""
from __future__ import annotations

import logging
import os
import time
from dataclasses import dataclass
from pathlib import Path

os.environ.setdefault("GRADIO_ANALYTICS_ENABLED", "False")   # no phoning home at sea

from fastapi import FastAPI, HTTPException, Query, Response  # noqa: E402
from fastapi.middleware.gzip import GZipMiddleware  # noqa: E402
from fastapi.responses import HTMLResponse, JSONResponse  # noqa: E402
from fastapi.staticfiles import StaticFiles  # noqa: E402

from . import bathy  # noqa: E402
from .config import Settings  # noqa: E402
from .nav import NavStore, make_store  # noqa: E402
from .overlays import OverlayRegistry  # noqa: E402
from .readers import adcp, ctd  # noqa: E402
from .tiles import TileRegistry  # noqa: E402

log = logging.getLogger(__name__)
STATIC = Path(__file__).parent / "static"
NO_CACHE = {"Cache-Control": "no-store"}


@dataclass
class Services:
    settings: Settings
    store: NavStore
    tiles: TileRegistry
    depth: bathy.DepthService
    overlays: OverlayRegistry
    started: float


def health(svc: Services) -> dict:
    s = svc.settings
    nav = svc.store.latest()
    return {
        "status": "ok" if nav["has_fix"] and not nav["stale"] else ("loading" if nav["loading"] else "degraded"),
        "uptime_s": round(time.time() - svc.started),
        "version": __import__("bonsai").__version__,
        "config_file": str(s.config_file) if s.config_file else None,
        "nav": {k: nav[k] for k in ("has_fix", "stale", "loading", "time", "data_age_s", "seq",
                                    "heading_source", "rejected", "last_error", "source")},
        "ctd": {"folder": str(s.ctd_folder), "exists": s.ctd_folder.is_dir(),
                "casts": len(ctd.list_casts(s.ctd_folder))},
        "adcp": {"folder": str(s.adcp_folder), "exists": s.adcp_folder.is_dir(),
                 "days": adcp.days(s.adcp_folder)[:5]},
        "tiles": {"folder": str(s.tiles_folder), "layers": [l["name"] for l in svc.tiles.layers()]},
        "overlays": {"folder": str(s.overlays_folder),
                     "files": [{k: o[k] for k in ("file", "points", "lines", "error")} for o in svc.overlays.layers()]},
    }


def build_api(svc: Services) -> FastAPI:
    api = FastAPI(title="Bonsai API", docs_url=None, redoc_url=None, openapi_url=None)
    api.add_middleware(GZipMiddleware, minimum_size=1024)
    s = svc.settings

    @api.get("/nav/latest")
    def nav_latest():
        return JSONResponse(svc.store.latest(), headers=NO_CACHE)

    @api.get("/nav/track")
    def nav_track(after_seq: int | None = Query(None, ge=0),
                  hours: float | None = Query(None, gt=0),
                  max_points: int | None = Query(None, gt=0, le=200_000)):
        return JSONResponse(svc.store.track_points(after_seq, hours, max_points), headers=NO_CACHE)

    @api.get("/map/config")
    def map_config():
        return JSONResponse({
            "vessel_name": s.vessel_name,
            "center": list(s.map_center),
            "zoom": s.map_zoom,
            "region_bbox": list(s.region_bbox),
            "stale_after_s": s.stale_after_s,
            "poll_ms": max(250, int(s.nav_poll_interval * 1000)),
            "layers": svc.tiles.layers(),
            "depth_legend": bathy.legend(),
            "has_depth": svc.depth.available(),
            # vector depth contours, drawn by the server from the depth grids
            "contours": {"url": "/api/contours/{z}/{x}/{y}?v=" + svc.depth.version(),
                         "min_zoom": bathy.DEFAULT_CONTOUR_ZOOM,
                         "levels": [int(d) for d in bathy._EDGES]} if svc.depth.available() else None,
            "overlays": svc.overlays.layers(),
        }, headers=NO_CACHE)

    @api.get("/depth")
    def depth(lat: float = Query(..., ge=-90, le=90), lon: float = Query(..., ge=-180, le=180)):
        # never block a page request on loading the grids: the first hover starts loading them
        return JSONResponse(svc.depth.lookup(lat, lon, wait=False) or {"kind": None})

    @api.get("/contours/{z}/{x}/{y}")
    def contours(z: int, x: int, y: int):
        if not (0 <= z <= 22 and 0 <= x < (1 << z) and 0 <= y < (1 << z)):
            raise HTTPException(404)
        data = svc.depth.contours(z, x, y) if z >= bathy.DEFAULT_CONTOUR_ZOOM else None
        # URLs carry ?v=<grid version>, so a day of browser caching is safe
        return JSONResponse(data or {"lines": []}, headers={"Cache-Control": "public, max-age=86400"})

    @api.get("/overlays")
    def overlay_list():
        return JSONResponse(svc.overlays.layers(), headers=NO_CACHE)

    @api.get("/overlays/{layer_id}")
    def overlay(layer_id: str):
        data = svc.overlays.geojson(layer_id)
        if data is None:
            raise HTTPException(404, f"no readable overlay {layer_id!r}")
        return JSONResponse(data, headers={"Cache-Control": "public, max-age=86400"})

    @api.get("/health")
    def api_health():
        return JSONResponse(health(svc), headers=NO_CACHE)

    return api


def create_app(settings: Settings, start: bool = True, with_ui: bool = True) -> tuple[FastAPI, Services]:
    depth = bathy.DepthService(settings.tiles_folder / "grids")
    # bathymetry tiles past the stored zoom are drawn from the depth grids on request
    tiles = TileRegistry(settings.tiles_folder, renderers={"bathymetry": depth.render})
    svc = Services(settings=settings, store=make_store(settings), tiles=tiles, depth=depth,
                   overlays=OverlayRegistry(settings.overlays_folder), started=time.time())
    app = FastAPI(title="Bonsai", docs_url=None, redoc_url=None, openapi_url=None)
    app.state.services = svc

    app.mount("/api", build_api(svc))
    app.mount("/static", StaticFiles(directory=STATIC), name="static")

    @app.get("/map", include_in_schema=False)
    def map_page():
        # stamp map.js/css URLs with their mtime: updated code reaches browsers without a hard refresh
        version = max(int((STATIC / f).stat().st_mtime) for f in ("map.js", "map.css"))
        html = (STATIC / "map.html").read_text(encoding="utf-8").replace("__V__", str(version))
        return HTMLResponse(html, headers=NO_CACHE)

    @app.get("/tiles/{layer}/{z}/{x}/{y}", include_in_schema=False)
    def tile(layer: str, z: int, x: int, y: str):
        try:
            yi = int(y.split(".")[0])
        except ValueError:
            raise HTTPException(404)
        if not (0 <= z <= 24 and 0 <= x < (1 << z) and 0 <= yi < (1 << z)):
            raise HTTPException(404)
        found = svc.tiles.tile(layer, z, x, yi)
        if found is None:
            raise HTTPException(404, f"unknown layer {layer!r}")
        data, mime = found
        return Response(data, media_type=mime, headers={"Cache-Control": "public, max-age=86400"})

    if with_ui:
        import gradio as gr

        from .ui import CSS, THEME, build_ui
        blocks = build_ui(svc)
        app = gr.mount_gradio_app(
            app, blocks, path="/",
            allowed_paths=[str(settings.adcp_folder)],
            theme=THEME, css=CSS, footer_links=[],
            favicon_path=str(STATIC / "favicon.svg"),
        )
        app.state.services = svc

    if start:
        svc.store.start()
    return app, svc
