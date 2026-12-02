"""NavSource backed by UHDAS .gbin (position) and .hbin (heading) files."""
from __future__ import annotations

import logging
import math
from pathlib import Path

import numpy as np

from ..readers.filecache import FileCache
from ..readers.uhdas import TIME_COLUMNS, BinData, list_bin_files, read_bin
from .store import NavBatch

log = logging.getLogger(__name__)
NAN = math.nan


class UhdasNavSource:
    name = "UHDAS gbin/hbin"

    def __init__(self, gbin_folder: Path, hbin_folder: Path,
                 gbin_columns: tuple[str, ...], hbin_columns: tuple[str, ...]):
        self.gbin_folder = Path(gbin_folder)
        self.hbin_folder = Path(hbin_folder)
        self._gcache = FileCache(lambda p: read_bin(p, gbin_columns))
        self._hcache = FileCache(lambda p: read_bin(p, hbin_columns))
        self._last_pos_t = -math.inf
        self._last_head_t: dict[str, float] = {}
        self._gfiles: list[Path] = []
        self._hfiles: list[Path] = []
        self.columns_seen: dict[str, tuple[str, ...]] = {}

    def poll(self) -> NavBatch:
        batch = NavBatch()
        self._gfiles = list_bin_files(self.gbin_folder, ".gbin")
        for p in self._gfiles:
            if not self._gcache.changed(p):
                continue                  # already ingested this exact file version
            d: BinData | None = self._gcache.get(p)
            if d is None:
                continue
            self.columns_seen["gbin"] = d.columns
            batch.positions.extend(self._positions(d))
        self._gcache.prune(set(self._gfiles))

        self._hfiles = list_bin_files(self.hbin_folder, ".hbin")
        for p in self._hfiles:
            if not self._hcache.changed(p):
                continue
            d = self._hcache.get(p)
            if d is None:
                continue
            self.columns_seen["hbin"] = d.columns
            t = d.epoch()
            for name in d.columns:
                if name.lower() in TIME_COLUMNS:
                    continue
                vals = d.col(name)
                last = self._last_head_t.get(name, -math.inf)
                mask = (t > last) & np.isfinite(vals)
                if mask.any():
                    batch.headings.setdefault(name, []).extend(zip(t[mask].tolist(), vals[mask].tolist()))
                    self._last_head_t[name] = float(t[mask][-1])
        self._hcache.prune(set(self._hfiles))
        return batch

    def _positions(self, d: BinData) -> list[tuple]:
        t = d.epoch()
        lat, lon = d.col("lat"), d.col("lon")
        if lat is None or lon is None:
            log.error("%s has no lat/lon columns (columns=%s)", d.path.name, d.columns)
            return []
        lon = np.where(lon > 180, lon - 360, lon)
        n = len(t)
        nan = np.full(n, NAN)
        quality = d.col("quality") if d.col("quality") is not None else nan
        hdop = d.col("hdop") if d.col("hdop") is not None else nan
        nsat = d.col("nsat") if d.col("nsat") is not None else nan
        mask = (t > self._last_pos_t) & np.isfinite(lat) & np.isfinite(lon)
        if not mask.any():
            return []
        self._last_pos_t = float(t[mask][-1])
        return list(zip(t[mask].tolist(), lat[mask].tolist(), lon[mask].tolist(),
                        nan[mask].tolist(), nan[mask].tolist(),
                        quality[mask].tolist(), hdop[mask].tolist(), nsat[mask].tolist()))

    def describe(self) -> dict:
        return {
            "type": self.name,
            "gbin_folder": str(self.gbin_folder),
            "hbin_folder": str(self.hbin_folder),
            "folder_exists": self.gbin_folder.is_dir(),
            "gbin_files": len(self._gfiles),
            "hbin_files": len(self._hfiles),
            "newest_file": self._gfiles[-1].name if self._gfiles else None,
            "columns": {k: list(v) for k, v in self.columns_seen.items()},
        }
