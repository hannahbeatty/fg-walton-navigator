"""
NavSource for the ship's LabVIEW NMEA loggers.

Each "<YYYYMMDOYHH><Location> GPS<TYPE> String.dat" file holds a 6-hour block at
~1 Hz.  Line 1 is instrument metadata, line 2 the column header, then rows of::

    MM/DD/YYYY <TAB> HH:MM:SS.fff <TAB> $..NMEA sentence*CS

Files are read by byte offset: each poll parses only the bytes added since the
last poll, so it works whether the logger appends to the current file or drops
whole files into the folder.  A cold start reads everything once (5 days of
1 Hz logs take about 8 s).

Timestamps
    The sentence's own UTC time-of-day is combined with the logger's computer
    date (rolled +/-1 day across midnight), so they are true GPS time even if
    the logging PC's clock is in local time.  Sentences without a time field
    (HDT, THS) use the computer time.
"""
from __future__ import annotations

import logging
import math
from calendar import timegm
from collections import Counter
from dataclasses import dataclass
from pathlib import Path

import numpy as np

from . import nmea
from .store import NavBatch

log = logging.getLogger(__name__)
NAN = math.nan

# Columns stored per sentence type (first is always time).
RECORD_FIELDS: dict[str, tuple[str, ...]] = {
    "RMC": ("t", "lat", "lon", "sog", "cog"),
    "GGA": ("t", "lat", "lon", "quality", "hdop", "nsat"),
    "PASHR": ("t", "heading", "roll", "pitch", "heave"),
    "HDT": ("t", "heading"),
    "THS": ("t", "heading"),
    "DPT": ("t", "depth"),
    "DBS": ("t", "depth"),
    "DBT": ("t", "depth"),
}


# ── Parsing ───────────────────────────────────────────────────────────────────

def _epoch(day_cache: dict, date_s: str, time_s: str, sentence_tod: float) -> float:
    day = day_cache.get(date_s)
    if day is None:
        mo, d, y = date_s.split("/")
        day = float(timegm((int(y), int(mo), int(d), 0, 0, 0)))
        day_cache[date_s] = day
    hh, mm, ss = time_s.split(":")
    comp_tod = int(hh) * 3600 + int(mm) * 60 + float(ss)
    if math.isnan(sentence_tod):
        return day + comp_tod
    diff = sentence_tod - comp_tod
    if diff > 43200:
        day -= 86400
    elif diff < -43200:
        day += 86400
    return day + sentence_tod


def parse_chunk(path: str, offset: int, kind: str | None):
    """Parse complete lines of ``path`` from byte ``offset``.

    Returns (new_offset, kind, skip, {type: ndarray}, bad_lines).
    """
    try:
        with open(path, "rb") as fh:
            fh.seek(offset)
            chunk = fh.read()
    except OSError:
        return offset, kind, False, {}, 0
    end = chunk.rfind(b"\n")
    if end < 0:
        return offset, kind, False, {}, 0        # wait for a complete line
    new_offset = offset + end + 1
    rows: dict[str, list[tuple]] = {}
    bad = seen = unsupported = 0
    day_cache: dict[str, float] = {}
    for line in chunk[: end + 1].decode("latin-1").splitlines():
        if not line or not line[0].isdigit():
            continue                              # header lines
        parts = line.split("\t")
        if len(parts) < 3:
            bad += 1
            continue
        sentence = parts[2].strip()
        seen += 1
        typ = nmea.sentence_type(sentence)
        if kind is None and sentence[:1] in ("$", "!"):
            kind = typ
        if typ not in RECORD_FIELDS:
            unsupported += 1                      # e.g. VTG, PRDID: not needed
            # a whole file of unsupported sentences: stop reading it for good
            if offset == 0 and seen >= 50 and unsupported == seen:
                return new_offset, kind, True, {}, bad
            continue
        parsed = nmea.parse(sentence)
        if parsed is None:
            bad += 1
            continue
        typ, f = parsed
        try:
            t = _epoch(day_cache, parts[0].strip(), parts[1].strip(), f["tod"])
        except (ValueError, IndexError):
            bad += 1
            continue
        names = RECORD_FIELDS[typ]
        rows.setdefault(typ, []).append((t, *(f[n] for n in names[1:])))
    arrays = {k: np.array(v, dtype=float).reshape(-1, len(RECORD_FIELDS[k])) for k, v in rows.items()}
    return new_offset, kind, False, arrays, bad


# ── Source ────────────────────────────────────────────────────────────────────

@dataclass
class _FileState:
    path: Path
    offset: int = 0
    kind: str | None = None        # first sentence type seen in the file
    skip: bool = False             # unsupported sentence type (e.g. VTG)
    rows: int = 0


def _concat(parts: list[np.ndarray], width: int) -> np.ndarray:
    return np.concatenate(parts) if parts else np.empty((0, width))


class DatNavSource:
    name = "NMEA .dat logs"
    # A position (RMC) is shown together with the GGA of the same second (fix quality,
    # HDOP, satellites).  When files are read while the logger writes them, that GGA can
    # arrive a poll later, so the newest RMC rows wait for it, for up to this many
    # seconds of log time.  Without this, live fixes would skip the quality/HDOP checks.
    GGA_WAIT_S = 3.0

    def __init__(self, folder: Path):
        self.folder = Path(folder)
        self._files: dict[Path, _FileState] = {}
        self._pending_gga = np.empty((0, 4))      # t, quality, hdop, nsat (last ~5 min)
        self._held_rmc = np.empty((0, len(RECORD_FIELDS["RMC"])))   # newest RMC rows awaiting their GGA
        self._seen_rmc = False
        self._seen_gga = False
        self.sentence_counts: Counter[str] = Counter()
        self.bad_lines = 0

    def _discover(self) -> list[_FileState]:
        if self.folder.is_dir():
            for p in self.folder.rglob("*.dat"):
                if "string" in p.name.lower() and p not in self._files:
                    self._files[p] = _FileState(p)
        return sorted(self._files.values(), key=lambda s: s.path.name)

    def _read(self, st: _FileState) -> dict[str, np.ndarray]:
        try:
            size = st.path.stat().st_size
        except OSError:
            return {}
        if size < st.offset:                     # truncated / rewritten
            log.info("%s shrank; re-reading from start", st.path.name)
            st.offset, st.kind, st.skip = 0, None, False
        if size == st.offset:
            return {}
        st.offset, st.kind, st.skip, recs, bad = parse_chunk(str(st.path), st.offset, st.kind)
        self.bad_lines += bad
        return recs

    def poll(self) -> NavBatch:
        merged: dict[str, list[np.ndarray]] = {}
        for st in self._discover():
            if st.skip:
                continue
            for typ, arr in self._read(st).items():
                if len(arr):
                    st.rows += len(arr)
                    self.sentence_counts[typ] += len(arr)
                    merged.setdefault(typ, []).append(arr)

        cat = {k: _concat(v, len(RECORD_FIELDS[k])) for k, v in merged.items()}
        headings = {}
        attitude: list[tuple] = []
        for typ in ("PASHR", "HDT", "THS"):
            a = cat.get(typ)
            if a is not None and len(a):
                headings[typ] = a[:, :2]
                if typ == "PASHR":
                    last = a[np.argmax(a[:, 0])]
                    attitude = [(last[0], last[2], last[3], last[4])]
        depths = {typ: cat[typ][:, :2] for typ in nmea.DEPTH_TYPES if typ in cat and len(cat[typ])}
        positions = self._join_positions(cat.get("RMC"), cat.get("GGA"))
        return NavBatch(positions=positions, headings=headings, attitude=attitude, depths=depths)

    def _join_positions(self, rmc: np.ndarray | None, gga: np.ndarray | None) -> np.ndarray:
        """RMC supplies position/SOG/COG; GGA within 1 s adds quality/HDOP/sats.

        If the logs have no RMC at all, GGA alone supplies the positions.  The newest RMC
        rows are held back (GGA_WAIT_S) until their GGA has been read.
        """
        if gga is not None and len(gga):
            self._seen_gga = True
            pend = np.concatenate((self._pending_gga, gga[:, [0, 3, 4, 5]]))
            pend = pend[np.argsort(pend[:, 0], kind="stable")]
        else:
            pend = self._pending_gga
        if rmc is not None and len(rmc):
            self._seen_rmc = True

        if self._seen_rmc:
            rows = rmc if rmc is not None and len(rmc) else self._held_rmc[:0]
            if len(self._held_rmc):
                rows = np.concatenate((self._held_rmc, rows))
                rows = rows[np.argsort(rows[:, 0], kind="stable")]
            n = len(rows)
            extra = np.full((n, 3), NAN)
            matched = np.zeros(n, bool)
            if n and len(pend):
                gt = pend[:, 0]
                idx = np.clip(np.searchsorted(gt, rows[:, 0]), 1, len(gt) - 1) if len(gt) > 1 else np.zeros(n, int)
                left = np.clip(idx - 1, 0, len(gt) - 1)
                use_left = np.abs(gt[left] - rows[:, 0]) <= np.abs(gt[idx] - rows[:, 0])
                best = np.where(use_left, left, idx)
                matched = np.abs(gt[best] - rows[:, 0]) <= 1.0
                extra[matched] = pend[best[matched], 1:4]
            cut = n
            if n and self._seen_gga:
                newest_gga = pend[-1, 0] if len(pend) else -np.inf
                newest = max(newest_gga, rows[-1, 0])
                # wait while this second's GGA could still come: the GGA read so far is more
                # than half a second older (a same-epoch pair is ~0.05 s apart), and the row
                # isn't GGA_WAIT_S older than the newest data (GGA stream stopped)
                wait = (rows[:, 0] > newest_gga + 0.5) & (rows[:, 0] > newest - self.GGA_WAIT_S)
                if wait.any():
                    cut = int(np.argmax(wait))       # emit in time order: hold from the first waiting row
            out = np.column_stack((rows[:cut], extra[:cut])) if n else np.empty((0, 8))
            self._held_rmc = rows[cut:]
        else:
            if gga is None or not len(gga):
                out = np.empty((0, 8))
            else:
                n = len(gga)
                out = np.column_stack((gga[:, 0:3], np.full((n, 2), NAN), gga[:, 3:6]))

        if len(pend):
            pend = pend[pend[:, 0] > pend[-1, 0] - 300]
        self._pending_gga = pend
        return out

    def describe(self) -> dict:
        active = [s for s in self._files.values() if not s.skip and s.rows]
        return {
            "type": self.name,
            "folder": str(self.folder),
            "folder_exists": self.folder.is_dir(),
            "files_seen": len(self._files),
            "files_used": len(active),
            "newest_file": max((s.path.name for s in active), default=None),
            "sentences": dict(self.sentence_counts),
            "bad_lines": self.bad_lines,
        }
