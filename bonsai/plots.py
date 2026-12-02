"""
Matplotlib figures for the Gradio tabs.

Uses the object-oriented ``Figure`` API with the Agg backend - never pyplot -
so figures are garbage-collected (no leak over a multi-week cruise) and
rendering is safe with several crew members connected at once.
"""
from __future__ import annotations

import matplotlib

matplotlib.use("Agg")

import matplotlib.dates as mdates  # noqa: E402
import numpy as np  # noqa: E402
from matplotlib.figure import Figure  # noqa: E402

from .readers.ctd import Cast  # noqa: E402

NAVY = "#12355b"
COLORS = ["#1f6feb", "#e8590c", "#2f9e44", "#ae3ec9", "#f08c00", "#0c8599"]


def _fig(w: float = 11, h: float = 5) -> Figure:
    fig = Figure(figsize=(w, h), layout="constrained")
    return fig


def _times(epoch: np.ndarray) -> np.ndarray:
    """Epoch seconds -> numpy datetime64 (UTC, naive) which matplotlib plots directly."""
    return (np.asarray(epoch, dtype=float) * 1000).astype("datetime64[ms]")


def _time_axis(ax) -> None:
    loc = mdates.AutoDateLocator(minticks=4, maxticks=10)
    ax.xaxis.set_major_locator(loc)
    ax.xaxis.set_major_formatter(mdates.ConciseDateFormatter(loc))
    ax.set_xlabel("Time (UTC)")


def _style(ax, title: str) -> None:
    ax.set_title(title, fontsize=13, fontweight="bold", color=NAVY, loc="left")
    ax.grid(True, alpha=0.3)


def message(text: str) -> Figure:
    fig = _fig(10, 4)
    ax = fig.add_subplot()
    ax.text(0.5, 0.5, text, ha="center", va="center", fontsize=14, color="#6c757d", transform=ax.transAxes)
    ax.set_axis_off()
    return fig


def _unwrap_for_plot(t: np.ndarray, deg: np.ndarray):
    """Insert NaNs where heading wraps 359->0 so lines don't streak across the plot."""
    if len(deg) < 2:
        return t, deg
    jumps = np.where(np.abs(np.diff(deg)) > 180)[0]
    if not len(jumps):
        return t, deg
    t = np.insert(t, jumps + 1, t[jumps])               # repeat the time, NaN value = line break
    deg = np.insert(deg.astype(float), jumps + 1, np.nan)
    return t, deg


# ── Navigation ────────────────────────────────────────────────────────────────

def nav_track(s: dict, label: str) -> Figure:
    lat, lon, hdop = s["lat"], s["lon"], s["hdop"]
    if not len(lat):
        return message("No position data yet")
    fig = _fig(10, 7)
    ax = fig.add_subplot()
    color = hdop if np.isfinite(hdop).any() else s["sog"]
    clabel = "HDOP (lower = better)" if np.isfinite(hdop).any() else "SOG (kn)"
    ax.plot(lon, lat, color="#adb5bd", lw=0.6, zorder=2)
    sc = ax.scatter(lon, lat, c=color, cmap="RdYlGn_r" if clabel.startswith("HDOP") else "viridis",
                    s=4, zorder=3)
    ax.scatter(lon[0], lat[0], marker="^", s=90, color="#2f9e44", label="Start", zorder=5)
    ax.scatter(lon[-1], lat[-1], marker="s", s=90, color="#e03131", label="Latest", zorder=5)
    fig.colorbar(sc, ax=ax, label=clabel, fraction=0.046, pad=0.02)
    ax.set_aspect(1 / max(0.05, np.cos(np.radians(np.nanmean(lat)))), adjustable="datalim")
    ax.set_xlabel("Longitude (°)")
    ax.set_ylabel("Latitude (°)")
    ax.legend(loc="best")
    _style(ax, f"Vessel GPS Track - {label}  ({len(lat):,} fixes shown)")
    return fig


# Heading series names per sensor: UHDAS .hbin columns, and the NMEA sentences each sensor sends.
HEADING_SENSORS = {
    "gyro": ("Gyro Compass", "#1f77b4", ("gyro", "hdt")),       # Ruhan's colours
    "posmv": ("POSMV Navigation", "#ff7f0e", ("posmv", "pashr")),
}


def _sensor_of(name: str) -> str | None:
    return next((k for k, (_, _, names) in HEADING_SENSORS.items() if name.lower() in names), None)


def nav_heading(s: dict, label: str, only: str | None = None) -> Figure:
    """All heading sensors (plus COG), or just one sensor ("gyro" / "posmv")."""
    heads = {n: v for n, v in s["headings"].items() if len(v[0]) and (only is None or _sensor_of(n) == only)}
    if only and not heads:
        avail = ", ".join(sorted(s["headings"])) or "none"
        return message(f"No {HEADING_SENSORS[only][0]} heading in this nav source\n(heading sensors found: {avail})")
    fig = _fig()
    ax = fig.add_subplot()
    plotted = 0
    for i, (name, (t, h)) in enumerate(sorted(heads.items())):
        sensor = _sensor_of(name)
        title, color = (HEADING_SENSORS[sensor][:2] if sensor else (name, COLORS[i % len(COLORS)]))
        tt, hh = _unwrap_for_plot(_times(t), h)
        ax.plot(tt, hh, lw=1.6, color=color, label=title if title == name else f"{title} ({name})")
        plotted += 1
    if only is None and len(s["t"]) and np.isfinite(s["cog"]).any():
        tt, cc = _unwrap_for_plot(_times(s["t"]), s["cog"])
        ax.plot(tt, cc, lw=0.8, color="#868e96", alpha=0.7, label="Course over ground")
        plotted += 1
    if not plotted:
        return message("No heading data yet")
    ax.set_ylim(0, 360)
    ax.set_yticks(range(0, 361, 45))
    ax.set_ylabel("Heading (° true)")
    ax.legend(loc="upper right")
    _time_axis(ax)
    _style(ax, f"{HEADING_SENSORS[only][0] if only else 'Both Headings'} - {label}")
    return fig


def nav_speed(s: dict, label: str) -> Figure:
    if not len(s["t"]):
        return message("No position data yet")
    fig = _fig()
    ax = fig.add_subplot()
    ax.plot(_times(s["t"]), s["sog"], lw=1.2, color=COLORS[0])
    ax.set_ylabel("Speed over ground (kn)")
    ax.set_ylim(bottom=0)
    _time_axis(ax)
    _style(ax, f"Speed Over Ground - {label}")
    return fig


def nav_hdop(s: dict, label: str) -> Figure:
    t, hdop = s["t"], s["hdop"]
    if not len(t) or not np.isfinite(hdop).any():
        return message("No HDOP in this nav source")
    tt = _times(t)
    fig = _fig()
    ax = fig.add_subplot()
    ax.plot(tt, hdop, lw=1.2, color="#e8590c", label="HDOP")
    ax.axhline(2.0, color="#2f9e44", ls="--", lw=1, label="Good (≤2)")
    ax.axhline(3.0, color="#f08c00", ls="--", lw=1, label="Moderate (≤3)")
    q, n = s["quality"], s["nsat"]
    if np.isfinite(n).any():
        ax2 = ax.twinx()
        ax2.plot(tt, n, lw=0.8, color="#1f6feb", alpha=0.6)
        ax2.set_ylabel("Satellites", color="#1f6feb")
    ax.set_ylim(bottom=0)
    ax.set_ylabel("HDOP")
    ax.legend(loc="upper left")
    _time_axis(ax)
    extra = ""
    if np.isfinite(q).any():
        vals, counts = np.unique(q[np.isfinite(q)].astype(int), return_counts=True)
        names = {1: "GPS", 2: "DGPS", 4: "RTK", 5: "RTK float", 6: "DR"}
        extra = "  |  " + ", ".join(f"{names.get(v, v)} {c / counts.sum():.0%}" for v, c in zip(vals, counts))
    _style(ax, f"GPS Accuracy (HDOP) Over Time - {label}{extra}")
    return fig


# Ruhan's graph options (same names), plus Speed Over Ground.
NAV_PLOTS = {
    "Both Headings (Gyro + POSMV)": nav_heading,
    "Gyro Compass Only": lambda s, label: nav_heading(s, label, only="gyro"),
    "POSMV Navigation Only": lambda s, label: nav_heading(s, label, only="posmv"),
    "Vessel GPS Track": nav_track,
    "GPS Accuracy (HDOP) vs Time": nav_hdop,
    "Speed Over Ground": nav_speed,
}


# ── CTD ───────────────────────────────────────────────────────────────────────

def _dark(ax, grid: bool) -> None:
    ax.set_facecolor("#0d1117")
    ax.tick_params(colors="white", labelsize=9)
    ax.xaxis.label.set_color("white")
    ax.yaxis.label.set_color("white")
    ax.title.set_color("white")
    for sp in ax.spines.values():
        sp.set_edgecolor("#444")
    if grid:
        ax.grid(True, alpha=0.15, color="#888", ls="--")


def _cbar(fig, sc, ax, label: str) -> None:
    cb = fig.colorbar(sc, ax=ax, pad=0.03, fraction=0.046)
    cb.set_label(label, color="white", fontsize=8)
    cb.ax.yaxis.set_tick_params(color="white")
    for t in cb.ax.get_yticklabels():
        t.set_color("white")
        t.set_fontsize(7)


def ctd_figure(cast: Cast, temp_cmap: str, sal_cmap: str, oxy_cmap: str, color_var: str,
               show_oxygen: bool, show_sensor2: bool, invert_depth: bool, show_grid: bool,
               pt_size: float, line_alpha: float) -> Figure:
    depth = cast.pressure
    has_oxy = cast.oxygen is not None
    has_s2 = cast.temperature2 is not None and cast.salinity2 is not None
    panels = 3 + (show_oxygen and has_oxy) + (show_sensor2 and has_s2)
    fig = Figure(figsize=(5.2 * panels, 8), layout="constrained")
    fig.patch.set_facecolor("#0a0a1a")
    axes = fig.subplots(1, panels, squeeze=False)[0]
    k = 0

    def profile(x, cmap, xlabel, title):
        nonlocal k
        ax = axes[k]
        sc = ax.scatter(x, depth, c=x, cmap=cmap, s=pt_size, alpha=0.85, zorder=3, edgecolors="none")
        ax.plot(x, depth, color="white", alpha=line_alpha, lw=0.9, zorder=2)
        _cbar(fig, sc, ax, xlabel)
        ax.set_xlabel(xlabel, fontweight="bold")
        ax.set_ylabel("Pressure (dbar)", fontweight="bold")
        ax.set_title(title, fontweight="bold")
        if invert_depth:
            ax.invert_yaxis()
        _dark(ax, show_grid)
        k += 1

    profile(cast.salinity, sal_cmap, "Salinity (PSU)", "Salinity")
    profile(cast.temperature, temp_cmap, "Temperature (°C)", "Temperature")

    ax = axes[k]
    cdata, cmap, clabel = ((cast.temperature, temp_cmap, "Temperature (°C)") if color_var == "Temperature"
                           else (cast.salinity, sal_cmap, "Salinity (PSU)"))
    sc = ax.scatter(cast.time, depth, c=cdata, cmap=cmap, s=pt_size, alpha=0.85, zorder=3, edgecolors="none")
    ax.plot(cast.time, depth, color="white", alpha=line_alpha, lw=0.9, zorder=2)
    _cbar(fig, sc, ax, clabel)
    ax.set_xlabel(cast.time_label, fontweight="bold")
    ax.set_ylabel("Pressure (dbar)", fontweight="bold")
    ax.set_title(f"Time vs depth (colour = {color_var})", fontweight="bold")
    if invert_depth:
        ax.invert_yaxis()
    _dark(ax, show_grid)
    k += 1

    if show_oxygen and has_oxy:
        profile(cast.oxygen, oxy_cmap, "Oxygen (mL/L)" if "ml/l" in cast.oxygen_label.lower() else "Oxygen",
                "Dissolved oxygen")

    if show_sensor2 and has_s2:
        ax = axes[k]
        ax.plot(cast.temperature, depth, color="#ff6b6b", lw=1.5, label="Sensor 1 temp")
        ax.plot(cast.temperature2, depth, color="#ffd93d", lw=1.5, ls="--", label="Sensor 2 temp")
        ax2 = ax.twiny()
        ax2.plot(cast.salinity, depth, color="#6bcbff", lw=1.5, label="Sensor 1 sal")
        ax2.plot(cast.salinity2, depth, color="#a8ff78", lw=1.5, ls="--", label="Sensor 2 sal")
        ax2.set_xlabel("Salinity (PSU)", color="#6bcbff", fontweight="bold")
        ax2.tick_params(colors="#6bcbff", labelsize=8)
        ax.set_xlabel("Temperature (°C)", color="#ff6b6b", fontweight="bold")
        ax.set_ylabel("Pressure (dbar)", fontweight="bold")
        ax.set_title("Sensor 1 vs sensor 2", fontweight="bold")
        if invert_depth:
            ax.invert_yaxis()
        _dark(ax, show_grid)
        h1, l1 = ax.get_legend_handles_labels()
        h2, l2 = ax2.get_legend_handles_labels()
        leg = ax.legend(h1 + h2, l1 + l2, loc="lower right", fontsize=7, facecolor="#1a1a2e", edgecolor="#444")
        for t in leg.get_texts():
            t.set_color("white")

    parts = [cast.name]
    if cast.position_text():
        parts.append(cast.position_text())
    parts.append(f"{cast.n:,} scans")
    parts.append(f"max {np.nanmax(depth):.0f} dbar")
    parts.append(f"salinity: {cast.salinity_source}")
    fig.suptitle("   |   ".join(parts), color="white", fontsize=11, fontweight="bold")
    return fig
