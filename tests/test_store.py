import math

import numpy as np

from bonsai.nav.store import NavBatch, NavStore

NAN = math.nan


class FakeSource:
    name = "fake"

    def __init__(self):
        self.batches = []

    def poll(self):
        return self.batches.pop(0) if self.batches else NavBatch()

    def describe(self):
        return {"type": "fake"}


def _store(settings_factory, **kw):
    return NavStore(FakeSource(), settings_factory(**kw))


def _row(t, lat, lon, sog=NAN, cog=NAN, q=2, hdop=1.0, nsat=10):
    return (t, lat, lon, sog, cog, q, hdop, nsat)


def test_quality_and_hdop_gates(settings_factory):
    st = _store(settings_factory, max_hdop=5.0)
    st.ingest(NavBatch(positions=[_row(1, 25, -80), _row(2, 25, -80, q=0), _row(3, 25, -80, hdop=9)]))
    assert st.seq == 1
    assert st.rejected["fix_quality"] == 1 and st.rejected["hdop"] == 1


def test_jump_rejected_then_recovers(settings_factory):
    st = _store(settings_factory)
    rows = [_row(t, 25.0, -80.0) for t in range(10)]
    rows.append(_row(10, 26.0, -80.0))                  # 60 nm in 1 s: GPS glitch
    rows.append(_row(11, 25.0, -80.0))
    st.ingest(NavBatch(positions=rows))
    assert st.seq == 11 and st.rejected["position_jump"] == 1

    st2 = _store(settings_factory)
    st2.ingest(NavBatch(positions=[_row(0, 25.0, -80.0)]))
    far = [_row(t, 30.0, -70.0) for t in range(1, 40)]  # genuinely new location (e.g. sim restart)
    st2.ingest(NavBatch(positions=far))
    assert st2.latest()["lat"] == 30.0                  # accepted after JUMP_RECOVERY rejections


def test_bulk_and_rowwise_paths_agree(settings_factory):
    t = np.arange(200.0)
    lat = 25 + t * 1e-5
    lon = -80 + t * 1e-5
    rows = [_row(a, b, c) for a, b, c in zip(t, lat, lon)]
    bulk = _store(settings_factory)
    bulk.ingest(NavBatch(positions=rows))               # >= 64 rows: vectorised path
    single = _store(settings_factory)
    for r in rows:
        single.ingest(NavBatch(positions=[r]))           # row-by-row path
    for c in ("t", "lat", "lon", "sog", "cog"):
        a, b = bulk.track.numpy(c), single.track.numpy(c)
        assert np.allclose(a, b, equal_nan=True), c
    # 1e-5 deg/s north and east at 25°N = 1.11 + 1.01 m/s -> 1.50 m/s = 2.92 kn toward ~42°
    assert 2.8 < bulk.latest()["sog"] < 3.0
    assert 40 < bulk.latest()["cog"] < 45


def test_duplicates_and_out_of_order(settings_factory):
    st = _store(settings_factory)
    st.ingest(NavBatch(positions=[_row(5, 25, -80), _row(5, 25, -80), _row(4, 25, -80)]))
    assert st.seq == 2                                   # sorted: 4, 5 ; duplicate 5 dropped
    st.ingest(NavBatch(positions=[_row(3, 25, -80)]))
    assert st.seq == 2


def test_track_incremental_and_window(settings_factory):
    st = _store(settings_factory, track_max_points=50)
    st.ingest(NavBatch(positions=[_row(t, 25 + t * 1e-6, -80) for t in range(0, 7200, 10)]))
    full = st.track_points()
    assert full["reset"] and len(full["points"]) <= 51
    assert full["points"][-1][2] == 7190.0               # newest point always included
    inc = st.track_points(after_seq=st.seq - 3)
    assert not inc["reset"] and len(inc["points"]) == 3
    win = st.track_points(hours=0.5)
    assert win["points"][0][2] >= 7190 - 1800


def test_heading_priority_and_staleness(settings_factory):
    st = _store(settings_factory, heading_priority=("HDT", "PASHR"), stale_after_s=30)
    st.ingest(NavBatch(positions=[_row(100, 25, -80)],
                       headings={"PASHR": [(100, 10.0)], "gyro": [(100, 12.0)]}))
    L = st.latest()
    assert L["heading"] == 10.0 and L["heading_source"] == "PASHR"
    assert not L["stale"]
    st.last_position_wall -= 31
    assert st.latest()["stale"]
