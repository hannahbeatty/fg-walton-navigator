"""
Replay recorded data into a watched folder so the app behaves as if it were live.

NMEA .dat logs (line by line, at N x real time, all sentence types interleaved
exactly as the logger wrote them):

    python tools/replay.py dat --src GPS2 --dst live_data/GPS2 --speed 10
    python tools/replay.py dat --src GPS2 --dst live_data/GPS2 --start "2024-10-12 12:00" --speed 30

  then run the app against the live folder:
    set BONSAI_DAT_FOLDER=live_data/GPS2      (Windows)
    export BONSAI_DAT_FOLDER=live_data/GPS2   (Linux/macOS)
    python -m bonsai

  Lines before --start are written instantly (they become "history"), then
  playback continues in (scaled) real time.

The same logs broadcast as NMEA over UDP, like a ship's nav system would (for
testing nav_source = "udp" on shore).  Sentence times are re-stamped to "now":

    python tools/replay.py udp --src GPS2 --port 10110 --speed 1
    python tools/replay.py udp --src GPS2 --host 192.168.1.255 --port 10110   (broadcast)

  then run the app with BONSAI_NAV_SOURCE=udp (and BONSAI_UDP_PORT if not 10110).
  Keep --speed 1 for a realistic feed: at --speed 10 the clock runs 10x fast.

Whole files (UHDAS .gbin/.hbin, CTD .csv, ADCP .png), one every N seconds:

    python tools/replay.py files --src sample_data/ctd --dst ctd --interval 30
"""
from __future__ import annotations

import argparse
import heapq
import re
import shutil
import socket
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from bonsai.nav import nmea  # noqa: E402

BLOCK = re.compile(r"^(\d+)")
TIME_FIELD = {"RMC": 1, "GGA": 1, "GLL": 5, "PASHR": 1}


def line_time(line: str) -> float | None:
    parts = line.split("\t", 2)
    if len(parts) < 2 or not parts[0][:1].isdigit():
        return None
    try:
        return datetime.strptime(f"{parts[0].strip()} {parts[1].strip()}", "%m/%d/%Y %H:%M:%S.%f").timestamp()
    except ValueError:
        try:
            return datetime.strptime(f"{parts[0].strip()} {parts[1].strip()}", "%m/%d/%Y %H:%M:%S").timestamp()
        except ValueError:
            return None


def replay_dat(a) -> None:
    src, dst = Path(a.src), Path(a.dst)
    files = sorted(p for p in src.rglob("*.dat") if "string" in p.name.lower())
    if not files:
        raise SystemExit(f"No '* String.dat' files under {src}")
    blocks: dict[str, list[Path]] = {}
    for p in files:
        m = BLOCK.match(p.name)
        blocks.setdefault(m.group(1) if m else p.name, []).append(p)
    start_ts = datetime.strptime(a.start, "%Y-%m-%d %H:%M").timestamp() if a.start else None
    dst.mkdir(parents=True, exist_ok=True)
    print(f"Replaying {len(files)} files in {len(blocks)} blocks from {src} -> {dst} at {a.speed:g}x")

    wall0 = data0 = None
    for key in sorted(blocks):
        handles = {}
        streams = []
        for p in blocks[key]:
            out = dst / p.relative_to(src)
            out.parent.mkdir(parents=True, exist_ok=True)
            lines = p.read_text(encoding="latin-1").splitlines(keepends=True)
            body_start = next((i for i, l in enumerate(lines) if line_time(l) is not None), len(lines))
            fh = open(out, "w", encoding="latin-1", newline="")
            fh.writelines(lines[:body_start])          # metadata + header rows
            fh.flush()
            handles[p] = fh
            streams.append([(line_time(l), i, p, l) for i, l in enumerate(lines[body_start:])])
        print(f"  block {key}: {len(blocks[key])} files", flush=True)
        try:
            pending = 0
            for t, _, p, line in heapq.merge(*streams, key=lambda r: (r[0] or 0, r[1])):
                if t is None:
                    continue
                if start_ts is not None and t < start_ts:
                    handles[p].write(line)               # fast-forward history
                    continue
                if wall0 is None:
                    wall0, data0 = time.monotonic(), t
                    for fh in handles.values():
                        fh.flush()
                    print(f"  live playback from {datetime.fromtimestamp(t):%Y-%m-%d %H:%M:%S}", flush=True)
                delay = wall0 + (t - data0) / a.speed - time.monotonic()
                if delay > 0:
                    for fh in handles.values():
                        fh.flush()
                    pending = 0
                    time.sleep(delay)
                handles[p].write(line)
                pending += 1
                if pending > 200:
                    for fh in handles.values():
                        fh.flush()
                    pending = 0
        finally:
            for fh in handles.values():
                fh.close()
    print("Replay finished.")


def retime(sentence: str, ts: float) -> str:
    """Put UTC time ``ts`` into the sentence's time (and RMC date) fields; fix the checksum."""
    body = sentence.strip().split("*", 1)[0]
    f = body.split(",")
    k = TIME_FIELD.get(nmea.sentence_type(body))
    if k is not None and len(f) > k and f[k]:
        dt = datetime.fromtimestamp(ts, tz=timezone.utc)
        frac = f[k].split(".", 1)[1] if "." in f[k] else ""
        f[k] = dt.strftime("%H%M%S") + (f".{dt.microsecond // 10 ** (6 - len(frac)):0{len(frac)}d}" if frac else "")
        if f[0].endswith("RMC") and len(f) > 9 and f[9]:
            f[9] = dt.strftime("%d%m%y")
    body = ",".join(f)
    return f"{body}*{nmea._xor_bytes(body[1:].encode('latin-1')):02X}"


def replay_udp(a) -> None:
    files = sorted(p for p in Path(a.src).rglob("*.dat") if "string" in p.name.lower())
    if not files:
        raise SystemExit(f"No '* String.dat' files under {a.src}")
    blocks: dict[str, list[Path]] = {}
    for p in files:
        m = BLOCK.match(p.name)
        blocks.setdefault(m.group(1) if m else p.name, []).append(p)
    start_ts = datetime.strptime(a.start, "%Y-%m-%d %H:%M").timestamp() if a.start else None
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    if a.host.endswith(".255"):
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
    print(f"Sending {len(files)} log files as NMEA over UDP to {a.host}:{a.port} at {a.speed:g}x")
    wall0 = data0 = now0 = None
    sent = 0
    for key in sorted(blocks):
        if start_ts is not None and len(key) == 11:          # YYYY MM DOY HH: skip whole blocks before --start
            block_start = datetime(int(key[:4]), 1, 1).timestamp() + (int(key[6:9]) - 1) * 86400 + int(key[9:]) * 3600
            if block_start + 6 * 3600 < start_ts:
                continue
        streams = []
        for p in blocks[key]:
            lines = p.read_text(encoding="latin-1").splitlines()
            streams.append([(t, i, ln) for i, ln in enumerate(lines) if (t := line_time(ln)) is not None])
        for t, _, line in heapq.merge(*streams, key=lambda r: (r[0], r[1])):
            if start_ts is not None and t < start_ts:
                continue
            sentence = line.split("\t", 2)[-1].strip()
            if sentence[:1] not in ("$", "!"):
                continue
            if wall0 is None:
                wall0, data0, now0 = time.monotonic(), t, time.time()
                print(f"  playback from logger time {datetime.fromtimestamp(t):%Y-%m-%d %H:%M:%S}", flush=True)
            delay = wall0 + (t - data0) / a.speed - time.monotonic()
            if delay > 0:
                time.sleep(delay)
            sock.sendto((retime(sentence, now0 + (t - data0)) + "\r\n").encode("latin-1"), (a.host, a.port))
            sent += 1
            if sent % 5000 == 0:
                print(f"  {sent:,} sentences sent", flush=True)
    print(f"Replay finished ({sent:,} sentences).")


def replay_files(a) -> None:
    src, dst = Path(a.src), Path(a.dst)
    files = sorted(p for p in src.iterdir() if p.is_file() and not p.name.startswith("."))
    if not files:
        raise SystemExit(f"No files in {src}")
    dst.mkdir(parents=True, exist_ok=True)
    print(f"Copying {len(files)} files {src} -> {dst}, one every {a.interval:g} s")
    for i, p in enumerate(files):
        tmp = dst / (p.name + ".partial")
        shutil.copy2(p, tmp)
        tmp.replace(dst / p.name)                   # atomic: the app never sees half a file
        print(f"  [{i + 1}/{len(files)}] {p.name}", flush=True)
        if i < len(files) - 1:
            time.sleep(a.interval)
    print("Replay finished.")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="mode", required=True)
    d = sub.add_parser("dat", help="stream NMEA .dat logs line by line")
    d.add_argument("--src", required=True)
    d.add_argument("--dst", required=True)
    d.add_argument("--speed", type=float, default=1.0, help="playback speed multiplier (default 1 = real time)")
    d.add_argument("--start", help='data time to start live playback, "YYYY-MM-DD HH:MM" (logger clock)')
    u = sub.add_parser("udp", help="send NMEA .dat logs as UDP datagrams (simulated nav feed)")
    u.add_argument("--src", required=True)
    u.add_argument("--host", default="127.0.0.1", help="destination (x.x.x.255 = broadcast)")
    u.add_argument("--port", type=int, default=10110)
    u.add_argument("--speed", type=float, default=1.0)
    u.add_argument("--start", help='data time to start from, "YYYY-MM-DD HH:MM" (logger clock)')
    f = sub.add_parser("files", help="copy whole files one at a time")
    f.add_argument("--src", required=True)
    f.add_argument("--dst", required=True)
    f.add_argument("--interval", type=float, default=30.0, help="seconds between files")
    a = ap.parse_args()
    try:
        {"dat": replay_dat, "udp": replay_udp, "files": replay_files}[a.mode](a)
    except KeyboardInterrupt:
        print("\nStopped.")


if __name__ == "__main__":
    main()
