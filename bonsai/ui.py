"""Gradio front-end: Home, Live Map, Graphical View, CTD Casts, ADCP."""
from __future__ import annotations

import html
import logging
import math
import threading
from collections import OrderedDict

import gradio as gr

from . import plots
from .nav.geo import format_ddm
from .readers import adcp, ctd

log = logging.getLogger(__name__)

THEME = gr.themes.Ocean(
    font=("system-ui", "Segoe UI", "Helvetica Neue", "Arial", "sans-serif"),     # local fonts only:
    font_mono=("ui-monospace", "Consolas", "Menlo", "monospace"),                 # no internet at sea
)

CSS = """
.bonsai-banner {display:flex; flex-wrap:wrap; align-items:center; gap:10px 22px; padding:12px 18px;
  border-radius:10px; background:linear-gradient(90deg,#0b2545,#13315c); color:#eef4ff !important;}
.bonsai-banner * {color:#eef4ff !important;}
.bonsai-banner .title {font-size:1.35rem; font-weight:700; letter-spacing:.3px; margin-right:auto;}
.bonsai-banner .kv {font-family:ui-monospace,Consolas,monospace; font-size:.92rem; line-height:1.25;}
.bonsai-banner .kv b {display:block; font-family:system-ui,sans-serif; font-size:.68rem; opacity:.7;
  text-transform:uppercase; letter-spacing:.06em; font-weight:600;}
.chip {padding:4px 10px; border-radius:999px; font-weight:700; font-size:.8rem; letter-spacing:.05em;}
.chip.live {background:#2b8a3e;} .chip.stale {background:#c92a2a;} .chip.loading {background:#e67700;}
.bonsai-map-frame {width:100%; height:calc(100vh - 250px); min-height:520px; border:1px solid #c8d3e0;
  border-radius:10px;}
.stream-table table {width:100%;} .stream-table td, .stream-table th {padding:6px 10px;}
.ok {color:#2b8a3e; font-weight:600;} .warn {color:#e67700; font-weight:600;} .bad {color:#c92a2a; font-weight:600;}
"""

WINDOWS = {"Last 1 hour": 1, "Last 6 hours": 6, "Last 24 hours": 24, "Last 3 days": 72, "Entire cruise": None}
TEMP_CMAPS = ["plasma", "inferno", "hot", "RdYlBu_r", "coolwarm", "magma", "turbo"]
SAL_CMAPS = ["viridis", "ocean", "Blues_r", "YlOrRd", "cividis", "turbo", "plasma"]
OXY_CMAPS = ["YlGnBu", "GnBu", "BuGn", "PuBu", "viridis", "cividis", "cool"]
QUALITY = {1: "GPS", 2: "DGPS", 3: "PPS", 4: "RTK fixed", 5: "RTK float", 6: "Dead reckoning"}


def _fmt(v, spec: str, unit: str = "") -> str:
    return "—" if v is None or (isinstance(v, float) and math.isnan(v)) else f"{v:{spec}}{unit}"


def _age(seconds: float | None) -> str:
    if seconds is None:
        return "never"
    if seconds < 90:
        return f"{seconds:.0f} s ago"
    if seconds < 5400:
        return f"{seconds / 60:.0f} min ago"
    return f"{seconds / 3600:.1f} h ago"


def banner_html(svc) -> str:
    L = svc.store.latest()
    if L["loading"]:
        chip = '<span class="chip loading">LOADING HISTORY</span>'
    elif not L["has_fix"]:
        chip = '<span class="chip stale">NO NAV DATA</span>'
    elif L["stale"]:
        chip = f'<span class="chip stale">STALE · {_age(L["data_age_s"])}</span>'
    else:
        chip = '<span class="chip live">● LIVE</span>'
    t = (L["time"] or "—").replace("T", " ").replace("Z", " UTC")
    pos = f'{format_ddm(L["lat"], True)} {format_ddm(L["lon"], False)}' if L["has_fix"] else "—"
    return f"""
<div class="bonsai-banner">
  <div class="title">{html.escape(svc.settings.vessel_name)}</div>
  {chip}
  <div class="kv"><b>Last fix</b>{html.escape(t)}</div>
  <div class="kv"><b>Position</b>{pos}</div>
  <div class="kv"><b>SOG</b>{_fmt(L["sog"], ".1f", " kn")}</div>
  <div class="kv"><b>COG</b>{_fmt(L["cog"], "05.1f", "°")}</div>
  <div class="kv"><b>Heading</b>{_fmt(L["heading"], "05.1f", "°")}</div>
</div>"""


def streams_html(svc) -> str:
    from .server import health
    h = health(svc)
    nav = h["nav"]
    src = nav["source"]

    def cls(ok, warn=False):
        return "ok" if ok else ("warn" if warn else "bad")

    nav_state = ("Loading history…" if nav["loading"] else
                 "No data" if not nav["has_fix"] else
                 f"Stale ({_age(nav['data_age_s'])})" if nav["stale"] else "Live")
    rej = sum(nav["rejected"].values())
    rows = [
        ("Navigation", src.get("type", ""), nav_state, cls(nav["has_fix"] and not nav["stale"], nav["loading"]),
         f"{nav['seq']:,} fixes · heading: {nav['heading_source'] or '—'} · newest file: "
         f"{src.get('newest_file') or '—'} · rejected fixes: {rej:,}"
         + (f" · <span class='bad'>error: {html.escape(nav['last_error'])}</span>" if nav["last_error"] else "")
         + (f" · <span class='bad'>{html.escape(src['problem'])}</span>" if src.get("problem") else "")),
        ("CTD casts", h["ctd"]["folder"], f"{h['ctd']['casts']} casts" if h["ctd"]["exists"] else "Folder missing",
         cls(h["ctd"]["casts"] > 0, h["ctd"]["exists"]), ""),
        ("ADCP products", h["adcp"]["folder"],
         f"Days {', '.join(map(str, h['adcp']['days']))}" if h["adcp"]["days"] else
         ("No products yet" if h["adcp"]["exists"] else "Folder missing"),
         cls(bool(h["adcp"]["days"]), h["adcp"]["exists"]), ""),
        ("Map layers", h["tiles"]["folder"],
         ", ".join(h["tiles"]["layers"]) or "Coastline only (no .mbtiles yet)",
         cls(bool(h["tiles"]["layers"]), True), ""),
        ("Map overlays", h["overlays"]["folder"],
         f"{sum(not o['error'] for o in h['overlays']['files'])} station plan / waypoint file(s)",
         cls(not any(o["error"] for o in h["overlays"]["files"]), True),
         " · ".join(f"<span class='bad'>{html.escape(o['file'])}: {html.escape(o['error'])}</span>"
                    for o in h["overlays"]["files"] if o["error"])),
    ]
    body = "".join(
        f"<tr><td><b>{n}</b></td><td><code>{html.escape(f)}</code></td>"
        f"<td class='{c}'>{html.escape(state)}</td><td>{d}</td></tr>"
        for n, f, state, c, d in rows)
    return ("<div class='stream-table'><table><thead><tr><th>Stream</th><th>Source</th>"
            f"<th>Status</th><th>Details</th></tr></thead><tbody>{body}</tbody></table></div>")


class _RenderCache:
    """Share rendered nav figures between browser sessions (one render per data version)."""

    def __init__(self, size: int = 12):
        self._d: OrderedDict = OrderedDict()
        self._lock = threading.Lock()
        self.size = size

    def get(self, key, make):
        with self._lock:
            if key in self._d:
                self._d.move_to_end(key)
                return self._d[key]
        value = make()
        with self._lock:
            self._d[key] = value
            while len(self._d) > self.size:
                self._d.popitem(last=False)
        return value


def build_ui(svc) -> gr.Blocks:
    s = svc.settings
    cache = _RenderCache()

    # ── callbacks ──
    def render_nav(choice, window, last_key):
        if not choice:
            return plots.message("Select a graph above"), "No graph selected.", None
        hours = WINDOWS.get(window)
        key = (choice, window, svc.store.version)
        if key == last_key:
            return gr.skip(), gr.skip(), last_key
        label = window.lower()

        def make():
            data = svc.store.series(hours)
            return plots.NAV_PLOTS[choice](data, label), len(data["t"])
        fig, n = cache.get(key, make)
        L = svc.store.latest()
        status = (f"{n:,} fixes plotted · latest fix {L['time'] or '—'} · "
                  f"{'STALE' if L['stale'] else 'live'}")
        return fig, status, key

    def render_ctd(name, *opts):
        if not name:
            return plots.message("No CTD casts found in " + str(s.ctd_folder)), "No cast selected."
        try:
            cast = ctd.get_cast(s.ctd_folder, name)
        except Exception as exc:
            log.exception("CTD load failed")
            return plots.message(f"Could not read {name}"), f"⚠ {type(exc).__name__}: {exc}"
        if cast is None:
            return plots.message(f"{name} not found"), "Cast file disappeared."
        return plots.ctd_figure(cast, *opts), f"{cast.name} · {cast.n:,} scans · salinity: {cast.salinity_source}"

    def rescan_ctd(current, known):
        files = ctd.list_casts(s.ctd_folder)
        if files == known:
            return gr.skip(), known
        follow = not current or (known and current == known[0])
        value = files[0] if (follow and files) else (current if current in files else (files[0] if files else None))
        return gr.Dropdown(choices=files, value=value), files

    def adcp_choices():
        return [(adcp.day_label(s.adcp_folder, d), d) for d in adcp.days(s.adcp_folder)]

    def render_adcp(day):
        prods = adcp.products_for_day(s.adcp_folder, day)
        out = []
        for p in prods:
            if p.path:
                out.append(gr.Image(value=str(p.path), label=f"{p.title} · {p.instrument}"))
            else:
                msg = f"{p.title} · not yet available" + (f" for day {day}" if day is not None else "")
                out.append(gr.Image(value=None, label=msg))
        have = sum(1 for p in prods if p.path)
        status = (f"{adcp.day_label(s.adcp_folder, day)}: {have}/4 products · click an image for full screen"
                  if day is not None else f"No ADCP products found in {s.adcp_folder}")
        return (*out, status)

    def rescan_adcp(current, known_sig, known_days):
        sig = adcp.signature(s.adcp_folder)
        if sig == known_sig:
            return (gr.skip(),) * 8
        days = adcp.days(s.adcp_folder)
        follow = current is None or (known_days and current == known_days[0])
        value = days[0] if (follow and days) else (current if current in days else (days[0] if days else None))
        # re-render images too: a product for the *same* day may have just arrived
        return (gr.Dropdown(choices=adcp_choices(), value=value), sig, days, *render_adcp(value))

    # ── layout ──
    with gr.Blocks(title=s.vessel_name, analytics_enabled=False) as demo:
        banner = gr.HTML()
        timer = gr.Timer(value=s.poll_interval)
        timer.tick(lambda: banner_html(svc), outputs=banner, show_progress="hidden")
        demo.load(lambda: banner_html(svc), outputs=banner, show_progress="hidden")

        with gr.Tabs():
            with gr.Tab("Home"):
                gr.Markdown(
                    "Live, auto-updating views of the ship's science data. Every tab refreshes on its own "
                    f"every **{s.poll_interval:g} s**; open this page from any computer on the ship network.\n\n"
                    "| Tab | Shows | Source |\n|---|---|---|\n"
                    "| **Live Map** | Ship position, heading, track on offline charts/bathymetry | GPS + heading |\n"
                    "| **Graphical View** | Track, heading, speed, GPS accuracy vs time | GPS + heading |\n"
                    "| **CTD Casts** | Temperature, salinity, oxygen profiles | Seabird `.csv` |\n"
                    "| **ADCP** | Surface currents and OS75 sections | UHDAS `.png` products |\n")
                gr.Markdown("### Data streams")
                streams = gr.HTML()
                timer.tick(lambda: streams_html(svc), outputs=streams, show_progress="hidden")
                demo.load(lambda: streams_html(svc), outputs=streams, show_progress="hidden")

            with gr.Tab("Live Map"):
                gr.HTML('<iframe class="bonsai-map-frame" src="/map" title="Live map"></iframe>'
                        '<p style="margin:6px 2px 0"><a href="/map" target="_blank">Open the map full screen ↗</a>'
                        ' &nbsp;·&nbsp; works offline · drag to pan (stops following the ship), '
                        '“Follow” to re-centre</p>')

            with gr.Tab("Graphical View"):
                with gr.Row(equal_height=False):
                    panels = []
                    for side, default in (("A", "Vessel GPS Track"), ("B", "Both Headings (Gyro + POSMV)")):
                        with gr.Column():
                            with gr.Row():
                                dd = gr.Dropdown(list(plots.NAV_PLOTS), value=default, label=f"Panel {side}")
                                win = gr.Dropdown(list(WINDOWS), value="Last 24 hours", label="Time window")
                            status = gr.Markdown()
                            plot = gr.Plot(show_label=False)
                            key = gr.State(None)
                            panels.append((dd, win, plot, status, key))
                for dd, win, plot, status, key in panels:
                    for trig in (dd.change, win.change):
                        trig(render_nav, [dd, win, gr.State(None)], [plot, status, key])
                    timer.tick(render_nav, [dd, win, key], [plot, status, key], show_progress="hidden")
                    demo.load(render_nav, [dd, win, gr.State(None)], [plot, status, key])

            with gr.Tab("CTD Casts"):
                casts = ctd.list_casts(s.ctd_folder)
                known_casts = gr.State(casts)
                with gr.Row():
                    cast_dd = gr.Dropdown(casts, value=casts[0] if casts else None, label="CTD cast", scale=3)
                    color_var = gr.Radio(["Temperature", "Salinity"], value="Temperature",
                                         label="Colour for time–depth panel", scale=2)
                with gr.Accordion("Display options", open=False):
                    with gr.Row():
                        temp_cmap = gr.Dropdown(TEMP_CMAPS, value="plasma", label="Temperature colormap")
                        sal_cmap = gr.Dropdown(SAL_CMAPS, value="viridis", label="Salinity colormap")
                        oxy_cmap = gr.Dropdown(OXY_CMAPS, value="YlGnBu", label="Oxygen colormap")
                    with gr.Row():
                        pt_size = gr.Slider(5, 120, value=25, step=5, label="Point size")
                        line_alpha = gr.Slider(0.0, 1.0, value=0.25, step=0.05, label="Connector line opacity")
                    with gr.Row():
                        invert = gr.Checkbox(True, label="Surface at top")
                        grid = gr.Checkbox(True, label="Grid")
                        show_oxy = gr.Checkbox(True, label="Oxygen panel")
                        show_s2 = gr.Checkbox(False, label="Sensor 1 vs 2")
                ctd_status = gr.Markdown()
                ctd_plot = gr.Plot(show_label=False)
                ctd_inputs = [cast_dd, temp_cmap, sal_cmap, oxy_cmap, color_var,
                              show_oxy, show_s2, invert, grid, pt_size, line_alpha]
                for c in ctd_inputs:
                    c.change(render_ctd, ctd_inputs, [ctd_plot, ctd_status])
                demo.load(render_ctd, ctd_inputs, [ctd_plot, ctd_status])
                timer.tick(rescan_ctd, [cast_dd, known_casts], [cast_dd, known_casts], show_progress="hidden")

            with gr.Tab("ADCP"):
                days0 = adcp.days(s.adcp_folder)
                adcp_sig = gr.State(adcp.signature(s.adcp_folder))
                adcp_days = gr.State(days0)
                day_dd = gr.Dropdown(adcp_choices(), value=days0[0] if days0 else None, label="Day number")
                adcp_status = gr.Markdown()
                # surface-current map on top; the three tall OS75 sections (U, V, RSSI) side by side
                img = dict(type="filepath", interactive=False, buttons=["fullscreen", "download"])
                with gr.Row():
                    imgs = [gr.Image(height=560, **img)]
                with gr.Row(equal_height=True):
                    imgs += [gr.Image(height=640, **img) for _ in range(3)]
                day_dd.change(render_adcp, day_dd, [*imgs, adcp_status])
                demo.load(render_adcp, day_dd, [*imgs, adcp_status])
                timer.tick(rescan_adcp, [day_dd, adcp_sig, adcp_days],
                           [day_dd, adcp_sig, adcp_days, *imgs, adcp_status], show_progress="hidden")

    return demo
