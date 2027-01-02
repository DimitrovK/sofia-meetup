"use strict";
// Display and ready-plan helpers. Loaded before app.js; also require()-able for tests under Node.
// Pure functions only: no DOM, no map.

// The server's journey can emit two walk legs in a row (origin -> stop, then a transfer walk).
// For display, fold each run of adjacent walk legs into one: first dep, last arr, joined path.
// Returns new objects; the input legs are not modified.
function mergeWalks(legs) {
  const out = [];
  for (const leg of legs) {
    const prev = out[out.length - 1];
    if (prev && prev.kind === "walk" && leg.kind === "walk") {
      const path = prev.path.slice();
      for (const p of leg.path) {
        const last = path[path.length - 1];
        if (!last || last[0] !== p[0] || last[1] !== p[1]) path.push(p);
      }
      out[out.length - 1] = { ...prev, arr: leg.arr, to_name: leg.to_name, path };
    } else out.push({ ...leg });
  }
  return out;
}

// "HH:MM" -> minutes since midnight.
function hhmmToMin(s) {
  const [h, m] = String(s).split(":").map(Number);
  return h * 60 + m;
}

// Minutes between two "HH:MM" on a 24 h clock, b after a (wraps past midnight).
function spanMin(a, b) {
  return (hhmmToMin(b) - hhmmToMin(a) + 1440) % 1440;
}

// Minutes from now (minutes since local midnight) until "HH:MM", folded into (-720, 720]:
// 00:10 seen at 23:50 is in 20 min, 23:55 seen at 00:05 was 10 min ago.
function minutesUntil(hhmm, nowMin) {
  let d = hhmmToMin(hhmm) - nowMin;
  while (d > 720) d -= 1440;
  while (d <= -720) d += 1440;
  return d;
}

function durationText(min) {
  if (min < 60) return `${min} min`;
  const h = Math.floor(min / 60), m = min % 60;
  return m ? `${h} h ${m} min` : `${h} h`;
}

// Countdown wording for a leave time `diff` minutes away (minutesUntil).
function countdownText(diff) {
  if (diff > 0) return `Leave in ${durationText(diff)}`;
  if (diff === 0) return "Leave now";
  return `You should have left ${durationText(-diff)} ago`;
}

// Wall clock in Europe/Sofia: {y, mo, d, min} whatever the device's own time zone is.
function sofiaNow(date = new Date()) {
  const parts = {};
  for (const p of new Intl.DateTimeFormat("en-GB", { timeZone: "Europe/Sofia", year: "numeric", month: "2-digit",
    day: "2-digit", hour: "2-digit", minute: "2-digit", hourCycle: "h23" }).formatToParts(date)) parts[p.type] = p.value;
  return { y: +parts.year, mo: +parts.month, d: +parts.day, min: +parts.hour * 60 + +parts.minute };
}

// The calendar date of the next meeting at "HH:MM", same rule as the server's deadline: a time more than
// 12 h before now means tomorrow (00:30 planned at 23:00). Returns {y, mo, d}.
function meetDate(hhmm, now) {
  const t = hhmmToMin(hhmm);
  const day = new Date(Date.UTC(now.y, now.mo - 1, now.d + (t < now.min - 720 ? 1 : 0)));
  return { y: day.getUTCFullYear(), mo: day.getUTCMonth() + 1, d: day.getUTCDate() };
}

// The last walk of a plan that rides first: {min, from} ("6 min walk from Serdica"); null otherwise.
function finalWalk(plan) {
  const legs = plan && plan.legs;
  if (!legs || legs.length < 2) return null;
  const last = legs[legs.length - 1];
  if (last.kind !== "walk" || !last.from_name) return null;
  return { min: spanMin(last.dep, last.arr), from: last.from_name };
}

// Step-by-step lines for a plan, for the ready plan and the calendar description.
function planSteps(plan, placeName) {
  const legs = mergeWalks(plan.legs);
  return legs.map((l, i) => {
    if (l.kind === "walk") {
      const to = i === legs.length - 1 ? (placeName || l.to_name) : l.to_name;
      return `${l.dep} walk ${spanMin(l.dep, l.arr)} min to ${to}`;
    }
    const toward = l.headsign ? ` toward ${l.headsign}` : "";
    const from = l.from_name ? ` from ${l.from_name}` : "";
    return `${l.dep} ${l.route}${toward}${from}, get off at ${l.to_name} (${l.arr})`;
  });
}

function shareText(name, meetAt, link) {
  return `Let's meet at ${name} at ${meetAt} — ${link}`;
}

// ---- .ics (RFC 5545), built client-side

function icsEscape(s) {
  return String(s ?? "").replace(/\\/g, "\\\\").replace(/;/g, "\\;").replace(/,/g, "\\,").replace(/\r?\n/g, "\\n");
}

// Fold a content line at 75 octets (UTF-8), never inside a character.
function icsFold(line) {
  const enc = new TextEncoder();
  const out = [];
  let cur = "", bytes = 0;
  for (const ch of line) {
    const n = enc.encode(ch).length;
    if (bytes + n > (out.length ? 74 : 75)) { out.push(cur); cur = ""; bytes = 0; }
    cur += ch; bytes += n;
  }
  out.push(cur);
  return out.join("\r\n ");
}

const pad2 = (n) => String(n).padStart(2, "0");

// One VEVENT at the place: floating local time (Europe/Sofia wall clock), one hour long, with an alarm
// at the leave time. o = {name, lat, lon, meetAt, leaveAt, steps: [str], link, now: sofiaNow(), uid, stamp: Date}
function buildIcs(o) {
  const day = meetDate(o.meetAt, o.now);
  const t = hhmmToMin(o.meetAt);
  const start = new Date(Date.UTC(day.y, day.mo - 1, day.d, Math.floor(t / 60), t % 60));
  const end = new Date(start.getTime() + 3600e3);
  const fmt = (d) => `${d.getUTCFullYear()}${pad2(d.getUTCMonth() + 1)}${pad2(d.getUTCDate())}T${pad2(d.getUTCHours())}${pad2(d.getUTCMinutes())}00`;
  const st = o.stamp || new Date();
  const stamp = `${st.getUTCFullYear()}${pad2(st.getUTCMonth() + 1)}${pad2(st.getUTCDate())}T${pad2(st.getUTCHours())}${pad2(st.getUTCMinutes())}${pad2(st.getUTCSeconds())}Z`;
  const before = o.leaveAt ? spanMin(o.leaveAt, o.meetAt) : 0;
  const desc = [o.leaveAt ? `Leave at ${o.leaveAt}.` : "", ...(o.steps || []), o.link || ""].filter(Boolean).join("\n");
  const lines = [
    "BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:-//sofia-meetup//EN", "CALSCALE:GREGORIAN", "METHOD:PUBLISH",
    "BEGIN:VEVENT",
    `UID:${o.uid || stamp + "@sofia-meetup"}`,
    `DTSTAMP:${stamp}`,
    `DTSTART:${fmt(start)}`,
    `DTEND:${fmt(end)}`,
    `SUMMARY:${icsEscape("Meet at " + o.name)}`,
    `LOCATION:${icsEscape(o.name)}`,
    ...(Number.isFinite(o.lat) && Number.isFinite(o.lon) ? [`GEO:${o.lat.toFixed(6)};${o.lon.toFixed(6)}`] : []),
    `DESCRIPTION:${icsEscape(desc)}`,
    ...(o.link ? [`URL:${o.link}`] : []),
    ...(o.leaveAt ? ["BEGIN:VALARM", "ACTION:DISPLAY", `DESCRIPTION:${icsEscape("Time to leave for " + o.name)}`,
      `TRIGGER:-PT${before}M`, "END:VALARM"] : []),
    "END:VEVENT", "END:VCALENDAR",
  ];
  return lines.map(icsFold).join("\r\n") + "\r\n";
}

// ---- room state helpers (pure: they read a server state message)

// One place is fixed (chosen, or Place mode): the ready plan is shown instead of cards.
const isReady = (st) => !!(st && (st.chosen || (st.where && st.where.mode === "place")));

// The fixed place's plans: only the suggestion for THAT place, never another one left over from the previous
// "where" while it is still being computed. null when there is none (yet).
function readySuggestion(st) {
  if (!isReady(st)) return null;
  const id = st.chosen || (st.where.place && st.where.place.id);
  return (id && st.suggestions.find((s) => s.id === id)) || null;
}

// Something is on its way (a where/choose we sent, or a server recompute): what is shown may be stale.
const isBusy = (st, draft) => !!(draft || (st && st.computing));

// The id "choose" would fix, or null when choosing is not possible right now (never while busy, so a
// stale suggestion can never be fixed).
function chooseId(st, selected, busy) {
  if (busy || !st || st.chosen) return null;
  const s = isReady(st) ? readySuggestion(st) : st.suggestions[selected];
  return s ? s.id : null;
}

// What to say about one person's plan at nowMin (minutes since local midnight): {cls, text}.
// mine: the recipient's own plan. A null plan means that person can no longer make it by meetAt.
function planStatus(plan, meetAt, nowMin, mine) {
  if (!plan) return { cls: "late", text: `${mine ? "You" : "They"} can't make it by ${meetAt} any more` };
  if (minutesUntil(meetAt, nowMin) < 0) return { cls: "late", text: "The meeting time has passed" };
  const diff = minutesUntil(plan.leave_at, nowMin);
  if (mine) return { cls: diff < 0 ? "late" : diff <= 5 ? "soon" : "", text: countdownText(diff) };
  if (plan.frozen || diff < 0) return { cls: "", text: "On the way" };
  return { cls: "", text: diff === 0 ? "Leaving now" : `Leaves in ${durationText(diff)}` };
}

// Is the place open at the meeting time? {cls, text}, or null when the server does not know.
// Closing within 90 min of the meeting (closes_at set) is a warning, not a green "open".
function openBadge(s) {
  if (!s || typeof s.open_at_meet !== "boolean") return null;
  if (s.open_at_meet && s.closes_at) return { cls: "closed", text: `Closes at ${s.closes_at}` };
  return s.open_at_meet
    ? { cls: "open", text: `Open at ${s.meet_at}` }
    : { cls: "closed", text: `May be closed at ${s.meet_at}` };
}

// Search result labels: up to ``max`` lines ({name, type}; the rest as "+n"), and the subtitle of a place.
function lineChips(lines, max = 6) {
  const all = Array.isArray(lines) ? lines : [];
  return { shown: all.slice(0, max), more: Math.max(0, all.length - max) };
}

function resultSub(p, catLabel) {
  const bits = [catLabel || p.cat];
  if (p.area) bits.push(`near ${p.area}`);
  return bits.join(" · ");
}

const STALE_S = 60; // a live feed older than this is treated as stale
function vehicleWarning(age) {
  if (!Number.isFinite(age)) return "Live positions unavailable";
  return age > STALE_S ? `Live positions are ${Math.floor(age / 60)} min old` : "";
}

// Use service-day seconds, not HH:MM, so delays across midnight work too.
function timetableDeparture(d) {
  const in_s = d.in_s + (d.pred_s == null ? 0 : d.sched_s - d.pred_s);
  return { ...d, in_s, live: false, predicted: null, pred_s: null, vehicle_id: null, stops_away: null,
    allow_s: 0, spare_s: d.walk_s == null ? null : in_s - d.walk_s };
}

// A message can only go out on an open socket after the server said hello.
const canSend = (readyState, joined) => readyState === 1 && !!joined;

if (typeof module !== "undefined") {
  module.exports = { mergeWalks, hhmmToMin, spanMin, minutesUntil, countdownText, durationText, sofiaNow, meetDate,
    finalWalk, planSteps, shareText, icsEscape, icsFold, buildIcs, isReady, readySuggestion, isBusy, chooseId,
    planStatus, canSend, openBadge, lineChips, resultSub, vehicleWarning, timetableDeparture, STALE_S };
}
