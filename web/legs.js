"use strict";
// Display helpers for journey legs. Loaded before app.js; also require()-able for tests under Node.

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

if (typeof module !== "undefined") module.exports = { mergeWalks };
