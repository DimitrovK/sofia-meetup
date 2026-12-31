"use strict";
// Live-map features on top of app.js: locate me, near me (do I need to hurry?), show my bus, find a line.
// Your position never leaves the browser: nearby stops are found here, and the server only gets a walk time.

const WALK_MPS = 5 / 3.6;   // planner's walking speed
const DETOUR = 1.3;         // straight line x 1.3, the planner's rule
const NEAR_MAX_WALK_S = 600;
const NEAR_GROUPS = 4;
const NEAR_FETCH_GROUPS = 7; // fetch a few more: stops with nothing in the next hour are skipped
const SAME_STOP_M = 150;    // same-name platforms closer than this are one stop card
const NEAR_REFRESH_MS = 20000;
const NEAR_HORIZON_S = 3600; // further out than an hour is not "do I need to hurry"
const CATCH_REFRESH_MS = 10000;
// Mirrors meetup.app.verdict (tested there): spare seconds after walking -> what to do.
const VERDICT = [[-30, "missed", "Too late"], [60, "run", "Run"], [180, "go", "Leave now"], [Infinity, "spare", ""]];

let me = null;            // {lat, lon, acc, t}
let meWatch = null;
let meWaiters = [];
let stopsIndex = null;    // [{stop_id, name, lat, lon, type}] surface stops + metro stations
let nearTimer = null, nearTick = null, nearData = null, nearAnchor = null;
let catchSel = null, catchTimer = null, catchTick = null;
let lineSel = null;       // {route_id, name, type, color}
let vehFocus = null;      // vehicle id highlighted on the map

const dist = (aLat, aLon, bLat, bLon) => metres([aLon, aLat], [bLon, bLat]);
const walkSecs = (lat, lon) => (me ? Math.round(dist(me.lat, me.lon, lat, lon) * DETOUR / WALK_MPS) : null);
const mins = (s) => Math.max(0, Math.round(s / 60));
// Mirrors meetup.app.early_allowance: live predictions further out are often early, so keep some time in hand.
const EARLY_ALLOW_FRAC = 0.2, EARLY_ALLOW_MAX_S = 150;
function spareAt(d, elapsed) {
  if (d.walk_s == null) return d.spare_s - elapsed;
  const left = d.in_s - elapsed;
  const allow = d.allow_s ? Math.min(EARLY_ALLOW_MAX_S, EARLY_ALLOW_FRAC * Math.max(0, left)) : 0;
  return left - d.walk_s - allow;
}

function verdictOf(spare) {
  for (const [lim, key, label] of VERDICT) if (spare < lim) return { key, label: label || `${mins(spare)} min spare` };
  return { key: "spare", label: "" };
}
const TYPE_WORD = { 0: "Tram", 1: "Metro", 3: "Bus", 11: "Trolleybus" };
const chipHtml = (name, type, colour) =>
  `<span class="chip" style="background:${col(colour || MODE_COLOR[type])}">${esc(name)}</span>`;

// ---------------------------------------------------------------- map layers + locate control

mapReady.then(() => {
  const waitLayers = () => (map.getLayer("vehicles") ? addTransitLayers() : setTimeout(waitLayers, 100));
  waitLayers();
});

function addTransitLayers() {
  const before = "vehicles";
  map.addSource("line", { type: "geojson", data: EMPTY });
  map.addLayer({ id: "line-casing", type: "line", source: "line", filter: ["==", ["get", "kind"], "line"],
    layout: { "line-cap": "round", "line-join": "round" },
    paint: { "line-color": "#fff", "line-width": 8, "line-opacity": 0.9 } }, before);
  map.addLayer({ id: "line-path", type: "line", source: "line", filter: ["==", ["get", "kind"], "line"],
    layout: { "line-cap": "round", "line-join": "round" },
    paint: { "line-color": ["coalesce", ["get", "color"], "#333"], "line-width": 4.5 } }, before);
  map.addLayer({ id: "line-stops", type: "circle", source: "line", filter: ["==", ["get", "kind"], "stop"], minzoom: 12,
    paint: { "circle-radius": 3.5, "circle-color": "#fff", "circle-stroke-color": "#1d2433", "circle-stroke-width": 1.5 } },
    before);
  map.addSource("catch", { type: "geojson", data: EMPTY });
  map.addLayer({ id: "catch-walk", type: "line", source: "catch", filter: ["==", ["get", "kind"], "walk"],
    layout: { "line-cap": "round" },
    paint: { "line-color": "#1a73e8", "line-width": 3.5, "line-dasharray": [0.6, 1.6] } }, before);
  map.addLayer({ id: "catch-stop", type: "circle", source: "catch", filter: ["==", ["get", "kind"], "stop"],
    paint: { "circle-radius": 8, "circle-color": "#fff", "circle-stroke-color": "#1d2433", "circle-stroke-width": 3 } },
    before);
  map.addSource("me", { type: "geojson", data: EMPTY });
  map.addLayer({ id: "me-acc", type: "circle", source: "me",
    paint: { "circle-radius": ["interpolate", ["exponential", 2], ["zoom"], 10, ["/", ["get", "acc"], 112.4], 20,
      ["/", ["get", "acc"], 0.1097]], "circle-color": "#1a73e8", "circle-opacity": 0.12 } });
  map.addLayer({ id: "me-dot", type: "circle", source: "me",
    paint: { "circle-radius": 7, "circle-color": "#1a73e8", "circle-stroke-color": "#fff", "circle-stroke-width": 2.5 } });
  map.on("click", "line-stops", (e) => {
    if (dropMode || e.defaultPrevented) return;
    e.preventDefault();
    const f = e.features[0];
    showDepartures(f.properties.stop_id, f.properties.name, f.geometry.coordinates);
  });
  applyVehicleView();
}

class LocateControl {
  onAdd() {
    this.el = document.createElement("div");
    this.el.className = "maplibregl-ctrl maplibregl-ctrl-group";
    this.btn = document.createElement("button");
    this.btn.className = "locate-btn";
    this.btn.title = "Show my location";
    this.btn.setAttribute("aria-label", "Show my location");
    this.btn.innerHTML = '<svg viewBox="0 0 24 24" width="20" height="20" aria-hidden="true"><circle cx="12" cy="12" r="4" fill="currentColor"/><circle cx="12" cy="12" r="8" fill="none" stroke="currentColor" stroke-width="2"/><path d="M12 1v4M12 19v4M1 12h4M19 12h4" stroke="currentColor" stroke-width="2"/></svg>';
    this.btn.onclick = () => locateMe(true);
    this.el.appendChild(this.btn);
    return this.el;
  }
  onRemove() { this.el.remove(); }
}
const locateCtl = new LocateControl();
map.addControl(locateCtl, "top-right");
const setLocateState = (s) => { if (locateCtl.btn) locateCtl.btn.dataset.state = s; };

// Start (or reuse) a position watch. Resolves with the first fix; centre=true flies there.
function locateMe(centre) {
  return new Promise((resolve, reject) => {
    if (!navigator.geolocation) { reject(new Error("unsupported")); return; }
    if (me && meWatch != null) {
      if (centre) map.flyTo({ center: [me.lon, me.lat], zoom: Math.max(map.getZoom(), 16) });
      resolve(me); return;
    }
    meWaiters.push({ resolve, reject, centre });
    if (meWatch != null) return;
    setLocateState("busy");
    meWatch = navigator.geolocation.watchPosition((pos) => {
      const first = !me;
      me = { lat: pos.coords.latitude, lon: pos.coords.longitude, acc: Math.min(pos.coords.accuracy || 50, 500), t: Date.now() };
      setLocateState("on");
      drawMe();
      for (const w of meWaiters.splice(0)) {
        if (w.centre || first) map.flyTo({ center: [me.lon, me.lat], zoom: Math.max(map.getZoom(), 16) });
        w.resolve(me);
      }
      onMoved();
    }, (err) => {
      stopLocating();
      setLocateState(err.code === 1 ? "denied" : "off");
      for (const w of meWaiters.splice(0)) w.reject(err);
    }, { enableHighAccuracy: true, maximumAge: 5000, timeout: 20000 });
  });
}

function stopLocating() {
  if (meWatch != null) navigator.geolocation.clearWatch(meWatch);
  meWatch = null;
}

document.addEventListener("visibilitychange", () => {
  if (document.hidden) { if (meWatch != null) { stopLocating(); setLocateState("paused"); } }
  else if (locateCtl.btn && locateCtl.btn.dataset.state === "paused") locateMe(false).catch(() => {});
});

function drawMe() {
  const src = map.getSource("me");
  if (src && me) src.setData({ type: "FeatureCollection", features: [{ type: "Feature",
    geometry: { type: "Point", coordinates: [me.lon, me.lat] }, properties: { acc: me.acc } }] });
  if (catchSel) drawCatch();
}

// Re-ask the server only when you have really moved; the countdown runs locally in between.
function onMoved() {
  if (!$("near").hidden && nearAnchor && dist(nearAnchor.lat, nearAnchor.lon, me.lat, me.lon) > 60) loadNear(false);
}

// ---------------------------------------------------------------- stops near me

async function loadStopsIndex() {
  if (stopsIndex) return stopsIndex;
  const [stops, metro] = await Promise.all([
    fetch("/api/stops").then((r) => r.json()),
    fetch("/api/metro").then((r) => r.json()),
  ]);
  const out = [];
  for (const f of stops.features) out.push({ stop_id: f.properties.stop_id, name: f.properties.name,
    type: f.properties.type, lon: f.geometry.coordinates[0], lat: f.geometry.coordinates[1] });
  for (const f of metro.features) if (f.geometry.type === "Point") out.push({ stop_id: f.properties.stop_id,
    name: f.properties.name, type: 1, lon: f.geometry.coordinates[0], lat: f.geometry.coordinates[1] });
  return (stopsIndex = out);
}

function nearbyGroups() {
  const cand = [];
  for (const s of stopsIndex) {
    const w = walkSecs(s.lat, s.lon);
    if (w <= NEAR_MAX_WALK_S) cand.push({ ...s, walk: w });
  }
  cand.sort((a, b) => a.walk - b.walk);
  const groups = [];
  for (const s of cand) {
    const g = groups.find((g) => g.name === s.name && dist(g.lat, g.lon, s.lat, s.lon) < SAME_STOP_M);
    if (g) g.stops.push(s);
    else groups.push({ name: s.name, lat: s.lat, lon: s.lon, walk: s.walk, stops: [s] });
  }
  return groups.slice(0, NEAR_FETCH_GROUPS);
}

$("btn-near").onclick = () => openNear();

async function openNear() {
  closeCatch(false);
  document.body.classList.add("near-open");
  $("near").hidden = false;
  $("near").innerHTML = `<div class="sub">Finding you…</div>`;
  try {
    await locateMe(true);
  } catch (e) {
    $("near").innerHTML = `<div class="status error">${e && e.code === 1
      ? "Location is blocked for this site. Allow it in the browser, or tap a stop on the map."
      : "Could not get your location. Tap a stop on the map instead."}</div>`;
    return;
  }
  await loadNear(true);
}

function closeNear() {
  document.body.classList.remove("near-open");
  $("near").hidden = true;
  $("near").innerHTML = "";
  renderNear.last = null;
  clearTimeout(nearTimer); clearInterval(nearTick);
  nearTimer = nearTick = nearData = null;
}

async function loadNear(fit) {
  clearTimeout(nearTimer);
  if (!me) return;
  nearAnchor = { lat: me.lat, lon: me.lon };
  try {
    await loadStopsIndex();
    const groups = nearbyGroups();
    if (!groups.length) {
      $("near").innerHTML = `<div class="near-head"><b>Near you</b><button class="link" id="near-close">Close</button></div>
        <div class="sub">No stop within a 10-minute walk.</div>`;
      $("near-close").onclick = closeNear;
      return;
    }
    const lists = await Promise.all(groups.map((g) => Promise.all(g.stops.map((s) =>
      fetch(`/api/stops/${encodeURIComponent(s.stop_id)}/departures?n=12&walk_s=${s.walk}`)
        .then((r) => (r.ok ? r.json() : [])).catch(() => []))).then((ls) => ls.flat())));
    const withDeps = groups.map((g, i) => ({ ...g, deps: pickDepartures(lists[i]) }));
    const live = shownGroups(withDeps);
    let timetable;
    nearData = {
      at: performance.now(),
      get groups() {
        if (!vehStale) return live;
        return timetable ??= shownGroups(groups.map((g, i) => ({ ...g, deps: pickDepartures(lists[i], true) })));
      },
    };
    renderNear();
    clearInterval(nearTick);
    nearTick = setInterval(renderNear, 1000);
    if (fit) fitTo([[me.lon, me.lat], ...nearData.groups.map((g) => [g.lon, g.lat])]);
  } catch (e) {
    console.warn("near failed", e);
    if (!nearData) $("near").innerHTML = `<div class="status error">Could not load departures.</div>`;
  }
  if (!$("near").hidden && !document.hidden) nearTimer = setTimeout(() => loadNear(false), NEAR_REFRESH_MS);
}

function shownGroups(groups) {
  const shown = groups.filter((g) => g.deps.length).slice(0, NEAR_GROUPS);
  return shown.length ? shown : groups.slice(0, 1);
}

// Per line + direction: the first departure you can still make, plus the one after; at most 6 per stop.
function pickDepartures(rows, timetable = false) {
  if (timetable) rows = rows.map((row) => ({ ...timetableDeparture(row), original: row }));
  rows = rows.filter((r) => r.in_s >= 0 && r.in_s <= NEAR_HORIZON_S).sort((a, b) => a.in_s - b.in_s);
  const by = new Map();
  for (const r of rows) {
    const k = `${r.route_id}|${r.headsign}`;
    if (!by.has(k)) by.set(k, []);
    by.get(k).push(r);
  }
  const out = [];
  for (const list of by.values()) {
    const i = list.findIndex((r) => (timetable ? verdictOf(r.spare_s).key : r.verdict) !== "missed");
    if (i < 0) continue;
    out.push({ ...list[i], missedBefore: i > 0, next: list[i + 1] || null });
  }
  out.sort((a, b) => a.in_s - b.in_s);
  return out.slice(0, 6);
}

function depLine(d, elapsed) {
  const left = d.in_s - elapsed;
  const v = verdictOf(spareAt(d, elapsed));
  const when = left < 45 ? "now" : `${mins(left)} min`;
  const where = d.stops_away != null ? (d.stops_away === 0 ? "next stop is yours" : `${d.stops_away} stop${d.stops_away === 1 ? "" : "s"} away`) : "";
  const src = d.live ? `<span class="live-dot" title="live"></span>` : `<span class="tt" title="timetable">timetable</span>`;
  return { left, v, when, where, src };
}

function renderNear() {
  if (!nearData || $("near").hidden) return;
  const elapsed = (performance.now() - nearData.at) / 1000;
  const groups = nearData.groups;
  const cards = groups.map((g, gi) => {
    const rows = g.deps.map((d, di) => {
      const x = depLine(d, elapsed);
      if (x.left < -60) return "";
      const nextTxt = d.next ? ` · then ${mins(d.next.in_s - elapsed)} min` : "";
      return `<button class="near-dep v-${x.v.key}" data-g="${gi}" data-d="${di}">
        ${chipHtml(d.route, d.type, d.color)}
        <span class="nd-main"><span class="nd-head">${esc(d.headsign)}</span>
          <span class="nd-sub">${x.src}${esc(x.where)}${x.where ? " · " : ""}${esc(d.predicted || d.scheduled)}${nextTxt}</span></span>
        <span class="nd-right"><span class="nd-when">${x.when}</span><span class="pill v-${x.v.key}">${esc(x.v.label)}</span></span>
      </button>`;
    }).join("");
    return `<div class="near-card"><div class="nc-head"><b>${esc(g.name)}</b>
      <span class="sub">${mins(g.walk) || "<1"} min walk</span></div>
      ${rows || '<div class="sub">Nothing in the next hour that you can still catch.</div>'}</div>`;
  }).join("");
  const age = Math.round(elapsed);
  const ageTxt = vehStale ? "Timetable only" : `updated ${age < 5 ? "now" : `${age} s ago`}`;
  const hint = vehStale ? "Tap a departure for its timetable and walking time."
    : "Live times further out are often early, so verdicts keep up to 2½ min in hand. Tap a departure to see that vehicle.";
  const html = `<div class="near-head"><b>Near you</b><span class="sub" id="near-age"></span>
    <button class="link" id="near-close">Close</button></div>${cards}
    <p class="hint tight">Walk time is a straight line × 1.3 at 5 km/h. ${hint}</p>`;
  // Rebuild only when the content changed and nobody is pressing: a rebuild between press and release eats the tap.
  if (!pressing) renderNear.rows = groups; // Indices must follow the departures still under the finger.
  if (html !== renderNear.last && !pressing) {
    renderNear.last = html;
    $("near").innerHTML = html;
    $("near-close").onclick = closeNear;
    for (const b of $("near").querySelectorAll(".near-dep")) {
      b.onclick = () => {
        const g = renderNear.rows[+b.dataset.g], d = g.deps[+b.dataset.d];
        const s = g.stops.find((s) => s.stop_id === d.stop_id) || g.stops[0];
        openCatch({ stop: s, dep: d });
      };
    }
  }
  const ageEl = $("near-age");
  if (ageEl) ageEl.textContent = ageTxt;
}

let pressing = false;
document.addEventListener("pointerdown", () => { pressing = true; }, true);
document.addEventListener("pointerup", () => { pressing = false; }, true);
document.addEventListener("pointercancel", () => { pressing = false; }, true);

// ---------------------------------------------------------------- show my bus

function openCatch({ stop, dep }) {
  catchSel = { stop, trip_id: dep.trip_id, dep, at: performance.now(), gone: false };
  $("near").hidden = true;
  renderNear.last = null;
  clearTimeout(nearTimer); clearInterval(nearTick);
  $("catch").hidden = false;
  vehFocus = dep.vehicle_id || null;
  applyVehicleView();
  drawCatch();
  renderCatch();
  const v = vehFocus && veh.get(String(vehFocus));
  fitTo([[stop.lon, stop.lat], ...(me ? [[me.lon, me.lat]] : []), ...(v ? [v.to] : [])]);
  if (!lineSel && dep.route_id) showRouteOnly(dep.route_id);
  clearInterval(catchTick); catchTick = setInterval(renderCatch, 1000);
  clearTimeout(catchTimer); catchTimer = setTimeout(refreshCatch, CATCH_REFRESH_MS);
}

async function refreshCatch() {
  if (!catchSel) return;
  const { stop } = catchSel;
  const w = walkSecs(stop.lat, stop.lon);
  try {
    const rows = await fetch(`/api/stops/${encodeURIComponent(stop.stop_id)}/departures?n=30${w != null ? `&walk_s=${w}` : ""}`)
      .then((r) => r.json());
    if (!catchSel) return;
    const d = rows.find((r) => r.trip_id === catchSel.trip_id);
    if (d) {
      Object.assign(catchSel, { dep: d, at: performance.now() });
      if (d.vehicle_id && d.vehicle_id !== vehFocus) { vehFocus = d.vehicle_id; applyVehicleView(); }
    } else catchSel.gone = true;
    renderCatch();
  } catch (e) { console.warn("catch refresh failed", e); }
  if (catchSel && !document.hidden) catchTimer = setTimeout(refreshCatch, CATCH_REFRESH_MS);
}

function renderCatch() {
  if (!catchSel) return;
  const { stop, dep, gone } = catchSel;
  const d = vehStale ? timetableDeparture(dep) : dep.original || dep;
  const elapsed = (performance.now() - catchSel.at) / 1000;
  const x = depLine(d, elapsed);
  const hasWalk = d.spare_s != null && me;
  const big = gone ? "It has left this stop" : hasWalk ? (x.v.label || `${mins(spareAt(d, elapsed))} min spare`) : `in ${x.when}`;
  const walk = me ? walkSecs(stop.lat, stop.lon) : null;
  const lines = [
    gone ? "" : `${x.src}${d.live ? "live" : ""} ${TYPE_WORD[d.type] || ""} due ${x.when === "now" ? "now" : `in ${x.when}`} (${esc(d.predicted || d.scheduled)})`,
    !gone && x.where ? esc(x.where) : "",
    walk != null ? `${mins(walk) || "<1"} min walk to ${esc(stop.name)}` : `Stop: ${esc(stop.name)}`,
    !d.vehicle_id && !gone ? (d.type === 1 ? "The metro has no live positions: this is the timetable." : "No live position for this one: timetable time.") : "",
  ].filter(Boolean);
  const html = `<div class="catch-head">${chipHtml(d.route, d.type, d.color)} <b>${esc(d.headsign)}</b>
      <button class="link" id="catch-back">Back</button></div>
    <div class="catch-big v-${gone ? "missed" : hasWalk ? x.v.key : "spare"}">${esc(big)}</div>
    ${lines.map((l) => `<div class="sub">${l}</div>`).join("")}`;
  if (html === renderCatch.last || pressing) return;
  renderCatch.last = html;
  $("catch").innerHTML = html;
  $("catch-back").onclick = () => closeCatch(true);
}

function drawCatch() {
  const src = map.getSource("catch");
  if (!src || !catchSel) return;
  const { stop } = catchSel;
  const feats = [{ type: "Feature", geometry: { type: "Point", coordinates: [stop.lon, stop.lat] }, properties: { kind: "stop" } }];
  if (me) feats.push({ type: "Feature", geometry: { type: "LineString", coordinates: [[me.lon, me.lat], [stop.lon, stop.lat]] },
    properties: { kind: "walk" } });
  src.setData({ type: "FeatureCollection", features: feats });
}

function closeCatch(backToNear) {
  const had = !!catchSel;
  catchSel = null;
  clearTimeout(catchTimer); clearInterval(catchTick);
  $("catch").hidden = true;
  $("catch").innerHTML = "";
  renderCatch.last = null;
  const src = map.getSource("catch");
  if (src) src.setData(EMPTY);
  vehFocus = null;
  applyVehicleView();
  if (!lineSel) { const ls = map.getSource("line"); if (ls) ls.setData(EMPTY); }
  if (had && backToNear && nearData) { $("near").hidden = false; loadNear(false); }
}

// From a stop popup (app.js): show this departure's vehicle.
function catchFromPopup(stopId, name, lngLat, dep) {
  openCatch({ stop: { stop_id: dep.stop_id || stopId, name, lon: lngLat[0], lat: lngLat[1] }, dep });
}

// ---------------------------------------------------------------- find a line

let lineTimer = null, lineSeq = 0;
$("line-q").addEventListener("input", () => {
  clearTimeout(lineTimer);
  const q = $("line-q").value.trim();
  if (!q) { $("line-results").innerHTML = ""; return; }
  lineTimer = setTimeout(async () => {
    const seq = ++lineSeq;
    try {
      const r = await fetch(`/api/lines?q=${encodeURIComponent(q)}`).then((r) => r.json());
      if (seq !== lineSeq) return;
      $("line-results").innerHTML = r.length ? r.map((l) => `<li><button data-route="${esc(l.route_id)}">
          ${chipHtml(l.name, l.type, l.color)} <span>${TYPE_WORD[l.type] || "Line"} ${esc(l.name)}</span></button></li>`).join("")
        : `<li class="sub">No line "${esc(q)}"</li>`;
      for (const b of $("line-results").querySelectorAll("button[data-route]")) b.onclick = () => selectLine(b.dataset.route);
    } catch (e) { console.warn("line search failed", e); }
  }, 180);
});
$("line-q").addEventListener("keydown", (e) => {
  if (e.key === "Enter") { const b = $("line-results").querySelector("button[data-route]"); if (b) b.click(); }
});

// Draw a route without filtering the vehicles (used while showing one departure).
async function showRouteOnly(routeId) {
  try {
    const g = await fetch(`/api/lines/${encodeURIComponent(routeId)}`).then((r) => r.json());
    if (catchSel && !lineSel && catchSel.dep.route_id === routeId) map.getSource("line").setData(g);
  } catch (e) { console.warn("route failed", e); }
}

async function selectLine(routeId) {
  try {
    const g = await fetch(`/api/lines/${encodeURIComponent(routeId)}`).then((r) => { if (!r.ok) throw new Error(r.status); return r.json(); });
    lineSel = { route_id: routeId, name: g.name, type: g.line_type, color: g.color };
    map.getSource("line").setData(g);
    $("line-q").value = "";
    $("line-results").innerHTML = "";
    applyVehicleView();
    renderLineActive();
    const pts = g.features.flatMap((f) => (f.geometry.type === "Point" ? [f.geometry.coordinates] : f.geometry.coordinates));
    fitTo(pts);
    if (window.innerWidth < 700) $("panel").classList.add("collapsed");
  } catch (e) { console.warn("line failed", e); }
}

function clearLine() {
  lineSel = null;
  const src = map.getSource("line");
  if (src) src.setData(EMPTY);
  $("line-active").hidden = true;
  applyVehicleView();
}

function renderLineActive(count) {
  if (!lineSel) return;
  const n = count ?? [...veh.values()].filter((v) => v.p.route_id === lineSel.route_id && v.fadeOut == null).length;
  const what = lineSel.type === 1 ? "metro: timetable only, no live positions"
    : `${n} on the road now`;
  const html = `${chipHtml(lineSel.name, lineSel.type, lineSel.color)} <span>${TYPE_WORD[lineSel.type] || "Line"} ${esc(lineSel.name)} · ${what}</span>
    <button class="link" id="line-clear">Show all</button>`;
  if ($("line-active").dataset.html !== html) {
    $("line-active").dataset.html = html;
    $("line-active").innerHTML = html;
    $("line-clear").onclick = clearLine;
  }
  $("line-active").hidden = false;
}

// ---------------------------------------------------------------- vehicle layer view (line filter + focus)

function applyVehicleView() {
  if (!map.getLayer("vehicles")) return;
  const lineF = lineSel ? ["==", ["get", "route_id"], lineSel.route_id] : null;
  const withLine = (f) => (lineF ? (f ? ["all", f, lineF] : lineF) : f);
  map.setFilter("vehicles", withLine(null));
  map.setFilter("vehicle-badges", withLine(null));
  map.setFilter("vehicle-pointers", withLine(["!=", ["get", "hd"], null]));
  const op = vehFocus ? ["*", ["get", "o"], ["case", ["==", ["get", "id"], String(vehFocus)], 1, 0.22]] : ["get", "o"];
  for (const l of ["vehicles", "vehicle-badges", "vehicle-pointers"]) map.setPaintProperty(l, "icon-opacity", op);
  map.setPaintProperty("vehicle-badges", "text-opacity", op);
  // the focused vehicle is drawn above the others
  const key = vehFocus ? ["case", ["==", ["get", "id"], String(vehFocus)], 1, 0] : 0;
  for (const l of ["vehicles", "vehicle-badges", "vehicle-pointers"]) map.setLayoutProperty(l, "symbol-sort-key", key);
}

function onVehiclesDrawn() {
  if (lineSel) renderLineActive();
}

function fitTo(points) {
  const pts = points.filter((p) => p && Number.isFinite(p[0]) && Number.isFinite(p[1]));
  if (!pts.length) return;
  const b = pts.reduce((b, p) => b.extend(p), new maplibregl.LngLatBounds(pts[0], pts[0]));
  const wide = window.innerWidth >= 700;
  const pad = wide ? { top: 60, bottom: 60, left: 400, right: 60 } : { top: 50, bottom: Math.round(window.innerHeight * 0.6), left: 40, right: 40 };
  map.fitBounds(b, { padding: pad, maxZoom: 16.5, duration: 600 });
}
