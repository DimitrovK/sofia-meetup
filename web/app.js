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

  map.addSource("vehicles", { type: "geojson", data: EMPTY });
  map.addLayer({ id: "vehicles", type: "circle", source: "vehicles",
    paint: { "circle-radius": ["interpolate", ["linear"], ["zoom"], 10, 2.5, 15, 5],
      "circle-color": ["match", ["get", "type"], 0, MODE_COLOR[0], 3, MODE_COLOR[3], 11, MODE_COLOR[11], 1, MODE_COLOR[1], "#555"],
      "circle-stroke-color": "#fff", "circle-stroke-width": 1 } });

  map.addSource("journeys", { type: "geojson", data: EMPTY });
  map.addLayer({ id: "journey-ride", type: "line", source: "journeys", filter: ["==", ["get", "kind"], "ride"],
    layout: { "line-cap": "round", "line-join": "round" },
    paint: { "line-color": ["coalesce", ["get", "color"], "#333"], "line-width": 6, "line-opacity": 0.9 } });
  map.addLayer({ id: "journey-walk", type: "line", source: "journeys", filter: ["==", ["get", "kind"], "walk"],
    paint: { "line-color": "#444", "line-width": 3.5, "line-dasharray": [1, 1.6] } });

  map.on("click", "metro-stations", (e) => {
    if (dropMode) return;
    const f = e.features[0];
    showDepartures(f.properties.stop_id, f.properties.name, f.geometry.coordinates);
  });
  map.on("click", "stops", (e) => {
    if (dropMode || e.defaultPrevented) return;
    const f = e.features[0];
    showDepartures(f.properties.stop_id, f.properties.name, f.geometry.coordinates);
  });
  map.on("click", "vehicles", (e) => {
    if (dropMode) return;
    const p = e.features[0].properties;
    new maplibregl.Popup({ closeButton: false }).setLngLat(e.lngLat)
      .setHTML(`<div class="popup-title">${esc(p.route)}</div><div class="sub">live vehicle</div>`).addTo(map);
  });
  for (const l of ["metro-stations", "stops", "vehicles"]) {
    map.on("mouseenter", l, () => { if (!dropMode) map.getCanvas().style.cursor = "pointer"; });
    map.on("mouseleave", l, () => { map.getCanvas().style.cursor = dropMode ? "crosshair" : ""; });
  }
  refreshVehicles();
  setInterval(refreshVehicles, 30000);
}

async function refreshVehicles() {
  try {
    const d = await fetch("/api/vehicles").then((r) => r.json());
    map.getSource("vehicles").setData({
      type: "FeatureCollection",
      features: d.vehicles.map((v) => ({ type: "Feature", geometry: { type: "Point", coordinates: [v.lon, v.lat] },
        properties: { route: v.route, type: v.type, color: v.color } })),
    });
  } catch (e) { console.warn("vehicles refresh failed", e); }
}

async function showDepartures(stopId, name, lngLat) {
  const popup = new maplibregl.Popup({ maxWidth: "300px" }).setLngLat(lngLat)
    .setHTML(`<div class="popup-title">${esc(name)}</div><div class="sub">Loading…</div>`).addTo(map);
  try {
    const r = await fetch(`/api/stops/${encodeURIComponent(stopId)}/departures?n=30`);
    if (!r.ok) throw new Error(r.status);
    const deps = await r.json();
    const groups = new Map(); // headsign -> next 3 departures, soonest group first
    for (const d of deps) {
      const key = d.headsign || d.route;
      if (!groups.has(key)) groups.set(key, []);
      if (groups.get(key).length < 3) groups.get(key).push(d);
    }
    const rows = [...groups].map(([head, list]) => `<div class="dir">→ ${esc(head)}</div>` + list.map((d) => {
      const shown = d.live && d.predicted ? d.predicted : d.scheduled;
      const tag = d.live ? `<span class="tag live">live</span>` : `<span class="tag">scheduled</span>`;
      const sub = d.live && d.predicted && d.predicted !== d.scheduled ? ` <span class="sub">(sched ${esc(d.scheduled)})</span>` : "";
      return `<div class="dep"><span class="chip" style="background:${col(d.color)}">${esc(d.route)}</span>
        <span class="t">${esc(shown)}</span>${tag}${sub}</div>`;
    }).join("")).join("");
    popup.setHTML(`<div class="popup-title">${esc(name)}</div><div class="deps">${rows || '<div class="sub">No more departures today</div>'}</div>`);
  } catch (e) {
    popup.setHTML(`<div class="popup-title">${esc(name)}</div><div class="sub">Could not load departures</div>`);
  }
}

// ---------------------------------------------------------------- room state

const room = {
  id: null, ws: null, token: null, slot: null, state: null, selected: 0,
  retries: 0, userPending: false, pin: null, stopMarkers: [], closedForGood: false,
};
let dropMode = false;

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
    if (ev.code === 4404) { room.closedForGood = true; try { localStorage.removeItem(tokenKey(room.id)); } catch {} setStatus("This room does not exist or has expired.", "error"); return; }
    setStatus("Connection lost, reconnecting…");
    const delay = Math.min(15000, 1000 * 2 ** room.retries++);
    setTimeout(() => { if (!room.closedForGood) connect(); }, delay);
  };
}

function send(msg) {
  if (room.ws && room.ws.readyState === WebSocket.OPEN) room.ws.send(JSON.stringify({ ...msg, token: room.token }));
}

function handleMessage(m) {
  if (m.type === "hello") {
    room.slot = m.slot; room.token = m.token;
    try { if (m.token) localStorage.setItem(tokenKey(room.id), m.token); } catch {}
    $("role").textContent = m.slot ? `You are person ${m.slot.toUpperCase()}.` : "This room is full: you are watching read-only.";
    $("controls").hidden = !m.slot || !!(room.state && room.state.chosen);
  } else if (m.type === "state") {
    room.state = m;
    if (!m.computing) room.userPending = false;
    renderState();
  } else if (m.type === "error") {
    setStatus(m.code === "forbidden" ? "Only the two people in the room can do that." : "Something went wrong, please retry.", "error");
  }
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
    return `No stop within 800 m of ${mine ? "your" : "their"} pin`;
  }
  if (err.code === "no_connection") return "No connection found tonight";
  if (err.code === "deadline_passed") return "That time has already passed";
  return "Something went wrong";
}

function renderState() {
  const st = room.state;
  if (st.deadline !== null && document.activeElement !== $("deadline")) $("deadline").value = st.deadline;
  if (st.deadline === null && document.activeElement !== $("deadline")) $("deadline").value = "";
  $("controls").hidden = !room.slot || !!st.chosen;

  if (st.error) setStatus(errorText(st.error, st), "error");
  else if (st.computing && room.userPending) setStatus("Computing the fairest stops…", "computing");
  else if (st.chosen) setStatus("Meeting point fixed.");
  else if (!st.origins.a || !st.origins.b) {
    const mineSet = st.you ? st.origins[st.you] : true;
    setStatus(mineSet ? "Waiting for the other person to set their pin." : "Set your pin: use your location or drop one on the map.");
  } else setStatus(st.suggestions.length ? "Pick a stop to see both journeys." : "");

  if (room.selected >= st.suggestions.length) room.selected = 0;
  renderCards();
  renderMine();
  drawSelected();
}

function legChips(plan) {
  return mergeWalks(plan.legs).map((l) => l.kind === "walk"
    ? `<span class="chip walk">walk ${esc(l.dep)}–${esc(l.arr)}</span>`
    : `<span class="chip" style="background:${col(l.color)}">${esc(l.route)}</span>`)
    .join('<span class="arrow">›</span>');
}

function personBlock(label, plan) {
  return `<div class="person"><b>${esc(label)}</b>leave ${esc(plan.leave_at)} → arrive ${esc(plan.arrive_at)}
    <div class="legs">${legChips(plan)}</div></div>`;
}

function renderCards() {
  const st = room.state;
  const box = $("cards");
  box.innerHTML = "";
  st.suggestions.forEach((s, i) => {
    const mine = st.you === "b" ? "b" : "a"; // viewers see A first
    const other = mine === "a" ? "b" : "a";
    const names = st.you ? ["You", "Them"] : ["Person A", "Person B"];
    const el = document.createElement("div");
    el.className = "card" + (i === room.selected ? " sel" : "");
    el.innerHTML = `<h3><span><span class="num">${i + 1}</span>${esc(s.name)}</span><span class="meta">meet ${esc(s.meet_at)}</span></h3>
      <div class="meta">longest trip ${s.worst_min} min</div>
      ${personBlock(names[0], s[mine])}${personBlock(names[1], s[other])}`;
    el.onclick = () => { room.selected = i; renderCards(); drawSelected(); };
    box.appendChild(el);
  });
  $("btn-choose").hidden = !(room.slot && !st.chosen && st.suggestions.length);
}

function drawSelected() {
  const st = room.state;
  room.stopMarkers.forEach((m) => m.remove());
  room.stopMarkers = [];
  const feats = [];
  const sel = st.suggestions[room.selected];
  if (sel) for (const who of ["a", "b"]) for (const leg of sel[who].legs) {
    if (leg.path.length < 2) continue; // the other person's origin walk arrives with a single point
    feats.push({ type: "Feature", geometry: { type: "LineString", coordinates: leg.path },
      properties: { kind: leg.kind, color: leg.color } });
  }
  map.getSource("journeys")?.setData({ type: "FeatureCollection", features: feats });
  st.suggestions.forEach((s, i) => {
    const el = document.createElement("div");
    el.className = "stopmark" + (i === room.selected ? " sel" : "");
    el.textContent = i + 1;
    el.onclick = (ev) => { ev.stopPropagation(); room.selected = i; renderCards(); drawSelected(); };
    room.stopMarkers.push(new maplibregl.Marker({ element: el }).setLngLat([s.lon, s.lat]).addTo(map));
  });
  if (sel) fit(sel);
}

let fitKey = null;
function fit(sel) {
  const key = sel.stop_id + room.selected;
  if (key === fitKey) return;
  fitKey = key;
  const b = new maplibregl.LngLatBounds([sel.lon, sel.lat], [sel.lon, sel.lat]);
  for (const who of ["a", "b"]) for (const leg of sel[who].legs) for (const p of leg.path) b.extend(p);
  if (room.state.mine) b.extend([room.state.mine[1], room.state.mine[0]]);
  map.fitBounds(b, { padding: { top: 60, bottom: window.innerWidth < 700 ? window.innerHeight * 0.5 : 60, left: window.innerWidth < 700 ? 40 : 400, right: 40 }, maxZoom: 15 });
}

// ---------------------------------------------------------------- my pin

function renderMine() {
  const mine = room.state.mine;
  if (!mine) { room.pin?.remove(); room.pin = null; return; }
  if (!room.pin) {
    const el = document.createElement("div");
    el.className = "pin";
    room.pin = new maplibregl.Marker({ element: el, draggable: true, anchor: "bottom" }).setLngLat([mine[1], mine[0]]).addTo(map);
    room.pin.on("dragend", () => { const p = room.pin.getLngLat(); setOrigin(p.lat, p.lng); });
  } else room.pin.setLngLat([mine[1], mine[0]]);
}

function setOrigin(lat, lon) {
  if (!room.slot) return;
  room.userPending = true;
  setStatus("Computing the fairest stops…", "computing");
  send({ type: "origin", lat, lon });
  room.pin?.setLngLat([lon, lat]);
}

function setDropMode(on) {
  dropMode = on;
  $("btn-drop").classList.toggle("active", on);
  $("btn-drop").textContent = on ? "Tap the map…" : "Drop a pin";
  map.getCanvas().style.cursor = on ? "crosshair" : "";
}

map.on("click", (e) => {
  if (!dropMode) return;
  setDropMode(false);
  setOrigin(e.lngLat.lat, e.lngLat.lng);
});

// ---------------------------------------------------------------- UI wiring

async function enterRoom(id) {
  room.id = id;
  $("start").hidden = true;
  $("room").hidden = false;
  $("room-link").value = `${location.origin}/r/${id}`;
  setStatus("Connecting…");
  connect();
}

$("btn-start").onclick = async () => {
  const r = await fetch("/api/rooms", { method: "POST" });
  const { id } = await r.json();
  history.pushState({}, "", `/r/${id}`);
  enterRoom(id);
};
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
$("btn-drop").onclick = () => setDropMode(!dropMode);
$("deadline").onchange = () => {
  room.userPending = true;
  send({ type: "deadline", hhmm: $("deadline").value || null });
};
$("btn-clear-deadline").onclick = () => { $("deadline").value = ""; $("deadline").onchange(); };
$("btn-choose").onclick = () => {
  const s = room.state.suggestions[room.selected];
  if (s) send({ type: "choose", stop_id: s.stop_id });
};
$("sheet-handle").onclick = () => $("panel").classList.toggle("collapsed");

// Dev/testing hook: lets automated checks place pins without real geolocation.
window.meetup = { setOrigin, room, map };

initMapLayers();
const m = location.pathname.match(/^\/r\/([^/]+)$/);
if (m) enterRoom(m[1]);
