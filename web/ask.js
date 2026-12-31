// Ask box helpers: turn /api/ask replies into chips, error text and sendWhere patches. Pure, no DOM.
// A classic script like legs.js; Node tests load it through module.exports.

const ASK_CATS = { coffee: "Coffee", food: "Food", drinks: "Drinks", shisha: "Shisha", station: "Station", any: "Any place" };
const ASK_NOT_FOUND = { line: "Couldn't find that line", stop: "Couldn't find that stop", meetup: "Couldn't find that place" };

// Error text for a reply, or null when it is usable. Failed requests are passed as {status}.
function askError(resp) {
  if (!resp) return "The assistant is unavailable";
  if (resp.status === 429) return "Too many requests, try in a minute";
  if (resp.status === 502 || resp.status === 503) return "The assistant is unavailable";
  if (resp.status === 422 || resp.error === "bad_text") return "Couldn't read that";
  if (resp.error === "time_passed") {
    const t = resp.fields && resp.fields.deadline_wanted;
    return t ? `${t} has passed` : "That time has passed";
  }
  if (resp.error === "not_found") return ASK_NOT_FOUND[resp.intent] || "Couldn't read that";
  if (resp.error) return "Couldn't read that";
  if (resp.intent === "unknown" || !resp.intent) return "Couldn't read that";
  return null;
}

// What the model understood, as small labels. Empty while an error is showing.
function askChips(resp) {
  if (!resp || resp.error) return [];
  const f = resp.fields || {};
  const out = [];
  if (resp.intent === "meetup") {
    out.push({ label: ASK_CATS[f.cat] || ASK_CATS.any, kind: "cat" });
    if (f.mode === "area" && f.area) out.push({ label: f.area_name ? `Area: ${f.area_name}` : "Area", kind: "where" });
    else if (f.mode === "place" && f.place_id) out.push({ label: f.place_name ? `Place: ${f.place_name}` : "Place", kind: "where" });
    if (f.deadline) out.push({ label: `Be there ${f.deadline}`, kind: "time" });
  } else if (resp.intent === "line" && f.route_id) {
    out.push({ label: f.name ? `Line ${f.name}` : "Line", kind: "line" });
  } else if (resp.intent === "stop" && f.stop_id) {
    out.push({ label: `Stop: ${f.name}`, kind: "stop" });
  }
  return out;
}

// True while the reply still lists candidates to choose from.
function needsPick(resp) {
  return !!(resp && !resp.error && resp.candidates && resp.candidates.length);
}

// A copy of the reply with candidate i filled into its field; the candidate list is cleared.
function pickCandidate(resp, i) {
  const c = resp.candidates[i];
  const fields = { ...resp.fields };
  if (resp.intent === "line") { fields.route_id = c.id; fields.name = c.name; }
  else if (resp.intent === "stop") { Object.assign(fields, { stop_id: c.id, name: c.name, lat: c.lat, lon: c.lon }); }
  else {
    fields.place_id = c.id; fields.place_name = c.name; fields.mode = "place"; fields.area = null;
  }
  return { ...resp, fields, candidates: [], error: null };
}

// Whether Apply can run: no open choice and a target for the intent.
function askReady(resp) {
  if (!resp || askError(resp) || needsPick(resp)) return false;
  const f = resp.fields || {};
  if (resp.intent === "meetup") return !(f.mode === "place" && !f.place_id) && !(f.mode === "area" && !f.area);
  if (resp.intent === "line") return !!f.route_id;
  if (resp.intent === "stop") return !!f.stop_id;
  return false;
}

// The patch for sendWhere (the deadline goes in its own message).
function meetupPatch(resp) {
  const f = resp.fields;
  return {
    mode: f.mode, cat: f.cat, area: f.mode === "area" ? f.area : null,
    place: f.mode === "place" && f.place_id ? { id: f.place_id, name: f.place_name || "" } : null,
  };
}

if (typeof module !== "undefined") {
  module.exports = { askError, askChips, needsPick, pickCandidate, askReady, meetupPatch };
}
