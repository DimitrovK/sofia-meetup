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

  map.addSource("area", { type: "geojson", data: EMPTY }); // the Area circle
  map.addLayer({ id: "area-fill", type: "fill", source: "area", paint: { "fill-color": "#0b6bcb", "fill-opacity": 0.08 } });
  map.addLayer({ id: "area-line", type: "line", source: "area",
    paint: { "line-color": "#0b6bcb", "line-width": 2, "line-dasharray": [2, 1.5] } });
  if (room.state) { renderWhere(); drawSelected(); }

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
  } else if (m.type === "state") {
    room.state = m;
    room.draft = null;
    if (!m.computing) room.userPending = false;
    renderState();
  } else if (m.type === "error") {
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
      <ol class="steps">${planSteps(plan, s.name).map((t) => `<li>${esc(t)}</li>`).join("")}</ol></div>`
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
  document.body.classList.add("in-room");
  room.id = id;
  $("start").hidden = true;
  $("room").hidden = false;
  $("room-link").value = roomLink();
  setStatus("Connecting…");
  connect();
}

$("btn-start").onclick = async () => {
  const r = await fetch("/api/rooms", { method: "POST" });
  if (!r.ok) return setStatus("Too many meet-ups right now, please try again later.", "error");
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
document.addEventListener("keydown", (ev) => { if (ev.key === "Escape" && dropMode) setDropMode(null); });

// Dev/testing hooks: let automated checks drive a room without real geolocation or map taps.
window.meetup = { setOrigin, room, map };
window.__dev = {
  setOrigin, room, map, tap: (lat, lon) => handleTap(lat, lon), setTapMode: setDropMode,
  where: (msg) => send({ type: "where", ...msg }),
  choose: (id) => send({ type: "choose", id }),
  deadline: (hhmm) => send({ type: "deadline", hhmm }),
};

initMapLayers();
const m = location.pathname.match(/^\/r\/([^/]+)$/);
if (m) enterRoom(m[1]);
