# Bonsai — live science data for the R/V F.G. Walton Smith

Bonsai is a small web app that runs on one computer aboard the ship. Anyone on the
ship network can then open it in a browser at `http://<that-computer's-IP>:7860`.
It **works with no internet connection** once it's set up.

| Tab | What it shows | Data it reads |
|---|---|---|
| **Live Map** | Ship position, heading, 6-minute COG/SOG vector and track on an offline, zoomable bathymetry map (standard blue depth colours, sharp labelled depth contours, depth legend, depth under the cursor and under the ship). Cruise station plans and waypoints as layers. Also has measure and follow. | GPS + heading (NMEA `.dat` logs, UHDAS `.gbin`/`.hbin`, **or** NMEA over UDP from the ship's nav system) |
| **Graphical View** | Ruhan's graphs in two panels side by side: Both Headings (Gyro + POSMV), Gyro Compass Only, POSMV Navigation Only, Vessel GPS Track, GPS Accuracy (HDOP) vs Time, plus Speed Over Ground | same as the Live Map |
| **CTD Casts** | Profiles of temperature, salinity (PSS-78), oxygen, and sensor 1 vs 2 | Seabird `.csv` exports |
| **ADCP** | WH600 surface currents and OS75 lat/lon/time contours | UHDAS `.png` products |
| **Home** | Health of every data stream: live, stale or missing | — |

You can also open the map full screen at `http://<ip>:7860/map`, which works well as a
lab display.

---

## 1. Install (once, in port with internet)

Requires Python 3.11+ (3.12 recommended).

```bash
# Windows
run_bonsai.bat                      # creates .venv, installs, starts the app

# Linux / macOS
./run_bonsai.sh
```

To install by hand instead: `python -m venv .venv`, activate it, then run
`pip install -r requirements.txt` followed by `python -m bonsai`.

## 2. Point it at the data: `bonsai.toml`

Every setting has a default. Edit `bonsai.toml` next to the code. Any setting can also be
set with an environment variable `BONSAI_<NAME>`, for example `BONSAI_PORT=8080` or
`BONSAI_DAT_FOLDER=D:\logs\GPS2`.

| Setting | Meaning |
|---|---|
| `nav_source` | `"dat"` for the LabVIEW NMEA loggers (`… GPSRMC String.dat`, `… PASHR String.dat`), `"uhdas"` for UHDAS `.gbin` + `.hbin`, or `"udp"` for NMEA sentences sent over the ship network (see below) |
| `dat_folder` | Folder the NMEA logger writes to. Subfolders are searched too. Point it at one GPS's folder (e.g. `GPS2` = POS MV). |
| `gbin_folder`, `hbin_folder` | UHDAS folders (used when `nav_source = "uhdas"`) |
| `gbin_columns`, `hbin_columns` | Column names, used **only if** a bin file's header doesn't list them. ⚠ Check these against a real UHDAS file. |
| `heading_priority` | Which heading sensor the map uses first, e.g. `["HDT","PASHR","posmv","gyro"]` |
| `udp_port`, `udp_record_folder`, `udp_max_rate_hz` | For `nav_source = "udp"`: the port to listen on (default 10110, the registered NMEA port), where the received nav is recorded, and how many sentences per second of each type to keep (default 1) |
| `ctd_folder`, `adcp_folder` | CTD `.csv` and ADCP `.png` folders |
| `tiles_folder` | Offline maps (`*.mbtiles` and `grids/`). See section 4. |
| `region_bbox` | Overview area that `tools/prepare_maps.py` downloads (default Gulf of Mexico + Caribbean) |
| `overlays_folder` | Station plans, waypoints and planned tracks shown on the map (default `overlays/`). See section 5. |
| `stale_after_s` | The map turns red and shows a warning when no new fix has arrived for this many seconds (default 30) |
| `host`, `port` | `0.0.0.0:7860` makes the app reachable from the ship network |

**What it reads from NMEA logs:** RMC (position, SOG, COG), GGA (fix quality, HDOP,
satellites, matched to RMC by second), heading from HDT, THS or PASHR (PASHR also
gives roll and pitch), and echosounder depth from DPT, DBS or DBT if present. Every
sentence's checksum is verified. Timestamps are true GPS UTC, so they're correct even if
the logging PC's clock runs on local time.

**Nav feed over the ship network (`nav_source = "udp"`).** Many nav systems (and
OpenRVDAS, NMEA multiplexers, OpenCPN) send each NMEA sentence as a UDP packet on the
science network. Bonsai listens on `udp_port` and records the sentences it uses (position,
heading, attitude, depth) to `udp_record_folder` in the same format as the LabVIEW
logger files, at most `udp_max_rate_hz` per sentence type. AIS and other sentences are not
kept. Because of the recording, the cruise track survives a restart, and one day of
1 Hz nav is about 10 MB. Other programs on the same PC can still receive a broadcast feed.
Ask the ship tech for the port; on Windows the firewall must allow it (see below). To try it
on shore, `tools/replay.py udp` sends the sample logs as a fake feed (section 6).

**Quality control:** fixes are dropped when the fix quality is 0, HDOP is above
`max_hdop`, or the position jumps faster than `max_speed_kn` (a GPS glitch). The count of
rejected fixes appears on the Home tab.

## 3. Run

```bash
python -m bonsai                 # or run_bonsai.bat / run_bonsai.sh
python -m bonsai --port 8080 --config /path/to/other.toml
```

On startup the app logs every address it can be reached at, for example
`Open from the ship LAN: http://10.0.1.23:7860/`. Logs go to the console and
to `logs/bonsai.log` (rotated).

**Start automatically when the computer boots:**
- **Windows:** in an Administrator PowerShell, run
  `powershell -ExecutionPolicy Bypass -File deploy\install_windows_autostart.ps1`.
  This registers a startup task and opens TCP 7860 in the Windows firewall. With the
  UDP nav feed, add `-UdpPort 10110` (or the ship's port) to also let the feed in.
- **Linux:** copy `deploy/bonsai.service` to `/etc/systemd/system/`, edit the paths
  and user, then run `sudo systemctl enable --now bonsai`.

**Restarting mid-cruise is cheap.** The whole log history is re-read at startup: 5 days
of 1 Hz logs take from about 10 s to a minute, depending on how busy the computer is. The
map shows "Loading navigation history…" until it's done.

## 4. Offline maps (do this in port, with internet)

One command downloads the depth data and builds the map:

```bash
python tools/prepare_maps.py                  # ~160 MB download the first time, then ~1-2 min to build
```

It downloads public NOAA depth grids into `tiles/grids/` (18 MB) and renders them into
`tiles/bathymetry.mbtiles` (7 MB):

| Area | Data | Detail | Tiles stored to zoom |
|---|---|---|---|
| `region` (Gulf + Caribbean, from `region_bbox`) | NOAA ETOPO 2022 | ~900 m | 8 |
| `florida-straits` | NOAA ETOPO 2022 | ~460 m | 9 |
| `florida-coast` (Miami, Keys, Straits, Bimini) | NOAA Coastal Relief Model | ~90 m | 11 |
| `miami-harbor` (Miami harbour, Virginia Key, Biscayne Bay) | NOAA NCEI Southern Florida coastal DEM | ~10 m | 14 |

The map uses standard bathymetry colours (pale blue on the shelf, darker with depth, light
tan land), with depth bands at 10, 20, 50, 100, 200, 400, 600, 800, 1000 m and every
1000 m below. Enclosed water such as Lake Okeechobee is shown as inland water, not sea.

**Why it is so small.** The colour layer is stored as WebP images, and only down to the
zoom where map pixels match the depth data. Storing finer images would only repeat the
same data, so the app draws closer zooms when asked for them, from the depth grids, and
caches them. Coastlines and depth-band edges stay sharp, traced on a smooth surface rather
than along grid cells, and the shading stays soft. **Depth contours are not baked into the images.** The app draws
them live as vector lines from the depth grids, so they are sharp at every zoom and on
high-resolution screens, carry depth labels, and take no disk space. The same grids give
the depth readout under the cursor and under the ship.

**Seafloor depth doesn't change, so this is needed once, not every trip.** Only add an
area when a cruise goes somewhere new:

```bash
python tools/prepare_maps.py --area bahamas                          # preset area
python tools/prepare_maps.py --bbox -87 28 -84 30.5 --name panhandle  # any box (lon/lat), ETOPO
python tools/prepare_maps.py --list                                  # grids, detail and sizes
python tools/prepare_maps.py --render-only                           # just rebuild the tiles
```

### Bring your own depth grid

Before a cruise, the science party can bring a better grid of the work area: a GMRT
download, NOAA BlueTopo, GEBCO, a NOAA DEM, or multibeam from earlier cruises. Load it
**in port, on the host computer** (finer grids win where they overlap):

```bash
python tools/prepare_maps.py --input cruise_area.tif --name cruise-area --source "GMRT v4"
```

- **Formats:** NetCDF (COARDS/CF, and GMT's older format), single-band GeoTIFF, ESRI ASCII
  grid, or `lon lat z` text that lies on a regular grid. Coordinates must be latitude/longitude.
  Projected grids (UTM etc.) and multi-band GeoTIFFs are refused with the GDAL command that
  converts them.
- **GMRT** (https://www.gmrt.org/GMRTMapTool/): draw the cruise box, then download GeoTIFF,
  ESRI ASCII or netCDF. All of them work.
- Values are elevations (negative = below sea level). For a file of positive depths add
  `--depths-positive`.
- **Size check:** the tool prints how many tiles and MB the new area adds, and asks before
  building more than 50 MB. To shrink it: a smaller `--bbox` (clips the file), `--stride 2`
  (every 2nd cell), or a lower `--maxzoom`. Very large grids are thinned automatically.

**Browsers:** WebP tiles need a browser from 2020 or later (any current Chrome, Edge or
Firefox; Safari 14+ on macOS 11+). For older computers, build with `--format png`. The
map is the same, but about 6× bigger.

**NOAA nautical charts (optional, US waters only):**
`python tools/prepare_maps.py --charts florida-straits` (also `gulf-coast`,
`miami-harbor`). Downloads are rate-limited and resume if interrupted. *Charts are for
situational awareness, not for navigation.*

The app picks up new map files without a restart: just reload the map. If nothing has
been prepared yet, the map falls back to a plain coastline.

## 5. Map controls

| Control | Action |
|---|---|
| **⌖ Follow** (F) | Keep the ship centred. Dragging the map turns it off. |
| **⤢ Track** | Zoom to the whole track |
| **History** | Show 1 h / 6 h / 24 h / 3 days / the whole cruise of track |
| **📏 Measure** (M) | Click points to get distance in nm and the bearing of each leg. Esc ends it. |
| Layer button (top left) | Switch base map (bathymetry, NOAA charts, plain coastline); turn depth contours, the lat/lon grid and station plans on and off |
| Depth legend (under the layer button) | Colour key for the depth bands; click "Depth" to fold it away |
| Cursor readout (bottom left) | Position under the mouse, plus the depth there |

The panel on the right shows UTC time, position (degrees and decimal minutes), SOG,
COG, heading and its source, fix type, HDOP, satellites, roll/pitch, depth and data age.
**DEPTH** shows the echosounder depth when the nav feed carries it (DPT/DBS/DBT) next to
the map's depth at the ship. **LIVE / STALE / NO DATA** shows at a glance whether the feed
is healthy.
`/map?zoom=9` opens the map at a fixed zoom, which is useful for a kiosk display, and
`/map?lat=25.6&lon=-79.8&zoom=10` opens a fixed view with Follow off.

**Station plans, waypoints and planned tracks.** Put `.csv`, `.gpx`, `.kml` or `.geojson`
files in the `overlays/` folder. Each becomes a layer (named after the file) with labelled
points and dashed lines; click a point for its details. A CSV needs latitude and longitude
columns and optionally a name or station column. Positions can be decimal degrees or
degrees and minutes (`25 34.0 N`). See `overlays/README.txt`. Files are picked up on the
next map reload. A file that can't be read is listed with the reason in `/api/health`.

## 6. Testing and simulating live data

```bash
pip install -r requirements-dev.txt
python -m pytest                      # 72 tests: parsers, QC, salinity, maps, contours, grids, overlays, UDP, API, UI
```

**Replay recorded data as if it were live.** This streams the logs line by line at N× speed:

```bash
python tools/replay.py dat --src GPS2/GPS2 --dst live_data/GPS2 --start "2024-10-12 23:30" --speed 10
# in a second terminal
set BONSAI_DAT_FOLDER=live_data/GPS2   (Windows)   |   export BONSAI_DAT_FOLDER=live_data/GPS2
python -m bonsai
```

`tools/replay.py files --src <folder> --dst <folder> --interval 30` copies whole files
(gbin/hbin, CTD casts, ADCP PNGs) one at a time.

**Simulate the ship's network nav feed.** This sends the logs as NMEA over UDP, re-stamped to the current time:

```bash
python tools/replay.py udp --src GPS2 --port 10110 --start "2024-10-14 15:00"
# in a second terminal
set BONSAI_NAV_SOURCE=udp   (Windows)   |   export BONSAI_NAV_SOURCE=udp
python -m bonsai
```

## 7. JSON API (for other ship software)

| Endpoint | Returns |
|---|---|
| `GET /api/nav/latest` | Latest fix, heading, attitude, data age, stale flag |
| `GET /api/nav/track?hours=6` / `?after_seq=N` | Track: a decimated window, or only the points added since sequence number N |
| `GET /api/health` | Status of every stream |
| `GET /api/map/config` | Map settings, available tile layers, depth legend |
| `GET /api/depth?lat=25.7&lon=-80.0` | Depth (or land / inland water) at a point, from the offline grids |
| `GET /api/contours/{z}/{x}/{y}` | Depth contour lines crossing one map tile (vector, JSON) |
| `GET /api/overlays` / `/api/overlays/{id}` | Station-plan layers, and one layer as GeoJSON |
| `GET /tiles/{layer}/{z}/{x}/{y}` | Offline map tiles |

## 8. Code layout

```
bonsai/
  config.py          settings (bonsai.toml + BONSAI_* env vars)
  nav/
    nmea.py          NMEA parsing + checksums
    dat_source.py    LabVIEW .dat logs, read incrementally by byte offset
    uhdas_source.py  UHDAS gbin/hbin source
    udp_source.py    NMEA over UDP: records to logger-format files, read by dat_source
    store.py         NavStore: QC, track buffer, background poller (shared by all users)
  readers/           uhdas.py (binary bins), ctd.py (PSS-78), adcp.py, filecache.py
  bathy.py           depth colours, tile rendering, vector contours, depth lookup
  overlays.py        station plans / waypoints from CSV, GPX, KML, GeoJSON
  tiles.py           MBTiles reader/writer + tile math
  plots.py           matplotlib figures (Agg + Figure API: no pyplot, no memory leak)
  ui.py              Gradio tabs
  server.py          FastAPI app: map page, JSON API, tiles; Gradio mounted at /
  static/            offline map: Leaflet (vendored), map.js/css, coastline GeoJSON
tools/               prepare_maps.py (offline maps, run in port), grid_readers.py (your own grids),
                     replay.py (simulate live data, incl. a UDP nav feed)
overlays/            station plans etc. for the map (see overlays/README.txt)
deploy/              systemd unit, Windows autostart script
tests/
early_work/          original notebook-style prototypes (see early_work/README.md), kept for reference
```

## 9. Open questions for the ship / Rosenstiel team

- Which nav feed should be used on board: the LabVIEW `.dat` loggers, UHDAS
  `.gbin`/`.hbin`, or NMEA over UDP straight from the nav system? For files, where do they
  live on the ship's PC or share? For UDP: which port, and which sentences (does it include
  echosounder depth, DPT/DBT)?
- What exact header and column order do the UHDAS `.gbin`/`.hbin` files have? Run
  `pytest` with a real file copied in, or check that the Home tab shows sensible
  positions, then set `gbin_columns`/`hbin_columns` if needed.
- Which machine will host the app, what OS does it run, and is port 7860 open on the
  ship network?
