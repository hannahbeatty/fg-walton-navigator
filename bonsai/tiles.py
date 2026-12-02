"""
Offline map tiles from MBTiles files (SQLite, the standard offline tile format).

Every ``*.mbtiles`` file in the tiles folder becomes a map layer.  Metadata
keys used: name, description, attribution, format, minzoom, maxzoom, bounds,
type ("baselayer" or "overlay").  Files are re-scanned when the folder changes,
so dropping a new chart pack in while the app runs just works.

A layer may hold detail areas at higher zoom than its overview area.  Where a
tile is missing, the nearest stored parent tile is scaled up instead, so the
overview never goes blank when zooming in outside a detail area.

A layer can also have a *renderer* (the bathymetry layer does): then a missing tile is
drawn on request at the zoom asked for, instead of being enlarged from a parent.  The
bathymetry file is stored only down to the zoom where its pixels match the depth data;
closer zooms are drawn from the depth grids, so coastlines and depth bands stay sharp.
"""
from __future__ import annotations

import io
import logging
import math
import re
import sqlite3
import threading
from dataclasses import dataclass
from pathlib import Path

log = logging.getLogger(__name__)

MIME = {"png": "image/png", "jpg": "image/jpeg", "jpeg": "image/jpeg", "webp": "image/webp"}
MAX_OVERZOOM = 6                  # scale a parent tile up by at most 2**6
RENDER_TO_ZOOM = 18               # layers with a renderer can be drawn down to this zoom


def _select(conn: sqlite3.Connection, z: int, x: int, y: int):
    return conn.execute("SELECT tile_data FROM tiles WHERE zoom_level=? AND tile_column=? AND tile_row=?",
                        (z, x, (1 << z) - 1 - y)).fetchone()   # MBTiles rows are TMS (origin bottom-left)


def _overzoom(data: bytes, k: int, x: int, y: int, fmt: str = "png") -> tuple[bytes, str]:
    """The part of an ancestor tile (k levels up) covering tile x/y, scaled to 256 px,
    re-encoded in the layer's own format (WebP stays WebP: ~6x less to send)."""
    from PIL import Image
    size = 256 >> k
    ox, oy = (x & ((1 << k) - 1)) * size, (y & ((1 << k) - 1)) * size
    img = Image.open(io.BytesIO(data)).crop((ox, oy, ox + size, oy + size)).resize((256, 256), Image.BICUBIC)
    buf = io.BytesIO()
    if fmt == "webp":
        img.save(buf, "WEBP", quality=88, method=4)
        return buf.getvalue(), MIME["webp"]
    if fmt in ("jpg", "jpeg") and img.mode == "RGB":
        img.save(buf, "JPEG", quality=88)
        return buf.getvalue(), MIME["jpg"]
    img.save(buf, "PNG")
    return buf.getvalue(), MIME["png"]


def _transparent_png() -> bytes:
    from PIL import Image
    buf = io.BytesIO()
    Image.new("RGBA", (256, 256), (0, 0, 0, 0)).save(buf, "PNG", optimize=True)
    return buf.getvalue()


EMPTY_TILE = _transparent_png()


@dataclass
class TileLayer:
    id: str
    path: Path
    name: str
    description: str
    attribution: str
    format: str
    minzoom: int
    maxzoom: int
    bounds: list[float] | None
    kind: str                     # "baselayer" | "overlay"
    render_to: int | None = None  # drawn on request down to this zoom (has a renderer)

    def info(self) -> dict:
        return {
            "id": self.id, "name": self.name, "description": self.description,
            "attribution": self.attribution, "format": self.format,
            "minzoom": self.minzoom, "maxzoom": self.maxzoom,
            "bounds": self.bounds, "type": self.kind, "render_to": self.render_to,
            # ?v= changes whenever the file is rebuilt, so browsers never show stale cached tiles
            "url": f"/tiles/{self.id}/{{z}}/{{x}}/{{y}}?v={self.path.stat().st_mtime_ns // 1_000_000_000}",
            "size_mb": round(self.path.stat().st_size / 1e6, 1) if self.path.exists() else None,
        }


class TileRegistry:
    """Layers = *.mbtiles in the folder.

    Files are opened per request and never held open, so a layer can be replaced
    or rebuilt while the app is running (Windows refuses to replace open files).
    """

    def __init__(self, folder: Path, renderers: dict | None = None):
        """``renderers``: {layer id: fn(z, x, y, fmt) -> bytes | None} for layers whose
        missing tiles can be drawn on request (e.g. bathymetry from the depth grids)."""
        self.folder = Path(folder)
        self.renderers = renderers or {}
        self._layers: dict[str, TileLayer] = {}
        self._sig: tuple | None = None
        self._lock = threading.Lock()

    def _files(self) -> list[Path]:
        if not self.folder.is_dir():
            return []
        return sorted(p for p in self.folder.glob("*.mbtiles") if not p.name.endswith(".building.mbtiles"))

    def _signature(self) -> tuple:
        out = []
        for p in self._files():
            try:
                out.append((p.name, p.stat().st_mtime_ns))
            except OSError:
                pass
        return tuple(out)

    @staticmethod
    def _connect(p: Path) -> sqlite3.Connection:
        return sqlite3.connect(f"file:{p.as_posix()}?mode=ro", uri=True)

    def refresh(self) -> None:
        sig = self._signature()
        if sig == self._sig:
            return
        layers = {}
        for p in self._files():
            try:
                layer = self._open(p)
                layers[layer.id] = layer
            except Exception as exc:
                log.warning("Skipping tile file %s: %s", p.name, exc)
        with self._lock:
            self._layers, self._sig = layers, sig
        log.info("Tile layers: %s", ", ".join(layers) or "none")

    def _open(self, p: Path) -> TileLayer:
        conn = self._connect(p)
        try:
            meta = dict(conn.execute("SELECT name, value FROM metadata").fetchall())
            zooms = conn.execute("SELECT MIN(zoom_level), MAX(zoom_level) FROM tiles").fetchone()
        finally:
            conn.close()
        layer_id = re.sub(r"[^a-z0-9_-]+", "-", p.stem.lower()).strip("-")
        bounds = None
        if meta.get("bounds"):
            try:
                bounds = [float(v) for v in meta["bounds"].split(",")]
            except ValueError:
                pass
        fmt = (meta.get("format") or "png").lower()
        return TileLayer(
            id=layer_id, path=p,
            name=meta.get("name") or p.stem,
            description=meta.get("description", ""),
            attribution=meta.get("attribution", ""),
            format=fmt,
            minzoom=int(meta.get("minzoom", zooms[0] if zooms[0] is not None else 0)),
            maxzoom=int(meta.get("maxzoom", zooms[1] if zooms[1] is not None else 0)),
            bounds=bounds,
            kind="overlay" if meta.get("type", "baselayer").lower() == "overlay" else "baselayer",
            render_to=RENDER_TO_ZOOM if layer_id in self.renderers else None,
        )

    def layers(self) -> list[dict]:
        self.refresh()
        return [l.info() for l in self._layers.values()]

    def tile(self, layer_id: str, z: int, x: int, y: int) -> tuple[bytes, str] | None:
        self.refresh()
        layer = self._layers.get(layer_id)
        if layer is None:
            return None
        try:
            conn = self._connect(layer.path)
        except sqlite3.Error:
            return None                             # file being replaced right now
        try:
            row = _select(conn, z, x, y)
            if row is not None:
                return bytes(row[0]), MIME.get(layer.format, "image/png")
        except sqlite3.Error:
            pass
        finally:
            conn.close()
        render = self.renderers.get(layer_id)
        if render is not None and z <= RENDER_TO_ZOOM:
            try:
                data = render(z, x, y, layer.format)
            except Exception:
                log.exception("Rendering %s tile %d/%d/%d failed", layer_id, z, x, y)
                data = None
            if data:
                return data, MIME.get(layer.format, "image/png")
        try:
            conn = self._connect(layer.path)
        except sqlite3.Error:
            return EMPTY_TILE, "image/png"
        try:
            for k in range(1, min(MAX_OVERZOOM, z - layer.minzoom) + 1):
                parent = _select(conn, z - k, x >> k, y >> k)
                if parent is not None:
                    return _overzoom(bytes(parent[0]), k, x, y, layer.format)
        except sqlite3.Error:
            pass
        finally:
            conn.close()
        return EMPTY_TILE, "image/png"


# ── Writing (used by the tile-building tools) ─────────────────────────────────

class MBTilesWriter:
    def __init__(self, path: Path, metadata: dict[str, str]):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        # callers serialise writes; allow use from download worker threads
        self.conn = sqlite3.connect(self.path, check_same_thread=False)
        self.conn.executescript("""
            CREATE TABLE IF NOT EXISTS metadata (name TEXT PRIMARY KEY, value TEXT);
            CREATE TABLE IF NOT EXISTS tiles (zoom_level INTEGER, tile_column INTEGER,
                                              tile_row INTEGER, tile_data BLOB);
            CREATE UNIQUE INDEX IF NOT EXISTS tile_index ON tiles (zoom_level, tile_column, tile_row);
        """)
        self.set_metadata(metadata)

    def set_metadata(self, metadata: dict[str, str]) -> None:
        self.conn.executemany("INSERT OR REPLACE INTO metadata VALUES (?, ?)",
                              [(k, str(v)) for k, v in metadata.items()])
        self.conn.commit()

    def has(self, z: int, x: int, y: int) -> bool:
        return self.conn.execute(
            "SELECT 1 FROM tiles WHERE zoom_level=? AND tile_column=? AND tile_row=?",
            (z, x, (1 << z) - 1 - y)).fetchone() is not None

    def put(self, z: int, x: int, y: int, data: bytes) -> None:
        self.conn.execute("INSERT OR REPLACE INTO tiles VALUES (?, ?, ?, ?)",
                          (z, x, (1 << z) - 1 - y, sqlite3.Binary(data)))

    def commit(self) -> None:
        self.conn.commit()

    def close(self) -> None:
        self.conn.commit()
        self.conn.close()


# ── Web-mercator tile math ────────────────────────────────────────────────────

def lonlat_to_tile(lon: float, lat: float, z: int) -> tuple[int, int]:
    lat = max(min(lat, 85.0511), -85.0511)
    n = 1 << z
    x = int((lon + 180.0) / 360.0 * n)
    y = int((1.0 - math.asinh(math.tan(math.radians(lat))) / math.pi) / 2.0 * n)
    return min(max(x, 0), n - 1), min(max(y, 0), n - 1)


def tile_bounds(z: int, x: int, y: int) -> tuple[float, float, float, float]:
    """(lon_min, lat_min, lon_max, lat_max) of a tile."""
    n = 1 << z

    def lat(yy: float) -> float:
        return math.degrees(math.atan(math.sinh(math.pi * (1 - 2 * yy / n))))

    return x / n * 360.0 - 180.0, lat(y + 1), (x + 1) / n * 360.0 - 180.0, lat(y)


def tiles_in_bbox(bbox: tuple[float, float, float, float], z: int):
    lon_min, lat_min, lon_max, lat_max = bbox
    x0, y0 = lonlat_to_tile(lon_min, lat_max, z)
    x1, y1 = lonlat_to_tile(lon_max, lat_min, z)
    for x in range(x0, x1 + 1):
        for y in range(y0, y1 + 1):
            yield x, y


def count_tiles(bbox, minzoom: int, maxzoom: int) -> int:
    total = 0
    for z in range(minzoom, maxzoom + 1):
        lon_min, lat_min, lon_max, lat_max = bbox
        x0, y0 = lonlat_to_tile(lon_min, lat_max, z)
        x1, y1 = lonlat_to_tile(lon_max, lat_min, z)
        total += (x1 - x0 + 1) * (y1 - y0 + 1)
    return total
