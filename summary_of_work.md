# Summary of work (updated 2026-12-01)

A live science-data web app for the **R/V F.G. Walton Smith**. It runs on one computer on
board, needs **no internet at sea**, and anyone on the ship network opens it in a browser at
`http://<host-ip>:7860`. Setup and use: `README.md`. Open questions: `plan.md`.

## What it does

| Tab | Shows |
|---|---|
| **Home** | Status of every data stream (live / stale / missing) |
| **Live Map** | Ship position, heading, track and course vector on an offline, zoomable bathymetry map, with labelled depth contours, cruise station plans and the depth under the ship |
| **Graphical View** | Ruhan's charts, two panels side by side: Both Headings, Gyro Only, POSMV Only, GPS Track, HDOP vs Time (plus Speed Over Ground) |
| **CTD Casts** | Jenny's profile dashboard, with corrected salinity |
| **ADCP** | Gui's four UHDAS products per day: WH600 surface currents on top, the three OS75 sections below |

**The map** uses standard blue depth colours, with depth contours from 10 m to 5000 m, a
depth legend, and the depth under the cursor. Inland water such as Lake Okeechobee is shown
separately from the sea. Detail varies by area:
- Gulf of Mexico + Caribbean: ~900 m
- Florida Straits: ~460 m
- Miami, the Keys and Bimini: ~90 m
- Miami harbour and Biscayne Bay: ~10 m

All map data is free NOAA data, downloaded once in port with `tools/prepare_maps.py`.
The map is a mix of raster and vector, which is how chart software works too:
- **Depth colours and hillshade** are pre-rendered WebP images, stored only down to the zoom
  that matches the data. Closer zooms are drawn by the app when needed, with smooth
  coastlines (traced on a smooth surface, not along grid cells) and soft shading.
- **Depth contours** are vector lines that the app draws live from the depth grids. They stay
  sharp at every zoom, have depth labels, and take no disk space.
- **Size:** 7 MB of tiles plus 18 MB of depth grids, down from about 190 MB (2026-12-01).

**Bring your own grid:** before a cruise, a better grid of the work area (GMRT, BlueTopo,
GEBCO, old multibeam) can be added in port with `prepare_maps.py --input`. It reads NetCDF,
GeoTIFF, ESRI ASCII or gridded XYZ, and says how big the result will be before building.
This matches how research ships do it: the tech loads requested grids before departure.

**Station plans and waypoints:** CSV, GPX, KML or GeoJSON files in `overlays/` show as map
layers.

**Navigation** comes from the ship's NMEA logger files (`… String.dat`), UHDAS
`.gbin`/`.hbin` files, or NMEA sentences sent over the ship network (UDP), set in
`bonsai.toml`. Network nav is recorded in the logger-file format, so the track survives a
restart. Bad GPS fixes are filtered out, and timestamps come from the GPS itself.
If the feed carries echosounder depth (DPT/DBS/DBT), the map shows it next to the map depth.

## Fixed from the prototypes
- **Salinity** was about 10× too low; it now uses the standard formula (PSS-78), checked against TEOS-10.
- **UHDAS time** now uses the zero-based day of year (Jan 1 00:00 = day 0), confirmed against Gui's plots.
- **Log filename dates** were misread; they are now parsed correctly.
- **No internet needed:** the map's scripts and tiles are served locally.
- **Ship-network access:** the app now listens on the network, not just on the host computer.
- **Long cruises:** the memory leak is fixed and data files are no longer re-read on every refresh.
- **Hardcoded paths** moved to the settings file.
- **Gradio** is pinned to version 6.

## Testing
- **Passing:** 76 automated tests, plus checks against real GPS logs (Oct 12–16, 2024) and screenshots of the map.
- **Load test (2026-12-01):** the real logs replayed live at 20× speed while three simulated browsers
  used the map for 8 minutes: no errors, never stale, memory steady at about 340 MB, nav status
  replies in about 13 ms. It found and fixed a live-only bug: about a third of live fixes went
  out before their GGA line was read (no fix quality/HDOP, so they skipped those checks).
- **Checked with real data (2026-12-01):** GMRT grids in all four download formats give the same depths; the
  sample logs replayed over UDP reach the map live.
- **Not yet tried on real files:** UHDAS `.gbin`/`.hbin`, CTD casts and ADCP images. These were checked only with made-up test files.
  The UDP feed has only been tested with replayed logs, not the ship's own nav system.

## Next steps
1. Get real `.gbin`/`.hbin`, CTD and ADCP sample files and check those tabs.
2. From the ship team: which navigation feed to use (logger files, UHDAS, or UDP: which port and
   sentences), which computer hosts the app, and which network port.
3. Install on the ship computer. Test from a second device and run it for several hours.
4. Check the map on the ship computers' browsers (WebP needs a 2020-or-later browser; else build with `--format png`).

## Layout
```
bonsai/     the app          tools/   prepare_maps.py, grid_readers.py, replay.py     tests/   automated tests
deploy/     autostart        tiles/   offline maps     overlays/  station plans      early_work/  original prototypes
```
