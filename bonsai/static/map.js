/* Bonsai live vessel map — fully offline (Leaflet + local bathymetry tiles + bundled coastline).
   Depth contours are vector lines from the server, drawn on canvas tiles (sharp at any zoom). */
(function () {
  'use strict';

  // ── utilities ───────────────────────────────────────────────────────────────
  const $ = (id) => document.getElementById(id);
  const M_PER_NM = 1852;
  const QUALITY = { 1: 'GPS', 2: 'DGPS', 3: 'PPS', 4: 'RTK fixed', 5: 'RTK float', 6: 'Dead reckoning', 8: 'Simulated' };
  const GAP_S = 600;                 // break the track line across data gaps longer than this
  const FULL_RELOAD_MS = 10 * 60e3;  // periodically re-fetch the (decimated) window

  const prefs = {
    get(k, d) { try { const v = localStorage.getItem('bonsai.' + k); return v === null ? d : JSON.parse(v); } catch (e) { return d; } },
    set(k, v) { try { localStorage.setItem('bonsai.' + k, JSON.stringify(v)); } catch (e) { /* private mode */ } },
  };

  const isNum = (v) => typeof v === 'number' && isFinite(v);
  const pad = (n, w) => String(n).padStart(w, '0');

  function ddm(v, isLat) {
    if (!isNum(v)) return '—';
    const hemi = isLat ? (v >= 0 ? 'N' : 'S') : (v >= 0 ? 'E' : 'W');
    const a = Math.abs(v);
    let deg = Math.floor(a);
    let min = (a - deg) * 60;
    if (min >= 59.9995) { deg += 1; min = 0; }
    return pad(deg, isLat ? 2 : 3) + '°' + min.toFixed(3).padStart(6, '0') + "'" + hemi;
  }
  const fmt = (v, d, unit) => (isNum(v) ? v.toFixed(d) + (unit || '') : '—');
  const escapeHtml = (s) => String(s).replace(/[&<>"']/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
  const fmtDeg = (v) => (isNum(v) ? pad(v.toFixed(1), 5) + '°' : '—');

  function ago(s) {
    if (!isNum(s)) return 'never';
    if (s < 90) return s.toFixed(s < 10 ? 1 : 0) + ' s';
    if (s < 5400) return (s / 60).toFixed(0) + ' min';
    return (s / 3600).toFixed(1) + ' h';
  }

  function destination(lat, lon, bearingDeg, meters) {
    const R = 6371008.8, d = meters / R, b = bearingDeg * Math.PI / 180;
    const p1 = lat * Math.PI / 180, l1 = lon * Math.PI / 180;
    const p2 = Math.asin(Math.sin(p1) * Math.cos(d) + Math.cos(p1) * Math.sin(d) * Math.cos(b));
    const l2 = l1 + Math.atan2(Math.sin(b) * Math.sin(d) * Math.cos(p1), Math.cos(d) - Math.sin(p1) * Math.sin(p2));
    return [p2 * 180 / Math.PI, ((l2 * 180 / Math.PI + 540) % 360) - 180];
  }

  function bearing(a, b) {
    const p1 = a.lat * Math.PI / 180, p2 = b.lat * Math.PI / 180, dl = (b.lng - a.lng) * Math.PI / 180;
    const x = Math.sin(dl) * Math.cos(p2);
    const y = Math.cos(p1) * Math.sin(p2) - Math.sin(p1) * Math.cos(p2) * Math.cos(dl);
    return (Math.atan2(x, y) * 180 / Math.PI + 360) % 360;
  }

  async function getJSON(url, timeoutMs = 15000) {
    const ctl = new AbortController();
    const timer = setTimeout(() => ctl.abort(), timeoutMs);
    try {
      const r = await fetch(url, { cache: 'no-store', signal: ctl.signal });
      if (!r.ok) throw new Error(url + ' → HTTP ' + r.status);
      return await r.json();
    } finally {
      clearTimeout(timer);
    }
  }

  // ── state ───────────────────────────────────────────────────────────────────
  const state = {
    follow: prefs.get('follow', true),
    hours: prefs.get('hours', 24),
    seq: -1,
    lastFull: 0,
    first: true,
    latest: null,
    segments: [],           // array of arrays of [lat, lon]
    lastT: null,
    measuring: false,
    measurePts: [],
  };
  let cfg, map, trackLine, headingLine, cogLine, vessel, layerControl, measureLine, legend;

  // ── map construction ────────────────────────────────────────────────────────
  async function init() {
    // keep trying until the server answers (it may still be starting up); never build an empty map
    for (;;) {
      try {
        cfg = await getJSON('/api/map/config');
        break;
      } catch (e) {
        showBanner('Connecting to the server…', 'warn');
        await new Promise((ok) => setTimeout(ok, 2000));
      }
    }
    hideBanner();
    document.title = 'Live Map · ' + cfg.vessel_name;
    $('hud-name').textContent = cfg.vessel_name;

    map = L.map('map', {
      center: cfg.center, zoom: cfg.zoom, zoomControl: false, preferCanvas: true,
      worldCopyJump: true, minZoom: 2, maxZoom: 18,
    });
    map.attributionControl.setPrefix('Leaflet');
    L.control.zoom({ position: 'bottomright' }).addTo(map);
    map.createPane('land').style.zIndex = 250;
    map.createPane('contours').style.zIndex = 300;
    map.createPane('contours').style.pointerEvents = 'none';
    map.createPane('graticule').style.zIndex = 380;
    map.createPane('track').style.zIndex = 420;
    map.createPane('stations').style.zIndex = 425;
    map.createPane('vectors').style.zIndex = 430;
    const toggleStationLabels = () => map.getContainer().classList.toggle('hide-station-labels', map.getZoom() < 9);
    map.on('zoomend', toggleStationLabels);
    toggleStationLabels();

    await buildLayers();
    buildVessel();
    buildControls();
    new NauticalScale({ position: 'bottomleft' }).addTo(map);
    poll();
    setInterval(() => { if (state.latest) updateAge(state.latest); }, 1000);
  }

  async function buildLayers() {
    const bases = {};
    const overlays = {};

    // offline tile layers (tiles/*.mbtiles, made in port by tools/prepare_maps.py)
    for (const l of cfg.layers || []) {
      // render_to: the server draws this layer's tiles at any zoom up to there (bathymetry);
      // otherwise the browser enlarges the deepest stored zoom
      const opts = { maxNativeZoom: l.render_to || l.maxzoom, minNativeZoom: l.minzoom, maxZoom: 18, attribution: l.attribution || '' };
      if (l.bounds && l.bounds.length === 4) opts.bounds = L.latLngBounds([l.bounds[1], l.bounds[0]], [l.bounds[3], l.bounds[2]]);
      const tl = L.tileLayer(l.url, opts);
      if (l.type === 'overlay') overlays[l.name] = tl; else bases[l.name] = tl;
    }

    // always available: the bundled coastline on a plain sea
    const plain = L.layerGroup();
    fetch('/static/data/coastline.geojson', { cache: 'force-cache' })
      .then((r) => r.json())
      .then((gj) => {
        L.geoJSON(gj, {
          pane: 'land', interactive: false,
          style: { color: '#8c836a', weight: 0.8, fillColor: '#ece6d3', fillOpacity: 1 },
          attribution: 'Coastline: Natural Earth',
        }).addTo(plain);
      })
      .catch(() => showBanner('Offline coastline file missing (static/data/coastline.geojson)', 'warn'));
    bases['Plain coastline'] = plain;

    const defaultOn = new Set();

    // depth contours: vector lines computed by the server from the depth grids
    if (cfg.contours) {
      const contours = new ContourLayer(cfg.contours.url, { minZoom: cfg.contours.min_zoom });
      overlays['Depth contours'] = contours;
      defaultOn.add(contours);
    }

    const grat = new Graticule();
    overlays['Lat/lon grid'] = grat;

    // station plans / waypoints / planned tracks from the overlays folder
    addFileOverlays(overlays, defaultOn);

    // default base: last used, else bathymetry, else the first layer
    const saved = prefs.get('base', null);
    const names = Object.keys(bases);
    const baseName = names.find((n) => n === saved) || names.find((n) => /bathy/i.test(n)) || names[0];
    bases[baseName].addTo(map);
    if (prefs.get('grid', true)) grat.addTo(map);
    for (const [name, layer] of Object.entries(overlays)) {
      if (layer !== grat && prefs.get('ov.' + name, defaultOn.has(layer))) layer.addTo(map);
    }

    layerControl = L.control.layers(bases, overlays, { position: 'topleft', collapsed: true }).addTo(map);
    setLegend(baseName);                          // after the layer button, so the key sits below it
    map.on('baselayerchange', (e) => { prefs.set('base', e.name); setLegend(e.name); });
    map.on('overlayadd overlayremove', (e) => {
      const on = e.type === 'overlayadd';
      if (e.layer === grat) prefs.set('grid', on); else prefs.set('ov.' + e.name, on);
    });
  }

  // depth legend, shown while the bathymetry map is the base layer
  const Legend = L.Control.extend({
    onAdd() {
      const div = L.DomUtil.create('div', 'depth-legend');
      div.innerHTML = '<header title="Click to hide/show">Depth</header><div class="rows">' +
        cfg.depth_legend.map((b) => '<div><i style="background:' + b.color + '"></i>' + b.label + '</div>').join('') +
        '</div>';
      div.querySelector('header').onclick = () => {
        div.classList.toggle('collapsed');
        prefs.set('legendCollapsed', div.classList.contains('collapsed'));
      };
      if (prefs.get('legendCollapsed', false)) div.classList.add('collapsed');
      L.DomEvent.disableClickPropagation(div);
      return div;
    },
  });

  function setLegend(baseName) {
    const show = /bathy/i.test(baseName) && (cfg.depth_legend || []).length > 0;
    if (show && !legend) legend = new Legend({ position: 'topleft' }).addTo(map);   // under the layer button, clear of the ship panel
    else if (!show && legend) { legend.remove(); legend = null; }
  }

  function depthText(d) {
    if (!d || !d.kind) return '';
    if (d.kind === 'sea') return 'depth ' + d.depth_m.toLocaleString() + ' m';
    return d.kind;                                // "land" or "inland water"
  }

  // ── vessel, vectors, track ──────────────────────────────────────────────────
  function buildVessel() {
    trackLine = L.polyline([], { pane: 'track', color: getVar('--track', '#1864ab'), weight: 2.5, opacity: 0.9, interactive: false }).addTo(map);
    headingLine = L.polyline([], { pane: 'vectors', color: '#212529', weight: 1.5, dashArray: '6 5', interactive: false }).addTo(map);
    cogLine = L.polyline([], { pane: 'vectors', color: '#c92a2a', weight: 2.5, interactive: false }).addTo(map);
    // square box so the hull never gets clipped when rotated; the ship's position is the centre
    const html =
      '<svg class="vessel-icon" viewBox="0 0 40 40" width="40" height="40">' +
      '<g class="hull"><path d="M20 2 C24.5 8 26 13 26 19 L26 34 Q20 37.5 14 34 L14 19 C14 13 15.5 8 20 2 Z" fill="#ff6b00" stroke="#fff" ' +
      'stroke-width="2" stroke-linejoin="round"/><circle cx="20" cy="20" r="2.5" fill="#fff"/></g></svg>';
    vessel = L.marker(cfg.center, {
      icon: L.divIcon({ html, className: '', iconSize: [40, 40], iconAnchor: [20, 20] }),
      keyboard: false, zIndexOffset: 1000, opacity: 0,
    }).addTo(map);
    vessel.bindTooltip('', { direction: 'top', offset: [0, -20] });
    map.on('zoomend', () => state.latest && updateVectors(state.latest));
  }

  function getVar(name, dflt) {
    return getComputedStyle(document.documentElement).getPropertyValue(name).trim() || dflt;
  }

  function setTrack(points) {
    state.segments = [];
    state.lastT = null;
    appendPoints(points, true);
  }

  function appendPoints(points, rebuild) {
    for (const p of points) {
      const pt = [p[0], p[1]];
      const t = p[2];
      const seg = state.segments[state.segments.length - 1];
      const gap = state.lastT !== null && t - state.lastT > GAP_S;
      const dateline = seg && seg.length && Math.abs(seg[seg.length - 1][1] - pt[1]) > 180;
      if (!seg || gap || dateline) state.segments.push([pt]); else seg.push(pt);
      state.lastT = t;
    }
    if (rebuild || points.length) trackLine.setLatLngs(state.segments);
  }

  async function loadFullTrack() {
    const q = state.hours > 0 ? '?hours=' + state.hours : '';
    const d = await getJSON('/api/nav/track' + q);
    setTrack(d.points);
    state.seq = d.seq;
    state.lastFull = Date.now();
  }

  function updateVectors(d) {
    const pos = [d.lat, d.lon];
    // heading line: fixed on-screen length (~70 px) so it is always visible
    const ref = map.latLngToContainerPoint(pos);
    const mPerPx = map.distance(map.containerPointToLatLng(ref), map.containerPointToLatLng(ref.add([1, 0]))) || 1;
    const hdg = isNum(d.heading) ? d.heading : d.cog;
    headingLine.setLatLngs(isNum(hdg) ? [pos, destination(d.lat, d.lon, hdg, 70 * mPerPx)] : []);
    // COG/SOG vector: where the ship will be in 6 minutes
    if (isNum(d.cog) && isNum(d.sog) && d.sog > 0.3) {
      cogLine.setLatLngs([pos, destination(d.lat, d.lon, d.cog, d.sog * M_PER_NM * 0.1)]);
    } else {
      cogLine.setLatLngs([]);
    }
  }

  function updateVessel(d) {
    if (!d.has_fix || !isNum(d.lat)) { vessel.setOpacity(0); return; }
    const pos = [d.lat, d.lon];
    vessel.setLatLng(pos).setOpacity(1);
    const hdg = isNum(d.heading) ? d.heading : (isNum(d.cog) ? d.cog : 0);
    const el = vessel.getElement();
    if (el) {
      const hull = el.querySelector('.hull');
      if (hull) {
        // rotate the short way round so 359°→1° doesn't spin the icon
        const prev = state.iconRot ?? hdg;
        let delta = ((hdg - (prev % 360)) + 540) % 360 - 180;
        state.iconRot = prev + delta;
        hull.style.transform = 'rotate(' + state.iconRot + 'deg)';
        hull.querySelector('path').setAttribute('fill', d.stale ? '#868e96' : '#ff6b00');
      }
    }
    vessel.setTooltipContent(cfg.vessel_name + '<br>' + ddm(d.lat, true) + ' ' + ddm(d.lon, false));
    updateVectors(d);
    if (state.first) {
      state.first = false;
      // /map?zoom=10 starts at that zoom; /map?lat=25.5&lon=-79.8&zoom=10 opens a fixed view (follow off)
      const q = new URLSearchParams(location.search);
      const urlZoom = Number(q.get('zoom'));
      const zoom = urlZoom > 0 ? urlZoom : Math.max(map.getZoom(), prefs.get('zoom', 12));
      const qlat = parseFloat(q.get('lat')), qlon = parseFloat(q.get('lon'));
      if (isFinite(qlat) && isFinite(qlon)) { setFollow(false); map.setView([qlat, qlon], zoom); }
      else map.setView(pos, zoom);
    } else if (state.follow) {
      const p = map.latLngToContainerPoint(pos), s = map.getSize();
      if (Math.abs(p.x - s.x / 2) > 2 || Math.abs(p.y - s.y / 2) > 2) map.panTo(pos, { animate: true, duration: 0.5 });
    }
  }

  // ── HUD & banner ────────────────────────────────────────────────────────────
  function updateHud(d) {
    const chip = $('hud-chip');
    if (d.loading) { chip.className = 'chip loading'; chip.textContent = 'LOADING'; }
    else if (!d.has_fix) { chip.className = 'chip stale'; chip.textContent = 'NO DATA'; }
    else if (d.stale) { chip.className = 'chip stale'; chip.textContent = 'STALE'; }
    else { chip.className = 'chip live'; chip.textContent = '● LIVE'; }

    $('v-time').textContent = d.time ? d.time.replace('T', ' ').replace(/\.\d+Z$/, '').replace('Z', '') : '—';
    $('v-lat').textContent = ddm(d.lat, true);
    $('v-lon').textContent = ddm(d.lon, false);
    $('v-sog').textContent = fmt(d.sog, 1, ' kn');
    $('v-cog').textContent = fmtDeg(d.cog);
    $('v-hdg').innerHTML = fmtDeg(d.heading) + (d.heading_source ? ' <small>' + d.heading_source + '</small>' : '');
    const q = isNum(d.quality) ? (QUALITY[d.quality] || 'Q' + d.quality) : '';
    const parts = [q, isNum(d.hdop) ? 'HDOP ' + d.hdop.toFixed(1) : '', isNum(d.nsat) ? d.nsat + ' sats' : ''].filter(Boolean);
    $('v-fix').textContent = parts.length ? parts.join(' · ') : '—';
    $('v-att').textContent = isNum(d.roll) ? fmt(d.roll, 1, '°') + ' / ' + fmt(d.pitch, 1, '°') : '—';
    updateDepth(d);
    updateAge(d);
  }

  // Depth under the ship: the echosounder (if the nav feed carries DPT/DBS/DBT)
  // next to the map's depth grid at the ship's position.
  const shipDepth = { lat: null, lon: null, at: 0, busy: false, kind: null, value: null };

  async function lookupShipDepth(d) {
    if (!cfg.has_depth || !isNum(d.lat) || shipDepth.busy) return;
    const moved = shipDepth.lat === null ? Infinity : map.distance([shipDepth.lat, shipDepth.lon], [d.lat, d.lon]);
    if (moved < 50 && Date.now() - shipDepth.at < 60e3) return;
    shipDepth.busy = true;
    try {
      const r = await getJSON('/api/depth?lat=' + d.lat.toFixed(5) + '&lon=' + d.lon.toFixed(5));
      if (r && r.kind) {
        Object.assign(shipDepth, { lat: d.lat, lon: d.lon, at: Date.now(), kind: r.kind, value: r.depth_m });
        updateDepth(d);
      }
    } catch (e) { /* grids still loading or server busy: try again next poll */ }
    finally { shipDepth.busy = false; }
  }

  function updateDepth(d) {
    const parts = [];
    const fresh = isNum(d.sounder_depth_m) &&
      (!isNum(d.epoch) || !isNum(d.sounder_epoch) || Math.abs(d.epoch - d.sounder_epoch) < 120);
    if (fresh) parts.push(Math.round(d.sounder_depth_m).toLocaleString() + ' m <small>' + escapeHtml(d.sounder_source || 'sounder') + '</small>');
    if (shipDepth.kind === 'sea' && isNum(shipDepth.value)) parts.push(shipDepth.value.toLocaleString() + ' m <small>map</small>');
    $('v-depth').innerHTML = parts.join(' · ') || '—';
  }

  function updateAge(d) {
    const extra = state.received ? (Date.now() - state.received) / 1000 : 0;
    $('v-age').textContent = isNum(d.data_age_s) ? ago(d.data_age_s + extra) : 'never';
  }

  function showBanner(text, kind) {
    const b = $('banner');
    b.textContent = text;
    b.className = 'banner ' + kind;
    b.hidden = false;
  }
  const hideBanner = () => { $('banner').hidden = true; };

  function updateBanner(d) {
    if (d.loading) showBanner('Loading navigation history… the track fills in as files are read.', 'warn');
    else if (!d.has_fix) {
      const src = d.source || {};
      const where = src.where ? ' — waiting for ' + src.where
        : (src.folder || src.gbin_folder) ? ' — checking ' + (src.folder || src.gbin_folder) : '';
      showBanner('No navigation data yet' + where +
        (src.problem ? ' (' + src.problem + ')' : src.folder_exists === false ? ' (folder not found)' : ''), 'bad');
    } else if (d.stale) showBanner('NAV DATA STALE — no new fix for ' + ago(d.data_age_s) + '. Position shown is the last known.', 'bad');
    else if (d.last_error) showBanner('Nav reader error: ' + d.last_error, 'warn');
    else if ((d.source || {}).problem) showBanner('Nav feed: ' + d.source.problem, 'warn');
    else hideBanner();
  }

  // ── polling ─────────────────────────────────────────────────────────────────
  async function poll() {
    try {
      const d = await getJSON('/api/nav/latest');
      state.received = Date.now();
      if (state.seq < 0 || d.seq < state.seq || Date.now() - state.lastFull > FULL_RELOAD_MS) {
        await loadFullTrack();
      } else if (d.seq > state.seq) {
        const inc = await getJSON('/api/nav/track?after_seq=' + state.seq);
        if (inc.reset) { setTrack(inc.points); } else { appendPoints(inc.points); }
        state.seq = inc.seq;
      }
      state.latest = d;
      updateVessel(d);
      updateHud(d);
      updateBanner(d);
      lookupShipDepth(d);
    } catch (e) {
      console.warn(e);
      showBanner('Connection to the server lost — retrying…', 'bad');
      const chip = $('hud-chip'); chip.className = 'chip stale'; chip.textContent = 'OFFLINE';
    } finally {
      setTimeout(poll, (cfg && cfg.poll_ms) || 1000);
    }
  }

  // ── controls ────────────────────────────────────────────────────────────────
  function setFollow(on) {
    state.follow = on;
    prefs.set('follow', on);
    $('btn-follow').classList.toggle('active', on);
    if (on && state.latest && state.latest.has_fix) map.panTo([state.latest.lat, state.latest.lon]);
  }

  function setMeasuring(on) {
    state.measuring = on;
    $('btn-measure').classList.toggle('active', on);
    map.getContainer().style.cursor = on ? 'crosshair' : '';
    if (on) {
      state.measurePts = [];
      if (!measureLine) measureLine = L.polyline([], { color: '#e03131', weight: 2, dashArray: '4 4' }).addTo(map);
      measureLine.setLatLngs([]);
      $('measure-info').hidden = false;
      $('measure-info').textContent = 'Click points to measure · Esc to finish';
      map.doubleClickZoom.disable();
    } else {
      if (measureLine) measureLine.setLatLngs([]);
      $('measure-info').hidden = true;
      map.doubleClickZoom.enable();
    }
  }

  function updateMeasure() {
    const pts = state.measurePts;
    measureLine.setLatLngs(pts);
    let total = 0;
    for (let i = 1; i < pts.length; i++) total += map.distance(pts[i - 1], pts[i]);
    let txt = 'Total ' + (total / M_PER_NM).toFixed(2) + ' nm (' + (total / 1000).toFixed(2) + ' km)';
    if (pts.length >= 2) {
      const a = pts[pts.length - 2], b = pts[pts.length - 1];
      txt += ' · last leg ' + (map.distance(a, b) / M_PER_NM).toFixed(2) + ' nm @ ' + fmtDeg(bearing(a, b)) + 'T';
    }
    $('measure-info').textContent = txt;
  }

  function buildControls() {
    setFollow(state.follow);
    $('btn-follow').onclick = () => setFollow(!state.follow);
    map.on('dragstart', () => { if (state.follow) setFollow(false); });
    map.on('zoomend', () => prefs.set('zoom', map.getZoom()));

    $('btn-fit').onclick = () => {
      const b = trackLine.getBounds();
      if (b.isValid()) { setFollow(false); map.fitBounds(b, { padding: [40, 40] }); }
    };

    const sel = $('sel-hours');
    sel.value = String(state.hours);
    sel.onchange = async () => {
      state.hours = Number(sel.value);
      prefs.set('hours', state.hours);
      await loadFullTrack().catch(console.warn);
    };

    $('btn-measure').onclick = () => setMeasuring(!state.measuring);
    map.on('click', (e) => {
      if (!state.measuring) return;
      state.measurePts.push(e.latlng);
      updateMeasure();
    });

    $('btn-full').onclick = () => {
      if (window.self !== window.top) { window.open('/map', '_blank'); return; }
      if (document.fullscreenElement) document.exitFullscreen(); else document.documentElement.requestFullscreen?.();
    };

    $('hud-toggle').onclick = () => {
      const hud = $('hud');
      hud.classList.toggle('collapsed');
      $('hud-toggle').textContent = hud.classList.contains('collapsed') ? '+' : '–';
    };

    // cursor readout: position, plus depth from the offline grids (looked up once the mouse rests)
    const cur = $('cursor');
    let depthTimer = null, depthReq = 0;
    map.on('mousemove', (e) => {
      const lat = e.latlng.lat, lon = ((e.latlng.lng + 540) % 360) - 180;
      const pos = ddm(lat, true) + '  ' + ddm(lon, false);
      cur.hidden = false;
      cur.textContent = pos;
      if (!cfg.has_depth) return;
      clearTimeout(depthTimer);
      depthTimer = setTimeout(async () => {
        const mine = ++depthReq;
        try {
          const d = await getJSON('/api/depth?lat=' + lat.toFixed(5) + '&lon=' + lon.toFixed(5));
          const txt = depthText(d);
          if (mine === depthReq && !cur.hidden && txt) cur.textContent = pos + '   ' + txt;
        } catch (err) { /* server busy or restarting: just show the position */ }
      }, 120);
    });
    map.on('mouseout', () => { cur.hidden = true; clearTimeout(depthTimer); });

    document.addEventListener('keydown', (e) => {
      if (e.target.tagName === 'SELECT' || e.ctrlKey || e.metaKey || e.altKey) return;
      if (e.key === 'f' || e.key === 'F') setFollow(!state.follow);
      else if (e.key === 'm' || e.key === 'M') setMeasuring(!state.measuring);
      else if (e.key === 'Escape' && state.measuring) setMeasuring(false);
    });
  }

  // ── station plans, waypoints, planned tracks (overlays folder) ──────────────
  const OV_COLORS = ['#e8590c', '#9c36b5', '#2b8a3e', '#c2255c', '#0c8599'];

  function addFileOverlays(overlays, defaultOn) {
    (cfg.overlays || []).forEach((o, i) => {
      if (o.error) { console.warn('Overlay ' + o.file + ': ' + o.error); return; }
      const color = OV_COLORS[i % OV_COLORS.length];
      const group = L.layerGroup();
      let loaded = false;
      group.on('add', () => {                       // fetch only when switched on
        if (loaded) return;
        loaded = true;
        getJSON(o.url, 30000).then((gj) => {
          L.geoJSON(gj, {
            pane: 'stations',
            style: () => ({ pane: 'stations', color, weight: 2, opacity: 0.9, dashArray: '6 4', fillOpacity: 0.06 }),
            pointToLayer: (f, latlng) => L.circleMarker(latlng, {
              pane: 'stations', radius: 5, color: '#fff', weight: 1.5, fillColor: color, fillOpacity: 1,
            }),
            onEachFeature: (f, layer) => {
              const p = f.properties || {};
              const name = p.name || p.Name || '';
              const isPoint = f.geometry && f.geometry.type === 'Point';
              if (isPoint && name) {
                layer.bindTooltip(escapeHtml(name), { permanent: true, direction: 'right', offset: [6, 0], className: 'station-label' });
              }
              let html = '<b>' + escapeHtml(name || o.name) + '</b>';
              if (isPoint) html += '<br>' + ddm(f.geometry.coordinates[1], true) + ' ' + ddm(f.geometry.coordinates[0], false);
              for (const [k, v] of Object.entries(p)) {
                if (k === 'name' || v === '' || v == null || typeof v === 'object') continue;
                html += '<br><small>' + escapeHtml(k) + ':</small> ' + escapeHtml(v);
              }
              layer.bindPopup(html + '<br><small>' + escapeHtml(o.file) + '</small>');
            },
          }).addTo(group);
        }).catch((e) => { loaded = false; showBanner('Could not load overlay ' + o.file + ': ' + e.message, 'warn'); });
      });
      overlays[o.name] = group;
      defaultOn.add(group);
    });
  }

  // ── vector depth contours ───────────────────────────────────────────────────
  // The server sends contour lines per tile as integer coordinates in 1/4 pixel;
  // they are drawn here at the screen's full resolution, with depth labels.
  const MAJOR_DEPTHS = new Set([200, 1000]);

  const ContourLayer = L.GridLayer.extend({
    options: { pane: 'contours', maxZoom: 18, updateWhenZooming: false, keepBuffer: 1 },
    initialize(url, opts) { this._url = url; L.setOptions(this, opts); },
    createTile(coords, done) {
      const tile = document.createElement('canvas');
      const ratio = Math.min(window.devicePixelRatio || 1, 3);
      tile.width = tile.height = 256 * ratio;
      const n = 1 << coords.z;
      if (coords.y < 0 || coords.y >= n) { setTimeout(() => done(null, tile), 0); return tile; }
      const url = this._url.replace('{z}', coords.z).replace('{x}', ((coords.x % n) + n) % n).replace('{y}', coords.y);
      fetch(url)
        .then((r) => (r.ok ? r.json() : { lines: [] }))
        .then((d) => { drawContours(tile.getContext('2d'), d.lines || [], ratio, coords.z); done(null, tile); })
        .catch((err) => done(err, tile));
      return tile;
    },
  });

  function drawContours(ctx, lines, ratio, z) {
    if (!lines.length) return;
    ctx.setTransform(ratio / 4, 0, 0, ratio / 4, 0, 0);       // 1/4-pixel coordinates
    ctx.lineJoin = 'round';
    ctx.lineCap = 'round';
    for (const major of [false, true]) {
      ctx.beginPath();
      for (const [d, c] of lines) {
        if (MAJOR_DEPTHS.has(d) !== major) continue;
        ctx.moveTo(c[0], c[1]);
        for (let i = 2; i < c.length; i += 2) ctx.lineTo(c[i], c[i + 1]);
      }
      ctx.strokeStyle = major ? 'rgba(16, 42, 84, 0.72)' : 'rgba(16, 42, 84, 0.40)';
      ctx.lineWidth = (major ? 1.3 : 0.8) * 4;
      ctx.stroke();
    }
    if (z >= 8) labelContours(ctx, lines, ratio);
  }

  // Depth labels along the lines, kept inside the tile (so none are cut at tile
  // edges), on fairly straight stretches, upright, and not overlapping each other.
  function labelContours(ctx, lines, ratio) {
    ctx.setTransform(ratio, 0, 0, ratio, 0, 0);
    ctx.font = '600 10px ' + getVar('--sans', 'sans-serif');
    ctx.textAlign = 'center';
    ctx.textBaseline = 'middle';
    const placed = [];
    const EDGE = 4, SPACING = 240;
    for (const [d, c] of lines) {
      const text = d.toLocaleString() + ' m';
      const half = ctx.measureText(text).width / 2 + 3;
      const xs = [], ys = [], cum = [0];
      for (let i = 0; i < c.length; i += 2) {
        xs.push(c[i] / 4); ys.push(c[i + 1] / 4);
        const k = xs.length - 1;
        if (k) cum.push(cum[k - 1] + Math.hypot(xs[k] - xs[k - 1], ys[k] - ys[k - 1]));
      }
      const total = cum[cum.length - 1];
      if (total < 2 * half + 40) continue;
      const at = (s) => {
        let k = 1;
        while (k < cum.length - 1 && cum[k] < s) k++;
        const seg = cum[k] - cum[k - 1] || 1, t = (s - cum[k - 1]) / seg;
        return [xs[k - 1] + (xs[k] - xs[k - 1]) * t, ys[k - 1] + (ys[k] - ys[k - 1]) * t];
      };
      for (let s = half + 20 + ((total - 2 * half - 40) % SPACING) / 2; s <= total - half - 20; s += SPACING) {
        const a = at(s - half), b = at(s + half), p = at(s);
        if (Math.hypot(b[0] - a[0], b[1] - a[1]) < 1.8 * half * 0.92) continue;   // too curved here
        let ang = Math.atan2(b[1] - a[1], b[0] - a[0]);
        if (ang > Math.PI / 2) ang -= Math.PI; else if (ang < -Math.PI / 2) ang += Math.PI;
        const ex = half * Math.abs(Math.cos(ang)) + 6 * Math.abs(Math.sin(ang));
        const ey = half * Math.abs(Math.sin(ang)) + 6 * Math.abs(Math.cos(ang));
        if (p[0] - ex < EDGE || p[0] + ex > 256 - EDGE || p[1] - ey < EDGE || p[1] + ey > 256 - EDGE) continue;
        const box = [p[0] - ex - 3, p[1] - ey - 3, p[0] + ex + 3, p[1] + ey + 3];
        if (placed.some((q) => box[0] < q[2] && box[2] > q[0] && box[1] < q[3] && box[3] > q[1])) continue;
        placed.push(box);
        ctx.save();
        ctx.translate(p[0], p[1]);
        ctx.rotate(ang);
        ctx.lineWidth = 3;
        ctx.strokeStyle = 'rgba(255, 255, 255, 0.85)';
        ctx.strokeText(text, 0, 0.5);
        ctx.fillStyle = '#173a66';
        ctx.fillText(text, 0, 0.5);
        ctx.restore();
      }
    }
  }

  // ── custom layers / controls ────────────────────────────────────────────────
  const Graticule = L.LayerGroup.extend({
    STEPS: [30, 10, 5, 2, 1, 0.5, 1 / 4, 1 / 6, 1 / 12, 1 / 30, 1 / 60, 1 / 120],
    onAdd(m) { L.LayerGroup.prototype.onAdd.call(this, m); m.on('moveend', this._draw, this); this._draw(); },
    onRemove(m) { m.off('moveend', this._draw, this); L.LayerGroup.prototype.onRemove.call(this, m); },
    _label(v, isLat, step) {
      const hemi = isLat ? (v >= 0 ? 'N' : 'S') : (v >= 0 ? 'E' : 'W');
      const a = Math.abs(v), d = Math.floor(a + 1e-9), mnt = Math.round((a - d) * 60);
      return step >= 1 ? d + '°' + hemi : d + '°' + pad(mnt, 2) + "'" + hemi;
    },
    _draw() {
      this.clearLayers();
      const m = this._map, b = m.getBounds();
      const span = Math.min(b.getNorth() - b.getSouth(), b.getEast() - b.getWest());
      const step = this.STEPS.find((s) => span / s >= 3) || this.STEPS[this.STEPS.length - 1];
      const style = { pane: 'graticule', color: '#36507a', weight: 0.6, opacity: 0.45, interactive: false };
      const s = Math.max(-85, b.getSouth()), n = Math.min(85, b.getNorth());
      const w = b.getWest(), e = b.getEast();
      const labelOpts = (html) => ({ icon: L.divIcon({ className: 'grat-label', html, iconSize: null }), interactive: false, pane: 'graticule' });
      for (let lat = Math.ceil(s / step) * step; lat <= n; lat += step) {
        this.addLayer(L.polyline([[lat, w], [lat, e]], style));
        const p = m.containerPointToLatLng([4, m.latLngToContainerPoint([lat, w]).y - 14]);
        this.addLayer(L.marker(p, labelOpts(this._label(lat, true, step))));
      }
      for (let lon = Math.ceil(w / step) * step; lon <= e; lon += step) {
        this.addLayer(L.polyline([[s, lon], [n, lon]], style));
        const p = m.containerPointToLatLng([m.latLngToContainerPoint([n, lon]).x + 3, m.getSize().y - 70]);
        const wrapped = ((lon + 540) % 360) - 180;
        this.addLayer(L.marker(p, labelOpts(this._label(wrapped, false, step))));
      }
    },
  });

  const NauticalScale = L.Control.extend({
    NICE: [0.01, 0.02, 0.05, 0.1, 0.2, 0.25, 0.5, 1, 2, 5, 10, 20, 25, 50, 100, 200, 250, 500, 1000],
    onAdd(m) {
      this._div = L.DomUtil.create('div', 'nm-scale');
      m.on('moveend zoomend', this._update, this);
      this._update();
      return this._div;
    },
    onRemove(m) { m.off('moveend zoomend', this._update, this); },
    _update() {
      const m = this._map, y = m.getSize().y / 2;
      const mPerPx = m.distance(m.containerPointToLatLng([0, y]), m.containerPointToLatLng([100, y])) / 100;
      const maxNm = (120 * mPerPx) / M_PER_NM;
      const nm = this.NICE.filter((v) => v <= maxNm).pop() || this.NICE[0];
      const px = Math.round((nm * M_PER_NM) / mPerPx);
      const km = (nm * M_PER_NM) / 1000;
      this._div.innerHTML = nm + ' nm <span style="color:#666">(' + (km < 1 ? Math.round(km * 1000) + ' m' : km.toFixed(km < 10 ? 1 : 0) + ' km') + ')</span>' +
        '<div class="bar" style="width:' + px + 'px"></div>';
    },
  });

  document.addEventListener('DOMContentLoaded', init);
})();
