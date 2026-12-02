"""
NavStore: the single in-memory source of truth for vessel navigation.

A background thread polls a ``NavSource`` (NMEA .dat logs or UHDAS bins),
quality-gates the fixes, and appends them to compact column buffers.  The web
map, the Gradio plots and the health endpoint all read from here, so files are
parsed exactly once no matter how many crew members have the app open.
"""
from __future__ import annotations

import bisect
import logging
import math
import threading
import time
from array import array
from collections import Counter, deque
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Protocol

import numpy as np

from .geo import M_PER_NM, bearing_deg, distance_m

log = logging.getLogger(__name__)
NAN = math.nan

POS_COLS = ("t", "lat", "lon", "sog", "cog", "quality", "hdop", "nsat")


# ── Interfaces ────────────────────────────────────────────────────────────────

@dataclass
class NavBatch:
    """New data produced by one poll of a NavSource. Times are UTC epoch seconds."""
    positions: list[tuple] | np.ndarray = field(default_factory=list)   # POS_COLS order
    headings: dict[str, list[tuple[float, float]] | np.ndarray] = field(default_factory=dict)
    attitude: list[tuple[float, float, float, float]] = field(default_factory=list)  # t, roll, pitch, heave
    # echosounder depth below the surface (m), per sentence type: DPT / DBS / DBT
    depths: dict[str, list[tuple[float, float]] | np.ndarray] = field(default_factory=dict)

    def __bool__(self) -> bool:
        return bool(len(self.positions) or len(self.attitude)
                    or any(len(v) for v in self.headings.values())
                    or any(len(v) for v in self.depths.values()))


class NavSource(Protocol):
    name: str

    def poll(self) -> NavBatch: ...

    def describe(self) -> dict: ...


# ── Storage ───────────────────────────────────────────────────────────────────

class ColumnBuffer:
    """Append-only float64 columns (array('d') = 8 bytes/value, no Python objects)."""

    def __init__(self, cols: tuple[str, ...]):
        self.cols = cols
        self.data = {c: array("d") for c in cols}

    def __len__(self) -> int:
        return len(self.data[self.cols[0]])

    def append(self, row: tuple) -> None:
        for c, v in zip(self.cols, row):
            self.data[c].append(NAN if v is None else float(v))

    def extend(self, block: np.ndarray) -> None:
        """Append rows of a 2-D float array whose columns match ``self.cols``."""
        for k, c in enumerate(self.cols):
            self.data[c].frombytes(np.ascontiguousarray(block[:, k], dtype=np.float64).tobytes())

    def last(self, col: str) -> float:
        a = self.data[col]
        return a[-1] if a else NAN

    def get(self, col: str, i: int) -> float:
        return self.data[col][i]

    def numpy(self, col: str, start: int = 0, stop: int | None = None, step: int = 1) -> np.ndarray:
        return np.array(self.data[col][start:stop:step], dtype=float)

    def index_at_or_after(self, t: float) -> int:
        return bisect.bisect_left(self.data["t"], t)


def _haversine_m(lat1, lon1, lat2, lon2) -> np.ndarray:
    p1, p2 = np.radians(lat1), np.radians(lat2)
    dl = np.radians(np.asarray(lon2) - np.asarray(lon1))
    a = np.sin((p2 - p1) / 2) ** 2 + np.cos(p1) * np.cos(p2) * np.sin(dl / 2) ** 2
    return 2 * 6_371_008.8 * np.arcsin(np.sqrt(np.clip(a, 0, 1)))


def _bearing(lat1, lon1, lat2, lon2) -> np.ndarray:
    p1, p2 = np.radians(lat1), np.radians(lat2)
    dl = np.radians(np.asarray(lon2) - np.asarray(lon1))
    x = np.sin(dl) * np.cos(p2)
    y = np.cos(p1) * np.sin(p2) - np.sin(p1) * np.cos(p2) * np.cos(dl)
    return (np.degrees(np.arctan2(x, y)) + 360.0) % 360.0


def _iso(t: float) -> str | None:
    if t is None or math.isnan(t):
        return None
    return datetime.fromtimestamp(t, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-4] + "Z"


def _num(v: float) -> float | None:
    return None if v is None or (isinstance(v, float) and math.isnan(v)) else round(float(v), 7)


# ── Store ─────────────────────────────────────────────────────────────────────

class NavStore:
    DERIVE_MIN_DT = 10.0          # seconds of baseline for derived SOG/COG
    JUMP_RECOVERY = 30            # accept after this many consecutive jump rejections

    def __init__(self, source: NavSource, settings):
        self.source = source
        self.settings = settings
        self.track = ColumnBuffer(POS_COLS)
        self.headings: dict[str, ColumnBuffer] = {}
        self.attitude: tuple[float, float, float, float] | None = None
        self.soundings: dict[str, tuple[float, float]] = {}   # type -> latest (t, depth m)
        self.version = 0
        self.rejected: Counter[str] = Counter()
        self.errors: deque[tuple[float, str]] = deque(maxlen=20)
        self.last_position_wall: float | None = None
        self.last_poll_wall: float | None = None
        self.started_wall = time.time()
        self.history_loaded_s: float | None = None
        self._consecutive_jumps = 0
        self._lock = threading.RLock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    # ── lifecycle ──
    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="nav-poller", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=5)
        close = getattr(self.source, "close", None)
        if close:
            close()                               # e.g. release the UDP port

    def _run(self) -> None:
        log.info("Nav poller started (%s)", self.source.name)
        while not self._stop.is_set():
            self.poll_once()
            self._stop.wait(self.settings.nav_poll_interval)

    def poll_once(self) -> None:
        try:
            batch = self.source.poll()
            if batch:
                self.ingest(batch)
            if self.history_loaded_s is None:
                self.history_loaded_s = time.time() - self.started_wall
                log.info("Nav history loaded: %d fixes in %.1f s", len(self.track), self.history_loaded_s)
        except Exception as exc:  # never let the poller die mid-cruise
            log.exception("Nav poll failed")
            self.errors.append((time.time(), f"{type(exc).__name__}: {exc}"))
        finally:
            self.last_poll_wall = time.time()

    # ── ingest ──
    def ingest(self, batch: NavBatch) -> None:
        s = self.settings
        with self._lock:
            added = 0
            if len(batch.positions) >= 64:
                added += self._ingest_bulk(batch.positions, s)
            else:
                for row in sorted(batch.positions, key=lambda r: r[0]):
                    if self._accept_position(row, s):
                        added += 1
            for name, rows in batch.headings.items():
                if not len(rows):
                    continue
                buf = self.headings.setdefault(name, ColumnBuffer(("t", "hdg")))
                h = np.array(rows, dtype=float).reshape(-1, 2)
                h = h[np.argsort(h[:, 0], kind="stable")]
                keep = np.isfinite(h[:, 0]) & np.isfinite(h[:, 1])
                keep[1:] &= np.diff(h[:, 0]) > 0
                if len(buf):
                    keep &= h[:, 0] > buf.last("t")
                h = h[keep]
                h[:, 1] %= 360.0
                buf.extend(h)
                added += len(h)
            for name, rows in batch.depths.items():
                d = np.array(rows, dtype=float).reshape(-1, 2)
                d = d[np.isfinite(d).all(axis=1)]
                if len(d):
                    newest = d[np.argmax(d[:, 0])]
                    if name not in self.soundings or newest[0] >= self.soundings[name][0]:
                        self.soundings[name] = (float(newest[0]), float(newest[1]))
                        added += 1
            if batch.attitude:
                latest = max(batch.attitude, key=lambda r: r[0])
                if self.attitude is None or latest[0] >= self.attitude[0]:
                    self.attitude = latest
                    added += 1
            if added:
                self.version += 1
                if len(batch.positions):
                    self.last_position_wall = time.time()

    def _ingest_bulk(self, rows: list[tuple], s) -> int:
        """Vectorised equivalent of _accept_position for big batches (startup, catch-up).

        Falls back to the row-by-row path if the batch contains position jumps,
        because jump rejection depends on the previously *accepted* fix.
        """
        a = np.array(rows, dtype=float).reshape(-1, len(POS_COLS))
        a = a[np.argsort(a[:, 0], kind="stable")]
        tr = self.track
        last_t = tr.last("t")

        # duplicate / out-of-order times (within the batch and vs the store)
        keep = np.isfinite(a[:, 0])
        if not math.isnan(last_t):
            keep &= a[:, 0] > last_t
        dup = np.zeros(len(a), bool)
        dup[1:] = np.diff(a[:, 0]) <= 0
        keep &= ~dup
        self.rejected["duplicate_or_old"] += int((~keep).sum())
        a = a[keep]

        lat, lon, q, hdop = a[:, 1], a[:, 2], a[:, 5], a[:, 6]
        bad_range = ~((np.abs(lat) <= 90) & (np.abs(lon) <= 180)) | ((lat == 0) & (lon == 0))
        bad_q = ~bad_range & np.isfinite(q) & (q < s.min_fix_quality)
        bad_h = ~bad_range & ~bad_q & np.isfinite(hdop) & (hdop > s.max_hdop)
        self.rejected["out_of_range"] += int(bad_range.sum())
        self.rejected["fix_quality"] += int(bad_q.sum())
        self.rejected["hdop"] += int(bad_h.sum())
        a = a[~(bad_range | bad_q | bad_h)]
        if not len(a):
            return 0

        # jump check against the previous point (including the store's last fix)
        prev_t = np.concatenate(([tr.last("t")], a[:-1, 0])) if len(tr) else np.concatenate(([np.nan], a[:-1, 0]))
        prev_lat = np.concatenate(([tr.last("lat")], a[:-1, 1])) if len(tr) else np.concatenate(([np.nan], a[:-1, 1]))
        prev_lon = np.concatenate(([tr.last("lon")], a[:-1, 2])) if len(tr) else np.concatenate(([np.nan], a[:-1, 2]))
        with np.errstate(invalid="ignore", divide="ignore"):
            spd = _haversine_m(prev_lat, prev_lon, a[:, 1], a[:, 2]) / M_PER_NM / ((a[:, 0] - prev_t) / 3600.0)
        if np.nanmax(spd, initial=0.0) > s.max_speed_kn:
            return sum(self._accept_position(tuple(r), s) for r in a)
        self._consecutive_jumps = 0

        # derive missing SOG/COG from a fix >= DERIVE_MIN_DT seconds earlier
        need = ~np.isfinite(a[:, 3]) | ~np.isfinite(a[:, 4])
        if need.any():
            n_prev = min(len(tr), 120)
            ref_t = np.concatenate((tr.numpy("t", len(tr) - n_prev), a[:, 0]))
            ref_lat = np.concatenate((tr.numpy("lat", len(tr) - n_prev), a[:, 1]))
            ref_lon = np.concatenate((tr.numpy("lon", len(tr) - n_prev), a[:, 2]))
            # newest reference >= DERIVE_MIN_DT back, else the oldest available (as in the row path)
            j = np.searchsorted(ref_t, a[:, 0] - self.DERIVE_MIN_DT, side="right") - 1
            jj = np.clip(j, 0, None)
            dt = a[:, 0] - ref_t[jj]
            ok = need & (dt >= self.DERIVE_MIN_DT / 2)
            d = _haversine_m(ref_lat[jj], ref_lon[jj], a[:, 1], a[:, 2])
            with np.errstate(invalid="ignore", divide="ignore"):
                sog = d / M_PER_NM / (dt / 3600.0)
            brg = _bearing(ref_lat[jj], ref_lon[jj], a[:, 1], a[:, 2])
            fill_s = ok & ~np.isfinite(a[:, 3])
            fill_c = ok & ~np.isfinite(a[:, 4]) & (d > 2.0)
            a[fill_s, 3] = sog[fill_s]
            a[fill_c, 4] = brg[fill_c]

        tr.extend(a)
        return len(a)

    def _accept_position(self, row: tuple, s) -> bool:
        t, lat, lon, sog, cog, quality, hdop, nsat = (NAN if v is None else float(v) for v in row)
        tr = self.track
        last_t = tr.last("t")
        if math.isnan(t) or (not math.isnan(last_t) and t <= last_t):
            self.rejected["duplicate_or_old"] += 1
            return False
        if not (-90 <= lat <= 90 and -180 <= lon <= 180) or (lat == 0 and lon == 0):
            self.rejected["out_of_range"] += 1
            return False
        if not math.isnan(quality) and quality < s.min_fix_quality:
            self.rejected["fix_quality"] += 1
            return False
        if not math.isnan(hdop) and hdop > s.max_hdop:
            self.rejected["hdop"] += 1
            return False

        n = len(tr)
        if n:
            plat, plon = tr.last("lat"), tr.last("lon")
            dt = t - last_t
            speed_kn = distance_m(plat, plon, lat, lon) / M_PER_NM / (dt / 3600.0)
            if speed_kn > s.max_speed_kn:
                self._consecutive_jumps += 1
                if self._consecutive_jumps < self.JUMP_RECOVERY:
                    self.rejected["position_jump"] += 1
                    return False
                log.warning("Accepting position after %d consecutive jumps (new reference)",
                            self._consecutive_jumps)
        self._consecutive_jumps = 0

        if (math.isnan(sog) or math.isnan(cog)) and n:
            # derive from a point >= DERIVE_MIN_DT seconds back
            j = n - 1
            lo = max(0, n - 120)
            while j > lo and t - tr.get("t", j) < self.DERIVE_MIN_DT:
                j -= 1
            dt = t - tr.get("t", j)
            if dt >= self.DERIVE_MIN_DT / 2:
                rlat, rlon = tr.get("lat", j), tr.get("lon", j)
                d = distance_m(rlat, rlon, lat, lon)
                if math.isnan(sog):
                    sog = d / M_PER_NM / (dt / 3600.0)
                if math.isnan(cog) and d > 2.0:
                    cog = bearing_deg(rlat, rlon, lat, lon)
        tr.append((t, lat, lon, sog, cog, quality, hdop, nsat))
        return True

    # ── queries ──
    @property
    def seq(self) -> int:
        return len(self.track)

    def _current_heading(self, ref_t: float) -> tuple[float, str | None, float]:
        candidates = list(self.settings.heading_priority) + sorted(self.headings)
        seen = set()
        fallback = (NAN, None, NAN)
        for name in candidates:
            if name in seen or name not in self.headings:
                continue
            seen.add(name)
            buf = self.headings[name]
            if not len(buf):
                continue
            ht, hv = buf.last("t"), buf.last("hdg")
            if math.isnan(ref_t) or abs(ref_t - ht) <= 60:
                return hv, name, ht
            if fallback[1] is None:
                fallback = (hv, name, ht)
        return fallback

    def latest(self) -> dict:
        now = time.time()
        with self._lock:
            tr = self.track
            n = len(tr)
            last = {c: tr.last(c) for c in POS_COLS} if n else {c: NAN for c in POS_COLS}
            hdg, hdg_src, hdg_t = self._current_heading(last["t"])
            att = self.attitude
            snd_src = next((k for k in ("DPT", "DBS", "DBT") if k in self.soundings),
                           next(iter(self.soundings), None))
            snd = self.soundings.get(snd_src) if snd_src else None
            pos_age = None if self.last_position_wall is None else now - self.last_position_wall
            out = {
                "seq": n,
                "version": self.version,
                "has_fix": n > 0,
                "time": _iso(last["t"]),
                "epoch": _num(last["t"]),
                "lat": _num(last["lat"]),
                "lon": _num(last["lon"]),
                "sog": _num(last["sog"]),
                "cog": _num(last["cog"]),
                "quality": _num(last["quality"]),
                "hdop": _num(last["hdop"]),
                "nsat": _num(last["nsat"]),
                "heading": _num(hdg),
                "heading_source": hdg_src,
                "heading_time": _iso(hdg_t),
                "roll": _num(att[1]) if att else None,
                "pitch": _num(att[2]) if att else None,
                "heave": _num(att[3]) if att else None,
                "sounder_depth_m": round(snd[1], 1) if snd else None,
                "sounder_source": snd_src,
                "sounder_epoch": _num(snd[0]) if snd else None,
                "data_age_s": None if pos_age is None else round(pos_age, 1),
                "stale": pos_age is None or pos_age > self.settings.stale_after_s,
                "loading": self.history_loaded_s is None,
                "track_start": _iso(tr.get("t", 0)) if n else None,
                "rejected": dict(self.rejected),
                "source": self.source.describe(),
                "last_error": self.errors[-1][1] if self.errors else None,
            }
        return out

    def track_points(self, after_seq: int | None = None, hours: float | None = None,
                     max_points: int | None = None) -> dict:
        """Points as [lat, lon, epoch] lists.

        ``after_seq`` -> only points appended since that sequence number (incremental).
        otherwise   -> the last ``hours`` (or everything), decimated to ``max_points``.
        """
        max_points = max_points or self.settings.track_max_points
        with self._lock:
            tr = self.track
            n = len(tr)
            reset = True
            if after_seq is not None and 0 <= after_seq <= n and n - after_seq <= max_points:
                start, step, reset = after_seq, 1, False
            else:
                start = 0
                if hours and n:
                    start = tr.index_at_or_after(tr.last("t") - hours * 3600.0)
                step = max(1, math.ceil((n - start) / max_points))
            lat = tr.data["lat"][start:n:step]
            lon = tr.data["lon"][start:n:step]
            t = tr.data["t"][start:n:step]
            pts = [[round(a, 6), round(b, 6), round(c, 1)] for a, b, c in zip(lat, lon, t)]
            # always include the newest point exactly
            if step > 1 and n and (n - 1 - start) % step:
                pts.append([round(tr.last("lat"), 6), round(tr.last("lon"), 6), round(tr.last("t"), 1)])
        return {"seq": n, "reset": reset, "points": pts}

    def series(self, hours: float | None = None, max_points: int = 20000) -> dict:
        """Numpy copies of the track (and headings) for plotting."""
        with self._lock:
            tr = self.track
            n = len(tr)
            start = 0
            if hours and n:
                start = tr.index_at_or_after(tr.last("t") - hours * 3600.0)
            step = max(1, math.ceil((n - start) / max_points)) if n else 1
            out = {c: tr.numpy(c, start, n, step) for c in POS_COLS}
            t0 = out["t"][0] if len(out["t"]) else None
            heads = {}
            for name, buf in self.headings.items():
                m = len(buf)
                hs = buf.index_at_or_after(t0) if t0 is not None else 0
                hstep = max(1, math.ceil((m - hs) / max_points)) if m else 1
                heads[name] = (buf.numpy("t", hs, m, hstep), buf.numpy("hdg", hs, m, hstep))
            out["headings"] = heads
            out["version"] = self.version
        return out
