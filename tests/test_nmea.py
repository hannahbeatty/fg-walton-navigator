import math

from bonsai.nav import nmea
from bonsai.nav.geo import format_ddm

from .conftest import checksum


def test_checksum_known_sentences():
    assert nmea.checksum_ok("$GPRMC,000000,A,2512.3456,N,07940.6543,W,6.2,135.4,150325,4.1,W*7A")
    assert nmea.checksum_ok("$PASHR,235959.601,135.48,T,1.37,-0.82,0.05,0.020,0.020,0.007,2,1*3E")
    assert not nmea.checksum_ok("$GPRMC,000000,A,2512.3456,N,07940.6543,W,6.2,135.4,150325,4.1,W*7B")


def test_xor_matches_naive():
    for s in ["", "A", "GPRMC,1,2,3", "x" * 257]:
        naive = 0
        for ch in s:
            naive ^= ord(ch)
        assert nmea._xor_bytes(s.encode()) == naive


def test_rmc():
    typ, f = nmea.parse("$INRMC,000000.60,A,2512.34567,N,07940.65432,W,6.2,135.4,150325,,,d*73")
    assert typ == "RMC"
    assert math.isclose(f["lat"], 25 + 12.34567 / 60)
    assert math.isclose(f["lon"], -(79 + 40.65432 / 60))
    assert f["sog"] == 6.2 and f["cog"] == 135.4
    assert math.isclose(f["tod"], 0.6)


def test_rmc_void_rejected():
    assert nmea.parse(checksum("GPRMC,000000,V,2512.3456,N,07940.6543,W,6.2,135.4,150325,,")) is None


def test_gga():
    typ, f = nmea.parse("$INGGA,235959.601,2512.34567,N,07940.65431,W,2,18,0.9,2.41,M,,,18,0131*3D")
    assert typ == "GGA" and f["quality"] == 2 and f["nsat"] == 18 and f["hdop"] == 0.9
    assert math.isclose(f["tod"], 86399.601)


def test_gga_no_fix_rejected():
    assert nmea.parse(checksum("GPGGA,000000,2512.3456,N,07940.6543,W,0,0,,,M,,,,")) is None


def test_pashr_and_hdt():
    typ, f = nmea.parse("$PASHR,000000.601,135.40,T,1.21,-0.66,0.00,0.020,0.020,0.007,2,1*3F")
    assert typ == "PASHR" and f["heading"] == 135.4 and f["roll"] == 1.21 and f["pitch"] == -0.66
    typ, f = nmea.parse(checksum("HEHDT,359.9,T"))
    assert typ == "HDT" and f["heading"] == 359.9


def test_southern_eastern_hemispheres():
    _, f = nmea.parse(checksum("GPRMC,120000,A,3351.1234,S,15112.5678,E,5.0,90.0,010125,,"))
    assert f["lat"] < 0 and f["lon"] > 0


def test_unsupported_and_garbage():
    assert nmea.parse("$INVTG,135.4,T,,M,6.2,N,11.5,K,D*2A") is None
    assert nmea.parse("garbage") is None
    assert nmea.parse("") is None


def test_format_ddm():
    assert format_ddm(25.205761, True) == "25°12.346'N"
    assert format_ddm(-79.677572, False) == "079°40.654'W"
    assert format_ddm(float("nan"), True) == "—"
