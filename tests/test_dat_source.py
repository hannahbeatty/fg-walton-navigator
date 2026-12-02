import shutil

import pytest

from bonsai.nav import make_store
from bonsai.nav.dat_source import DatNavSource

from .conftest import SAMPLE_GPS2, checksum

HEADER = "Software Version Number: 1\tManufacturer: test\nComputer Date\tComputer Time\tX String\n"


def _line(date, tm, body):
    return f"{date}\t{tm}\t{checksum(body)}\n"


def _rmc(hhmmss, lat="2512.3456", lon="07940.6543", sog="5.0", cog="90.0"):
    return f"GPRMC,{hhmmss},A,{lat},N,{lon},W,{sog},{cog},121024,,"


def _gga(hhmmss, q=2, lat="2512.3456", lon="07940.6543"):
    return f"GPGGA,{hhmmss},{lat},N,{lon},W,{q},12,0.9,1.0,M,,,,"


def test_incremental_tailing(settings_factory):
    s = settings_factory()
    s.dat_folder.mkdir()
    rmc = s.dat_folder / "20241028600Bridge GPSRMC String.dat"
    gga = s.dat_folder / "20241028600Bridge GPSGGA String.dat"
    rmc.write_text(HEADER + _line("10/12/2024", "00:00:00.5", _rmc("000000")))
    gga.write_text(HEADER + _line("10/12/2024", "00:00:00.3", _gga("000000")))
    store = make_store(s)
    store.poll_once()
    assert store.seq == 1
    assert store.latest()["quality"] == 2                       # GGA joined onto RMC

    with open(rmc, "a") as fh:                                  # logger appends...
        fh.write(_line("10/12/2024", "00:00:01.5", _rmc("000001", lon="07940.6525")))
        fh.write("10/12/2024\t00:00:02.5\t$GPRMC,0000")         # ...partial line mid-write
    with open(gga, "a") as fh:
        fh.write(_line("10/12/2024", "00:00:01.3", _gga("000001")))
        fh.write(_line("10/12/2024", "00:00:02.3", _gga("000002")))
    store.poll_once()
    assert store.seq == 2
    with open(rmc, "a") as fh:
        fh.write(f"02,A,2512.3456,N,07940.6505,W,5.0,90.0,121024,,*{_cs_tail()}\n")
    store.poll_once()
    assert store.seq == 3                                       # completed line picked up
    assert store.latest()["quality"] == 2


def test_live_fix_waits_for_its_gga(settings_factory):
    """While the logger writes, a second's GGA can land a poll after its RMC.  The fix
    must still get its quality/HDOP (and so its QC checks), not go out without them."""
    s = settings_factory()
    s.dat_folder.mkdir()
    rmc = s.dat_folder / "20241028600Bridge GPSRMC String.dat"
    gga = s.dat_folder / "20241028600Bridge GPSGGA String.dat"
    rmc.write_text(HEADER + _line("10/12/2024", "00:00:00.5", _rmc("000000")))
    gga.write_text(HEADER + _line("10/12/2024", "00:00:00.6", _gga("000000")))
    store = make_store(s)
    store.poll_once()
    for k in range(1, 4):
        with open(rmc, "a") as fh:                              # RMC of second k first...
            fh.write(_line("10/12/2024", f"00:00:0{k}.5", _rmc(f"00000{k}")))
        store.poll_once()
        assert store.seq == k                                   # ...held: no fix without its GGA
        with open(gga, "a") as fh:                              # ...its GGA in the next poll
            fh.write(_line("10/12/2024", f"00:00:0{k}.6", _gga(f"00000{k}", q=4)))
        store.poll_once()
        assert store.seq == k + 1 and store.latest()["quality"] == 4


def test_fix_shown_without_gga_if_gga_stops(settings_factory):
    s = settings_factory()
    s.dat_folder.mkdir()
    rmc = s.dat_folder / "20241028600Bridge GPSRMC String.dat"
    gga = s.dat_folder / "20241028600Bridge GPSGGA String.dat"
    gga.write_text(HEADER + _line("10/12/2024", "00:00:00.6", _gga("000000")))
    rmc.write_text(HEADER + "".join(_line("10/12/2024", f"00:00:0{k}.5", _rmc(f"00000{k}")) for k in range(6)))
    store = make_store(s)
    store.poll_once()
    # GGA stopped after second 0: seconds 1-2 are older than the GGA_WAIT_S window and go
    # out without quality; seconds 3-5 still wait (they would follow up to 3 s later)
    assert store.seq == 3
    assert store.latest()["quality"] is None


def _cs_tail():
    body = "GPRMC,000002,A,2512.3456,N,07940.6505,W,5.0,90.0,121024,,"
    return checksum(body).split("*")[1]


def test_midnight_rollover_and_local_clock(settings_factory):
    s = settings_factory()
    s.dat_folder.mkdir()
    f = s.dat_folder / "20241028600X GPSRMC String.dat"
    # logger PC clock just after midnight; GPS time 23:59:59 of the previous day
    f.write_text(HEADER + _line("10/12/2024", "00:00:00.6", _rmc("235959")))
    store = make_store(s)
    store.poll_once()
    assert store.latest()["time"].startswith("2024-10-11T23:59:59")


def test_unsupported_file_skipped_and_mixed_file_read(settings_factory):
    s = settings_factory()
    s.dat_folder.mkdir()
    vtg = "".join(_line("10/12/2024", f"00:00:{i:02d}.0", "INVTG,135.4,T,,M,6.2,N,11.5,K,D") for i in range(60))
    (s.dat_folder / "20241028600X GPSVTG String.dat").write_text(HEADER + vtg)
    mixed = (_line("10/12/2024", "00:00:00.1", "INVTG,135.4,T,,M,6.2,N,11.5,K,D")
             + _line("10/12/2024", "00:00:00.2", _rmc("000000")))
    (s.dat_folder / "20241028600Y mixed String.dat").write_text(HEADER + mixed)
    src = DatNavSource(s.dat_folder)
    batch = src.poll()
    assert len(batch.positions) == 1
    states = {p.name: st for p, st in src._files.items()}
    assert states["20241028600X GPSVTG String.dat"].skip
    assert not states["20241028600Y mixed String.dat"].skip


def test_new_file_dropped_in(settings_factory):
    """Works whether the logger appends or delivers whole new files."""
    s = settings_factory()
    s.dat_folder.mkdir()
    (s.dat_folder / "20241028600X GPSRMC String.dat").write_text(
        HEADER + _line("10/12/2024", "05:59:59.5", _rmc("055959")))
    store = make_store(s)
    store.poll_once()
    (s.dat_folder / "20241028606X GPSRMC String.dat").write_text(
        HEADER + _line("10/12/2024", "06:00:00.5", _rmc("060000", lon="07940.6525")))
    store.poll_once()
    assert store.seq == 2 and store.latest()["time"].startswith("2024-10-12T06:00:00")


@pytest.mark.skipif(not SAMPLE_GPS2.is_dir(), reason="sample data not present")
def test_real_sample_block(settings_factory, tmp_path):
    s = settings_factory(dat_folder=tmp_path / "gps2")
    s.dat_folder.mkdir()
    for f in SAMPLE_GPS2.glob("20241028606*String.dat"):
        shutil.copy2(f, s.dat_folder / f.name)

    store = make_store(s)
    store.poll_once()
    d = store.latest()
    assert d["seq"] > 20000
    assert d["heading_source"] == "PASHR"
    assert d["quality"] == 2 and d["nsat"] > 10
    assert sum(d["rejected"].values()) == 0
    assert d["time"].startswith("2024-10-12T11:59")            # 06-12 UTC block
    assert not d["loading"]
