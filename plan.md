# Bonsai — Walton Smith Data Visualization App: Finish Plan

## Project context

- **What:** A live, auto-updating Gradio web app for the **R/V Walton Smith** (University of Miami Rosenstiel School). Crew members open it in a browser from any computer on the ship's LAN.
- **Team:** Ruhan Haq (heading + GPS graphs, app layout), Jenny (CTD graphs), Hannah Beatty (bathymetric map, final integration and on-board testing), Isaiah Wang (project lead, graduated), Campbell.
- **Science contact:** Guillaume (Gui) Novelli, gnovelli@miami.edu. He specified the ADCP plots.
- **Current state:** Ruhan's `bonsai_app.py` already combines his code with Jenny's: Home, Graphical View (hbin/gbin) and CTD Dashboard tabs. Still missing: Hannah's map tab, the ADCP tab, the bug fixes below, and LAN deployment.

## Data sources

| Stream | Format | Filename pattern | Notes |
|---|---|---|---|
| Ship heading | UHDAS `.hbin` | `wsYYYY_DOY_SECONDS.hbin` | Columns: dday, gyro heading, POSMV heading (currently hardcoded as 3) |
| GPS navigation | UHDAS `.gbin` | `wsYYYY_DOY_SECONDS*.gbin` | Columns: dday, lon (0–360), lat, quality, HDOP, … (currently hardcoded as 6) |
| CTD casts | `.csv` (Seabird export) | any `*.csv` | Columns include `Pressure [Digiquartz db]`, `Temperature [ITS-90 deg C]`, `Conductivity [S/m]`, optional oxygen and secondary sensor |
| ADCP plots | `.png` (made by UHDAS) | see the ADCP section | Display only, no plotting needed |
| Bathymetry | GEBCO 2024 NetCDF | — | Offline, for the map basemap |

Binary hbin/gbin files have an ASCII header, then little-endian float64 (`<f8`) data. The current readers look for the header line that contains `<f8` and read everything after it.

## Gui's ADCP requirements (email, Apr 13)

1. **Surface current arrows on a map** from the WH600: `[daynumber]_wh600_shallow.png`
2. **Contour profiles** from the OS75nb (or OS75bb) as a function of latitude, longitude and day:
   - `[daynumber]_os75nb_latcont.png`
   - `[daynumber]_os75nb_loncont.png`
   - `[daynumber]_os75nb_ddaycont.png`

---

## Step 0 — Set up the repo

- [ ] Put `bonsai_app.py` (Ruhan's code) and `bathy_basemap.py` (Hannah's) in one folder.
- [ ] Move the hardcoded Windows paths (`C:\Users\ruhan\...`) into `config.py`, or read them from environment variables:
  - `HBIN_FOLDER`, `GBIN_FOLDER`, `CTD_FOLDER`, `ADCP_FOLDER`, `GEBCO_PATH`, `POLL_INTERVAL`, `PORT`
- [ ] Add a `requirements.txt` with pinned versions: `gradio`, `numpy`, `matplotlib`, `pandas`, `xarray`, `netCDF4`, and optionally `gsw`.
  - **Pinning Gradio matters.** The current code passes `css` to `gr.Blocks()` and `theme` to `launch()`. Gradio 5 and 6 differ on where these go (6 moved both to `launch()`). Choose one version and make the code match it.
- [ ] Create a `sample_data/` folder with real hbin, gbin, CTD and ADCP files for testing (Jenny's files are in the team Google Drive folder).

## Step 1 — Fix the existing code

### Must fix (wrong data or unusable)

- [ ] **Salinity is wrong by about 10×.** `compute_salinity` divides conductivity in **S/m** by `42.914`, but that constant is in **mS/cm**; for S/m it is `4.2914`. The function also skips PSS-78's temperature and pressure corrections, so seawater reads about 3 PSU instead of about 36.
  - Fix, in order of preference:
    1. Use the salinity column already in the CSV, if there is one (e.g. `Salinity, Practical [PSU]`).
    2. `gsw.SP_from_C(C_Sm * 10, T90, p_dbar)`
    3. A full PSS-78 implementation (conductivity ratio, Rp, rT, Rt, then the a_i/b_i polynomial with T68 = 1.00024·T90).
  - Test: C = 4.2914 S/m, T = 15 °C, p = 0 should give S = 35.000.
- [ ] **hbin and gbin interpret time differently.**
  - hbin: `midnight_of_file_date + dday`
  - gbin: `Jan 1 + dday − 1`
  - At least one is wrong. In UHDAS/CODAS, `dday` is decimal day of year counted from zero (Jan 1 00:00 = 0.0), so both should use **`datetime(year,1,1) + timedelta(days=dday)`**.
  - Check: the seconds-of-day in the filename should match the fractional part of the first `dday` in the file.
- [ ] **The app only listens on localhost.** `launch()` defaults to 127.0.0.1, so crew on other machines can't connect. Use:
  ```python
  app.launch(server_name="0.0.0.0", server_port=7860)
  ```

### Should fix (the app runs for days during a cruise)

- [ ] **Memory leak.** Every refresh creates pyplot figures and never closes them. Call `matplotlib.use("Agg")` at the top and build `matplotlib.figure.Figure()` objects directly instead of `plt.subplots`. pyplot is also not thread-safe with several users at once.
- [ ] **Every file is re-read on every tick, for each panel.** Startup and refresh get slower as the cruise goes on. Cache the parsed result per file, keyed on `(path, mtime, size)`, and parse only new or changed files.
- [ ] **Unnecessary redraws.** If the data signature hasn't changed since the last tick, return `gr.skip()` instead of re-rendering. This also prevents flicker (the reason Plotly was rejected).
- [ ] **Column counts are hardcoded** (`ncols = 3` and `ncols = 6`). Parse the column count and names from the hbin/gbin header.
- [ ] **Minor:**
  - Move `import pandas as pd` to the top of the file.
  - The CTD suptitle prints negative longitude followed by "°W". Print `abs(lon)` with °W/°E based on the sign.
  - The gbin `quality` column is read but never used. Use it to filter out bad fixes.
  - The CTD folder isn't polled; it has a refresh button. Optionally add it to the timer.

## Step 2 — Map tab (Hannah)

- [ ] Add a `🗺️ Live Map` tab.
- [ ] **At startup:** render the GEBCO basemap **once** (from `bathy_basemap.py`) and cache it as an RGB ndarray plus its extent `(lon_min, lon_max, lat_min, lat_max)`.
  - Extent: auto-fit to the gbin track with padding, or a fixed cruise area as a setting. Re-render only if the ship leaves the extent.
- [ ] **On every tick:** draw only the dynamic overlays on top of `ax.imshow(cached_array, extent=...)`:
  - Track trail (the last N hours or the whole cruise, configurable)
  - Current position marker (latest gbin fix)
  - Heading arrow (latest hbin gyro or POSMV heading)
- [ ] Status line: last fix time (UTC), lat/lon, heading, HDOP.
- [ ] Reuse `load_all_gbin_data` and `load_all_hbin_data` with the Step 1 caching. Don't write new readers.
- [ ] Optional: add a "Track on bathymetry" choice to the Graphical View dropdowns.

## Step 3 — ADCP tab (Gui's requirements)

- [ ] Add a `🌀 ADCP` tab and the `ADCP_FOLDER` setting.
- [ ] Scan the folder with a regex such as `^(\d+)_(wh600_shallow|os75nb_latcont|os75nb_loncont|os75nb_ddaycont|os75bb_latcont|os75bb_loncont|os75bb_ddaycont)\.png$` and group the files by day number.
- [ ] **Day dropdown** that defaults to the newest day.
- [ ] **2×2 grid** of `gr.Image`:
  - WH600 shallow (surface currents) | OS75 lat contour
  - OS75 lon contour | OS75 dday contour
- [ ] Prefer `os75nb` and fall back to `os75bb` for each image. Show which instrument was used.
- [ ] Missing image: show a "Not yet available for day N" placeholder.
- [ ] Rescan on the timer so new days appear without a restart. Keep the user's selected day unless they had the newest day selected; in that case, advance to the new newest day.

## Step 4 — Home tab and testing

- [ ] Add rows to the Home tab's table for **Live Map** (GEBCO + gbin/hbin) and **ADCP** (UHDAS PNG products).
- [ ] **Replay script** (`replay.py`): copies files from `sample_data/` into the watched folders one at a time, at an interval, to simulate live data arriving.
- [ ] Test plan:
  - [ ] Each tab renders with sample data.
  - [ ] Empty folders show friendly placeholders, not errors.
  - [ ] New files appear within one poll interval.
  - [ ] Salinity reads about 34–37 PSU for Florida Straits water.
  - [ ] Timestamps match the filename times.
  - [ ] The app runs for 1+ hours under replay without memory growth (watch Task Manager or `htop`).
  - [ ] It opens from a second device on the same network at `http://<host-ip>:7860`.
  - [ ] Two browser sessions at once, with different dropdown selections, don't interfere.

## Step 5 — Hand-off to Rosenstiel

- [ ] `README.md`: setup, `pip install -r requirements.txt`, how to set the folder paths, how to run it, the port, and how the crew opens it (`http://<ship-pc-ip>:7860`).
- [ ] Ask the ship's tech or the Rosenstiel team:
  - Which UHDAS directories hold hbin, gbin and the ADCP PNGs on the ship PC
  - Which machine will host the app, its OS, and whether Python is installed
  - Firewall/port rules on the ship network
- [ ] Optional: a start-up script (`run_bonsai.bat` / `.sh`) or a service, so the app starts when the machine boots.
- [ ] Email Isaiah, Ruhan and Gui with the final version and the README.

---

## Status, assumptions, remaining work and questions (updated 2026-11-30)

Steps 0–4 and most of Step 5 are implemented in the `bonsai/` package. See
`summary_of_work.md` for what was built, and `README.md` for how to run it. The original
prototypes are archived in `early_work/`.

### Assumptions made

**Data formats**
- **UHDAS `.gbin`:** if the header doesn't name the columns, they are assumed to be
  `dday, lon, lat, quality, hdop, extra` (from this plan and the original reader).
  `.hbin` is assumed to be `dday, gyro, posmv`. Neither has been checked against a real
  file; both can be changed in `bonsai.toml` (`gbin_columns`, `hbin_columns`).
- **UHDAS header:** column names are read from any header line that contains a
  `dday`/`u_dday` token. The binary data starts after the line that contains `<f8`.
- **UHDAS time:** `dday` is a zero-based decimal day of the year (Jan 1 00:00 UTC = 0.0),
  per CODAS. `dday` (GPS time) is preferred over `u_dday` (computer clock).
- **NMEA `.dat` logs:** files are named `YYYY MM DOY HH<location> GPS<TYPE> String.dat`
  (6-hour blocks at 1 Hz). The format is two header lines, then
  `MM/DD/YYYY <tab> HH:MM:SS.fff <tab> sentence`. Only the `… String.dat` files are read;
  the pre-parsed `.dat` tables are ignored.
- **Logger appends:** the logger appends to the current block while it runs, so files are
  tailed by byte offset. A block untouched for 15 minutes counts as finished and is cached.
- **Timestamps:** the computer date is combined with the sentence's own UTC time of day,
  rolled ±1 day across midnight. This assumes the logging PC's clock is within 12 h of UTC.
  The Raymarine RMC date field (`260205`) is wrong, so it is ignored.
- **Which GPS:** GPS2 (Applanix POS MV, "E.T. Shop" files plus `GPS1PASHR`) is the default,
  because it supplies heading, roll and pitch. GPS1 (Raymarine, bridge) gives position only.
- **Sentences used:** RMC for position/SOG/COG, GGA for quality/HDOP/satellites (matched to
  RMC within 1 s), and HDT/THS/PASHR for heading. VTG and PRDID are skipped as redundant.
- **CTD exports:** Seabird CSV exports. Columns are found by name pattern (pressure,
  temperature, conductivity, salinity, oxygen, `_1`/`2` for the secondary sensor).
  Conductivity units come from the column name; if there's no unit, values under 10 are
  taken as S/m.
- **ADCP products:** PNG names follow Gui's pattern, `[day]_wh600_shallow.png` and
  `[day]_os75{nb,bb}_{lat,lon,dday}cont.png`, with nb preferred over bb.

**Quality control**
- A fix is rejected when GGA quality is below 1, HDOP is above 10, the implied speed is
  above 40 kn (a GPS glitch), or it is a duplicate or out of order.
- After 30 consecutive "jumps" the new position is accepted as the new reference.
- Where the source doesn't give SOG/COG (e.g. UHDAS), they are derived from a fix at least
  10 s earlier.
- Data counts as **stale** after 30 s with no new fix arriving.

**Deployment and map**
- One PC on the ship hosts the app on port 7860. Crew reach it over the ship LAN; there is
  no internet at sea. The host OS is unknown, so Windows and Linux are both supported.
- Operating region: Gulf of Mexico + Caribbean (lon −98 to −60, lat 15 to 31).
- **Bathymetry:** rendered once in port into map tiles (MBTiles) by `tools/prepare_maps.py`,
  instead of a matplotlib image redrawn every tick, so the map zooms smoothly. It replaces
  `bathy_basemap.py`, which is lost. Data: NOAA ETOPO 2022 (15″) and the NOAA Coastal
  Relief Model (3″) from NOAA ERDDAP; standard blue depth colours (Hannah tried Gui's
  UHDAS tan/brown style, then chose standard colours, 2026-12-01).
- **Raster + vector (2026-12-01, after reviewing chart software):** nautical charts are
  vector now (NOAA has retired its raster charts), but depth data stays a grid everywhere,
  including the new S-102 standard, GMRT and BlueTopo. Research-ship displays such as
  CORIOLIX use Leaflet over cached GMRT plus an ENC layer. So Bonsai keeps raster depth colours
  (WebP, stored only to each grid's native zoom: 120 MB → 7 MB) and draws contours as vector
  lines from the grids on request. It stays on Leaflet: MapLibre would need WebGL on every
  ship PC for little saving. Contours and colour bands sit half a metre shallow of their label
  (the grids hold whole metres), which stops staircase lines on flat banks.
- **Own grids** are loaded in port by whoever runs the host (`prepare_maps.py --input`), not
  uploaded from the web page. This matches ship practice (CORIOLIX: layers "by request or by
  editing the map configuration file"; Sikuliaq: grids requested at the pre-cruise meeting),
  and keeps random uploads from filling the host's disk.
- **Network nav (UDP):** assumed to be one NMEA sentence per datagram (the de-facto
  convention), on port 10110 unless the ship says otherwise. Received sentences are thinned
  to 1 Hz per type and recorded in the logger-file format.
- **NOAA charts:** NOAA retired its raster chart (RNC) tile service, so chart imagery comes
  from the ENC Chart Display Service (US waters only, not for navigation). Optional.
- **No online layers:** Esri's Ocean basemap may only be used offline inside Esri software,
  and OpenStreetMap forbids bulk tile downloads, so the map is offline-only.
- **Science viewer, not a navigation display:** no bridge/night mode (confirmed with Hannah).
- **Stack:** Gradio is pinned to 6.11 (css/theme are passed to `mount_gradio_app`), on
  Python 3.12.

### Remaining work

- [ ] **Verify UHDAS on real files:** copy one real `.gbin` and `.hbin` into `gps_nav/` and
      `ship_heading/`, set `nav_source = "uhdas"`, and confirm the positions, headings and
      time match the filename (Step 1 check). Adjust `gbin_columns`/`hbin_columns` if needed.
- [ ] **Real sample files:** add real CTD casts (Jenny's, from the team Drive) and ADCP PNGs
      to `sample_data/`, and check those tabs. So far they are tested only with synthetic
      files.
- [x] **Bathymetry:** built for the Gulf + Caribbean overview, the Florida Straits and the
      Miami/Keys coast (`tools/prepare_maps.py`). The old `etopo1_bathymetry.mbtiles` was
      removed on 2026-12-01 (a copy is kept outside the project).
- [x] **Map upgrade (2026-12-01):** WebP tiles, vector contours with labels, bring-your-own grids
      (NetCDF/GeoTIFF/ASCII/XYZ, checked with real GMRT downloads), station-plan overlays,
      NMEA-over-UDP nav source, echosounder depth on the map.
- [ ] **CTD file format:** the reader takes Seabird `.csv` exports only. The ship's Seabird
      processing normally writes `.cnv` files: find out what the ship produces, and add a `.cnv`
      reader if needed (standard text format, small job).
- [ ] **Autostart vs network shares (Windows):** the autostart task runs as SYSTEM, which on a
      ship network without a Windows domain usually can't read shared folders on other PCs
      (and can't see mapped drive letters). If data is read from another PC's share, run the
      task as a normal user account with its password, use UNC paths (`\\pc\share\GPS2`),
      or use the UDP nav feed.
- [x] **Load test (2026-12-01):** 8 min of live replay at 20× with 3 simulated users: no errors,
      never stale, memory flat (~340 MB). Fixed: live fixes going out before their GGA line.
- [ ] **UDP nav on the ship:** confirm the port and sentence list with the ship tech, then
      run with `nav_source = "udp"` and check the map goes LIVE. So far tested only with
      `tools/replay.py udp`.
- [ ] **Browsers on ship PCs:** confirm they show WebP tiles (2020+ browsers). If not, rebuild with
      `prepare_maps.py --render-only --format png`.
- [ ] Optional: NOAA ENC chart features (channels, buoys, restricted areas) as a vector layer,
      via GDAL + tippecanoe. US waters only. Deferred, since Bonsai is not a navigation display.
- [ ] **NOAA charts (optional):** `tools/prepare_maps.py --charts florida-straits` in port.
- [ ] **Remaining Step 4 test-plan items:** a 1+ hour run under `tools/replay.py` while
      watching memory; opening the app from a second device on the LAN; two browser
      sessions with different selections. The automated tests (76 passing) and a 20×
      replay test have already been done.
- [ ] **Install on the ship host:** run `run_bonsai.bat` or `.sh`. For autostart, use
      `deploy/install_windows_autostart.ps1` (Windows, also opens the firewall port) or
      `deploy/bonsai.service` (Linux).
- [ ] **Version control:** the project is a git repo; share it with the team. The map data
      (public NOAA grids and tiles, ~25 MB) is included so a clone has a working map; ship
      data (nav logs, UDP recordings, UHDAS, CTD, ADCP) is excluded by `.gitignore`.
- [ ] **Hand-off:** email Isaiah, Ruhan and Gui the final version, the README and
      `summary_of_work.md`.
- [ ] Optional: hbin heading-difference plot (gyro − POS MV), CTD cast locations on the
      map, and ADCP surface vectors as a map overlay.

### Questions to ask

**Ship tech / Rosenstiel team**
- Which nav feed should the app use on board: the LabVIEW NMEA `.dat` loggers, UHDAS
  `.gbin`/`.hbin`, or NMEA over UDP from the nav system? What are the exact folder paths, or
  the network share, on the ship PC? For UDP: which port, broadcast or unicast, and which
  sentences (is echosounder depth, DPT/DBT, included)?
- Does the logger append to the current 6-hour file continuously (needed for live updates),
  or does it write each file only when the block ends?
- Is the logging PC's clock set to UTC or local time?
- Which machine will host the app? Its OS, whether Python 3.11+ is installed, and whether
  admin rights are available for autostart and the firewall.
- Is TCP port 7860 open on the ship LAN, or is another port preferred? Should access be
  password-protected?
- Is there ever internet on board (VSAT)? This decides whether the online map layers are
  worth keeping on.
- Which heading sensor is authoritative for display: POS MV, the gyro, or another HDT
  source?

**Gui Novelli (science)**
- Where does UHDAS write the ADCP PNGs on the ship, and how often are they updated?
  (Answered from Gui's samples: the file day number is the integer part of the zero-based
  `dday`, e.g. `232_…png` = 21 Aug 2023, and the plots cover a rolling ~1.5-day window.)
- Is the OS75nb-first, OS75bb-fallback rule right?
- Is ETOPO1/GEBCO resolution enough for the bathymetry basemap, or is a higher-resolution
  local survey grid available?

**Team (Ruhan, Jenny, Isaiah)**
- Can you share real `.gbin`/`.hbin` files (the ones `ruhan_work.py` was built on) so the
  column order can be checked?
- Which CTD export columns do Jenny's casts actually contain (salinity column present? which
  oxygen units?)
- Does the team agree with retiring `bathy_basemap.py` in favour of pre-rendered map tiles?
