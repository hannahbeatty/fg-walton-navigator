from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from bonsai.config import load_settings  # noqa: E402

SAMPLE_GPS2 = ROOT / "GPS2" / "GPS2"


@pytest.fixture
def settings_factory(tmp_path):
    def make(**kw):
        base = dict(dat_folder=tmp_path / "nav",
                    ctd_folder=tmp_path / "ctd", adcp_folder=tmp_path / "adcp",
                    tiles_folder=tmp_path / "tiles", gbin_folder=tmp_path / "gbin",
                    hbin_folder=tmp_path / "hbin", log_folder=tmp_path / "logs",
                    overlays_folder=tmp_path / "overlays", udp_record_folder=tmp_path / "nav_udp")
        base.update(kw)
        return load_settings(tmp_path / "none.toml", **base)
    return make


def checksum(body: str) -> str:
    x = 0
    for ch in body:
        x ^= ord(ch)
    return f"${body}*{x:02X}"
