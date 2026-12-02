import math, re, threading, time
from pathlib import Path

import pandas as pd
import gradio as gr
import uvicorn
from fastapi import FastAPI
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.middleware.cors import CORSMiddleware

# ── 1. Load GPS data ──────────────────────────────────────────────────────────

GPS1_DIR = Path("GPS1")

def parse_filename_info(filename: str):
    stem = Path(filename).stem
    m = re.match(r"(\d{2})(\d{2})(\d{3})(\d{3})(.+?)\s+GPS([A-Z]+)", stem)
    if m:
        return {
            "source_file": filename,
            "year": int(m.group(1)), "month": int(m.group(2)),
            "doy":  int(m.group(3)), "hour_block": m.group(4),
            "location": m.group(5).strip(), "gps_type": m.group(6),
        }
    return {
        "source_file": filename, "year": None, "month": None,
        "doy": None, "hour_block": None, "location": None, "gps_type": None
    }

def parse_rmc_string(sentence: str):
    try:
        sentence = sentence.split("*")[0]
        fields = sentence.split(",")

        if len(fields) < 10 or fields[2] != "A":
            return None

        raw_lat = fields[3]   # e.g. 2512.3456
        lat_dir = fields[4]
        raw_lon = fields[5]   # e.g. 07940.6543
        lon_dir = fields[6]

        # Latitude: ddmm.mmmm
        lat_deg = int(raw_lat[:2])
        lat_min = float(raw_lat[2:])
        lat = lat_deg + lat_min / 60.0
        if lat_dir == "S":
            lat = -lat

        # Longitude: dddmm.mmmm
        lon_deg = int(raw_lon[:3])
        lon_min = float(raw_lon[3:])
        lon = lon_deg + lon_min / 60.0
        if lon_dir == "W":
            lon = -lon

        return {
            "Lat Deg": lat_deg,
            "Lat Min": lat_min,
            "Lat Dir": lat_dir,
            "Lon Deg": lon_deg,
            "Lon Min": lon_min,
            "Lon Dir": lon_dir,
            "latitude": lat,
            "longitude": lon,
            "SOG": float(fields[7]) if fields[7] else None,
            "True Course": float(fields[8]) if fields[8] else None,
        }

    except (ValueError, IndexError):
        return None

dfs = []
for f in sorted(f for f in GPS1_DIR.glob("*GPSRMC String*.dat") if "String" in f.name):
    df = pd.read_csv(f, sep="\t", skiprows=1)
    df.columns = df.columns.str.strip()

    parsed = df["RMC String"].apply(parse_rmc_string)
    mask = parsed.notna()
    df = df[mask].copy()

    parsed_df = pd.DataFrame(parsed[mask].tolist(), index=df.index)
    df = pd.concat([df, parsed_df], axis=1)

    df["computer_datetime"] = (
        df["Computer Date"].astype(str).str.strip() + " " +
        df["Computer Time"].astype(str).str.strip()
    )

    for k, v in parse_filename_info(f.name).items():
        df[k] = v

    dfs.append(df)

rmc_df = pd.concat(dfs, ignore_index=True)
print(f"Loaded {len(rmc_df)} GPS rows")

TAIL = 1000
ARROW_SCALE = 0.002
ROWS_PER_TICK = 1

# tolerance so tiny GPS jitter in harbor does not count as "left harbor"
MOVE_THRESHOLD_DEG = 0.00005   # ~5–6 meters latitude scale

def haversine_m(lat1, lon1, lat2, lon2):
    import math
    R = 6371000  # meters

    p1 = math.radians(lat1)
    p2 = math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)

    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * R * math.asin(math.sqrt(a))

def find_departure_idx(df, radius_m=80, sustain=5):
    """
    Start when vessel has been outside an 80 m radius from the initial point
    for 5 consecutive rows.
    """
    if df.empty:
        return 0

    start_lat = float(df.iloc[0]["latitude"])
    start_lon = float(df.iloc[0]["longitude"])

    outside_count = 0

    for i in range(len(df)):
        lat = float(df.iloc[i]["latitude"])
        lon = float(df.iloc[i]["longitude"])

        d = haversine_m(start_lat, start_lon, lat, lon)

        if d > radius_m:
            outside_count += 1
            if outside_count >= sustain:
                return i - sustain + 1
        else:
            outside_count = 0

    return 0

START_IDX = find_departure_idx(rmc_df, radius_m=80, sustain=5)
print(f"Starting playback at departure index: {START_IDX}")
if len(rmc_df) > 0:
    print(
        "Departure row:",
        START_IDX,
        rmc_df.iloc[START_IDX]["computer_datetime"],
        rmc_df.iloc[START_IDX]["latitude"],
        rmc_df.iloc[START_IDX]["longitude"],
    )

# ── 2. Shared playback state ──────────────────────────────────────────────────

_lock  = threading.Lock()
_state = {"idx": START_IDX, "playing": False}

def _row_to_state(idx: int, playing: bool) -> dict:
    idx = max(0, min(int(idx), len(rmc_df) - 1))
    row = rmc_df.iloc[idx]

    lat = float(row["latitude"])
    lon = float(row["longitude"])

    bear = None if pd.isna(row["True Course"]) else float(row["True Course"])
    sog = None if pd.isna(row["SOG"]) else float(row["SOG"])

    trail_start = max(START_IDX, idx - TAIL + 1)
    trail_df = rmc_df.iloc[trail_start:idx + 1]

    trail = [
        [float(a), float(b)]
        for a, b in zip(trail_df["latitude"].tolist(), trail_df["longitude"].tolist())
    ]

    arrow_end = None
    if bear is not None:
        # note: this is your existing simple arrow logic
        arrow_end = [
            float(lat + ARROW_SCALE * math.cos(math.radians(bear))),
            float(lon + ARROW_SCALE * math.sin(math.radians(bear))),
        ]

    doy_val = row["doy"]
    doy = None if pd.isna(doy_val) else int(doy_val)

    return {
        "idx": int(idx),
        "total": int(len(rmc_df)),
        "playing": bool(playing),
        "lat": lat,
        "lon": lon,
        "bearing": bear,
        "sog": sog,
        "arrow_end": arrow_end,
        "trail": trail,
        "time": str(row["computer_datetime"]),
        "doy": doy,
        "source_file": str(row["source_file"]),
    }

def get_state() -> dict:
    with _lock:
        return _row_to_state(_state["idx"], _state["playing"])

def set_idx_playing(idx: int, playing: bool):
    with _lock:
        _state["idx"] = max(0, min(int(idx), len(rmc_df) - 1))
        _state["playing"] = playing

# ── 3. Background playback thread ─────────────────────────────────────────────

def _playback_loop():
    while True:
        time.sleep(1.0)
        with _lock:
            if not _state["playing"]:
                continue

            next_idx = _state["idx"] + ROWS_PER_TICK
            if next_idx >= len(rmc_df) - 1:
                _state["idx"] = len(rmc_df) - 1
                _state["playing"] = False
            else:
                _state["idx"] = next_idx

_thread = threading.Thread(target=_playback_loop, daemon=True)
_thread.start()

# ── 4. FastAPI app ─────────────────────────────────────────────────────────────

api = FastAPI()
api.add_middleware(
    CORSMiddleware,
    allow_origins=["*"], allow_methods=["*"], allow_headers=["*"],
)

@api.get("/gps/state")
def gps_state():
    return JSONResponse(get_state())

LEAFLET_HTML = """<!DOCTYPE html>
<html>
<head>
<meta charset="utf-8">
<title>GPS Map</title>
<link rel="stylesheet" href="https://unpkg.com/leaflet@1.9.4/dist/leaflet.css">
<script src="https://unpkg.com/leaflet@1.9.4/dist/leaflet.js"></script>
<style>
  html, body, #map { margin:0; padding:0; width:100%; height:100%; }
  #hud {
    position:absolute; top:10px; right:10px; z-index:1000;
    background:rgba(0,0,0,0.65); color:#fff;
    font:13px/1.6 monospace; padding:8px 12px;
    border-radius:6px; min-width:180px;
  }
  #autocenter-btn {
    position:absolute; bottom:30px; right:10px; z-index:1000;
    background:#1a73e8; color:#fff; border:none;
    padding:6px 12px; border-radius:4px; cursor:pointer; font-size:13px;
  }
</style>
</head>
<body>
<div id="map"></div>
<div id="hud">Loading…</div>
<button id="autocenter-btn" onclick="toggleAutoCenter()">📍 Auto-center: ON</button>
<script>
var map = L.map('map').setView([25.0, -80.0], 13);
L.tileLayer('https://{s}.tile.openstreetmap.org/{z}/{x}/{y}.png', {
  attribution: '© OpenStreetMap contributors', maxZoom: 19
}).addTo(map);

var boatMarker = null;
var trailLine  = L.polyline([], { color:'#1a73e8', weight:3, opacity:0.8 }).addTo(map);
var arrowLine  = L.polyline([], { color:'#e8340a', weight:3, opacity:0.9 }).addTo(map);
var autoCenter = true;
var initialized = false;

map.on('dragstart', function() { autoCenter = false; updateACBtn(); });

function toggleAutoCenter() {
  autoCenter = !autoCenter;
  updateACBtn();
}
function updateACBtn() {
  document.getElementById('autocenter-btn').textContent =
    '📍 Auto-center: ' + (autoCenter ? 'ON' : 'OFF');
}

function makeIcon(sog, bearing) {
  var s = sog     != null ? sog.toFixed(1)     + ' kn' : '–';
  var b = bearing != null ? bearing.toFixed(0) + '°'   : '–';
  return L.divIcon({
    className: '',
    html: '<div style="width:14px;height:14px;background:#1a73e8;border:2px solid #fff;'
        + 'border-radius:50%;box-shadow:0 0 5px rgba(0,0,0,.5)"></div>'
        + '<div style="background:rgba(0,60,120,.85);color:#fff;font:11px monospace;'
        + 'padding:1px 5px;border-radius:3px;margin-top:2px;white-space:nowrap">'
        + s + ' | ' + b + '</div>',
    iconAnchor: [7, 7]
  });
}

function poll() {
  fetch('/gps/state')
    .then(function(r) { return r.json(); })
    .then(function(d) {
      var pos = [d.lat, d.lon];

      if (!initialized) {
        map.setView(pos, 15);
        boatMarker = L.marker(pos, { icon: makeIcon(d.sog, d.bearing) }).addTo(map);
        initialized = true;
      }

      boatMarker.setLatLng(pos);
      boatMarker.setIcon(makeIcon(d.sog, d.bearing));
      trailLine.setLatLngs(d.trail);
      arrowLine.setLatLngs(d.arrow_end ? [pos, d.arrow_end] : []);

      if (autoCenter && d.playing) {
        map.panTo(pos, { animate:true, duration:0.4 });
      }

      document.getElementById('hud').innerHTML =
        '<b>Row:</b> ' + (d.idx+1) + ' / ' + d.total + '<br>' +
        '<b>Time:</b> ' + d.time + '<br>' +
        '<b>SOG:</b> '  + (d.sog != null ? d.sog.toFixed(2) + ' kn' : 'N/A') + '<br>' +
        '<b>Bearing:</b> ' + (d.bearing != null ? d.bearing.toFixed(1) + '°' : 'N/A') + '<br>' +
        '<b>DOY:</b> '  + d.doy + '<br>' +
        '<b>Playing:</b> ' + d.playing;
    })
    .catch(function(e) { console.warn('poll error', e); });
}

setInterval(poll, 500);
poll();
</script>
</body>
</html>"""

@api.get("/map", response_class=HTMLResponse)
def map_page():
    return LEAFLET_HTML

# ── 5. Gradio UI ───────────────────────────────────────────────────────────────

def make_status():
    s = get_state()
    sog_t  = f"{s['sog']:.2f} kn" if s['sog'] is not None else "N/A"
    bear_t = f"{s['bearing']:.1f}°" if s['bearing'] is not None else "N/A"
    return (
        f"Playing:  {s['playing']}\n"
        f"Row:      {s['idx']+1} / {s['total']}\n"
        f"Time:     {s['time']}\n"
        f"Speed:    {sog_t}\n"
        f"Bearing:  {bear_t}\n"
        f"DOY:      {s['doy']}\n"
        f"File:     {s['source_file']}\n"
        f"Start idx: {START_IDX}\n"
        f"Rows/tick: {ROWS_PER_TICK}"
    )

def cb_play():
    s = get_state()
    set_idx_playing(s["idx"], True)
    return make_status()

def cb_pause():
    s = get_state()
    set_idx_playing(s["idx"], False)
    return make_status()

def cb_reset():
    set_idx_playing(START_IDX, False)
    return make_status()

def cb_step():
    s = get_state()
    set_idx_playing(min(s["idx"] + ROWS_PER_TICK, len(rmc_df) - 1), False)
    return make_status()

def cb_refresh():
    return make_status()

MAP_URL = "http://localhost:7860/map"

with gr.Blocks(title="GPS Playback") as gradio_app:
    gr.Markdown("## Live GPS Playback")
    gr.Markdown(
        f'Map opens at: **<a href="{MAP_URL}" target="_blank">{MAP_URL}</a>**'
    )

    gr.HTML(f'<iframe src="{MAP_URL}" style="width:100%;height:560px;border:1px solid #ddd;border-radius:6px;"></iframe>')

    with gr.Row():
        play_btn    = gr.Button("▶ Play")
        pause_btn   = gr.Button("⏸ Pause")
        reset_btn   = gr.Button("⏮ Reset")
        step_btn    = gr.Button("⏭ Step")
        refresh_btn = gr.Button("🔄 Refresh Status")

    status = gr.Textbox(label="Playback Status", lines=10, value=make_status())

    play_btn.click(cb_play, outputs=status)
    pause_btn.click(cb_pause, outputs=status)
    reset_btn.click(cb_reset, outputs=status)
    step_btn.click(cb_step, outputs=status)
    refresh_btn.click(cb_refresh, outputs=status)

app = gr.mount_gradio_app(api, gradio_app, path="/")

if __name__ == "__main__":
    print("\nOpen:  http://localhost:7860/     ← Gradio controls")
    print("       http://localhost:7860/map  ← standalone Leaflet map\n")
    uvicorn.run(app, host="127.0.0.1", port=7860)