import gradio as gr
import numpy as np
import matplotlib.pyplot as plt
import matplotlib.dates as mdates
import os
import re
from datetime import datetime, timedelta

# ─────────────────────────────────────────────────────────────

HBIN_FOLDER = r"C:\Users\ruhan\OneDrive\Documents\Bonsai\ShipHeading (hbin)"
GBIN_FOLDER = r"C:\Users\ruhan\OneDrive\Documents\Bonsai\Gpsnav (gbin)"
CTD_FOLDER  = r"C:\Users\ruhan\Downloads\Ws286_Beal_CTD-20260505T211616Z-3-001\Ws286_Beal_CTD"

POLL_INTERVAL = 5


# ── HBIN  (Ship Heading)


def parse_hbin_filename(filename):
    match = re.match(r"ws(\d{4})_(\d{3})_(\d+)\.hbin", filename, re.IGNORECASE)
    if not match:
        return None
    year, doy, seconds = int(match.group(1)), int(match.group(2)), int(match.group(3))
    return datetime(year, 1, 1) + timedelta(days=doy - 1, seconds=seconds)


def read_hbin_file(filepath):
    try:
        with open(filepath, "rb") as f:
            while True:
                line = f.readline()
                if not line:
                    return None
                if b"<f8" in line:
                    break
            data = np.fromfile(f, dtype="<f8")
        ncols = 3
        data = data[:len(data) - len(data) % ncols]
        if len(data) < ncols:
            return None
        data = data.reshape(-1, ncols)
        return data[:, 0], data[:, 1], data[:, 2]
    except Exception as e:
        print(f"[WARN] {filepath}: {e}")
        return None


def get_sorted_hbin_files(folder):
    if not os.path.isdir(folder):
        return []
    entries = []
    for fname in os.listdir(folder):
        if not fname.lower().endswith(".hbin"):
            continue
        dt = parse_hbin_filename(fname)
        if dt:
            entries.append((dt, os.path.join(folder, fname)))
    return sorted(entries)


def load_all_hbin_data(folder):
    files = get_sorted_hbin_files(folder)
    if not files:
        return None
    all_ts, all_gyro, all_posmv = [], [], []
    loaded = 0
    for file_dt, filepath in files:
        result = read_hbin_file(filepath)
        if result is None:
            continue
        dday, gyro, posmv = result
        midnight = datetime(file_dt.year, file_dt.month, file_dt.day)
        all_ts.extend([midnight + timedelta(days=float(d)) for d in dday])
        all_gyro.extend(gyro.tolist())
        all_posmv.extend(posmv.tolist())
        loaded += 1
    return {"timestamps": all_ts, "gyro": all_gyro, "posmv": all_posmv, "loaded": loaded} if loaded else None


def _apply_time_axis(ax, timestamps):
    span_hours = (timestamps[-1] - timestamps[0]).total_seconds() / 3600
    if span_hours < 2:
        ax.xaxis.set_major_formatter(mdates.DateFormatter("%H:%M"))
        ax.xaxis.set_major_locator(mdates.MinuteLocator(interval=10))
    elif span_hours < 24:
        ax.xaxis.set_major_formatter(mdates.DateFormatter("%H:%M"))
        ax.xaxis.set_major_locator(mdates.HourLocator(interval=2))
    else:
        ax.xaxis.set_major_formatter(mdates.DateFormatter("%b %d\n%H:%M"))
        ax.xaxis.set_major_locator(mdates.AutoDateLocator())


def _empty_fig(message="No data available"):
    fig, ax = plt.subplots(figsize=(10, 5))
    ax.text(0.5, 0.5, message, ha="center", va="center",
            fontsize=15, color="gray", transform=ax.transAxes)
    ax.set_title("Waiting for data…", fontsize=13)
    ax.set_facecolor("#f9f9f9")
    return fig


def build_hbin_both(data):
    fig, ax = plt.subplots(figsize=(11, 5))
    ax.plot(data["timestamps"], data["gyro"],  label="Gyro Compass",      linewidth=1.8, color="#1f77b4")
    ax.plot(data["timestamps"], data["posmv"], label="POSMV Navigation",  linewidth=1.8, color="#ff7f0e")
    _apply_time_axis(ax, data["timestamps"])
    ax.set_xlabel("Time (UTC)", fontsize=12); ax.set_ylabel("Heading (°)", fontsize=12)
    ax.set_title(f"Both Headings — {data['loaded']} file(s)", fontsize=14, fontweight="bold")
    ax.legend(fontsize=11); ax.grid(True, alpha=0.4); plt.tight_layout()
    return fig


def build_hbin_gyro(data):
    fig, ax = plt.subplots(figsize=(11, 5))
    ax.plot(data["timestamps"], data["gyro"], linewidth=1.8, color="#1f77b4")
    _apply_time_axis(ax, data["timestamps"])
    ax.set_xlabel("Time (UTC)", fontsize=12); ax.set_ylabel("Heading (°)", fontsize=12)
    ax.set_title(f"Gyro Compass — {data['loaded']} file(s)", fontsize=14, fontweight="bold")
    ax.grid(True, alpha=0.4); plt.tight_layout()
    return fig


def build_hbin_posmv(data):
    fig, ax = plt.subplots(figsize=(11, 5))
    ax.plot(data["timestamps"], data["posmv"], linewidth=1.8, color="#ff7f0e")
    _apply_time_axis(ax, data["timestamps"])
    ax.set_xlabel("Time (UTC)", fontsize=12); ax.set_ylabel("Heading (°)", fontsize=12)
    ax.set_title(f"POSMV Navigation — {data['loaded']} file(s)", fontsize=14, fontweight="bold")
    ax.grid(True, alpha=0.4); plt.tight_layout()
    return fig


HBIN_GRAPH_OPTIONS = {
    "Both Headings (Gyro + POSMV)": build_hbin_both,
    "Gyro Compass Only":            build_hbin_gyro,
    "POSMV Navigation Only":        build_hbin_posmv,
}


# ── GBIN  (GPS Navigation)


def parse_gbin_filename(filename):
    match = re.match(r"ws(\d{4})_(\d{3})_(\d+).*\.gbin", filename, re.IGNORECASE)
    if not match:
        return None
    year, doy, seconds = int(match.group(1)), int(match.group(2)), int(match.group(3))
    return datetime(year, 1, 1) + timedelta(days=doy - 1, seconds=seconds)


def read_gbin_file(filepath):
    try:
        file_dt = parse_gbin_filename(os.path.basename(filepath))
        if file_dt is None:
            return None
        with open(filepath, "rb") as f:
            while True:
                line = f.readline()
                if not line:
                    return None
                if b"<f8" in line:
                    break
            data = np.fromfile(f, dtype="<f8")
        ncols = 6
        data = data[:len(data) - len(data) % ncols]
        if len(data) < ncols:
            return None
        data = data.reshape(-1, ncols)
        dday, lon_raw, lat = data[:, 0], data[:, 1], data[:, 2]
        quality, hdop     = data[:, 3], data[:, 4]
        jan1       = datetime(file_dt.year, 1, 1)
        timestamps = [jan1 + timedelta(days=float(d) - 1) for d in dday]
        lon        = np.where(lon_raw > 180, lon_raw - 360, lon_raw)
        return {"timestamps": timestamps, "lon": lon, "lat": lat, "quality": quality, "hdop": hdop}
    except Exception as e:
        print(f"[WARN] {filepath}: {e}")
        return None


def get_sorted_gbin_files(folder):
    if not os.path.isdir(folder):
        return []
    entries = []
    for fname in os.listdir(folder):
        if not fname.lower().endswith(".gbin"):
            continue
        dt = parse_gbin_filename(fname)
        if dt:
            entries.append((dt, os.path.join(folder, fname)))
    return sorted(entries)


def load_all_gbin_data(folder):
    files = get_sorted_gbin_files(folder)
    if not files:
        return None
    all_ts, all_lon, all_lat, all_hdop, all_quality = [], [], [], [], []
    loaded = 0
    for _, filepath in files:
        result = read_gbin_file(filepath)
        if result is None:
            continue
        all_ts.extend(result["timestamps"])
        all_lon.extend(result["lon"].tolist())
        all_lat.extend(result["lat"].tolist())
        all_hdop.extend(result["hdop"].tolist())
        all_quality.extend(result["quality"].tolist())
        loaded += 1
    if loaded == 0:
        return None
    return {"timestamps": all_ts, "lon": np.array(all_lon), "lat": np.array(all_lat),
            "hdop": np.array(all_hdop), "quality": np.array(all_quality), "loaded": loaded}


def build_gbin_track(data):
    lon, lat, hdop = data["lon"], data["lat"], data["hdop"]
    fig, ax = plt.subplots(figsize=(10, 7))
    sc = ax.scatter(lon, lat, c=hdop, cmap="RdYlGn_r", s=6, vmin=1.0, vmax=4.0, zorder=3)
    ax.plot(lon, lat, color="grey", linewidth=0.5, alpha=0.4, zorder=2)
    ax.scatter(lon[0],  lat[0],  marker="^", s=90, color="green", label="Start", zorder=5)
    ax.scatter(lon[-1], lat[-1], marker="s", s=90, color="red",   label="End",   zorder=5)
    cbar = fig.colorbar(sc, ax=ax, fraction=0.046, pad=0.04)
    cbar.set_label("HDOP (lower = better)", fontsize=11)
    ax.set_xlabel("Longitude (°)", fontsize=12); ax.set_ylabel("Latitude (°)", fontsize=12)
    ax.set_title(f"Vessel GPS Track — {data['loaded']} file(s)  |  {len(lon):,} fixes",
                 fontsize=14, fontweight="bold")
    ax.legend(loc="best", fontsize=11); ax.grid(True, alpha=0.3)
    lat_range = lat.max() - lat.min()
    lon_range = lon.max() - lon.min()
    if lat_range > 0 and lon_range > 0:
        ax.set_aspect(1 / abs(np.cos(np.radians(lat.mean()))), adjustable="datalim")
    plt.tight_layout()
    return fig


def build_gbin_hdop(data):
    timestamps, hdop = data["timestamps"], data["hdop"]
    fig, ax = plt.subplots(figsize=(11, 5))
    ax.plot(timestamps, hdop, linewidth=1.8, color="#e67e22", label="HDOP")
    ax.axhline(y=2.0, color="green",  linestyle="--", linewidth=1.2, alpha=0.7, label="Good (≤2)")
    ax.axhline(y=3.0, color="orange", linestyle="--", linewidth=1.2, alpha=0.7, label="Moderate (≤3)")
    ax.fill_between(timestamps, hdop, 1.0, where=(hdop <= 2.0), alpha=0.15, color="green")
    ax.fill_between(timestamps, hdop, 2.0, where=(hdop > 2.0),  alpha=0.15, color="orange")
    _apply_time_axis(ax, timestamps)
    ax.set_xlabel("Time (UTC)", fontsize=12); ax.set_ylabel("HDOP", fontsize=12)
    ax.set_title(f"GPS Accuracy (HDOP) Over Time — {data['loaded']} file(s)",
                 fontsize=14, fontweight="bold")
    ax.legend(loc="upper right", fontsize=11); ax.grid(True, alpha=0.3); ax.set_ylim(bottom=0)
    plt.tight_layout()
    return fig


GBIN_GRAPH_OPTIONS = {
    "Vessel GPS Track":            build_gbin_track,
    "GPS Accuracy (HDOP) vs Time": build_gbin_hdop,
}

ALL_GRAPH_OPTIONS = {**HBIN_GRAPH_OPTIONS, **GBIN_GRAPH_OPTIONS}


# ── CTD  (Cast Viewer)

# PSS-78 practical salinity from conductivity (S/m)
def compute_salinity(cond):
    R = cond / 42.914
    return (0.008 - 0.1692 * np.sqrt(R) + 25.3851 * R
            + 14.0941 * R**1.5 - 7.0261 * R**2 + 2.7081 * R**2.5)


def get_ctd_files(folder):
    """Returns sorted list of CSV filenames found in CTD_FOLDER."""
    if not os.path.isdir(folder):
        return []
    return sorted([f for f in os.listdir(folder) if f.lower().endswith(".csv")])


def _style_ax(ax, grid):
    ax.set_facecolor("#0d1117")
    ax.tick_params(colors="white", labelsize=9)
    ax.xaxis.label.set_color("white")
    ax.yaxis.label.set_color("white")
    ax.title.set_color("white")
    for spine in ax.spines.values():
        spine.set_edgecolor("#444")
    if grid:
        ax.grid(True, alpha=0.15, color="#888", linestyle="--")


def _style_cbar(fig, sc, ax, label):
    cb = fig.colorbar(sc, ax=ax, pad=0.03, fraction=0.046)
    cb.set_label(label, color="white", fontsize=8)
    cb.ax.yaxis.set_tick_params(color="white")
    plt.setp(cb.ax.yaxis.get_ticklabels(), color="white", fontsize=7)


def _scatter_profile(fig, ax, xdata, depth, cmap, xlabel, title,
                     pt_size, line_alpha, invert, grid):
    sc = ax.scatter(xdata, depth, c=xdata, cmap=cmap,
                    s=pt_size, alpha=0.85, zorder=3, edgecolors="none")
    ax.plot(xdata, depth, color="white", alpha=line_alpha, linewidth=0.9, zorder=2)
    _style_cbar(fig, sc, ax, xlabel)
    ax.set_xlabel(xlabel, fontweight="bold", fontsize=10)
    ax.set_ylabel("Depth (dbar)", fontweight="bold", fontsize=10)
    ax.set_title(title, fontweight="bold", fontsize=11, pad=8)
    if invert:
        ax.invert_yaxis()
    _style_ax(ax, grid)


# ── Main CTD plot function

def plot_ctd(selected_file, temp_cmap, sal_cmap, oxy_cmap, color_var,
             show_oxygen, show_sensor2, invert_depth, show_grid, pt_size, line_alpha):
    if not selected_file:
        return None

    df       = pd.read_csv(os.path.join(CTD_FOLDER, selected_file))
    depth    = df["Pressure [Digiquartz db]"]
    temp     = df["Temperature [ITS-90 deg C]"]
    salinity = compute_salinity(df["Conductivity [S/m]"])

    if "Time [Elapsed seconds]" in df.columns:
        time_vals  = df["Time [Elapsed seconds]"].to_numpy(dtype=float)
        time_label = "Elapsed Time (s)"
    else:
        time_vals  = df.index.to_numpy(dtype=float)
        time_label = "Sample Index"

    has_oxygen  = "Oxygen [Derived mL/L]" in df.columns
    has_sensor2 = ("Temperature_1 [ITS-90 deg C]" in df.columns and
                   "Conductivity_1 [S/m]"          in df.columns)

    panels = 3
    if show_oxygen  and has_oxygen:   panels += 1
    if show_sensor2 and has_sensor2:  panels += 1

    fig, axes = plt.subplots(1, panels, figsize=(5.5 * panels, 8))
    fig.patch.set_facecolor("#0a0a1a")
    if panels == 1:
        axes = [axes]
    ax_idx = 0

    # Panel 1 — Salinity
    _scatter_profile(fig, axes[ax_idx], salinity, depth, sal_cmap,
                     "Salinity (PSU)", "Salinity Profile",
                     pt_size, line_alpha, invert_depth, show_grid)
    ax_idx += 1

    # Panel 2 — Temperature
    _scatter_profile(fig, axes[ax_idx], temp, depth, temp_cmap,
                     "Temperature (°C)", "Temperature Profile",
                     pt_size, line_alpha, invert_depth, show_grid)
    ax_idx += 1

    # Panel 3 — Time vs Depth
    c3_data  = temp      if color_var == "Temperature" else salinity
    c3_cmap  = temp_cmap if color_var == "Temperature" else sal_cmap
    c3_label = "Temperature (°C)" if color_var == "Temperature" else "Salinity (PSU)"
    sc3 = axes[ax_idx].scatter(time_vals, depth, c=c3_data, cmap=c3_cmap,
                                s=pt_size, alpha=0.85, zorder=3, edgecolors="none")
    axes[ax_idx].plot(time_vals, depth, color="white", alpha=line_alpha, linewidth=0.9, zorder=2)
    _style_cbar(fig, sc3, axes[ax_idx], c3_label)
    axes[ax_idx].set_xlabel(time_label, fontweight="bold", fontsize=10)
    axes[ax_idx].set_ylabel("Depth (dbar)", fontweight="bold", fontsize=10)
    axes[ax_idx].set_title(f"Time vs Depth\n(colour = {color_var})", fontweight="bold", fontsize=11, pad=8)
    if invert_depth:
        axes[ax_idx].invert_yaxis()
    _style_ax(axes[ax_idx], show_grid)
    ax_idx += 1

    # Panel 4 (optional) — Dissolved Oxygen
    if show_oxygen and has_oxygen:
        oxygen = df["Oxygen [Derived mL/L]"]
        _scatter_profile(fig, axes[ax_idx], oxygen, depth, oxy_cmap,
                         "Oxygen (mL/L)", "Dissolved Oxygen Profile",
                         pt_size, line_alpha, invert_depth, show_grid)
        ax_idx += 1

    # Panel 5 (optional) — Sensor 1 vs Sensor 2 comparison
    if show_sensor2 and has_sensor2:
        temp2 = df["Temperature_1 [ITS-90 deg C]"]
        sal2  = compute_salinity(df["Conductivity_1 [S/m]"])
        ax    = axes[ax_idx]
        ax.plot(temp,  depth, color="#ff6b6b", linewidth=1.5, label="Sensor 1 Temp", alpha=0.9)
        ax.plot(temp2, depth, color="#ffd93d", linewidth=1.5, linestyle="--", label="Sensor 2 Temp", alpha=0.9)
        ax2t = ax.twiny()
        ax2t.plot(salinity, depth, color="#6bcbff", linewidth=1.5, label="Sensor 1 Sal", alpha=0.9)
        ax2t.plot(sal2,     depth, color="#a8ff78", linewidth=1.5, linestyle="--", label="Sensor 2 Sal", alpha=0.9)
        ax2t.set_xlabel("Salinity (PSU)", color="#6bcbff", fontsize=9, fontweight="bold")
        ax2t.tick_params(colors="#6bcbff", labelsize=8)
        for spine in ax2t.spines.values(): spine.set_edgecolor("#444")
        ax.set_xlabel("Temperature (°C)", fontweight="bold", fontsize=10, color="#ff6b6b")
        ax.set_ylabel("Depth (dbar)",     fontweight="bold", fontsize=10)
        ax.set_title("Sensor 1 vs Sensor 2",   fontweight="bold", fontsize=11, pad=8)
        if invert_depth: ax.invert_yaxis()
        _style_ax(ax, show_grid)
        lines1, labels1 = ax.get_legend_handles_labels()
        lines2, labels2 = ax2t.get_legend_handles_labels()
        legend = ax.legend(lines1 + lines2, labels1 + labels2,
                           loc="lower right", fontsize=7,
                           facecolor="#1a1a2e", edgecolor="#444")
        for text in legend.get_texts(): text.set_color("white")

    # Suptitle with cast metadata
    info_parts = [f"🌊  {selected_file}"]
    if "Latitude [deg]" in df.columns:
        lat = df["Latitude [deg]"].median()
        lon = df["Longitude [deg]"].median()
        info_parts.append(f"  |  📍 {lat:.4f}°N, {lon:.4f}°W")
    info_parts.append(f"  |  {len(df):,} scans  |  max depth: {depth.max():.0f} dbar")
    fig.suptitle("".join(info_parts), color="white", fontsize=11, fontweight="bold", y=1.01)
    plt.tight_layout()
    return fig


# Colormap option lists
TEMP_CMAPS = ["plasma", "inferno", "hot", "RdYlBu_r", "coolwarm", "magma", "jet"]
SAL_CMAPS  = ["viridis", "ocean",  "Blues_r", "YlOrRd",  "cividis", "turbo", "plasma"]
OXY_CMAPS  = ["YlGnBu", "GnBu",   "BuGn",    "PuBu",    "viridis", "cividis", "cool"]

# ── SHARED CSS

CUSTOM_CSS = """
.tab-nav button { font-size:16px !important; font-weight:600 !important; padding:10px 24px !important; }

.live-header { text-align:center; padding:18px 0 8px 0; border-bottom:2px solid #d0d7e3; margin-bottom:16px; }
.live-header h1 { font-size:2rem !important; font-weight:700 !important; color:#1a3a5c; margin:0 0 4px 0; }
.live-header p  { font-size:1rem !important; color:#5a6a7e; margin:0; }

.panel-label h3 { font-size:1.15rem !important; font-weight:600 !important; color:#1a3a5c; margin-bottom:6px !important; }
label span      { font-size:14px !important; }
.status-box textarea { font-size:13px !important; }

.v-divider { width:2px; background:#d0d7e3; height:100%; min-height:420px; margin:0 10px; border-radius:1px; }
"""

# ── GRADIO APP

import pandas as pd


def make_app():

    def refresh_panel(choice):
        """Load + render the selected hbin/gbin graph. Returns (figure, status)."""
        if not choice:
            return _empty_fig("Select a graph from the dropdown above"), "No graph selected."
        if choice in HBIN_GRAPH_OPTIONS:
            data = load_all_hbin_data(HBIN_FOLDER)
            if data is None:
                return _empty_fig("No .hbin files found in folder"), "⚠️ No .hbin files found."
            fix_count = ""
        else:
            data = load_all_gbin_data(GBIN_FOLDER)
            if data is None:
                return _empty_fig("No .gbin files found in folder"), "⚠️ No .gbin files found."
            fix_count = f" | {len(data['lon']):,} GPS fixes"
        fig    = ALL_GRAPH_OPTIONS[choice](data)
        status = (f"✅ {data['loaded']} file(s){fix_count} | "
                  f"Last update: {datetime.now().strftime('%H:%M:%S')}")
        return fig, status

    def refresh_ctd(selected_file, temp_cmap, sal_cmap, oxy_cmap, color_var,
                    show_oxygen, show_sensor2, invert_depth, show_grid, pt_size, line_alpha):
        """Wrapper that also returns a status string for the CTD tab."""
        if not selected_file:
            return None, "No CTD cast selected."
        fig    = plot_ctd(selected_file, temp_cmap, sal_cmap, oxy_cmap, color_var,
                          show_oxygen, show_sensor2, invert_depth, show_grid, pt_size, line_alpha)
        status = f"✅ Cast: {selected_file}  |  Rendered: {datetime.now().strftime('%H:%M:%S')}"
        return fig, status

    # ── Build the file list once at startup; user can refresh via button ──
    ctd_files = get_ctd_files(CTD_FOLDER)

    with gr.Blocks(title="Walton Smith — Data Visualisation", css=CUSTOM_CSS) as app:

        # ══════════════════════════════════════════════════════
        # TAB 1 — HOME
        # ══════════════════════════════════════════════════════
        with gr.Tab("🏠  Home"):
            gr.Markdown(
                """
                # Walton Smith App
                ### Ocean Sensor Data Visualisation

                ---

                Welcome! This application provides **live, auto-updating visualisations**
                of ocean sensor data collected aboard the **R/V Walton Smith**.

                Navigate to the tabs above to explore the data.

                ---

                | Data Stream | Description | Format |
                |---|---|---|
                | **Ship Heading** | Gyro compass & POSMV navigation heading | `.hbin` |
                | **GPS Navigation** | Vessel GPS track & HDOP accuracy | `.gbin` |
                | **CTD Casts** | Temperature, salinity, oxygen depth profiles | `.csv` |

                ---
                *Graphical View refreshes automatically every **5 seconds** as new files arrive.*
                """
            )

        # ══════════════════════════════════════════════════════
        # TAB 2 — GRAPHICAL VIEW  (hbin + gbin, 2-column dropdown)
        # ══════════════════════════════════════════════════════
        with gr.Tab("📊  Graphical View"):

            gr.HTML(
                """
                <div class="live-header">
                    <h1>📡 Live Graphical Data Visualization</h1>
                    <p>Select a graph in each panel — auto-refreshes every 5 s.</p>
                </div>
                """
            )

            with gr.Row():
                # ── Panel A ───────────────────────────────────
                with gr.Column():
                    gr.HTML('<div class="panel-label"><h3>Panel A</h3></div>')
                    left_dd     = gr.Dropdown(choices=list(ALL_GRAPH_OPTIONS.keys()),
                                              label="Select Graph", value=None)
                    left_status = gr.Textbox(label="Status", interactive=False,
                                             elem_classes=["status-box"])
                    left_plot   = gr.Plot(label="Panel A — Graph")

                # ── Divider ───────────────────────────────────
                with gr.Column(scale=0, min_width=4):
                    gr.HTML('<div class="v-divider"></div>')

                # ── Panel B ───────────────────────────────────
                with gr.Column():
                    gr.HTML('<div class="panel-label"><h3>Panel B</h3></div>')
                    right_dd     = gr.Dropdown(choices=list(ALL_GRAPH_OPTIONS.keys()),
                                               label="Select Graph", value=None)
                    right_status = gr.Textbox(label="Status", interactive=False,
                                              elem_classes=["status-box"])
                    right_plot   = gr.Plot(label="Panel B — Graph")

            left_dd.change(fn=refresh_panel,  inputs=[left_dd],  outputs=[left_plot,  left_status])
            right_dd.change(fn=refresh_panel, inputs=[right_dd], outputs=[right_plot, right_status])

            poll_timer = gr.Timer(value=POLL_INTERVAL)
            poll_timer.tick(fn=refresh_panel, inputs=[left_dd],  outputs=[left_plot,  left_status])
            poll_timer.tick(fn=refresh_panel, inputs=[right_dd], outputs=[right_plot, right_status])

        # ══════════════════════════════════════════════════════
        # TAB 3 — CTD DASHBOARD
        # ══════════════════════════════════════════════════════
        with gr.Tab("🌊  CTD Dashboard"):

            gr.HTML(
                """
                <div class="live-header">
                    <h1>🌊 CTD Cast Viewer</h1>
                    <p>Select a cast and customise the display options below.</p>
                </div>
                """
            )

            with gr.Row():
                ctd_dropdown = gr.Dropdown(
                    choices=ctd_files,
                    value=ctd_files[0] if ctd_files else None,
                    label="CTD Cast",
                    scale=3,
                )
                # Refresh button — rescans the folder without restarting the app
                refresh_btn = gr.Button("🔄 Refresh file list", scale=1)
                color_var   = gr.Radio(choices=["Temperature", "Salinity"],
                                       value="Temperature",
                                       label="Colour variable for Time–Depth plot",
                                       scale=2)

            with gr.Row():
                temp_cmap = gr.Dropdown(choices=TEMP_CMAPS, value="plasma",  label="Temperature Colormap")
                sal_cmap  = gr.Dropdown(choices=SAL_CMAPS,  value="viridis", label="Salinity Colormap")
                oxy_cmap  = gr.Dropdown(choices=OXY_CMAPS,  value="YlGnBu",  label="Oxygen Colormap")

            with gr.Row():
                pt_size    = gr.Slider(5, 120, value=25,   step=5,    label="Point size")
                line_alpha = gr.Slider(0.0, 1.0, value=0.25, step=0.05, label="Connector line opacity")

            with gr.Row():
                invert_depth = gr.Checkbox(value=True,  label="Invert depth axis (surface at top)")
                show_grid    = gr.Checkbox(value=True,  label="Show grid")
                show_oxygen  = gr.Checkbox(value=True,  label="Show Oxygen panel")
                show_sensor2 = gr.Checkbox(value=False, label="Show Sensor 1 vs 2 comparison")

            ctd_status = gr.Textbox(label="Status", interactive=False, elem_classes=["status-box"])
            ctd_plot   = gr.Plot(label="CTD Profile")

            # All controls that should trigger a re-render
            ctd_inputs = [ctd_dropdown, temp_cmap, sal_cmap, oxy_cmap, color_var,
                          show_oxygen, show_sensor2, invert_depth, show_grid, pt_size, line_alpha]

            for ctrl in ctd_inputs:
                ctrl.change(fn=refresh_ctd, inputs=ctd_inputs, outputs=[ctd_plot, ctd_status])

            # Initial render when the tab first loads
            app.load(fn=refresh_ctd, inputs=ctd_inputs, outputs=[ctd_plot, ctd_status])

            # Refresh button rescans the folder and updates the dropdown choices
            def rescan_ctd_folder():
                new_files = get_ctd_files(CTD_FOLDER)
                return gr.Dropdown(choices=new_files, value=new_files[0] if new_files else None)

            refresh_btn.click(fn=rescan_ctd_folder, inputs=[], outputs=[ctd_dropdown])

    return app


if __name__ == "__main__":
    make_app().launch(theme=gr.themes.Ocean())