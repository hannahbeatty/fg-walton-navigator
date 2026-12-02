"""
NavSource for NMEA 0183 sentences broadcast on the ship network over UDP.

Many nav systems (and OpenRVDAS, chartplotter multiplexers, OpenCPN) send each
NMEA sentence as a UDP datagram to a port on the science network; 10110 is the
registered NMEA-0183 port.  Set in bonsai.toml::

    [navigation]
    nav_source = "udp"
    udp_port = 10110

How it works
    A listener thread receives the datagrams and RECORDS the useful sentences
    (position, heading, attitude, sounder depth) to files in ``udp_record_folder``,
    in exactly the format of the ship's LabVIEW logger files
    ("MM/DD/YYYY <TAB> HH:MM:SS.fff <TAB> sentence", one file per 6-hour block).
    The normal logger-file reader (``DatNavSource``) then reads that folder.  So:
      * there is one NMEA parser for every source,
      * the cruise track survives an app restart (the files are re-read),
      * a busy feed is thinned to ``udp_max_rate_hz`` per sentence type (default
        1 Hz, like the ship loggers) and AIS / unused sentences are not stored,
        which keeps the recording small (~10 MB/day for GGA+RMC+HDT at 1 Hz).

The computer clock (UTC) dates each sentence; the sentence's own UTC time of day
is used where it has one, as for the logger files.
"""
from __future__ import annotations

import logging
import socket
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

from . import nmea
from .dat_source import RECORD_FIELDS, DatNavSource
from .store import NavBatch

log = logging.getLogger(__name__)


class UdpNavSource:
    name = "NMEA over UDP"

    def __init__(self, port: int, bind: str, folder: Path, max_rate_hz: float = 1.0):
        self.port = int(port)
        self.bind = bind
        self.folder = Path(folder)
        self.min_interval = 1.0 / max_rate_hz if max_rate_hz > 0 else 0.0
        self.files = DatNavSource(self.folder)
        self.packets = 0
        self.kept = 0
        self.last_packet_wall: float | None = None
        self.error: str | None = None
        self._last_kept: dict[str, float] = {}
        self._fh = None
        self._block: tuple | None = None
        self._sock: socket.socket | None = None
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._write_lock = threading.Lock()

    # ── listener ──
    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        try:
            self.folder.mkdir(parents=True, exist_ok=True)
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            sock.bind((self.bind, self.port))
            sock.settimeout(1.0)
        except OSError as exc:
            self.error = f"cannot listen on UDP port {self.port}: {exc}"
            log.error(self.error)
            return
        self._sock, self.error = sock, None
        self.port = sock.getsockname()[1]           # actual port if 0 was asked (tests)
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="nav-udp", daemon=True)
        self._thread.start()
        log.info("Listening for NMEA on UDP %s:%d, recording to %s", self.bind, self.port, self.folder)

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                data, _ = self._sock.recvfrom(65535)
            except socket.timeout:
                continue
            except OSError as exc:
                if not self._stop.is_set():
                    self.error = f"UDP receive failed: {exc}"
                    log.error(self.error)
                break
            try:
                self.handle(data, time.time())
            except Exception:                        # never let a bad packet stop the listener
                log.exception("Bad UDP nav packet")

    def handle(self, data: bytes, now: float) -> int:
        """Record the useful sentences in one datagram; returns how many were kept."""
        self.packets += 1
        self.last_packet_wall = now
        kept = 0
        for line in data.decode("latin-1").splitlines():
            s = line.strip()
            if len(s) < 7 or s[0] not in "$!":
                continue
            typ = nmea.sentence_type(s)
            if typ not in RECORD_FIELDS:
                continue                             # AIS, VTG, ZDA, ...: not used by the map
            last = self._last_kept.get(typ)
            if last is not None and now - last < self.min_interval - 0.05:
                continue                             # thin a fast feed to ~max_rate_hz
            if not nmea.checksum_ok(s):
                continue
            self._last_kept[typ] = now
            self._write(s, now)
            kept += 1
        self.kept += kept
        return kept

    def _write(self, sentence: str, now: float) -> None:
        dt = datetime.fromtimestamp(now, tz=timezone.utc)
        block = (dt.year, dt.timetuple().tm_yday, dt.hour // 6 * 6)
        with self._write_lock:
            if block != self._block or self._fh is None:
                if self._fh:
                    self._fh.close()
                y, doy, hh = block
                path = self.folder / f"{y}{dt.month:02d}{doy:03d}{hh:02d}Bonsai UDP{self.port} String.dat"
                new = not path.exists() or path.stat().st_size == 0
                self._fh = open(path, "a", encoding="latin-1", newline="\n")
                if new:
                    self._fh.write(f"Bonsai UDP recorder, port {self.port}\n"
                                   "Computer Date\tComputer Time\tNMEA String\n")
                self._block = block
            self._fh.write(f"{dt:%m/%d/%Y}\t{dt:%H:%M:%S}.{dt.microsecond // 1000:03d}\t{sentence}\n")
            self._fh.flush()

    def close(self) -> None:
        self._stop.set()
        if self._sock:
            self._sock.close()
        if self._thread:
            self._thread.join(timeout=3)
        with self._write_lock:
            if self._fh:
                self._fh.close()
                self._fh = None

    # ── NavSource ──
    def poll(self) -> NavBatch:
        if self._thread is None and self.error is None:
            self.start()
        return self.files.poll()

    def describe(self) -> dict:
        d = self.files.describe()
        age = None if self.last_packet_wall is None else round(time.time() - self.last_packet_wall, 1)
        d.update({
            "type": f"{self.name} (port {self.port})",
            "where": f"UDP port {self.port}",
            "listening": bool(self._thread and self._thread.is_alive()),
            "packets": self.packets,
            "sentences_kept": self.kept,
            "last_packet_age_s": age,
            "recording_folder": str(self.folder),
            "problem": self.error,
        })
        return d
