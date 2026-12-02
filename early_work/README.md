# Early work (archived)

These are the original exploratory, notebook-style prototypes from before the app was
restructured into the `bonsai/` package. They are kept **for reference only**: they aren't
imported by the app, aren't maintained, and contain known bugs that are fixed in `bonsai/`.

| File | What it was | Superseded by |
|---|---|---|
| `gps_testing.ipynb` | First exploration of the GPS1 `.dat` RMC logs, with a Plotly map redrawn every tick | `bonsai/nav/`, `bonsai/static/map.js` |
| `gps_app.py` | FastAPI + Leaflet playback map that steps through RMC rows (online tiles) | `bonsai/server.py`, `bonsai/static/` |
| `gps_app_v2.py` | Same as `gps_app.py`, with JSON type fixes and notes on the target architecture | same |
| `gps_app_demo.py` | Demo version: starts at harbor departure, longer trail | `tools/replay.py` (live simulation) |
| `ruhan_work.py` | Ruhan's and Jenny's combined Gradio app: hbin/gbin heading and GPS graphs, CTD dashboard | `bonsai/ui.py`, `bonsai/plots.py`, `bonsai/readers/` |

## Known problems in these files (fixed in `bonsai/`)

- **Salinity is off by about 10×** (`ruhan_work.py`). It divides conductivity in S/m by a
  constant in mS/cm and skips the PSS-78 temperature and pressure terms.
- **The filename date regex is wrong** (`gps_app*.py`, notebook). It parses `20241028600`
  as year 20, month 24. The real layout is `YYYY MM DOY HH`.
- **hbin and gbin use different `dday` time conventions** (`ruhan_work.py`).
- **The map needs internet** (`gps_app*.py`). It loads OpenStreetMap tiles and Leaflet
  from a CDN, so it would be blank offshore.
- **Memory leak**: pyplot figures are never closed, and every file is re-read on every
  refresh (`ruhan_work.py`).
- **Hardcoded paths** (`C:\Users\ruhan\…`), and the app listens on localhost only.
- **The notebook says the `.dat` files cover 6 minutes.** They actually cover 6-hour blocks
  at 1 Hz.
