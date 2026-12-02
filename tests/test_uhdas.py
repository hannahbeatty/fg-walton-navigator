from calendar import timegm
from datetime import datetime, timezone

import numpy as np

from bonsai.nav import make_store
from bonsai.readers.uhdas import parse_ws_filename, read_bin


def _write_bin(path, header: str, rows: np.ndarray):
    with open(path, "wb") as fh:
        fh.write(header.encode("ascii"))
        fh.write(rows.astype("<f8").tobytes())


def test_filename_time():
    assert parse_ws_filename("ws2024_286_43200.gbin") == datetime(2024, 10, 12, 12, tzinfo=timezone.utc)
    assert parse_ws_filename("ws2024_286_43200_extra.hbin").hour == 12
    assert parse_ws_filename("readme.txt") is None


def test_dday_is_zero_based_and_matches_filename(tmp_path):
    # file starts 2024 day-of-year 286 at 43200 s -> CODAS dday = 285.5
    dday = 285.5 + np.arange(5) / 86400
    rows = np.column_stack([dday, np.full(5, 279.84), np.full(5, 25.73), np.ones(5), np.full(5, 1.2), np.zeros(5)])
    p = tmp_path / "ws2024_286_43200.gbin"
    _write_bin(p, "UHDAS gbin\ncolumns: dday lon lat quality hdop extra\ndtype <f8\n", rows)
    d = read_bin(p, ("dday", "lon", "lat", "quality", "hdop", "extra"))
    first = d.epoch()[0]
    assert first == timegm((2024, 10, 12, 12, 0, 0))
    assert parse_ws_filename(p.name).timestamp() == first


def test_header_columns_override_defaults(tmp_path):
    rows = np.column_stack([np.arange(4) / 86400 + 10, np.full(4, 90.0)])
    p = tmp_path / "ws2025_011_0.hbin"
    _write_bin(p, "names: dday heading\n<f8\n", rows)
    d = read_bin(p, ("dday", "gyro", "posmv"))      # defaults would be wrong (3 cols)
    assert d.columns == ("dday", "heading")
    assert d.data.shape == (4, 2)


def test_partial_last_row_dropped(tmp_path):
    rows = np.arange(3 * 3, dtype=float).reshape(3, 3)
    p = tmp_path / "ws2025_001_0.hbin"
    with open(p, "wb") as fh:
        fh.write(b"hdr <f8\n")
        fh.write(rows.astype("<f8").tobytes())
        fh.write(np.array([1.0], "<f8").tobytes())     # writer mid-row
    d = read_bin(p, ("dday", "gyro", "posmv"))
    assert d.data.shape == (3, 3)


def test_uhdas_source_end_to_end(settings_factory, tmp_path):
    s = settings_factory(nav_source="uhdas")
    s.gbin_folder.mkdir()
    s.hbin_folder.mkdir()
    n = 120
    dday = 285.5 + np.arange(n) / 86400
    lon = 279.84 + np.arange(n) * 1e-5                 # 0-360 longitude, moving east ~1 m/s
    g = np.column_stack([dday, lon, np.full(n, 25.73), np.ones(n), np.full(n, 1.1), np.zeros(n)])
    _write_bin(s.gbin_folder / "ws2024_286_43200.gbin", "gbin\n<f8\n", g)
    h = np.column_stack([dday, np.full(n, 90.0), np.full(n, 91.0)])
    _write_bin(s.hbin_folder / "ws2024_286_43200.hbin", "hbin\n<f8\n", h)

    store = make_store(s)
    store.poll_once()
    L = store.latest()
    assert L["seq"] == n
    assert -80.17 < L["lon"] < -80.15                  # converted from 0-360
    assert L["heading"] == 91.0 and L["heading_source"] == "posmv"   # priority: posmv over gyro
    assert 1.5 < L["sog"] < 2.5                        # derived from positions (~1 m/s = 1.9 kn)
    assert 85 < L["cog"] < 95
    store.poll_once()                                  # unchanged files: nothing new
    assert store.latest()["seq"] == n
