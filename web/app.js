"use strict";
// Sofia meet-up client: MapLibre map + room WebSocket. No framework, no build step.

const SOFIA = [23.3219, 42.6977];
const MODE_COLOR = { 0: "#e8590c", 1: "#1971c2", 3: "#2f9e44", 11: "#9c36b5" }; // tram, metro, bus, trolleybus
const $ = (id) => document.getElementById(id);
const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
const col = (c) => (/^#[0-9a-f]{6}$/i.test(c || "") ? c : "#777");
const EMPTY = { type: "FeatureCollection", features: [] };

const map = new maplibregl.Map({
  container: "map",
  style: "https://tiles.openfreemap.org/styles/liberty",
  center: SOFIA, zoom: 12,
  attributionControl: { compact: false },
});
map.addControl(new maplibregl.NavigationControl({ showCompass: false }), "top-right");
new ResizeObserver(() => map.resize()).observe(document.getElementById("map"));
const mapReady = new Promise((res) => map.on("load", res));

// ---------------------------------------------------------------- base map layers

async function initMapLayers() {
  await mapReady;
  const metro = await fetch("/api/metro").then((r) => r.json());
  map.addSource("metro", { type: "geojson", data: metro });
  map.addLayer({ id: "metro-casing", type: "line", source: "metro", filter: ["==", "$type", "LineString"],
    paint: { "line-color": "#fff", "line-width": 8, "line-opacity": 0.9 } });
  map.addLayer({ id: "metro-lines", type: "line", source: "metro", filter: ["==", "$type", "LineString"],
    layout: { "line-cap": "round", "line-join": "round" },
    paint: { "line-color": ["get", "color"], "line-width": 4.5 } });
  map.addLayer({ id: "metro-stations", type: "circle", source: "metro", filter: ["==", "$type", "Point"],
    paint: { "circle-radius": ["interpolate", ["linear"], ["zoom"], 10, 3, 14, 6], "circle-color": "#fff",
      "circle-stroke-color": "#1d2433", "circle-stroke-width": 2 } });
  map.addLayer({ id: "metro-labels", type: "symbol", source: "metro", filter: ["==", "$type", "Point"], minzoom: 13,
    layout: { "text-field": ["get", "name"], "text-font": ["Noto Sans Regular"], "text-size": 11, "text-offset": [0, 1.1], "text-anchor": "top" },
    paint: { "text-color": "#1d2433", "text-halo-color": "#fff", "text-halo-width": 1.5 } });

  map.addSource("stops", { type: "geojson", data: EMPTY });
  map.addLayer({ id: "stops", type: "circle", source: "stops", minzoom: 14,
    paint: { "circle-radius": ["interpolate", ["linear"], ["zoom"], 14, 3, 17, 6],
      "circle-color": ["match", ["get", "type"], 0, MODE_COLOR[0], 3, MODE_COLOR[3], 11, MODE_COLOR[11], "#555"],
      "circle-opacity": 0.55, "circle-stroke-color": "#fff", "circle-stroke-width": 1 } });
  fetch("/api/stops").then((r) => r.json()).then((d) => map.getSource("stops").setData(d)).catch((e) => console.warn("stops failed", e));

  addVehicleImages();
  map.addSource("vehicles", { type: "geojson", data: EMPTY });
  // Zoomed out: small arrows (hundreds of them must stay readable). From VEH_ICON_ZOOM: an upright
  // bus / tram / trolleybus badge, with a separate pointer that rotates around it to show the heading.
  map.addLayer({ id: "vehicles", type: "symbol", source: "vehicles", maxzoom: VEH_ICON_ZOOM,
    layout: {
      "icon-image": ["concat", "veh-", ["get", "kind"], ["case", ["==", ["get", "hd"], null], "-dot", "-arrow"]],
      "icon-rotate": ["coalesce", ["get", "hd"], 0], "icon-rotation-alignment": "map",
      "icon-size": ["interpolate", ["linear"], ["zoom"], 10, 0.45, 13, 0.7],
      "icon-allow-overlap": true, "icon-ignore-placement": true,
    },
    paint: { "icon-opacity": ["get", "o"] } });
  map.addLayer({ id: "vehicle-pointers", type: "symbol", source: "vehicles", minzoom: VEH_ICON_ZOOM,
    filter: ["!=", ["get", "hd"], null],
    layout: {
      "icon-image": ["concat", "veh-", ["get", "kind"], "-ptr"],
      "icon-rotate": ["get", "hd"], "icon-rotation-alignment": "map",
      "icon-size": ["interpolate", ["linear"], ["zoom"], VEH_ICON_ZOOM, 0.75, 17, 1],
      "icon-allow-overlap": true, "icon-ignore-placement": true,
    },
    paint: { "icon-opacity": ["get", "o"] } });
  map.addLayer({ id: "vehicle-badges", type: "symbol", source: "vehicles", minzoom: VEH_ICON_ZOOM,
    layout: {
      "icon-image": ["concat", "veh-", ["get", "kind"], "-badge"],
      "icon-size": ["interpolate", ["linear"], ["zoom"], VEH_ICON_ZOOM, 0.75, 17, 1],
      "icon-allow-overlap": true, "icon-ignore-placement": true,
      "text-field": ["step", ["zoom"], "", 14, ["get", "route"]], "text-font": ["Noto Sans Bold"], "text-size": 11,
      "text-anchor": "left", "text-offset": [1.25, 0], "text-allow-overlap": true, "text-ignore-placement": true,
    },
    paint: { "icon-opacity": ["get", "o"], "text-opacity": ["get", "o"],
      "text-color": "#1d2433", "text-halo-color": "#fff", "text-halo-width": 1.6 } });

  map.addSource("journeys", { type: "geojson", data: EMPTY });
  map.addLayer({ id: "journey-ride", type: "line", source: "journeys", filter: ["==", ["get", "kind"], "ride"],
    layout: { "line-cap": "round", "line-join": "round" },
    paint: { "line-color": ["coalesce", ["get", "color"], "#333"], "line-width": 6, "line-opacity": 0.9 } });
  map.addLayer({ id: "journey-walk", type: "line", source: "journeys", filter: ["==", ["get", "kind"], "walk"],
    paint: { "line-color": "#444", "line-width": 3.5, "line-dasharray": [1, 1.6] } });

  map.addSource("area", { type: "geojson", data: EMPTY }); // the Area circle
  map.addLayer({ id: "area-fill", type: "fill", source: "area", paint: { "fill-color": "#0b6bcb", "fill-opacity": 0.08 } });
  map.addLayer({ id: "area-line", type: "line", source: "area",
    paint: { "line-color": "#0b6bcb", "line-width": 2, "line-dasharray": [2, 1.5] } });
  if (room.state) { renderWhere(); drawSelected(); }

  for (const l of VEH_LAYERS) map.on("click", l, (e) => {
    if (dropMode || e.defaultPrevented) return;
    e.preventDefault(); // registered first: a vehicle sits on top of a stop: don't open the stop too
    followVehicle(e.features[0].properties.id);
  });
  map.on("click", "metro-stations", (e) => {
    if (dropMode || e.defaultPrevented) return;
    const f = e.features[0];
    showDepartures(f.properties.stop_id, f.properties.name, f.geometry.coordinates);
  });
  map.on("click", "stops", (e) => {
    if (dropMode || e.defaultPrevented) return;
    const f = e.features[0];
    showDepartures(f.properties.stop_id, f.properties.name, f.geometry.coordinates);
  });
  for (const l of ["metro-stations", "stops", ...VEH_LAYERS]) {
    map.on("mouseenter", l, () => { if (!dropMode) map.getCanvas().style.cursor = "pointer"; });
    map.on("mouseleave", l, () => { map.getCanvas().style.cursor = dropMode ? "crosshair" : ""; });
  }
  startVehicles();
}

// ---------------------------------------------------------------- live vehicles
// Positions arrive every VEH_POLL_MS. Each vehicle glides from where it is drawn to its new
// position over one poll interval, so the map is ~5 s behind the feed but never jumps.
// Heading comes from the server (derived from movement; the city feed has no bearing).

const VEH_POLL_MS = 5000;
const VEH_SNAP_M = 1500;   // a longer move than this is a reassignment or a GPS glitch: snap, don't glide
const VEH_GRACE = 2;       // polls a vehicle may be missing from the feed before it fades out
const VEH_FADE_MS = 800;
const VEH_TYPE_NAME = { 0: "Tram", 3: "Bus", 11: "Trolleybus" };
const VEH_ICON_ZOOM = 13.5;
const VEH_LAYERS = ["vehicles", "vehicle-badges"];
const reduceMotion = matchMedia("(prefers-reduced-motion: reduce)");
const veh = new Map(); // id -> {from, to, t0, dur, p, fadeIn, missed, fadeOut}
let vehTimer = null, vehFrame = null, vehSeq = 0, vehFollow = null, vehPopup = null, vehFeedTs = null;
let vehFeedAt = null, vehStale = false, vehHadFeed = false;

function addVehicleImages() {
  const px = 2; // drawn at 2x for sharp icons on retina; icon-size scales them
  const kinds = { 0: MODE_COLOR[0], 3: MODE_COLOR[3], 11: MODE_COLOR[11], x: "#555" };
  const canvas = (w) => { const c = document.createElement("canvas"); c.width = c.height = w * px;
    const g = c.getContext("2d"); g.scale(px, px); g.lineJoin = "round"; g.lineCap = "round"; return g; };
  const add = (name, g) => map.addImage(name, g.getImageData(0, 0, g.canvas.width, g.canvas.height), { pixelRatio: px });
  for (const [kind, colour] of Object.entries(kinds)) {
    // zoomed-out marks: a disc, or a disc with a point towards north (icon-rotate turns it)
    for (const arrow of [false, true]) {
      const g = canvas(30), m = 15, r = 8;
      g.lineWidth = 2.2; g.strokeStyle = "#fff"; g.fillStyle = colour;
      g.beginPath();
      if (arrow) { const a = Math.asin(5.5 / 8); g.moveTo(m, m - r - 5.5); g.arc(m, m, r, -Math.PI / 2 + a, 1.5 * Math.PI - a); g.closePath(); }
      else g.arc(m, m, r, 0, 2 * Math.PI);
      g.fill(); g.stroke();
      add(`veh-${kind}-${arrow ? "arrow" : "dot"}`, g);
    }
    // heading pointer: a small chevron just outside the badge, pointing north before rotation
    { const g = canvas(44), m = 22;
      g.fillStyle = colour; g.strokeStyle = "#fff"; g.lineWidth = 1.6;
      g.beginPath(); g.moveTo(m, 1.5); g.lineTo(m + 6.5, 9.5); g.lineTo(m - 6.5, 9.5); g.closePath();
      g.stroke(); g.fill();
      add(`veh-${kind}-ptr`, g); }
    // upright badge with a front-view pictogram
    { const g = canvas(44), m = 22;
      g.fillStyle = colour; g.strokeStyle = "#fff"; g.lineWidth = 2;
      g.beginPath(); g.roundRect(m - 11, m - 11, 22, 22, 6); g.fill(); g.stroke();
      drawVehicleGlyph(g, kind, m, colour);
      add(`veh-${kind}-badge`, g); }
  }
}

// White front-view pictograms on a 22 px badge centred at (m, m).
function drawVehicleGlyph(g, kind, m, colour) {
  g.fillStyle = "#fff"; g.strokeStyle = "#fff";
  const body = (x, y, w, h, r) => { g.beginPath(); g.roundRect(m + x, m + y, w, h, r); g.fill(); };
  const hole = (x, y, w, h, r) => { g.save(); g.fillStyle = colour; // windows show the badge colour
    g.beginPath(); g.roundRect(m + x, m + y, w, h, r); g.fill(); g.restore(); };
  const line = (pts, w) => { g.lineWidth = w; g.beginPath(); g.moveTo(m + pts[0], m + pts[1]);
    for (let i = 2; i < pts.length; i += 2) g.lineTo(m + pts[i], m + pts[i + 1]); g.stroke(); };
  if (kind === "0") { // tram: pantograph on the roof, tall body, coupler bar
    line([-3, -5, 0, -8.5, 3, -5], 1.3); line([-3.5, -8.5, 3.5, -8.5], 1.3);
    body(-5, -5, 10, 11.5, 2.5);
    hole(-3.5, -3.3, 7, 4, 1);
    line([-3, 8.5, 3, 8.5], 1.4);
  } else if (kind === "11") { // trolleybus: two poles up to the wires, bus body
    line([-2.5, -4.5, -5, -9], 1.2); line([2.5, -4.5, 5, -9], 1.2);
    body(-6, -4.5, 12, 10.5, 2.5);
    hole(-4.5, -3, 9, 4, 1);
    body(-5, 6, 2.6, 2.5, 1); body(2.4, 6, 2.6, 2.5, 1);
  } else { // bus (and anything unknown): wide body, windscreen, mirrors, wheels
    body(-6.5, -7, 13, 13, 3);
    hole(-5, -5.3, 10, 5, 1);
    body(-5.5, 6, 2.8, 2.6, 1); body(2.7, 6, 2.8, 2.6, 1);
    line([-7.5, -4, -8.5, -2], 1.2); line([7.5, -4, 8.5, -2], 1.2);
  }
  // headlights
  g.save(); g.fillStyle = colour;
  g.beginPath(); g.arc(m - 3, m + 3.5, 0.9, 0, 2 * Math.PI); g.arc(m + 3, m + 3.5, 0.9, 0, 2 * Math.PI); g.fill(); g.restore();
}

function startVehicles() {
  pollVehicles();
  // The last successful response keeps ageing even if a request hangs.
  setInterval(() => { if (!document.hidden) updateVehicleAge(); }, VEH_POLL_MS);
  document.addEventListener("visibilitychange", () => {
    if (document.hidden) { clearTimeout(vehTimer); vehTimer = null; return; }
    pollVehicles(true); // back from the background: positions are stale, snap instead of gliding
  });
}

function updateVehicleAge() {
  // No feed_ts right after page load (server just started, or no live feed) is not stale yet: give it STALE_S.
  const noFeedYet = vehFeedAt == null && !vehHadFeed && performance.now() / 1000 <= STALE_S;
  const warning = vehicleWarning(noFeedYet ? 0 : vehFeedAt == null ? null : Math.floor((performance.now() - vehFeedAt) / 1000));
  const el = $("feed-warning");
  if (el.textContent === warning) return;
  el.textContent = warning;
  el.hidden = !warning;
  if (vehStale === !!warning) return;
  vehStale = !!warning;
  if (typeof syncCatchFocus === "function") syncCatchFocus();
  drawVehicles();
  if (typeof renderNear === "function") { renderNear(); renderCatch(); }
}

async function pollVehicles(snap = false) {
  clearTimeout(vehTimer);
  const seq = ++vehSeq;
  try {
    const d = await fetch("/api/vehicles", { cache: "no-store" }).then((r) => {
      if (!r.ok) throw new Error(`HTTP ${r.status}`);
      return r.json();
    });
    if (seq === vehSeq && !document.hidden) applyVehicles(d, snap);
  } catch (e) { console.warn("vehicles refresh failed", e); }
  if (seq === vehSeq && !document.hidden) vehTimer = setTimeout(pollVehicles, VEH_POLL_MS);
}

function metres(a, b) {
  const k = Math.cos(((a[1] + b[1]) / 2) * Math.PI / 180);
  return Math.hypot((b[0] - a[0]) * k * 111320, (b[1] - a[1]) * 110540);
}

function vehPos(v, now) {
  const t = v.dur > 0 ? Math.min(1, (now - v.t0) / v.dur) : 1;
  return [v.from[0] + (v.to[0] - v.from[0]) * t, v.from[1] + (v.to[1] - v.from[1]) * t];
}

function applyVehicles(d, snap) {
  const now = performance.now();
  // If the server feed has not changed, nothing moved: let current glides finish.
  const fresh = d.feed_ts == null || d.feed_ts !== vehFeedTs;
  vehFeedTs = d.feed_ts ?? null;
  vehFeedAt = vehFeedTs == null ? null : now - Math.max(0, d.ts - vehFeedTs) * 1000;
  if (vehFeedTs != null) vehHadFeed = true;
  updateVehicleAge();
  const seen = new Set();
  for (const v of d.vehicles || []) {
    if (!Number.isFinite(v.lat) || !Number.isFinite(v.lon) || v.id == null) continue;
    const id = String(v.id);
    seen.add(id);
    const to = [v.lon, v.lat];
    const p = { id, route: v.route || "", route_id: v.route_id || "", type: v.type, kind: VEH_TYPE_NAME[v.type] ? String(v.type) : "x",
      hd: Number.isFinite(v.heading) ? v.heading : null, speed: v.speed_kmh, next: v.next_stop,
      occ: v.occupancy, ts: v.ts };
    const cur = veh.get(id);
    if (!cur) {
      veh.set(id, { from: to, to, t0: now, dur: 0, p, fadeIn: snap ? null : now, missed: 0, fadeOut: null });
      continue;
    }
    cur.p = p; cur.missed = 0; cur.fadeOut = null;
    if (!fresh) continue;
    const from = vehPos(cur, now);
    const glide = !snap && !reduceMotion.matches && metres(from, to) < VEH_SNAP_M;
    Object.assign(cur, { from: glide ? from : to, to, t0: now, dur: glide ? VEH_POLL_MS : 0 });
  }
  for (const [id, v] of veh) {
    if (seen.has(id)) continue;
    if (snap) { veh.delete(id); continue; }
    if (fresh && ++v.missed > VEH_GRACE && v.fadeOut == null) v.fadeOut = now;
  }
  drawVehicles();
}

function drawVehicles() {
  if (vehFrame == null) vehFrame = requestAnimationFrame(vehicleFrame);
}

let vehLastPaint = 0;
function vehicleFrame(now) {
  vehFrame = null;
  let busy = false;
  if (now - vehLastPaint < 45) { vehFrame = requestAnimationFrame(vehicleFrame); return; } // ~20 fps is plenty
  vehLastPaint = now;
  const features = [];
  for (const [id, v] of veh) {
    let o = 1;
    if (v.fadeIn != null) {
      o = Math.min(1, (now - v.fadeIn) / VEH_FADE_MS);
      if (o >= 1) v.fadeIn = null; else busy = true;
    }
    if (v.fadeOut != null) {
      o = Math.max(0, 1 - (now - v.fadeOut) / VEH_FADE_MS);
      if (o <= 0) { veh.delete(id); if (vehFollow === id) closeVehiclePopup(); continue; }
      busy = true;
    }
    if (v.dur > 0 && now - v.t0 < v.dur) busy = true;
    const pos = vehPos(v, now);
    features.push({ type: "Feature", geometry: { type: "Point", coordinates: pos }, properties: { ...v.p, o: vehStale ? o * 0.35 : o } });
    if (vehFollow === id && vehPopup) vehPopup.setLngLat(pos);
  }
  const src = map.getSource("vehicles");
  if (src) src.setData({ type: "FeatureCollection", features });
  if (vehFollow && vehPopup) updateVehiclePopup();
  if (typeof onVehiclesDrawn === "function") onVehiclesDrawn(features);
  if (busy) vehFrame = requestAnimationFrame(vehicleFrame);
}

function vehiclePopupHtml(p) {
  const name = VEH_TYPE_NAME[p.type] || "Vehicle";
  const chip = `<span class="line" style="background:${col(MODE_COLOR[p.type])}">${esc(p.route || "?")}</span>`;
  const bits = [];
  if (p.next) bits.push(`next stop ${esc(p.next)}`);
  if (Number.isFinite(p.speed)) bits.push(p.speed > 0 ? `${p.speed} km/h` : "stopped");
  if (p.occ) bits.push(esc(p.occ));
  const age = Number.isFinite(p.ts) && p.ts > 0 ? Math.max(0, Math.round(Date.now() / 1000 - p.ts)) : null;
  return `<div class="popup-title"><span class="lines">${chip}</span> ${name}</div>`
    + (bits.length ? `<div class="sub">${bits.join(" · ")}</div>` : "")
    + `<div class="sub">live position${age != null ? `, ${age < 60 ? `${age} s` : `${Math.round(age / 60)} min`} old` : ""}</div>`;
}

let mapPopup = null;
function openMapPopup(popup, trigger = map.getCanvas()) {
  mapPopup?.remove();
  mapPopup = popup;
  popup.on("close", () => {
    mapPopup = null;
    if (document.activeElement === document.body) (trigger.isConnected ? trigger : map.getCanvas()).focus();
  });
  return popup.addTo(map);
}

let vehPopupHtml = "";
function updateVehiclePopup() {
  const v = veh.get(vehFollow);
  if (!v) return;
  const html = vehiclePopupHtml(v.p);
  const el = vehPopup.getElement();
  const line = el.querySelector(".popup-btn");
  if (html === vehPopupHtml && line.hidden === !v.p.route_id) return;
  vehPopupHtml = html;
  // MapLibre's setHTML focuses the first button on every update, even when
  // the user has left the popup. Keep both buttons in place as the age ticks.
  el.querySelector(".vehicle-info").innerHTML = html;
  line.hidden = line.disabled = !v.p.route_id;
  const label = `Show line ${v.p.route || ""}`;
  if (line.textContent !== label) line.textContent = label;
}

function followVehicle(id) {
  const v = veh.get(String(id));
  if (!v) return;
  closeVehiclePopup();
  vehFollow = String(id);
  vehPopupHtml = vehiclePopupHtml(v.p);
  vehPopup = openMapPopup(new maplibregl.Popup({ closeButton: true, closeOnClick: true, offset: 12 })
    .setLngLat(vehPos(v, performance.now())).setHTML(`<div class="vehicle-info">${vehPopupHtml}</div>
      <button class="popup-btn" ${v.p.route_id ? "" : "hidden disabled"}>Show line ${esc(v.p.route || "")}</button>`));
  vehPopup.on("close", () => { vehFollow = null; vehPopup = null; });
  vehPopup.getElement().querySelector(".popup-btn").addEventListener("click", () => {
    const routeId = veh.get(vehFollow)?.p.route_id;
    if (routeId && typeof selectLine === "function") { closeVehiclePopup(); selectLine(routeId); }
  });
  clearInterval(followVehicle.tick); // keeps the "N s old" text current while nothing is gliding
  followVehicle.tick = setInterval(() => { if (vehPopup) updateVehiclePopup(); else clearInterval(followVehicle.tick); }, 1000);
}

function closeVehiclePopup() {
  const p = vehPopup;
  vehFollow = null; vehPopup = null;
  if (p) p.remove();
}

async function showDepartures(stopId, name, lngLat, trigger) {
  const popup = openMapPopup(new maplibregl.Popup({ maxWidth: "320px" }).setLngLat(lngLat)
    .setHTML(`<div class="popup-title">${esc(name)}</div><div class="sub">Loading…</div>`), trigger);
  try {
    const walk = typeof walkSecs === "function" ? walkSecs(lngLat[1], lngLat[0]) : null;
    const r = await fetch(`/api/stops/${encodeURIComponent(stopId)}/departures?n=30${walk != null ? `&walk_s=${walk}` : ""}`);
    if (!r.ok) throw new Error(r.status);
    const deps = await r.json();
    if (!popup.isOpen()) return;
    const groups = new Map(); // headsign -> next 3 departures, soonest group first
    for (const d of deps) {
      const key = d.headsign || d.route;
      if (!groups.has(key)) groups.set(key, []);
      if (groups.get(key).length < 3) groups.get(key).push(d);
    }
    const shown = [];
    const rows = [...groups].map(([head, list]) => `<div class="dir">→ ${esc(head)}</div>` + list.map((d) => {
      const t = d.live && d.predicted ? d.predicted : d.scheduled;
      const tag = d.live ? `<span class="tag live">live</span>` : `<span class="tag">scheduled</span>`;
      const sub = d.live && d.predicted && d.predicted !== d.scheduled ? ` <span class="sub">(sched ${esc(d.scheduled)})</span>` : "";
      const pill = d.verdict && d.verdict !== "spare"
        ? ` <span class="pill v-${d.verdict}">${{ missed: "Too late", run: "Run", go: "Leave now" }[d.verdict]}</span>` : "";
      const i = shown.push(d) - 1;
      const find = d.vehicle_id ? ` <button class="popup-btn small" data-dep="${i}" title="Show this vehicle on the map"
        aria-label="Show ${esc(d.route)} to ${esc(head)} at ${esc(t)} on map">on map</button>` : "";
      return `<div class="dep"><span class="chip" style="background:${col(d.color)}">${esc(d.route)}</span>
        <span class="t">${esc(t)}</span>${tag}${sub}${pill}${find}</div>`;
    }).join("")).join("");
    const head = walk != null ? `<div class="sub">${Math.max(1, Math.round(walk / 60))} min walk from you</div>` : "";
    popup.setHTML(`<div class="popup-title">${esc(name)}</div>${head}<div class="deps">${rows || '<div class="sub">No more departures today</div>'}</div>`);
    popup.getElement().addEventListener("click", (e) => {
      const b = e.target.closest("[data-dep]");
      if (!b || typeof catchFromPopup !== "function") return;
      popup.remove();
      catchFromPopup(stopId, name, lngLat, shown[+b.dataset.dep], trigger);
    });
  } catch (e) {
    popup.setHTML(`<div class="popup-title">${esc(name)}</div><div class="sub">Could not load departures</div>`);
  }
}

// ---------------------------------------------------------------- room state

const CENTRE = { lat: 42.6977, lon: 23.3219, radius_m: 1200 }; // Serdica
const CAT_ICON = { coffee: "☕", food: "🍽️", drinks: "🍸", shisha: "💨", landmark: "📍", station: "🚇", pin: "📌" };
const CAT_LABEL = { coffee: "Coffee", food: "Food", drinks: "Drinks", shisha: "Shisha", landmark: "Landmark",
  station: "Station", pin: "Dropped pin", any: "any venue" };
const icon = (cat) => CAT_ICON[cat] || "📍";

const room = {
  id: null, ws: null, token: null, slot: null, state: null, selected: 0,
  retries: 0, userPending: false, pin: null, stopMarkers: [], placeMarker: null, closedForGood: false,
  draft: null, // where we just sent, shown until the server's state echoes it
  joined: false, // hello received on the current socket: messages can go out
  lastSent: null, // type of the last message we sent (to word an error reply)
};
// Next map tap: null | "origin" (my start) | "area" (circle centre) | "pin" (meeting pin).
let dropMode = null;

const tokenKey = (id) => `sofia-meetup-token:${id}`;

function connect() {
  const proto = location.protocol === "https:" ? "wss" : "ws";
  const ws = new WebSocket(`${proto}://${location.host}/ws/${room.id}`);
  room.ws = ws;
  ws.onopen = () => {
    room.retries = 0;
    let token = null;
    try { token = localStorage.getItem(tokenKey(room.id)); } catch {}
    ws.send(JSON.stringify({ type: "join", token }));
  };
  ws.onmessage = (ev) => handleMessage(JSON.parse(ev.data));
  ws.onclose = (ev) => {
    if (room.ws !== ws) return;
    room.joined = false;
    room.draft = null;
    room.userPending = false;
    if (room.state) renderState(); // nothing can be sent now: the choose button turns off
    if (ev.code === 4404) { room.closedForGood = true; try { localStorage.removeItem(tokenKey(room.id)); } catch {} setStatus("This room does not exist or has expired.", "error"); return; }
    if (ev.code === 4429) { room.closedForGood = true; setStatus("This room is full.", "error"); return; }
    setStatus("Connection lost, reconnecting…");
    const delay = Math.min(15000, 1000 * 2 ** room.retries++);
    setTimeout(() => { if (!room.closedForGood) connect(); }, delay);
  };
}

// Send a room message; false (and a visible note) when we are not connected, so nothing is silently lost.
function send(msg) {
  if (!room.ws || !canSend(room.ws.readyState, room.joined)) {
    setStatus("Not connected, try again in a moment.", "error");
    return false;
  }
  room.ws.send(JSON.stringify({ ...msg, token: room.token }));
  room.lastSent = msg.type;
  return true;
}

function handleMessage(m) {
  if (m.type === "hello") {
    room.slot = m.slot; room.token = m.token;
    room.joined = true;
    try { if (m.token) localStorage.setItem(tokenKey(room.id), m.token); } catch {}
    $("role").textContent = m.slot ? `You are person ${m.slot.toUpperCase()}. Send the link to the other person.`
      : "This room is full: you are watching read-only.";
    if (room.state) renderState();
    if (!m.slot && askPending) { // a watcher cannot send: drop the waiting Ask and say so
      askPending = null;
      setStatus("Only the two people in the room can do that.", "error");
    }
    flushAsk();
  } else if (m.type === "state") {
    room.state = m;
    room.draft = null;
    if (!m.computing) room.userPending = false;
    renderState();
    flushAsk();
  } else if (m.type === "error") {
    askPending = null;
    room.draft = null;
    room.userPending = false;
    if (room.state) renderState();
    const text = m.code === "forbidden"
      ? (room.state && room.state.chosen ? "The meeting place is already fixed." : "Only the two people in the room can do that.")
      : m.code === "bad_message" && (room.lastSent === "where" || room.lastSent === "choose")
        ? "That place can't be used, pick another."
        : "That did not work, please try again.";
    setStatus(text, "error");
  }
}

// The where to show: what we just sent, else the server's.
function whereNow() {
  return room.draft || (room.state && room.state.where) || { mode: "anywhere", cat: "any", area: null, place: null };
}

function sendWhere(patch) {
  if (!room.slot || !room.state || room.state.chosen) return;
  const w = { ...whereNow(), ...patch };
  if (w.mode === "area" && !w.area) w.area = { ...CENTRE };
  if (!send({ type: "where", mode: w.mode, cat: w.cat, area: w.area, place_id: w.place ? w.place.id : null })) {
    renderWhere();
    return;
  }
  room.draft = w;
  room.userPending = true;
  renderState(); // the shown plan is stale until the server answers
  setStatus("Finding the fairest places…", "computing");
}

// ---------------------------------------------------------------- rendering

function setStatus(text, cls = "") {
  const el = $("status");
  el.textContent = text;
  el.className = "status " + cls;
}

function errorText(err, st) {
  if (err.code === "no_stop_nearby") {
    const mine = err.who === st.you;
    return `No stop within 800 m of ${mine ? "your" : "their"} start. Move the pin closer to a stop.`;
  }
  if (err.code === "no_connection") return "No connection found for both of you in time. Try another place or time.";
  if (err.code === "deadline_passed") return "That time has already passed. Pick a later time or clear it.";
  if (err.reason === "closed") {
    return err.code === "no_places_in_area"
      ? "Nothing open there at that time. Try another time, a bigger area, or another kind of place."
      : "Nothing open at that time. Try another time or another kind of place.";
  }
  if (err.code === "no_places_in_area") {
    const c = st.where && st.where.cat;
    const what = c === "station" ? "stations" : c && c !== "any" ? `${CAT_LABEL[c].toLowerCase()} places` : "places";
    return `No ${what} in this area. Make the circle bigger, move it, or try another kind of place.`;
  }
  return "Something went wrong";
}

function renderState() {
  const st = room.state;
  const dl = $("deadline");
  if (document.activeElement !== dl) dl.value = st.deadline || "";
  $("deadline-hint").textContent = st.deadline ? "Both plans arrive by this time."
    : st.meet_at ? `Meeting time fixed at ${st.meet_at}. Set a time here to change it.`
    : "Empty: as soon as we both can.";
  $("btn-clear-deadline").hidden = !st.deadline;

  const person = !!room.slot;
  $("origin-controls").hidden = !person;
  $("time-controls").hidden = !person;
  $("where-controls").hidden = !person || !!st.chosen;

  const w = st.where;
  const mineSet = st.you ? st.origins[st.you] : true;
  if (st.error) setStatus(errorText(st.error, st), "error");
  else if (st.computing && room.userPending) setStatus("Finding the fairest places…", "computing");
  else if (!st.origins.a || !st.origins.b) {
    setStatus(!mineSet ? "Set where you start: use your location or drop a pin on the map."
      : "Waiting for the other person to set where they start.");
  } else if (w.mode === "place" && !w.place) {
    setStatus(person ? "Search for a place or drop a meeting pin on the map." : "Waiting for them to pick a place.");
  } else if (st.chosen) setStatus("Meeting place fixed. Here is your plan.");
  else if (isReady(st)) setStatus(readySuggestion(st) ? "Here is the plan for both of you." : "");
  else setStatus(st.suggestions.length ? "Tap a place to see both journeys." : "");

  if (room.selected >= st.suggestions.length) room.selected = 0;
  renderWhere();
  renderReady();
  renderCards();
  renderMine();
  drawSelected();
}

function whereSummary(w, st) {
  const cat = w.cat === "any" ? "any venue" : CAT_LABEL[w.cat].toLowerCase();
  if (st.chosen || w.mode === "place") return w.place ? `Meeting at ${w.place.name}` : "Meeting at a place you pick";
  if (w.mode === "area") {
    const a = w.area;
    const centre = a && Math.abs(a.lat - CENTRE.lat) < 1e-4 && Math.abs(a.lon - CENTRE.lon) < 1e-4;
    return `Fairest ${cat} ${centre ? "in the Centre" : "in the circle"} (${(a.radius_m / 1000).toFixed(1)} km)`;
  }
  return `Fairest ${cat} anywhere in Sofia`;
}

function renderWhere() {
  const st = room.state;
  if (!st) return;
  const w = whereNow();
  for (const b of document.querySelectorAll(".seg button")) {
    const on = b.dataset.mode === w.mode;
    b.classList.toggle("on", on);
    b.setAttribute("aria-selected", on);
  }
  for (const b of document.querySelectorAll("#cats button")) b.classList.toggle("on", b.dataset.cat === w.cat);
  $("cats").hidden = w.mode === "place";
  $("area-controls").hidden = w.mode !== "area";
  $("place-controls").hidden = w.mode !== "place";
  if (w.area && document.activeElement !== $("radius")) {
    $("radius").value = w.area.radius_m;
    $("radius-out").textContent = `${(w.area.radius_m / 1000).toFixed(1)} km`;
  }
  $("where-summary").textContent = whereSummary(w, st);
  drawArea(w.mode === "area" && !st.chosen ? w.area : null);
}

function legChips(plan) {
  return mergeWalks(plan.legs).map((l) => l.kind === "walk"
    ? `<span class="chip walk">🚶 ${spanMin(l.dep, l.arr)} min</span>`
    : `<span class="chip" style="background:${col(l.color)}">${esc(l.route)}</span>`)
    .join('<span class="arrow">›</span>');
}

function personBlock(label, plan, meetAt, status) {
  if (!plan) return `<div class="person"><b>${esc(label)}</b><span class="late">can't make it by ${esc(meetAt)} any more</span></div>`;
  const st = status ? ` · <span class="${status.cls}">${esc(status.text)}</span>` : "";
  return `<div class="person"><b>${esc(label)}</b>leave ${esc(plan.leave_at)} → arrive ${esc(plan.arrive_at)}${st}
    <div class="legs">${legChips(plan)}</div></div>`;
}

// The recipient's own side ("a" for viewers, who see A first) and labels.
function sides(st) {
  const mine = st.you === "b" ? "b" : "a";
  return { mine, other: mine === "a" ? "b" : "a", names: st.you ? ["You", "Them"] : ["Person A", "Person B"] };
}

function placeMeta(s, plan) {
  const bits = [CAT_LABEL[s.cat] || s.cat];
  const fw = finalWalk(plan);
  if (fw && s.cat !== "station") bits.push(`${fw.min} min walk from ${esc(fw.from)}`);
  return bits.map((b) => `<span>${b}</span>`).join(" · ");
}

function hoursLine(s) {
  const b = openBadge(s);
  const badge = b ? `<span class="openness ${b.cls}">${esc(b.text)}</span> ` : "";
  if (!badge && !s.opening_hours) return "";
  const raw = s.opening_hours ? `🕒 ${esc(s.opening_hours)} <span class="sub">(from OpenStreetMap)</span>` : "";
  return `<div class="meta hours">${badge}${raw}</div>`;
}

function renderCards() {
  const st = room.state;
  const box = $("cards");
  box.innerHTML = "";
  const ready = isReady(st);
  const busy = isBusy(st, room.draft);
  if (!ready) st.suggestions.forEach((s, i) => {
    const { mine, other, names } = sides(st);
    const el = document.createElement("div");
    el.className = "card" + (i === room.selected ? " sel" : "") + (busy ? " stale" : "");
    el.setAttribute("role", "button");
    el.tabIndex = 0;
    el.innerHTML = `<h3><span><span class="num">${i + 1}</span>${icon(s.cat)} ${esc(s.name)}</span><span class="meta nowrap">meet ${esc(s.meet_at)}</span></h3>
      <div class="meta">${placeMeta(s, s[mine])}</div>${hoursLine(s)}
      <div class="meta">longest trip ${s.worst_min} min · ${st.you ? "you leave" : "A leaves"} ${esc(s[mine].leave_at)}</div>
      ${i === room.selected ? personBlock(names[0], s[mine], s.meet_at) + personBlock(names[1], s[other], s.meet_at) : ""}`;
    el.onclick = () => { room.selected = i; renderCards(); drawSelected(); };
    el.onkeydown = (ev) => { if (ev.key === "Enter" || ev.key === " ") { ev.preventDefault(); el.onclick(); } };
    box.appendChild(el);
  });
  const choose = $("btn-choose");
  const id = chooseId(st, room.selected, busy);
  choose.hidden = !(room.slot && !st.chosen && (ready ? readySuggestion(st) || busy : st.suggestions.length));
  choose.disabled = !id || !room.joined;
  choose.textContent = busy ? "Updating the plan…" : ready ? "Fix this place for both of us" : `Let's meet at #${room.selected + 1}`;
}

// ---------------------------------------------------------------- ready plan

function readyPlace(st) {
  if (!isReady(st)) return null;
  return readySuggestion(st) || st.where.place;
}

function renderReady() {
  const st = room.state;
  const box = $("ready");
  const p = readyPlace(st);
  if (!p) { box.hidden = true; box.innerHTML = ""; return; }
  box.classList.toggle("stale", isBusy(st, room.draft));
  const s = readySuggestion(st);
  const { mine, other, names } = sides(st);
  let html = `<div class="ready-head"><span class="big-icon">${icon(p.cat)}</span><div><h2>${esc(p.name)}</h2>
    <div class="meta">${s ? placeMeta(s, s[mine]) : esc(CAT_LABEL[p.cat] || p.cat)}</div></div></div>`;
  if (s) html += hoursLine(s);
  if (!s) {
    box.innerHTML = html;
    box.hidden = false;
    return;
  }
  html += `<div class="be-there">Be there at <b>${esc(s.meet_at)}</b></div>`;
  const now = sofiaNow().min;
  if (st.you) {
    const plan = s[st.you];
    html += plan ? `<div class="mine">
      <div class="leave">Leave at <b>${esc(plan.leave_at)}</b> · arrive ${esc(plan.arrive_at)}</div>
      <div id="countdown" class="countdown"></div>
      <ol class="steps">${planSteps(plan, s.name).map((t) => `<li>${esc(t)}</li>`).join("")}</ol>
      ${plan.legs.some((l) => l.kind === "ride") ? `<div class="hint">${MARGIN_HINT}</div>` : ""}</div>`
      : `<div class="mine"><div id="countdown" class="countdown late"></div>
      <div class="hint">From where you start now there is no way to be there in time. Pick a later "Be there at".</div></div>`;
    html += personBlock(names[1], s[other], s.meet_at, planStatus(s[other], s.meet_at, now, false));
  } else html += personBlock(names[0], s[mine], s.meet_at, planStatus(s[mine], s.meet_at, now, false))
    + personBlock(names[1], s[other], s.meet_at, planStatus(s[other], s.meet_at, now, false));
  html += `<div class="row actions">${st.you && s[st.you] ? '<button id="btn-ics">📅 Add to calendar</button>' : ""}
    <button id="btn-share">↗ Share plan</button></div>`;
  box.innerHTML = html;
  box.hidden = false;
  if ($("btn-ics")) $("btn-ics").onclick = downloadIcs;
  $("btn-share").onclick = sharePlan;
  updateCountdown();
}

// fair.BOARD_EARLY_S / ARRIVE_EARLY_S: buses here often leave a little early and arrive a little late (lab/notes.md).
const MARGIN_HINT = "The plan has you at the stop 2 min before it leaves, and due 3 min before the meeting time.";

function updateCountdown() {
  const el = $("countdown");
  const st = room.state;
  const s = st && st.you && readySuggestion(st);
  if (!el || !s) return;
  const { cls, text } = planStatus(s[st.you], s.meet_at, sofiaNow().min, true);
  el.textContent = text;
  el.className = "countdown" + (cls ? " " + cls : "");
}
setInterval(updateCountdown, 15000);
document.addEventListener("visibilitychange", () => { if (!document.hidden) updateCountdown(); });

const roomLink = () => `${location.origin}/r/${room.id}`;

function downloadIcs() {
  const st = room.state;
  const s = readySuggestion(st);
  if (!s || !st.you || !s[st.you]) return;
  const plan = s[st.you];
  const text = buildIcs({ name: s.name, lat: s.lat, lon: s.lon, meetAt: s.meet_at, leaveAt: plan.leave_at,
    steps: planSteps(plan, s.name), link: roomLink(), now: sofiaNow(), uid: `${room.id}-${st.you}@sofia-meetup` });
  const url = URL.createObjectURL(new Blob([text], { type: "text/calendar;charset=utf-8" }));
  const a = document.createElement("a");
  a.href = url;
  a.download = "meetup.ics";
  document.body.appendChild(a);
  a.click();
  a.remove();
  setTimeout(() => URL.revokeObjectURL(url), 10000);
}

async function sharePlan() {
  const s = readySuggestion(room.state);
  if (!s) return;
  const text = shareText(s.name, s.meet_at, roomLink());
  const btn = $("btn-share");
  if (navigator.share) {
    try { await navigator.share({ text }); return; } catch (e) { if (e && e.name === "AbortError") return; }
  }
  try { await navigator.clipboard.writeText(text); btn.textContent = "Copied ✓"; }
  catch { window.prompt("Copy this message:", text); }
  setTimeout(() => { if ($("btn-share")) $("btn-share").textContent = "↗ Share plan"; }, 1800);
}

// ---------------------------------------------------------------- map drawing

function markerEl(cat, n, sel) {
  const el = document.createElement("div");
  el.className = "stopmark" + (sel ? " sel" : "");
  el.textContent = icon(cat);
  if (n) el.dataset.n = n;
  return el;
}

function drawSelected() {
  const st = room.state;
  room.stopMarkers.forEach((m) => m.remove());
  room.stopMarkers = [];
  const feats = [];
  const sel = st.suggestions[room.selected];
  if (sel) for (const who of ["a", "b"]) for (const leg of sel[who] ? sel[who].legs : []) {
    if (leg.path.length < 2) continue; // the other person's origin walk arrives with a single point
    feats.push({ type: "Feature", geometry: { type: "LineString", coordinates: leg.path },
      properties: { kind: leg.kind, color: leg.color } });
  }
  map.getSource("journeys")?.setData({ type: "FeatureCollection", features: feats });
  const many = st.suggestions.length > 1;
  st.suggestions.forEach((s, i) => {
    const el = markerEl(s.cat, many ? i + 1 : null, i === room.selected);
    el.title = s.name;
    el.onclick = (ev) => { ev.stopPropagation(); room.selected = i; renderCards(); drawSelected(); };
    room.stopMarkers.push(new maplibregl.Marker({ element: el }).setLngLat([s.lon, s.lat]).addTo(map));
  });
  const p = readyPlace(st);
  if (!sel && p) { // a picked place before both plans exist
    const el = markerEl(p.cat, null, true);
    el.title = p.name;
    room.stopMarkers.push(new maplibregl.Marker({ element: el }).setLngLat([p.lon, p.lat]).addTo(map));
    fitPoint(p);
  }
  if (sel) fit(sel);
}

let fitKey = null;
function padding() {
  const small = window.innerWidth < 700;
  return { top: 60, bottom: small ? $("panel").offsetHeight + 20 : 60, left: small ? 40 : 400, right: 40 };
}
function fit(sel) {
  const key = sel.id + "|" + room.selected + "|" + (sel.a && sel.a.leave_at) + (sel.b && sel.b.leave_at);
  if (key === fitKey) return;
  fitKey = key;
  const b = new maplibregl.LngLatBounds([sel.lon, sel.lat], [sel.lon, sel.lat]);
  for (const who of ["a", "b"]) for (const leg of sel[who] ? sel[who].legs : []) for (const p of leg.path) b.extend(p);
  if (room.state.mine) b.extend([room.state.mine[1], room.state.mine[0]]);
  map.fitBounds(b, { padding: padding(), maxZoom: 15 });
}
function fitPoint(p) {
  const key = "pt|" + p.id;
  if (key === fitKey) return;
  fitKey = key;
  // fitBounds, not easeTo: easeTo's padding sticks to the map and would add up with later fits.
  const d = 0.004;
  map.fitBounds([[p.lon - d, p.lat - d], [p.lon + d, p.lat + d]], { padding: padding(), maxZoom: 15 });
}

function circle(lat, lon, r, n = 72) {
  const ring = [];
  const dLat = r / 111320, dLon = r / (111320 * Math.cos((lat * Math.PI) / 180));
  for (let i = 0; i <= n; i++) {
    const t = (i / n) * 2 * Math.PI;
    ring.push([lon + dLon * Math.cos(t), lat + dLat * Math.sin(t)]);
  }
  return { type: "Feature", geometry: { type: "Polygon", coordinates: [ring] }, properties: {} };
}

let areaKey = null;
function drawArea(a) {
  const src = map.getSource("area");
  if (!src) return;
  src.setData(a ? { type: "FeatureCollection", features: [circle(a.lat, a.lon, a.radius_m)] } : EMPTY);
  const key = a ? `${a.lat},${a.lon},${a.radius_m}` : null;
  if (a && key !== areaKey && !room.state.suggestions.length) {
    const d = a.radius_m / 111320;
    map.fitBounds([[a.lon - d * 1.4, a.lat - d], [a.lon + d * 1.4, a.lat + d]], { padding: padding(), maxZoom: 16 });
  }
  areaKey = key;
}

// ---------------------------------------------------------------- my pin

function renderMine() {
  const mine = room.state.mine;
  if (!mine) { room.pin?.remove(); room.pin = null; return; }
  if (!room.pin) {
    const el = document.createElement("div");
    el.className = "pin";
    el.title = "Your start (only you see it)";
    room.pin = new maplibregl.Marker({ element: el, draggable: true, anchor: "bottom" }).setLngLat([mine[1], mine[0]]).addTo(map);
    room.pin.on("dragend", () => { const p = room.pin.getLngLat(); setOrigin(p.lat, p.lng); });
  } else room.pin.setLngLat([mine[1], mine[0]]);
}

function setOrigin(lat, lon) {
  if (!room.slot) return;
  if (!send({ type: "origin", lat, lon })) {
    if (room.pin && room.state && room.state.mine) room.pin.setLngLat([room.state.mine[1], room.state.mine[0]]);
    return;
  }
  room.userPending = true;
  setStatus("Finding the fairest places…", "computing");
  room.pin?.setLngLat([lon, lat]);
}

const TAP_HINT = { origin: "Tap the map where you start", area: "Tap the map to centre the circle",
  pin: "Tap the map where you want to meet" };
const TAP_BTN = { origin: ["btn-drop", "Drop a pin"], area: ["btn-pick-area", "Pick on map"], pin: ["btn-pin-place", "Drop meeting pin"] };

function setDropMode(mode) {
  dropMode = mode;
  for (const [m, [id, label]] of Object.entries(TAP_BTN)) {
    $(id).classList.toggle("active", m === mode);
    $(id).textContent = m === mode ? "Tap the map… (cancel)" : label;
  }
  const hint = $("map-hint");
  hint.hidden = !mode;
  hint.textContent = mode ? TAP_HINT[mode] : "";
  map.getCanvas().style.cursor = mode ? "crosshair" : "";
  // On a phone the sheet covers the map: tuck it away while the person taps, then bring it back.
  const panel = $("panel");
  if (mode && window.innerWidth < 700 && !panel.classList.contains("collapsed")) {
    panel.classList.add("collapsed");
    tuckedForTap = true;
  } else if (!mode && tuckedForTap) {
    panel.classList.remove("collapsed");
    tuckedForTap = false;
  }
}
let tuckedForTap = false;
const toggleTap = (mode) => setDropMode(dropMode === mode ? null : mode);

function handleTap(lat, lon) {
  const mode = dropMode;
  setDropMode(null);
  if (mode === "origin") setOrigin(lat, lon);
  else if (mode === "area") sendWhere({ mode: "area", area: { lat: +lat.toFixed(6), lon: +lon.toFixed(6), radius_m: +$("radius").value } });
  else if (mode === "pin") {
    const la = lat.toFixed(6), lo = lon.toFixed(6);
    sendWhere({ mode: "place", place: { id: `pin:${la},${lo}`, name: "Dropped pin", cat: "pin", lat: +la, lon: +lo } });
  }
}

map.on("click", (e) => { if (dropMode) handleTap(e.lngLat.lat, e.lngLat.lng); });

// ---------------------------------------------------------------- place search

let searchTimer = null, searchSeq = 0;
function runSearch() {
  const q = $("place-q").value.trim();
  const list = $("place-results");
  clearTimeout(searchTimer);
  if (q.length < 2) { searchSeq++; list.innerHTML = ""; return; }
  searchTimer = setTimeout(async () => {
    const seq = ++searchSeq;
    try {
      const r = await fetch(`/api/places/search?q=${encodeURIComponent(q.slice(0, 60))}`);
      const res = r.ok ? await r.json() : [];
      if (seq !== searchSeq) return;
      list.innerHTML = res.length ? "" : `<li class="empty">Nothing found for “${esc(q)}”. Try another spelling or drop a pin.</li>`;
      for (const p of res) {
        const li = document.createElement("li");
        const b = document.createElement("button");
        let sub = `<span class="sub">${esc(resultSub(p, CAT_LABEL[p.cat]))}</span>`, chips = "";
        if (p.lines) {
          const { shown, more } = lineChips(p.lines);
          sub = "";
          chips = `<span class="lines">${shown.map((l) => `<span class="line" style="background:${col(MODE_COLOR[l.type])}">${esc(l.name)}</span>`).join("")}`
            + `${more ? `<span class="sub">+${more}</span>` : ""}</span>`;
        }
        b.innerHTML = `<span class="ic">${icon(p.cat)}</span><span class="txt"><span class="nm">${esc(p.name)}</span>${sub}</span>${chips}`;
        b.onclick = () => {
          $("place-q").value = "";
          list.innerHTML = "";
          $("place-q").blur();
          sendWhere({ mode: "place", place: p });
        };
        li.appendChild(b);
        list.appendChild(li);
      }
    } catch (e) {
      if (seq === searchSeq) list.innerHTML = `<li class="empty">Search failed, please try again.</li>`;
    }
  }, 250);
}

// ---------------------------------------------------------------- UI wiring

async function enterRoom(id) {
  if (room.id && room.id !== id) askPending = null; // a waiting Ask belongs to the room it was made for
  document.body.classList.add("in-room");
  room.id = id;
  $("start").hidden = true;
  if (typeof closeNear === "function") { closeNear(); closeCatch(false); clearLine(); }
  $("room").hidden = false;
  $("room-link").value = roomLink();
  setStatus("Connecting…");
  connect();
}

async function createRoom() {
  const r = await fetch("/api/rooms", { method: "POST" });
  if (!r.ok) { setStatus("Too many meet-ups right now, please try again later.", "error"); return false; }
  const { id } = await r.json();
  history.pushState({}, "", `/r/${id}`);
  enterRoom(id);
  return true;
}
$("btn-start").onclick = createRoom;
$("btn-copy").onclick = async () => {
  $("room-link").select();
  try { await navigator.clipboard.writeText($("room-link").value); $("btn-copy").textContent = "Copied"; }
  catch { document.execCommand("copy"); }
  setTimeout(() => ($("btn-copy").textContent = "Copy"), 1500);
};
$("btn-geo").onclick = () => {
  if (!navigator.geolocation) return setStatus("Location is not available in this browser.", "error");
  setStatus("Asking for your location…");
  navigator.geolocation.getCurrentPosition(
    (p) => { setOrigin(p.coords.latitude, p.coords.longitude); map.easeTo({ center: [p.coords.longitude, p.coords.latitude], zoom: 14 }); },
    () => setStatus("Could not get your location. Drop a pin on the map instead.", "error"),
    { enableHighAccuracy: true, timeout: 10000, maximumAge: 60000 });
};
$("btn-drop").onclick = () => toggleTap("origin");
$("btn-pick-area").onclick = () => toggleTap("area");
$("btn-pin-place").onclick = () => toggleTap("pin");
$("map-hint").onclick = () => setDropMode(null);
for (const b of document.querySelectorAll(".seg button")) b.onclick = () => sendWhere({ mode: b.dataset.mode });
for (const b of document.querySelectorAll("#cats button")) b.onclick = () => sendWhere({ cat: b.dataset.cat });
$("btn-centre").onclick = () => sendWhere({ mode: "area", area: { ...CENTRE, radius_m: +$("radius").value } });
$("radius").oninput = () => {
  const r = +$("radius").value;
  $("radius-out").textContent = `${(r / 1000).toFixed(1)} km`;
  const a = whereNow().area;
  if (a) map.getSource("area")?.setData({ type: "FeatureCollection", features: [circle(a.lat, a.lon, r)] });
};
$("radius").onchange = () => {
  const a = whereNow().area || CENTRE;
  sendWhere({ mode: "area", area: { lat: a.lat, lon: a.lon, radius_m: +$("radius").value } });
};
$("place-q").oninput = runSearch;
$("place-q").onkeydown = (ev) => { if (ev.key === "Enter") { ev.preventDefault(); $("place-results").querySelector("button")?.click(); } };
$("deadline").onchange = () => {
  if (!send({ type: "deadline", hhmm: $("deadline").value || null })) {
    $("deadline").value = (room.state && room.state.deadline) || "";
    return;
  }
  room.userPending = true;
};
$("btn-clear-deadline").onclick = () => { $("deadline").value = ""; $("deadline").onchange(); };
$("btn-choose").onclick = () => {
  const id = chooseId(room.state, room.selected, isBusy(room.state, room.draft));
  if (id && send({ type: "choose", id })) room.userPending = true;
};
$("sheet-handle").onclick = () => $("panel").classList.toggle("collapsed");
document.addEventListener("keydown", (ev) => {
  if (ev.key !== "Escape" || ev.defaultPrevented) return;
  const t = ev.target;
  if (t && (t.isContentEditable || /^(INPUT|TEXTAREA|SELECT)$/.test(t.tagName))) return;
  if (dropMode) setDropMode(null);
  else mapPopup?.remove();
});

// ---------------------------------------------------------------- Ask box
// A typed sentence becomes chips; nothing happens until the user taps Apply.

let askResp = null;   // the reply being shown, candidates filled in as they are picked
let askText = "";     // the sentence that produced it
let askNote = null;   // a message to show under the chips (cleared on the next render of a new reply)
let askBusy = false;  // an Apply or a request is running: nothing else may start
let askReading = false; // the request is in flight
let askPending = null; // meetup waiting for the room's hello and first state: {patch, hhmm}

function renderAsk() {
  const out = $("ask-out");
  $("ask-q").disabled = askBusy;
  if (askReading) { out.innerHTML = `<p class="hint tight">Reading…</p>`; out.hidden = false; return; }
  if (!askResp) { out.hidden = true; out.innerHTML = ""; return; }
  const dis = askBusy ? " disabled" : "";
  const err = askError(askResp);
  let html = askNote ? `<p class="ask-err">${esc(askNote)}</p>` : "";
  if (err) html += `<p class="ask-err">${esc(err)}</p>`;
  else html += `<div class="ask-chips">${askChips(askResp).map((c) => `<span class="ask-chip ${esc(c.kind)}">${esc(c.label)}</span>`).join("")}</div>`;
  if (needsPick(askResp)) {
    const what = askResp.intent === "line" ? "Which line?" : askResp.intent === "stop" ? "Which stop?" : "Which place?";
    html += `<p class="hint tight">${esc(what)}</p><div class="ask-cands">${askResp.candidates.map((c, i) =>
      `<button type="button" data-pick="${i}"${dis}>${esc(c.name)}${c.mode ? ` · ${c.mode === "metro" ? "metro" : "tram/bus"}` : ""}</button>`).join("")}</div>`;
  }
  html += `<div class="row">${askReady(askResp) ? `<button type="button" id="ask-apply" class="primary"${dis}>Apply</button>` : ""}` +
    `<button type="button" id="ask-edit"${dis}>Edit</button></div>`;
  out.innerHTML = html;
  out.hidden = false;
}

function askClear() { askResp = null; renderAsk(); }

async function askSubmit(text) {
  text = String(text ?? "").trim();
  if (!text || askBusy) return null;
  const input = $("ask-q");
  input.value = text;
  askText = text;
  askBusy = askReading = true;
  renderAsk();
  let resp;
  try {
    const r = await fetch("/api/ask", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ text }) });
    resp = r.ok ? await r.json() : { status: r.status };
  } catch { resp = { status: 503 }; }
  if (resp.intent === "line" && resp.fields && resp.fields.route_id && !resp.fields.name) {
    try { // the chip shows the line's name; the id alone says nothing
      const g = await fetch(`/api/lines/${encodeURIComponent(resp.fields.route_id)}`).then((x) => x.json());
      resp.fields.name = g.name;
    } catch {}
  }
  askBusy = askReading = false;
  askResp = resp;
  askNote = null;
  renderAsk();
  return resp;
}

async function askApply() {
  const resp = askResp;
  if (askBusy || !askReady(resp)) return;
  askBusy = true;
  renderAsk();
  let done = true;
  try {
    const f = resp.fields;
    if (resp.intent === "line") selectLine(f.route_id);
    else if (resp.intent === "stop") showDepartures(f.stop_id, f.name, [f.lon, f.lat]);
    else if (room.id && room.joined && !room.slot) {
      askPending = null;
      askNote = "Only the two people in the room can do that.";
      done = false;
    } else if (room.id && room.state && room.state.chosen) {
      askNote = "The meeting place is already fixed.";
      done = false;
    } else {
      askPending = { patch: meetupPatch(resp), hhmm: f.deadline || null };
      if (room.id) flushAsk();
      else {
        let ok = false;
        try { ok = await createRoom(); } catch {}
        if (!ok) {
          askPending = null;
          askNote = "Could not start a meet-up, please try again.";
          done = false;
        }
      }
    }
  } finally {
    askBusy = false;
    if (done) { askClear(); $("ask-q").value = ""; } else renderAsk();
  }
}

// Send the waiting meetup once we hold a slot and the first state.
function flushAsk() {
  if (!askPending || !room.slot || !room.state) return;
  const job = askPending;
  askPending = null;
  if (room.state.chosen) { setStatus("The meeting place is already fixed.", "error"); return; }
  sendWhere(job.patch);
  if (job.hhmm && send({ type: "deadline", hhmm: job.hhmm })) room.userPending = true;
}

$("ask").onsubmit = (ev) => { ev.preventDefault(); askSubmit($("ask-q").value); };
$("ask-out").onclick = (ev) => {
  const b = ev.target.closest("button");
  if (!b) return;
  if (b.id === "ask-apply") askApply();
  else if (b.id === "ask-edit") { askClear(); $("ask-q").value = askText; $("ask-q").focus(); }
  else if (b.dataset.pick !== undefined) { askResp = pickCandidate(askResp, +b.dataset.pick); renderAsk(); }
};
// The box only exists when the server has a model key; no answer from /api/health hides it.
fetch("/api/health").then((r) => r.json()).then((h) => { $("ask").hidden = !h.ask; }).catch(() => { $("ask").hidden = true; });

// Dev/testing hooks: let automated checks drive a room without real geolocation or map taps.
window.meetup = { setOrigin, room, map };
window.__dev = {
  setOrigin, room, map, tap: (lat, lon) => handleTap(lat, lon), setTapMode: setDropMode,
  where: (msg) => send({ type: "where", ...msg }),
  choose: (id) => send({ type: "choose", id }),
  deadline: (hhmm) => send({ type: "deadline", hhmm }),
  ask: (text) => askSubmit(text),
};

initMapLayers();
const m = location.pathname.match(/^\/r\/([^/]+)$/);
if (m) enterRoom(m[1]);
