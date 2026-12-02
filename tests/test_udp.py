"""NMEA over UDP (recorded in logger-file format) and echosounder depth."""
import socket
import time
from calendar import timegm

import pytest

from bonsai.config import load_settings
from bonsai.nav import make_source, nmea
from bonsai.nav.store import NavBatch, NavStore
from bonsai.nav.udp_source import UdpNavSource

from .conftest import checksum

T0 = timegm((2026, 3, 1, 12, 0, 0))        # 2026-03-01 12:00:00 UTC


def _rmc(hhmmss):
    return checksum(f"GPRMC,{hhmmss},A,2534.0000,N,07957.0000,W,9.5,90.0,010326,,")


def _gga(hhmmss):
    return checksum(f"GPGGA,{hhmmss},2534.0000,N,07957.0000,W,2,14,0.8,1.0,M,,,,")


# ── echosounder sentences ─────────────────────────────────────────────────────

def test_depth_sentences():
    assert nmea.parse(checksum("SDDPT,612.4,0.0,"))[1]["depth"] == pytest.approx(612.4)
    assert nmea.parse(checksum("SDDPT,612.4,3.1"))[1]["depth"] == pytest.approx(615.5)   # + transducer depth
    assert nmea.parse(checksum("SDDPT,612.4,-2.0"))[1]["depth"] == pytest.approx(612.4)  # keel offset ignored
    assert nmea.parse(checksum("SDDBT,2009.2,f,612.4,M,334.9,F"))[1]["depth"] == pytest.approx(612.4)
    assert nmea.parse(checksum("SDDBT,100.0,f,,M,,F"))[1]["depth"] == pytest.approx(30.48)
    assert nmea.parse(checksum("SDDBS,,f,48.0,M,,F"))[0] == "DBS"
    assert nmea.parse(checksum("SDDPT,0.0,0.0")) is None                                  # no bottom lock
    assert nmea.parse(checksum("SDDBT,,f,,M,,F")) is None


def test_store_reports_sounder_depth(settings_factory):
    class Src:
        name = "x"

        def poll(self):
            return NavBatch()

        def describe(self):
            return {}

    st = NavStore(Src(), settings_factory())
    st.ingest(NavBatch(positions=[(T0, 25.5, -79.9, 9, 90, 2, 0.8, 14)],
                       depths={"DBT": [(T0 - 5, 600.0), (T0, 601.0)], "DPT": [(T0, 605.0)]}))
    d = st.latest()
    assert d["sounder_depth_m"] == 605.0 and d["sounder_source"] == "DPT"      # DPT preferred
    assert d["sounder_epoch"] == T0
    st.ingest(NavBatch(depths={"DPT": [(T0 - 60, 1.0)]}))                       # older: ignored
    assert st.latest()["sounder_depth_m"] == 605.0


# ── UDP recorder ──────────────────────────────────────────────────────────────

def test_udp_records_in_logger_format_and_reloads(tmp_path):
    src = UdpNavSource(10110, "127.0.0.1", tmp_path, max_rate_hz=1.0)
    for k in range(5):
        hhmmss = f"1200{k:02d}.00"
        packet = "\r\n".join([_rmc(hhmmss), _gga(hhmmss), checksum("GPHDT,91.5,T"),
                              checksum("SDDPT,612.4,0.0"), checksum("GPVTG,90.0,T,,M,9.5,N,17.6,K"),
                              "!AIVDM,1,1,,A,13aG?P0P00PD;88MD5MTDww@2<0L,0*2D"])
        assert src.handle(packet.encode(), T0 + k) == 4             # RMC, GGA, HDT, DPT kept
    # extra sentences within the same second are thinned to max_rate_hz
    assert src.handle(_rmc("120004.50").encode(), T0 + 4.5) == 0
    # a corrupted checksum is not recorded
    assert src.handle(_rmc("120005.00")[:-2].encode() + b"00", T0 + 6) == 0

    files = list(tmp_path.glob("*String.dat"))
    assert len(files) == 1 and files[0].name.startswith("2026030601")   # YYYY MM DOY 6-h block
    lines = files[0].read_text().splitlines()
    assert lines[1].startswith("Computer Date") and lines[2].startswith("03/01/2026\t12:00:00.000\t$GPRMC")

    batch = src.poll()
    assert len(batch.positions) == 5 and batch.positions[0][0] == T0
    assert batch.positions[0][6] == pytest.approx(0.8)                 # HDOP joined from GGA
    assert len(batch.headings["HDT"]) == 5 and batch.depths["DPT"][-1][1] == pytest.approx(612.4)
    src.close()

    # restart: a new source over the same folder gets the whole track back
    again = UdpNavSource(10110, "127.0.0.1", tmp_path)
    assert len(again.files.poll().positions) == 5


def test_udp_socket_end_to_end(tmp_path):
    src = UdpNavSource(0, "127.0.0.1", tmp_path)                       # port 0 = any free port
    src.start()
    assert src.describe()["listening"]
    now = time.gmtime()
    hhmmss = time.strftime("%H%M%S.00", now)
    out = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    out.sendto((_rmc(hhmmss) + "\r\n" + _gga(hhmmss)).encode(), ("127.0.0.1", src.port))
    out.close()
    positions = []
    for _ in range(50):
        positions = src.poll().positions
        if len(positions):
            break
        time.sleep(0.1)
    d = src.describe()
    src.close()
    assert len(positions) == 1 and positions[0][1] == pytest.approx(25 + 34 / 60)
    assert d["packets"] == 1 and d["where"] == f"UDP port {src.port}" and d["problem"] is None


def test_udp_listen_failure_is_reported_not_fatal(tmp_path):
    src = UdpNavSource(10110, "256.1.1.1", tmp_path)                  # not a valid address
    batch = src.poll()
    assert not batch and "cannot listen" in src.describe()["problem"]


def test_nav_source_setting(settings_factory, tmp_path):
    s = settings_factory(nav_source="udp", udp_port=0, udp_bind="127.0.0.1")
    src = make_source(s)
    assert isinstance(src, UdpNavSource) and src.folder == s.udp_record_folder
    with pytest.raises(ValueError, match="nav_source"):
        load_settings(tmp_path / "none.toml", nav_source="serial")
