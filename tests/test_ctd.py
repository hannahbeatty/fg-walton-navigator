import numpy as np
import pandas as pd
import pytest

from bonsai.readers.ctd import list_casts, load_cast, pss78_salinity


def test_pss78_standard_seawater():
    # C(35, 15 °C IPTS-68, 0) = 42.914 mS/cm. At 15 °C ITS-90 (=15.0036 °C IPTS-68)
    # the practical salinity is 34.9968 - the same value TEOS-10 gives.
    s = float(pss78_salinity(42.914, 15.0, 0.0))
    assert abs(s - 35.0) < 0.005
    assert s == pytest.approx(34.99677, abs=1e-4)


def test_pss78_matches_teos10():
    gsw = pytest.importorskip("gsw")
    rng = np.random.default_rng(1)
    C, T, P = rng.uniform(20, 65, 500), rng.uniform(-1, 32, 500), rng.uniform(0, 6000, 500)
    ref = gsw.SP_from_C(C, T, P)
    ok = ref > 2
    assert np.nanmax(np.abs(pss78_salinity(C, T, P)[ok] - ref[ok])) < 1e-9


def test_florida_straits_range():
    # typical surface water: 5.6 S/m, 27 °C -> ~35-36 PSU (old code gave ~3.7)
    assert 34 < float(pss78_salinity(56.0, 27.0, 5.0)) < 37


def _write_cast(path, extra=None):
    n = 50
    p = np.linspace(1, 500, n)
    t = np.linspace(27, 8, n)
    df = pd.DataFrame({
        "Pressure [Digiquartz db]": p,
        "Temperature [ITS-90 deg C]": t,
        "Conductivity [S/m]": np.linspace(5.6, 3.9, n),
        "Temperature_1 [ITS-90 deg C]": t + 0.001,
        "Conductivity_1 [S/m]": np.linspace(5.6, 3.9, n),
        "Oxygen [Derived mL/L]": np.linspace(4.5, 3.0, n),
        "Time [Elapsed seconds]": np.arange(n, dtype=float),
        "Latitude [deg]": 25.5, "Longitude [deg]": -79.9,
        **(extra or {}),
    })
    df.to_csv(path, index=False)


def test_load_cast_computes_salinity(tmp_path):
    f = tmp_path / "cast01.csv"
    _write_cast(f)
    c = load_cast(f)
    assert c.salinity_source.startswith("PSS-78")
    assert 33 < np.nanmedian(c.salinity) < 37          # the old ÷42.914 bug gave ~3
    assert c.salinity2 is not None and c.oxygen is not None
    assert c.position_text() == "25.5000°N, 79.9000°W"  # abs() + hemisphere, no "-79°W"


def test_load_cast_prefers_file_salinity(tmp_path):
    f = tmp_path / "cast02.csv"
    _write_cast(f, {"Salinity, Practical [PSU]": np.full(50, 36.1)})
    c = load_cast(f)
    assert "file column" in c.salinity_source
    assert np.allclose(c.salinity, 36.1)


def test_list_casts(tmp_path):
    (tmp_path / "a.csv").write_text("x")
    (tmp_path / "b.csv").write_text("x")
    (tmp_path / "notes.txt").write_text("x")
    assert list_casts(tmp_path) == ["b.csv", "a.csv"]
    assert list_casts(tmp_path / "missing") == []
