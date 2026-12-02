"""
Minimal, dependency-free NMEA 0183 parsing for the sentences a research
vessel's nav loggers produce.

Supported: RMC, GGA, HDT, THS, PASHR (Applanix/Ashtech attitude+heading), and
echosounder depth DPT, DBS, DBT.
All parsers take the sentence string and return a dict or ``None`` when the
sentence is malformed, invalid (e.g. RMC status 'V') or has a bad checksum.
"""
from __future__ import annotations

import math
from typing import Callable

NAN = math.nan


def checksum_ok(sentence: str) -> bool:
    """True when the sentence has no checksum or the checksum matches."""
    s = sentence.strip()
    if "*" not in s:
        return True
    body, _, cs = s.partition("*")
    body = body.lstrip("$!")
    try:
        expected = int(cs[:2], 16)
    except ValueError:
        return False
    return _xor_bytes(body.encode("latin-1")) == expected


def _xor_bytes(b: bytes) -> int:
    """XOR of all bytes, folded as one big integer (much faster than a per-char loop)."""
    x = int.from_bytes(b, "little")
    n = len(b)
    while n > 1:
        half = (n + 1) // 2
        x = (x & ((1 << (half * 8)) - 1)) ^ (x >> (half * 8))
        n = half
    return x


def _f(x: str) -> float:
    try:
        return float(x) if x else NAN
    except ValueError:
        return NAN


def parse_latlon(value: str, hemi: str, deg_digits: int) -> float:
    """``ddmm.mmmm`` / ``dddmm.mmmm`` + hemisphere -> signed decimal degrees."""
    if not value or len(value) < deg_digits + 2:
        return NAN
    try:
        deg = int(value[:deg_digits])
        minutes = float(value[deg_digits:])
    except ValueError:
        return NAN
    out = deg + minutes / 60.0
    if hemi in ("S", "W"):
        out = -out
    return out


def parse_hhmmss(value: str) -> float:
    """``hhmmss[.sss]`` -> seconds of day (NaN if missing)."""
    if not value or len(value) < 6:
        return NAN
    try:
        return int(value[0:2]) * 3600 + int(value[2:4]) * 60 + float(value[4:])
    except ValueError:
        return NAN


def sentence_type(sentence: str) -> str:
    """'$GPRMC,...' -> 'RMC', '$PASHR,...' -> 'PASHR'."""
    head = sentence.lstrip("$!").split(",", 1)[0]
    if head.startswith("P"):          # proprietary: keep whole tag
        return head
    return head[2:] if len(head) == 5 else head


def _fields(sentence: str) -> list[str]:
    return sentence.strip().split("*", 1)[0].split(",")


def parse_rmc(sentence: str) -> dict | None:
    f = _fields(sentence)
    if len(f) < 10 or f[2] != "A":
        return None
    lat = parse_latlon(f[3], f[4], 2)
    lon = parse_latlon(f[5], f[6], 3)
    if math.isnan(lat) or math.isnan(lon):
        return None
    return {"tod": parse_hhmmss(f[1]), "lat": lat, "lon": lon,
            "sog": _f(f[7]), "cog": _f(f[8]), "date": f[9]}


def parse_gga(sentence: str) -> dict | None:
    f = _fields(sentence)
    if len(f) < 10:
        return None
    try:
        quality = int(f[6]) if f[6] else 0
    except ValueError:
        return None
    lat = parse_latlon(f[2], f[3], 2)
    lon = parse_latlon(f[4], f[5], 3)
    if quality == 0 or math.isnan(lat) or math.isnan(lon):
        return None
    return {"tod": parse_hhmmss(f[1]), "lat": lat, "lon": lon, "quality": quality,
            "nsat": _f(f[7]), "hdop": _f(f[8]), "alt": _f(f[9])}


def parse_hdt(sentence: str) -> dict | None:
    f = _fields(sentence)
    if len(f) < 2:
        return None
    h = _f(f[1])
    return None if math.isnan(h) else {"tod": NAN, "heading": h % 360.0}


def parse_ths(sentence: str) -> dict | None:
    f = _fields(sentence)
    if len(f) < 3 or f[2] not in ("A", "E", "M", "S"):
        return None
    h = _f(f[1])
    return None if math.isnan(h) else {"tod": NAN, "heading": h % 360.0}


def parse_pashr(sentence: str) -> dict | None:
    # $PASHR,hhmmss.sss,heading,T,roll,pitch,heave,roll_acc,pitch_acc,head_acc,gps_q,ins_q*cs
    f = _fields(sentence)
    if len(f) < 7:
        return None
    h = _f(f[2])
    if math.isnan(h):
        return None
    return {"tod": parse_hhmmss(f[1]), "heading": h % 360.0,
            "roll": _f(f[4]), "pitch": _f(f[5]), "heave": _f(f[6])}


def _depth_ok(d: float) -> bool:
    return not math.isnan(d) and 0 < d < 12000          # 0 / empty = no bottom lock


def parse_dpt(sentence: str) -> dict | None:
    # $SDDPT,depth_m,offset_m[,max_range]*cs ; offset > 0 = transducer depth below the waterline
    f = _fields(sentence)
    if len(f) < 2:
        return None
    d = _f(f[1])
    if not _depth_ok(d):
        return None
    off = _f(f[2]) if len(f) > 2 else NAN
    if not math.isnan(off) and off > 0:
        d += off                                      # -> depth below the surface
    return {"tod": NAN, "depth": d}


def _parse_db(sentence: str) -> dict | None:
    # $SDDBT,feet,f,metres,M,fathoms,F*cs  (DBS: same, below the surface)
    f = _fields(sentence)
    for i, unit, k in ((3, "M", 1.0), (1, "f", 0.3048), (5, "F", 1.8288)):
        if len(f) > i + 1 and f[i + 1].upper() == unit.upper():
            d = _f(f[i]) * k
            if _depth_ok(d):
                return {"tod": NAN, "depth": d}
    return None


PARSERS: dict[str, Callable[[str], dict | None]] = {
    "RMC": parse_rmc,
    "GGA": parse_gga,
    "HDT": parse_hdt,
    "THS": parse_ths,
    "PASHR": parse_pashr,
    "DPT": parse_dpt,
    "DBS": _parse_db,
    "DBT": _parse_db,
}

POSITION_TYPES = {"RMC", "GGA"}
HEADING_TYPES = {"HDT", "THS", "PASHR"}
DEPTH_TYPES = ("DPT", "DBS", "DBT")        # preference order: DPT/DBS are below the surface


def parse(sentence: str, verify_checksum: bool = True) -> tuple[str, dict] | None:
    """Parse any supported sentence -> (type, fields) or None."""
    if not sentence or sentence[0] not in "$!":
        return None
    if verify_checksum and not checksum_ok(sentence):
        return None
    typ = sentence_type(sentence)
    parser = PARSERS.get(typ)
    if parser is None:
        return None
    out = parser(sentence)
    return (typ, out) if out is not None else None
