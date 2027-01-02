"""HTTP API and room WebSocket for the Sofia meet-up planner.

Times on the wire are local Europe/Sofia "HH:MM"; ``*_s`` fields are seconds since
the timetable's service-date midnight (noon - 12 h, so DST days stay consistent).
Colours are "#RRGGBB". Coordinates in GeoJSON and in ``path`` arrays are [lon, lat];
``mine`` is [lat, lon] (same order the client sends).

The same read endpoints are also served under ``/v1`` with response models and one error shape, described by
the committed schema ``docs/api/v1.openapi.json``, plus the stateless ``POST /v1/meet``; the contract lives in
``meetup/api_v1.py``.

HTTP
----
GET  /api/health                   {"ok": true, "service_date": "YYYY-MM-DD", "rt_age_s": int|null, "rooms": int, "ask": bool (the Ask box is configured)}
GET  /api/metro                    GeoJSON FeatureCollection:
                                     LineString per metro route, properties {"route": "M1", "color": "#RRGGBB"}
                                     Point per metro station, properties {"name": str, "stop_id": str}
GET  /api/stops                    GeoJSON FeatureCollection of Points, one per boardable stop served by at least one
                                   non-metro pattern; properties {"stop_id", "name", "type"} (type = lowest route type
                                   serving it among 0 tram, 3 bus, 11 trolleybus). Cache-Control: public, max-age=3600.
GET  /api/lines?q=94               [{"route_id", "name", "type", "color"}], up to 12; "tm 5" / "трамвай 5" pick a mode
GET  /api/lines/{route_id}         GeoJSON: LineStrings (kind "line") and stop Points (kind "stop", stop_id, name)
GET  /api/vehicles                 {"ts": epoch_s, "feed_ts": epoch_s|null, "vehicles": [{id, route_id, route, type, color,
                                     lat, lon, bearing, heading, speed_kmh, next_stop, occupancy, ts}]}
                                   Positions refresh every 5 s; heading is derived from movement (the feed has no bearing).
GET  /api/stops/{stop_id}/departures?n=6&walk_s=   (n in 1..50; a parent station covers its platforms; 404 if unknown)
                                   [{"route", "route_id", "type", "color", "headsign", "stop_id" (platform), "trip_id"
                                     (GTFS-RT id), "scheduled": "HH:MM", "predicted": "HH:MM"|null, "live": bool,
                                     "sched_s": int, "pred_s": int|null, "in_s": seconds from now,
                                     "vehicle_id": str|null, "stops_away": int|null,
                                     with walk_s: "walk_s", "allow_s" (kept in hand for an early live prediction:
                                     min(150, 0.2 * in_s), 0 for timetable times), "spare_s": in_s - walk_s - allow_s,
                                     "verdict": missed|run|go|spare}]
                                   sorted by predicted-else-scheduled time, all at or after now.
                                   Metro (type 1) is never live: the feed has no metro predictions.
GET  /api/places/search?q=         [{"id", "name", "cat", "lat", "lon", "lines"?, "area"?}], up to 8, over OSM places
                                   (id "n123"/"w123"/"r123", cat coffee|food|drinks|shisha|landmark; "area": the name
                                   of the nearest stop, or null) and stations (id "stop:<stop_id>", cat "station";
                                   only stops with service, so every result resolves; "lines": route short names
                                   serving it as [{"name", "type"}] (GTFS route_type), each (name, type) once, sorted
                                   metro, tram, trolleybus, bus, then by number: [{"name": "M2", "type": 1},
                                   {"name": "1", "type": 0}, {"name": "10", "type": 3}]);
                                   case-, accent- and Cyrillic/Latin-insensitive. 422 unless 2 <= len(q) <= 60.
POST /api/ask                      {"text": str} (stripped, 1..200 chars, else 422; a body over 4096 bytes is
                                   413 {"error": "too_large"}, checked on content-length and on the bytes read) -> 200
                                   {"intent": meetup|line|stop|unknown, "fields": {...}, "candidates": [...],
                                    "error": str|null, "model": str, "ms": int} (see meetup.assistant.resolve).
                                   meetup fields: cat, mode, deadline, area, area_name (district name|null), place_id,
                                   place_name (name when place_id is set|null), and deadline_wanted "HH:MM" only
                                   when error is time_passed (the time the user asked for).
                                   Nothing is applied by the server; names are resolved against repo data only.
                                   503 {"error": "ask_unavailable"} without DO_INFERENCE_KEY; 429 past 10 requests/min
                                   per client IP (the peer; DigitalOcean's do-connecting-ip only when TRUST_PROXY_HEADERS=1) or 500/day
                                   per instance; 502 {"error": "model_unavailable"} when the model (and its
                                   fallback) failed. One log line per request (intent, model, ms, status); the typed text is never logged.
POST /api/rooms                    {"id": "..."}; 503 {"error": "too_many_rooms"} once MAX_ROOMS (default 200)
                                   unexpired rooms exist
GET  /r/{id}                       web/index.html (404 if the room does not exist or expired)
GET  /  and  /static/...           the web/ directory

WebSocket /ws/{id}
------------------
Missing/expired room: the server accepts, then closes with code 4404.
More than MAX_ROOM_CONNECTIONS (default 8) open sockets in one room: the server sends
{"type": "error", "code": "room_full"} and closes with code 4429.
1. Client -> {"type": "join", "token": str|null}
   A token that owns a slot reclaims it (keep it in localStorage for reloads); otherwise a
   free slot is assigned; a full room makes the client a read-only viewer.
   Server -> {"type": "hello", "slot": "a"|"b"|null, "token": str|null}, then a state message.
   Any other message before a successful join is answered with bad_message.
2. Client messages (token = the one from hello):
     {"type": "origin",   "token", "lat": float, "lon": float}
     {"type": "deadline", "token", "hhmm": "HH:MM"|null}    meet-by ("Be there at"), local time; its next
                                                            occurrence (00:30 set at 23:00 means after
                                                            midnight). Replaces a locked meeting time.
     {"type": "where",    "token", "mode": "anywhere"|"area"|"place",
                          "cat": "coffee"|"food"|"drinks"|"shisha"|"any"|"station",
                          "area": {"lat", "lon", "radius_m"}|null, "place_id": str|null}
         where to meet. anywhere: the fairest venues of ``cat`` in Sofia; area: the fairest inside the circle
         (radius 300..3000 m, centre within lat 42.4..43.0, lon 23.0..23.7; required in area mode);
         place: both plans to ``place_id`` (null = nothing picked yet: no suggestions, no error).
         place_id = a place id from search, "stop:<stop_id>" or "pin:<lat>,<lon>" (a dropped pin, same
         bounds; named "Dropped pin", cat "pin"); it must resolve. area and place are kept whatever the
         mode (switching back restores them). "any" = coffee/food/drinks/shisha, never landmarks;
         "station" = v1 (meet at a transit stop). New rooms: anywhere / any. Without a places snapshot
         the category is forced to "station". Refused (forbidden) once a place is chosen.
     {"type": "choose",   "token", "id": str}               fixes the meeting place (any id place_id
                                                            accepts, normally a suggestion's id) and sets
                                                            mode "place"; only once per room. v1's
                                                            {"stop_id": str} is still accepted (= "stop:<id>").
   Errors (the socket stays open): {"type": "error", "code": "bad_message"} for malformed input (also numbers
   too large for a float) or an unknown place, {"type": "error", "code": "forbidden"} for a read-only viewer, a wrong token, a second
   choose, a where after choose.
3. Server -> every connection, on every change (built per recipient):
     {"type": "state",
      "you": "a"|"b"|null,
      "origins": {"a": bool, "b": bool},
      "mine": [lat, lon]|null,          only the recipient's own origin, never the other's
      "deadline": "HH:MM"|null,
      "meet_at": "HH:MM"|null,          the locked meeting time of a fixed place when no deadline is set
      "where": {"mode", "cat", "area": {"lat", "lon", "radius_m"}|null,
                "place": {"id", "name", "cat", "lat", "lon"}|null},
                                        a meeting point is not private: both see it
      "chosen": id|null,                the chosen place's id once "choose" fixed it
      "suggestions": [Suggestion],      fairest first, up to 3; in place mode only plans to that place
                                        (none while they are still being computed)
      "error": null | {"code": "no_stop_nearby", "who": "a"|"b"} | {"code": "no_connection"}
                    | {"code": "deadline_passed"} | {"code": "no_places_in_area", "reason"?: "closed"},
                                        no_places_in_area: the area holds no venue of the category
                                        (reported even before both origins are set); with
                                        "reason": "closed" it has some, but none is open at the meeting
                                        time (for at least an hour) (Anywhere: no_connection with "reason": "closed")
      "computing": bool}                true while a recompute is pending; a settled state follows
   Suggestion = {"id", "name", "cat", "lat", "lon", "opening_hours"?: str, "open_at_meet": bool|null,
                 "closes_at": "HH:MM"|null, "stop_id": str|null, "meet_at": "HH:MM", "worst_min": int, "a": Plan|null, "b": Plan|null}
       id = the place id ("stop:<stop_id>" for stations, "pin:..." for a pin); cat = a venue/landmark
       category, "station" or "pin"; opening_hours = the raw OSM value, only when known and it looks like
       a schedule (has a digit or a day abbreviation Mo..Su/PH; not enforced);
       open_at_meet = whether the venue is open at meet_at (Europe/Sofia) by its opening_hours; null when
       unknown (no hours, a format meetup.hours does not read, PH on a public holiday, stations, pins).
       closes_at = when it closes, only when that is within 90 min of meet_at (open_at_meet true); else null.
       Opening hours: Anywhere/Area never suggest a venue that is closed at its meet_at (the deadline when
       one is set, else each candidate's own "as soon as we both can") or that closes less than 60 min after
       it; unknown hours stay allowed. A place picked in Place mode is never refused, only flagged
       (open_at_meet false: "may be closed"; closes_at: "closes at").
       stop_id = the platform both meet at, only for stations (null otherwise).
       A plan is null only for a fixed place (below): that person cannot make it by meet_at any more.
   Plan = {"leave_at": "HH:MM", "arrive_at": "HH:MM", "legs": [Leg], "frozen": bool}
       frozen: the leave time has passed, so the plan is kept as it was (that person should be on the way)
   Leg  = {"kind": "walk"|"ride", "route": str|null, "color": "#RRGGBB"|null, "headsign": str|null,
           "from_name": str|null, "to_name": str, "dep": "HH:MM", "arr": "HH:MM", "path": [[lon, lat], ...]}
   Ride path follows the trip's stops from boarding to alighting; walk path is [from, to]. A plan to a
   venue/landmark/pin ends with a walk from the last stop to the place (to_name = the place's name, path
   ends at its coordinate); an origin within walking distance gets a single walk leg straight there.
   Privacy: legs[0] of a plan is the walk from that person's origin (also when it is the only leg). For
   the OTHER person's plan (and for both plans when the recipient is read-only) that leg has from_name
   null and path [[to_lon, to_lat]] only, so no origin coordinate ever reaches anyone but its owner.

Fixed place: once a place is fixed (chosen, or Place mode with a place and both origins), the meeting time
is LOCKED. With a deadline it is the deadline. Without one, the meet_at both saw when the place was chosen
(else the first result's "as soon as we both can") becomes the room's ``meet_at``; a deadline message
replaces it (clearing the deadline locks a fresh time), and picking another place clears it. Plans are then
computed per person against that time:
  - a plan whose leave time has passed is kept unchanged ("frozen": true) and never recomputed away;
  - a plan whose leave time is still ahead is recomputed (live delays, the 60 s tick);
  - a person who changes their origin is planned afresh from now; if they can no longer make it, their
    plan is null (the other person's plan stays) instead of a room-wide error.
  no_connection only when nobody has a plan; deadline_passed when the time has passed and no plan is kept.

Recompute: debounced (1 s) after origin/deadline/where/choose changes, and for rooms with both origins
whenever the live feed publishes a new delays snapshot, and every 60 s so plans never go stale.
A where/choose clears the previous error at once (its computing=true state carries no stale error).
Logs carry room id and event type only, never coordinates or tokens.
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import math
import os
import re
import secrets
import time
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Callable
from zoneinfo import ZoneInfo

import numpy as np
from fastapi import FastAPI, HTTPException, Query, Request, WebSocket
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from starlette.websockets import WebSocketDisconnect, WebSocketState

from meetup import timetable as timetable_mod
from meetup.hours import is_open, open_until
from meetup.fair import (NoStopNearby, Plan, Suggestion, Target, pick_meeting, place_targets, plans_at,
                         plans_to, station_target, station_targets)
from meetup import build as build_mod
from meetup import api_v1
from meetup.api_v1 import Busy, install_v1
from meetup.assistant import build_messages, load_districts, parse_reply, resolve, RESPONSE_SCHEMA
from meetup.inference import AskModel, InferenceClient, ModelUnavailable, RateLimit
from meetup.live import LiveFeed, service_midnight_epoch
from meetup.places import CATS, Place, PlaceIndex, load_places, normalize
from meetup.raptor import Leg
from meetup.rooms import SIDES, Room, RoomStore
from meetup.timetable import PREV_SUFFIX, Timetable
from meetup.walk import haversine_m, nearby_stops

log = logging.getLogger("meetup.app")
ASK_MAX_BODY = 4096  # bytes

ROOT = Path(__file__).resolve().parent.parent
WEB_DIR = ROOT / "web"
DATA_DIR = ROOT / "data"
METRO = 1
SWEEP_EVERY_S = 60
_TZ = ZoneInfo("Europe/Sofia")
_HHMM = re.compile(r"([01]\d|2[0-3]):([0-5]\d)")
ROLLOVER_AT = (3, 30)  # local Europe/Sofia time of the daily timetable swap
ROLLOVER_RETRY_S = 1800
DEFAULT_MAX_ROOMS = 200  # self-hosting abuse caps; override with MAX_ROOMS / MAX_ROOM_CONNECTIONS
DEFAULT_MAX_CONNS = 8
MODES = ("anywhere", "area", "place")
AREA_RADIUS_M = (300, 3000)
LAT_RANGE = (42.4, 43.0)  # areas and pins must lie in/around Sofia
LON_RANGE = (23.0, 23.7)
PLACE_RADIUS_M = 800  # Place mode: stops around a pin (or a venue with none within 500 m)
PIN_NAME = "Dropped pin"
MAX_PLACE_ID = 64
_PIN = re.compile(r"pin:(-?\d{1,3}(?:\.\d{1,9})?),(-?\d{1,3}(?:\.\d{1,9})?)")


# ---- helpers ------------------------------------------------------------------


VERDICT_MISSED_S = -30   # later than this you cannot make it even running
VERDICT_RUN_S = 60       # under a minute of spare: run
VERDICT_GO_S = 180       # under three minutes: leave now
# Live predictions further out are often early: measured 2026-12-28/29 against GPS departures (lab/eta_accuracy.py),
# 10-15 min ahead at peak 27% of vehicles left > 60 s before the predicted time. The verdict keeps this much in hand,
# which brings "Leave now" down to <= ~5% left-before-you-arrive at every horizon up to 20 min.
EARLY_ALLOW_FRAC = 0.2
EARLY_ALLOW_MAX_S = 150


def early_allowance(in_s: int, predicted: bool) -> int:
    """Seconds to keep in hand because a live prediction may be early; timetable times get none."""
    return round(min(EARLY_ALLOW_MAX_S, EARLY_ALLOW_FRAC * max(0, in_s))) if predicted else 0


def verdict(spare_s: int) -> str:
    """missed / run / go / spare for the seconds left over after walking to the stop."""
    if spare_s < VERDICT_MISSED_S:
        return "missed"
    if spare_s < VERDICT_RUN_S:
        return "run"
    if spare_s < VERDICT_GO_S:
        return "go"
    return "spare"


def rt_trip_id(trip_id: str) -> str:
    """The GTFS-RT id of a timetable trip (yesterday's after-midnight copies share it)."""
    return trip_id[: -len(PREV_SUFFIX)] if trip_id.endswith(PREV_SUFFIX) else trip_id


def stops_away(tt: Timetable, pi: int, pos: int, vehicle_stop_id: str | None) -> int | None:
    """Stops between a vehicle's reported next stop and position ``pos`` of pattern ``pi`` (0: it is due at
    this stop next). None when the vehicle's stop is unknown or not at or before ``pos`` (already past)."""
    si = tt.stop_index.get(vehicle_stop_id) if vehicle_stop_id else None
    if si is None:
        return None
    stops = tt.patterns[pi].stops[: pos + 1]
    hits = (stops == si).nonzero()[0]
    return int(pos - hits[-1]) if len(hits) else None


LINE_TYPE_ORDER = {0: 0, 11: 1, 3: 2, 1: 3}  # tram, trolleybus, bus, metro
_MODE_WORDS = {  # normalised words people put before a line number
    "tm": 0, "tram": 0, "tramvay": 0, "tramvai": 0, "tramway": 0,
    "tb": 11, "troley": 11, "troleybus": 11, "trolei": 11, "troleibus": 11, "trolley": 11, "trolleybus": 11,
    "a": 3, "avtobus": 3, "bus": 3,
    "metro": 1,
}


def search_lines(tt: Timetable, q: str, limit: int = 12) -> list[dict]:
    """Lines whose number matches ``q`` ("94", "tm 5", "трамвай 5", "m2"); exact numbers first.

    Each route is listed with its type, because Sofia reuses numbers across modes (tram 1 and trolleybus 1)."""
    words = normalize(q).split()
    want_type = None
    if len(words) > 1 and words[0] in _MODE_WORDS:
        want_type, words = _MODE_WORDS[words[0]], words[1:]
    elif len(words) == 1 and len(words[0]) > 2 and words[0][:2] in ("tm", "tb") and words[0][2].isdigit():
        want_type, words = _MODE_WORDS[words[0][:2]], [words[0][2:]]  # "тм5", "tb1"
    needle = "".join(words)
    if not needle:
        return []
    hits = []
    for rid, info in tt.routes.items():
        if want_type is not None and info.type != want_type:
            continue
        name = "".join(normalize(info.short_name).split())
        if not name.startswith(needle):
            continue
        num = int("".join(c for c in name if c.isdigit()) or 0)
        hits.append(((name != needle, LINE_TYPE_ORDER.get(info.type, 9), num, name), rid, info))
    hits.sort(key=lambda h: h[0])
    return [{"route_id": rid, "name": info.short_name, "type": info.type, "color": colour(tt, rid)}
            for _, rid, info in hits[:limit]]


def line_geojson(tt: Timetable, route_id: str) -> dict:
    """The route's line(s) and its stops. GTFS shapes when the timetable has them, else straight lines through the
    stops of its longest pattern per first stop (pickles built before route shapes existed)."""
    info = tt.routes[route_id]
    pats = [p for p in tt.patterns if p.route_id == route_id]
    lines = (getattr(tt, "route_shapes", None) or {}).get(route_id)
    if not lines:
        longest: dict[int, object] = {}
        for p in pats:
            k = int(p.stops[0])
            if k not in longest or len(p.stops) > len(longest[k].stops):
                longest[k] = p
        lines = [[[round(float(tt.stop_lon[s]), 5), round(float(tt.stop_lat[s]), 5)] for s in p.stops.tolist()]
                 for p in longest.values()]
    col = colour(tt, route_id)
    feats = [{"type": "Feature", "geometry": {"type": "LineString", "coordinates": c},
              "properties": {"kind": "line", "color": col}} for c in lines if len(c) >= 2]
    seen = set()
    for p in pats:
        for s in p.stops.tolist():
            if s in seen:
                continue
            seen.add(s)
            feats.append({"type": "Feature",
                          "geometry": {"type": "Point", "coordinates": [float(tt.stop_lon[s]), float(tt.stop_lat[s])]},
                          "properties": {"kind": "stop", "stop_id": tt.stop_ids[s], "name": tt.stop_names[s]}})
    return {"type": "FeatureCollection", "route_id": route_id, "name": info.short_name, "line_type": info.type,
            "color": col, "features": feats}


# The page and its scripts change with each deploy: browsers may keep them but must revalidate (ETag) every load.
REVALIDATE = {"Cache-Control": "no-cache"}


class RevalidatingStatic(StaticFiles):
    def file_response(self, *args, **kwargs):
        resp = super().file_response(*args, **kwargs)
        resp.headers["Cache-Control"] = "no-cache"
        return resp


def hhmm(s: int) -> str:
    return f"{(s // 3600) % 24:02d}:{(s // 60) % 60:02d}"


def parse_hhmm(v: object) -> int | None:
    """'HH:MM' -> seconds since midnight; raises ValueError if malformed."""
    if not isinstance(v, str):
        raise ValueError("hhmm")
    m = _HHMM.fullmatch(v)
    if not m:
        raise ValueError("hhmm")
    return int(m.group(1)) * 3600 + int(m.group(2)) * 60


def colour(tt: Timetable, route_id: str | None) -> str | None:
    info = tt.routes.get(route_id) if route_id else None
    return f"#{info.color.upper()}" if info and info.color else None


def effective_deadline(deadline: int, now: int) -> int:
    """A meet-by HH:MM (seconds from 00:00) as service-day seconds: its next occurrence at or after ``now``.

    ``now`` counts from the service-date midnight, so it passes 86,400 between 00:00 and the 03:30 rollover.
    A deadline more than 12 h before ``now`` means tomorrow's (e.g. 00:30 set at 23:00); otherwise it is
    today's and may have passed.
    """
    return deadline + 86_400 if deadline < now - 43_200 else deadline


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, default))
    except ValueError:
        return default


def pick_timetable(data_dir: Path = DATA_DIR, today: date | None = None) -> Path:
    """TT_PATH, else the newest data/tt-YYYYMMDD.pkl not after today (Sofia), else the newest."""
    env = os.environ.get("TT_PATH")
    if env:
        return Path(env)
    files = sorted(data_dir.glob("tt-*.pkl"))
    if not files:
        raise FileNotFoundError(f"no tt-*.pkl in {data_dir}; set TT_PATH")
    day = (today or datetime.now(_TZ).date()).strftime("%Y%m%d")
    past = [f for f in files if f.stem[3:] <= day]
    return (past or files)[-1]


def _startup_timetable(builder: Callable[[date], Timetable], data_dir: Path = DATA_DIR,
                       today: date | None = None) -> tuple[Timetable, str]:
    """Blocking: TT_PATH, else today's data/tt-*.pkl, else build today's on the fly, else the newest pickle.

    The on-the-fly build covers a container started days after its image was built. ``today`` comes from the
    app's clock; it defaults to the wall clock for standalone use.
    """
    if os.environ.get("TT_PATH"):
        path = pick_timetable(data_dir, today)
        return timetable_mod.load(path), path.name
    today = today or datetime.now(_TZ).date()
    path = data_dir / f"tt-{today:%Y%m%d}.pkl"
    if path.exists():
        return timetable_mod.load(path), path.name
    try:
        return builder(today), f"built {today.isoformat()}"
    except Exception as exc:
        log.error("startup_build_failed %s", type(exc).__name__)
    path = pick_timetable(data_dir, today)
    return timetable_mod.load(path), path.name


def seconds_until_rollover(now: datetime) -> float:
    """Seconds from ``now`` (tz-aware) to the next 03:30 Europe/Sofia, strictly in the future."""
    local = now.astimezone(_TZ)
    day = local.date()
    while True:  # compare real timestamps: same-tzinfo datetimes compare by wall clock and ignore fold
        target = datetime(day.year, day.month, day.day, *ROLLOVER_AT, tzinfo=_TZ)
        if target.timestamp() > now.timestamp():
            return target.timestamp() - now.timestamp()
        day += timedelta(days=1)


def _is_number(v: object) -> bool:
    if not isinstance(v, (int, float)) or isinstance(v, bool):
        return False
    try:
        return math.isfinite(v)
    except (OverflowError, ValueError):  # an int too large for a float (e.g. a 400-digit number)
        return False


_HOURS_DAY = re.compile(r"\b(Mo|Tu|We|Th|Fr|Sa|Su|PH)\b")


def looks_like_hours(v: object) -> bool:
    """An OSM opening_hours value worth showing: it has a digit ("08:00-22:00", "24/7") or a day
    abbreviation ("Mo-Fr", "PH off"). Free text ("yes", "by appointment") is left out."""
    return isinstance(v, str) and (any(c.isdigit() for c in v) or bool(_HOURS_DAY.search(v)))


def _in_sofia(lat: float, lon: float) -> bool:
    return LAT_RANGE[0] <= lat <= LAT_RANGE[1] and LON_RANGE[0] <= lon <= LON_RANGE[1]


def parse_area(v: object) -> dict:
    """{"lat", "lon", "radius_m"} -> the stored area; raises ValueError if malformed or out of range."""
    if not isinstance(v, dict):
        raise ValueError("area")
    lat, lon, r = v.get("lat"), v.get("lon"), v.get("radius_m")
    if not (_is_number(lat) and _is_number(lon) and _is_number(r)):
        raise ValueError("area")
    if not (_in_sofia(lat, lon) and AREA_RADIUS_M[0] <= r <= AREA_RADIUS_M[1]):
        raise ValueError("area")
    return {"lat": float(lat), "lon": float(lon), "radius_m": r}


def resolve_place(tt: Timetable, index: PlaceIndex | None, pid: object) -> Target | None:
    """A place id ("n123"), "stop:<stop_id>" or "pin:<lat>,<lon>" as a fair.Target; None if unknown.

    Stations meet at their best boardable platform (v1). A venue reaches its stops within 500 m, or
    within PLACE_RADIUS_M when it has none; a pin uses the stops within PLACE_RADIUS_M.
    """
    if not isinstance(pid, str) or len(pid) > MAX_PLACE_ID:
        return None
    if pid.startswith("stop:"):
        si = tt.stop_index.get(pid[5:])
        return station_target(tt, si) if si is not None else None
    m = _PIN.fullmatch(pid)
    if m:
        lat, lon = round(float(m.group(1)), 6), round(float(m.group(2)), 6)
        if not _in_sofia(lat, lon):
            return None
        return Target(id=f"pin:{lat},{lon}", name=PIN_NAME, cat="pin", lat=lat, lon=lon,
                      access=nearby_stops(tt, lat, lon, PLACE_RADIUS_M))
    i = index.by_id.get(pid) if index is not None else None
    if i is None:
        return None
    p = index.places[i]
    access = index.access[i] or nearby_stops(tt, p.lat, p.lon, PLACE_RADIUS_M)
    return Target(id=p.id, name=p.name, cat=p.cat, lat=float(p.lat), lon=float(p.lon), access=access)


def target_dict(t: Target) -> dict:
    return {"id": t.id, "name": t.name, "cat": t.cat, "lat": t.lat, "lon": t.lon}


def has_venues(index: PlaceIndex | None) -> bool:
    return index is not None and len(index.places) > 0


def effective_cat(cat: str, index: PlaceIndex | None) -> str:
    """Without a places snapshot only stations can be suggested."""
    return cat if has_venues(index) else "station"


def where_targets(tt: Timetable, index: PlaceIndex | None, cat: str, area: dict | None) -> list[Target] | None:
    """Candidate targets for Anywhere (``area`` None) / Area; None = every station (pick_meeting's default)."""
    if cat == "station" or not has_venues(index):
        if area is None:
            return None
        ts = station_targets(tt)
        lat = np.fromiter((t.lat for t in ts), dtype=np.float64, count=len(ts))
        lon = np.fromiter((t.lon for t in ts), dtype=np.float64, count=len(ts))
        inside = np.atleast_1d(haversine_m(area["lat"], area["lon"], lat, lon)) <= area["radius_m"]
        return [t for t, ok in zip(ts, inside.tolist()) if ok]
    mask = index.venue_mask(cat)
    if area is not None:
        mask = mask & index.in_circle(area["lat"], area["lon"], area["radius_m"])
    return place_targets(index, mask)


CLOSING_SOON_S = 3600  # Anywhere/Area: a venue closing sooner than this after the meeting time is dropped
CLOSES_AT_SHOWN_S = 5400  # suggestions say "closes_at" when the venue closes within this


def venue_hours(index: PlaceIndex | None, midnight: int, place_id: str,
                meet_at: int) -> tuple[bool | None, int | None]:
    """(open at service-day second ``meet_at``?, seconds from then until it closes or None).
    (None, None) for stations, pins, and venues whose opening_hours are missing or not understood."""
    i = index.by_id.get(place_id) if index is not None else None
    if i is None:
        return None, None
    spec = index.places[i].opening_hours
    when = datetime.fromtimestamp(midnight + meet_at, _TZ)
    ok = is_open(spec, when)
    if ok is not True:
        return ok, None
    until = open_until(spec, when)
    if until is None:
        return True, None
    # both are wall-clock times in the same zone: their difference is the wall-clock gap
    return True, int((until.replace(tzinfo=None) - when.replace(tzinfo=None, second=0, microsecond=0)).total_seconds())


def usable_at(index: PlaceIndex | None, midnight: int, place_id: str, meet_at: int) -> bool:
    """Can Anywhere/Area suggest it for ``meet_at``: not closed then, and not closing within
    CLOSING_SOON_S of it (unknown hours stay allowed)."""
    ok, left = venue_hours(index, midnight, place_id, meet_at)
    return ok is not False and (left is None or left >= CLOSING_SOON_S)


class OpenFilter:
    """pick_meeting's ``keep``: drops venues known to be closed, or closing within the hour, at their
    meeting time (unknown stays),
    counting what it saw so an empty result can say "nothing open" instead of "no connection"."""

    def __init__(self, index: PlaceIndex | None, midnight: int):
        self.index, self.midnight = index, midnight
        self.open = self.closed = 0

    def __call__(self, t: Target, meet_at: int) -> bool:
        if not usable_at(self.index, self.midnight, t.id, meet_at):
            self.closed += 1
            return False
        self.open += 1
        return True


def _closed_error(mode: str) -> dict:
    return {"code": "no_places_in_area" if mode == "area" else "no_connection", "reason": "closed"}


@dataclass
class Prepared:
    """What is known about a meet-up before any routing: the targets to search, or why there is nothing to do."""
    target: Target | None = None          # place mode: the one place
    targets: list[Target] | None = None   # where-mode candidates (None: every stop)
    keep: OpenFilter | None = None
    error: dict | None = None
    idle: bool = False                    # place mode with nothing picked yet: no suggestions, no error


def prepare_where(tt: Timetable, index: PlaceIndex | None, midnight: int,
                  origins: dict[str, tuple[float, float] | None], mode: str, cat: str, area: dict | None,
                  place: dict | None, deadline: int | None, now: int) -> Prepared:
    """The checks that come before routing a meet-up, shared by rooms and the /v1 API.

    ``deadline`` is the raw meet-by time (seconds from 00:00), resolved against ``now`` here."""
    out = Prepared()
    for s in SIDES:
        if origins.get(s) is not None and not nearby_stops(tt, *origins[s]):
            out.error = {"code": "no_stop_nearby", "who": s}
            return out
    if mode == "place":
        if place is None:
            out.idle = True
        else:
            out.target = resolve_place(tt, index, place["id"])
            if out.target is None:
                out.error = {"code": "no_connection"}
        return out
    targets = where_targets(tt, index, cat, area if mode == "area" else None)
    if targets is not None and not targets:
        out.error = {"code": "no_places_in_area" if mode == "area" else "no_connection"}
    elif targets and deadline is not None:  # the meeting time is known: drop closed venues now
        at = effective_deadline(deadline, now)
        targets = [t for t in targets if usable_at(index, midnight, t.id, at)]
        if not targets:
            out.error = _closed_error(mode)
    out.targets = targets
    out.keep = OpenFilter(index, midnight) if targets else None
    return out


def finish_outcome(suggestions: list[Suggestion], keep: OpenFilter | None, mode: str) -> dict | None:
    """The checks after routing: everything filtered as closed, else nothing found; None when there is a result."""
    if suggestions:
        return None
    if keep is not None and keep.closed and not keep.open:
        return _closed_error(mode)
    return {"code": "no_connection"}


def _startup_places() -> list[Place]:
    """Blocking: the committed OSM snapshot; [] (stations only) if it is missing or unreadable."""
    try:
        return load_places()
    except Exception as exc:
        log.warning("places snapshot unavailable (%s): stations only", type(exc).__name__)
        return []


def _startup_districts():
    """Blocking: the committed districts file; [] if it is missing or unreadable (district names then find nothing)."""
    try:
        return load_districts()
    except Exception as exc:
        log.warning("districts unavailable (%s)", type(exc).__name__)
        return []


def _client_ip(request: Request, trust_proxy: bool) -> str:
    """The peer, or DigitalOcean's ``do-connecting-ip`` when the app sits behind its proxy (TRUST_PROXY_HEADERS=1)."""
    ip = request.headers.get("do-connecting-ip", "").strip() if trust_proxy else ""
    if not ip:
        ip = request.client.host if request.client else "unknown"
    return ip[:64]


class _Hub:
    """Per-room server state: connections and the last computed result."""

    def __init__(self):
        self.conns: dict[WebSocket, str | None] = {}
        self.task: asyncio.Task | None = None
        self.suggestions: list[Suggestion] = []
        self.origins_used: dict[str, tuple[float, float] | None] = {"a": None, "b": None}
        self.error: dict | None = None
        self.running = False  # holds the compute permit right now (False while queued)
        self.computed_fn: object | None = None  # delays_fn the current result was computed with
        self.computed_at: float | None = None  # monotonic time of that result; None = never / invalidated
        self.sockets = 0  # open WebSockets, joined or not (capped per room)


# ---- app ----------------------------------------------------------------------


def create_app(
    tt: Timetable | None = None,
    live: LiveFeed | None = None,
    rooms: RoomStore | None = None,
    clock: Callable[[], float] | None = None,
    *,
    debounce_s: float = 1.0,
    poll_s: float = 5.0,
    builder: Callable[[date], Timetable] | None = None,
    live_factory: Callable[[Timetable], LiveFeed] | None = None,
    max_rooms: int | None = None,
    max_conns: int | None = None,
    places: list[Place] | None = None,
    ask_model: AskModel | None = None,
    ask_limit: RateLimit | None = None,
    meet_limit: RateLimit | None = None,
    trust_proxy_headers: bool | None = None,
) -> FastAPI:
    """``places``: venues to index; None loads the committed snapshot in production (``tt`` None) and means
    no venues (stations only) when a timetable is injected (tests).
    ``ask_model``: the model behind POST /api/ask; None builds one from the environment in production
    (``tt`` None) and means no assistant when a timetable is injected. ``ask_limit``: its rate limit.
    ``meet_limit``: POST /v1/meet's rate limit (None: ``api_v1.MEET_LIMIT``'s, fresh per app)."""
    st = _State(tt, live, rooms if rooms is not None else RoomStore(), clock or time.time, debounce_s, poll_s,
                builder or build_mod.build_for, live_factory or LiveFeed)
    st.places = places
    st.ask_model = ask_model
    st.ask_limit = ask_limit if ask_limit is not None else RateLimit()
    st.meet_limit = meet_limit
    st.districts = []
    st.trust_proxy = (os.environ.get("TRUST_PROXY_HEADERS") == "1") if trust_proxy_headers is None \
        else trust_proxy_headers
    st.max_rooms = max_rooms if max_rooms is not None else _env_int("MAX_ROOMS", DEFAULT_MAX_ROOMS)
    st.max_conns = max_conns if max_conns is not None else _env_int("MAX_ROOM_CONNECTIONS", DEFAULT_MAX_CONNS)

    @contextlib.asynccontextmanager
    async def lifespan(app: FastAPI):
        if st.tt is None:  # production start-up (tests inject a timetable)
            _configure_logging()
            st.tt, source = await asyncio.to_thread(_startup_timetable, st.builder, DATA_DIR, st.today())
            log.info("timetable loaded: %s", source)
            if st.places is None:
                st.places = await asyncio.to_thread(_startup_places)
                log.info("places loaded: %d", len(st.places))
            if st.ask_model is None:
                st.ask_model = InferenceClient.from_env()
        st.districts = await asyncio.to_thread(_startup_districts)
        st.index = await asyncio.to_thread(st.build_index, st.tt)
        if st.live is None:
            st.live = st.live_factory(st.tt)
        st.midnight = service_midnight_epoch(st.tt)
        st.publish()
        st.live_task = asyncio.create_task(st.live.run())
        tasks = [asyncio.create_task(st.maintenance()), asyncio.create_task(st.rollover_loop())]
        try:
            yield
        finally:
            for t in [*tasks, st.live_task]:
                t.cancel()
            for hub in st.hubs.values():
                if hub.task:
                    hub.task.cancel()
            await asyncio.gather(*tasks, st.live_task, return_exceptions=True)
            with contextlib.suppress(Exception):
                await st.live.aclose()
            aclose = getattr(st.ask_model, "aclose", None)
            if aclose is not None:
                with contextlib.suppress(Exception):
                    await aclose()

    app = FastAPI(title="Sofia meet-up", lifespan=lifespan)
    app.state.meetup = st

    # -- HTTP --
    @app.get("/api/health")
    async def health():
        stats = st.live.stats() if st.live is not None else {}
        return {
            "ok": True,
            "service_date": st.tt.service_date.isoformat(),
            "rt_age_s": stats.get("rt_age_s"),
            "rooms": len(st.rooms),
            "ask": st.ask_model is not None,
        }

    @app.post("/api/ask")
    async def ask(request: Request):
        if st.ask_model is None:
            return JSONResponse({"error": "ask_unavailable"}, status_code=503)
        try:
            declared = int(request.headers.get("content-length", "0"))
        except ValueError:
            declared = 0
        if declared > ASK_MAX_BODY:
            return JSONResponse({"error": "too_large"}, status_code=413)
        body = await request.body()
        if len(body) > ASK_MAX_BODY:
            return JSONResponse({"error": "too_large"}, status_code=413)
        try:
            text = json.loads(body).get("text")
        except Exception:
            text = None
        text = text.strip() if isinstance(text, str) else ""
        if not 1 <= len(text) <= 200:
            return JSONResponse({"error": "bad_text"}, status_code=422)
        if not st.ask_limit.allow(_client_ip(request, st.trust_proxy)):
            log.info("ask intent=- model=- ms=0 status=429")
            return JSONResponse({"error": "rate_limited"}, status_code=429)
        t0 = time.perf_counter()
        now = datetime.fromtimestamp(st.clock(), ZoneInfo("Europe/Sofia"))
        try:
            raw, model_used, _usage = await st.ask_model.complete(build_messages(text, now), RESPONSE_SCHEMA)
        except Exception:  # ModelUnavailable, or a broken model: never a 500 carrying the prompt
            log.warning("ask intent=- model=- ms=%d status=502", int((time.perf_counter() - t0) * 1000))
            return JSONResponse({"error": "model_unavailable"}, status_code=502)
        result = resolve(parse_reply(raw), st.tt, st.index, st.districts, now)
        ms = int((time.perf_counter() - t0) * 1000)
        log.info("ask intent=%s model=%s ms=%d status=200", result["intent"], model_used, ms)
        return {**result, "model": model_used, "ms": ms}

    @app.get("/api/metro")
    def metro():
        tt = st.tt
        feats = []
        for rid, coords in tt.metro_shapes.items():
            info = tt.routes.get(rid)
            feats.append({
                "type": "Feature",
                "geometry": {"type": "LineString", "coordinates": coords},
                "properties": {"route": info.short_name if info else rid, "color": colour(tt, rid)},
            })
        for s in tt.metro_stations:
            feats.append({
                "type": "Feature",
                "geometry": {"type": "Point", "coordinates": [float(tt.stop_lon[s]), float(tt.stop_lat[s])]},
                "properties": {"name": tt.stop_names[s], "stop_id": tt.stop_ids[s]},
            })
        return {"type": "FeatureCollection", "features": feats}

    @app.get("/api/stops")
    def surface_stops():
        tt = st.view[0]
        cached = st.surface_stops
        if cached is None or cached[0] is not tt:
            feats = []
            for s in range(len(tt.stop_ids)):
                types = {tt.routes[tt.patterns[pi].route_id].type for pi, _ in tt.stop_patterns[s]}
                types.discard(METRO)
                if not types:
                    continue
                feats.append({
                    "type": "Feature",
                    "geometry": {"type": "Point", "coordinates": [float(tt.stop_lon[s]), float(tt.stop_lat[s])]},
                    "properties": {"stop_id": tt.stop_ids[s], "name": tt.stop_names[s], "type": min(types)},
                })
            cached = st.surface_stops = (tt, {"type": "FeatureCollection", "features": feats})
        return JSONResponse(cached[1], headers={"Cache-Control": "public, max-age=3600"})

    @app.get("/api/lines")
    def lines(q: str = Query(..., min_length=1, max_length=30)):
        return search_lines(st.tt, q)

    @app.get("/api/lines/{route_id}")
    def line(route_id: str):
        tt = st.tt
        if route_id not in tt.routes:
            raise HTTPException(404, "unknown line")
        return JSONResponse(line_geojson(tt, route_id), headers={"Cache-Control": "public, max-age=3600"})

    @app.get("/api/vehicles")
    def vehicles():
        tt, live_feed, _ = st.view
        out = []
        for v in live_feed.vehicles():
            info = tt.routes.get(v.get("route_id"))
            out.append({**v, "route": info.short_name if info else None,
                        "type": info.type if info else v.get("type"), "color": colour(tt, v.get("route_id"))})
        return JSONResponse({"ts": int(st.clock()), "feed_ts": getattr(live_feed, "vehicles_ts", None), "vehicles": out},
                            headers={"Cache-Control": "no-store"})

    @app.get("/api/stops/{stop_id}/departures")
    def departures(stop_id: str, n: int = Query(6, ge=1, le=50), walk_s: int | None = Query(None, ge=0, le=7200)):
        view = st.view
        si = view[0].stop_index.get(stop_id)
        if si is None:
            raise HTTPException(404, "unknown stop")
        return JSONResponse(st.departures(view, si, n, walk_s), headers={"Cache-Control": "no-store"})

    @app.get("/api/places/search")
    def places_search(q: str = Query(..., min_length=2, max_length=60)):
        index = st.index
        return index.search(q, 8) if index is not None else []

    @app.post("/api/rooms")
    async def create_room():
        if len(st.rooms) >= st.max_rooms:
            log.warning("room_cap_reached %d", st.max_rooms)
            return JSONResponse({"error": "too_many_rooms"}, status_code=503)
        room = st.rooms.create()
        log.info("room %s created", room.id)
        return {"id": room.id}

    @app.get("/r/{room_id}")
    async def room_page(room_id: str):
        if st.rooms.get(room_id) is None:
            raise HTTPException(404, "room not found")
        return FileResponse(WEB_DIR / "index.html", headers=REVALIDATE)

    @app.get("/")
    def index():
        return FileResponse(WEB_DIR / "index.html", headers=REVALIDATE)

    # -- WebSocket --
    @app.websocket("/ws/{room_id}")
    async def ws_room(ws: WebSocket, room_id: str):
        await ws.accept()
        if st.rooms.get(room_id) is None:
            await ws.close(code=4404)
            return
        await st.serve(ws, room_id)

    app.mount("/static", RevalidatingStatic(directory=WEB_DIR, check_dir=False), name="static")
    install_v1(app, st, {"health": health, "metro": metro, "stops": surface_stops, "lines": lines, "line": line,
                         "vehicles": vehicles, "departures": departures, "places_search": places_search})
    return app


class _State:
    def __init__(self, tt, live, rooms, clock, debounce_s, poll_s, builder, live_factory):
        self.builder = builder
        self.live_factory = live_factory
        self.live_task: asyncio.Task | None = None
        self.tt: Timetable | None = tt
        self.live = live
        self.rooms: RoomStore = rooms
        self.clock = clock
        self.debounce_s = debounce_s
        self.poll_s = poll_s
        self.midnight = service_midnight_epoch(tt) if tt is not None else 0
        self.hubs: dict[str, _Hub] = {}
        self.compute_sem = asyncio.Semaphore(1)  # one pick_meeting/plans_to thread at a time (1 vCPU)
        self.surface_stops: tuple[Timetable, dict] | None = None  # keyed by timetable identity
        self.view = (tt, live, self.midnight)
        self.max_rooms = DEFAULT_MAX_ROOMS
        self.max_conns = DEFAULT_MAX_CONNS
        self.places: list[Place] | None = None
        self.index: PlaceIndex | None = None  # built off-loop for the current timetable; swapped with it

    def build_index(self, tt: Timetable) -> PlaceIndex | None:
        """Blocking (~1 s on the real data): the place index for ``tt``; None if it cannot be built."""
        try:
            return PlaceIndex(tt, self.places or [])
        except Exception as exc:
            log.warning("places_index_failed %s", type(exc).__name__)
            return None

    def publish(self) -> None:
        """Atomically expose (timetable, live feed, midnight) to handlers running in the threadpool."""
        self.view = (self.tt, self.live, self.midnight)

    def now(self) -> int:
        return int(self.clock()) - self.midnight

    def local_now(self) -> datetime:
        """The injected clock as a Europe/Sofia datetime (never the wall clock: tests run on a fixed date)."""
        return datetime.fromtimestamp(self.clock(), _TZ)

    def today(self) -> date:
        return self.local_now().date()

    # ---- departures ----
    def departures(self, view: tuple, si: int, n: int, walk_s: int | None = None) -> list[dict]:
        tt, live_feed, midnight = view
        platforms = [si] if tt.stop_patterns[si] else []
        platforms += [int(c) for c in (tt.parent == si).nonzero()[0] if tt.stop_patterns[int(c)]]
        now = int(self.clock()) - midnight
        fn = live_feed.delays_fn if live_feed is not None else None
        rows = []
        for s in platforms:
            for pi, pos in tt.stop_patterns[s]:
                p = tt.patterns[pi]
                if pos == len(p.stops) - 1:
                    continue  # trips end here: arrivals only
                info = tt.routes[p.route_id]
                is_metro = info.type == METRO
                for row, sched in enumerate(p.dep[:, pos].tolist()):
                    trip = int(p.trips[row])
                    live = False
                    pred = None
                    if fn is not None and not is_metro and _has_update(fn, trip):
                        live = True
                        pred = sched + int(fn(trip, pos))
                    eff = pred if pred is not None else sched
                    if eff < now:
                        continue
                    rows.append((eff, sched, trip, info, live, pred, pi, pos, s))
        rows.sort(key=lambda r: (r[0], r[1], r[2]))
        out = []
        for eff, sched, trip, info, live, pred, pi, pos, s in rows[:n]:
            rt_id = rt_trip_id(tt.trip_ids[trip])
            veh = live_feed.vehicle_for_trip(rt_id) if live_feed is not None and not info.type == METRO else None
            d = {
                "route": info.short_name,
                "route_id": tt.patterns[pi].route_id,
                "type": info.type,
                "color": f"#{info.color.upper()}" if info.color else None,
                "headsign": tt.trip_headsign[trip],
                "stop_id": tt.stop_ids[s],
                "trip_id": rt_id,
                "scheduled": hhmm(sched),
                "predicted": hhmm(pred) if pred is not None else None,
                "live": live,
                "sched_s": sched,
                "pred_s": pred,
                "in_s": eff - now,
                "vehicle_id": veh["id"] if veh else None,
                "stops_away": stops_away(tt, pi, pos, veh.get("stop_id")) if veh else None,
            }
            if walk_s is not None:
                d["walk_s"] = walk_s
                d["allow_s"] = early_allowance(eff - now, pred is not None)
                d["spare_s"] = eff - now - walk_s - d["allow_s"]
                d["verdict"] = verdict(d["spare_s"])
            out.append(d)
        return out

    # ---- rooms: socket loop ----
    async def serve(self, ws: WebSocket, room_id: str) -> None:
        hub = self.hubs.setdefault(room_id, _Hub())
        if hub.sockets >= self.max_conns:
            log.warning("room %s connection_cap_reached", room_id)
            await _send(ws, {"type": "error", "code": "room_full"})
            with contextlib.suppress(Exception):
                await ws.close(code=4429)
            return
        hub.sockets += 1
        slot: str | None = None
        joined = False
        try:
            while True:
                msg = await ws.receive()
                if msg["type"] == "websocket.disconnect":
                    break
                data = _decode(msg)
                if not joined:
                    if data is None or data.get("type") != "join":
                        await _send(ws, {"type": "error", "code": "bad_message"})
                        continue
                    room = self.rooms.get(room_id)
                    if room is None:
                        await ws.close(code=4404)
                        return
                    slot, token = _reclaim(room, data.get("token"))
                    if slot is None:
                        slot, token = self.rooms.join(room_id)
                    joined = True
                    hub.conns[ws] = slot
                    log.info("room %s join %s", room_id, slot or "viewer")
                    await _send(ws, {"type": "hello", "slot": slot, "token": token})
                    self.refresh_if_stale(room_id, hub)
                    await _send(ws, self.state_for(room_id, slot))
                    continue
                code = await self.handle(room_id, data)
                if code is not None:
                    await _send(ws, {"type": "error", "code": code})
        except WebSocketDisconnect:
            pass
        except Exception as exc:  # never let one socket take the room down
            log.error("room %s socket_error %s", room_id, type(exc).__name__)
        finally:
            hub.sockets -= 1
            hub.conns.pop(ws, None)
            log.info("room %s leave", room_id)

    async def handle(self, room_id: str, data: dict | None) -> str | None:
        """Apply one client message; returns an error code or None."""
        if data is None:
            return "bad_message"
        kind, token = data.get("type"), data.get("token")
        tt = self.tt
        if kind == "origin":
            lat, lon = data.get("lat"), data.get("lon")
            if not (_is_number(lat) and _is_number(lon) and -90 <= lat <= 90 and -180 <= lon <= 180):
                return "bad_message"
            ok = self.rooms.set_origin(room_id, token, float(lat), float(lon))
        elif kind == "deadline":
            v = data.get("hhmm")
            try:
                secs = None if v is None else parse_hhmm(v)
            except ValueError:
                return "bad_message"
            ok = self.rooms.set_deadline(room_id, token, secs)
        elif kind == "where":
            mode, cat = data.get("mode"), data.get("cat")
            if not (isinstance(mode, str) and mode in MODES and isinstance(cat, str) and cat in CATS):
                return "bad_message"
            try:
                area = None if data.get("area") is None else parse_area(data["area"])
            except ValueError:
                return "bad_message"
            if mode == "area" and area is None:
                return "bad_message"
            place = None
            if data.get("place_id") is not None:
                target = resolve_place(tt, self.index, data["place_id"])
                if target is None:
                    return "bad_message"
                place = target_dict(target)
            ok = self.rooms.set_where(room_id, token, mode, effective_cat(cat, self.index), area, place)
        elif kind == "choose":
            pid = data.get("id")
            if pid is None and isinstance(data.get("stop_id"), str):
                pid = "stop:" + data["stop_id"]  # v1 clients
            target = resolve_place(tt, self.index, pid)
            if target is None:
                return "bad_message"
            ok = self.rooms.choose(room_id, token, target_dict(target))
            if ok:
                self._lock_from_shown(room_id, target.id)
        else:
            return "bad_message"
        if not ok:
            return "forbidden"
        if kind in ("where", "choose"):
            self.hubs.setdefault(room_id, _Hub()).error = None  # it was about the previous where
        log.info("room %s %s", room_id, kind)
        self.schedule(room_id)
        await self.broadcast(room_id)  # new origins/deadline/chosen, computing=true
        return None

    def _lock_from_shown(self, room_id: str, place_id: str) -> None:
        """A suggestion was chosen: its meeting time (the one both people saw) becomes the room's locked time."""
        room, hub = self.rooms.get(room_id), self.hubs.get(room_id)
        if room is None or hub is None or room.deadline is not None or room.meet_at is not None:
            return
        sg = next((sg for sg in hub.suggestions if sg.id == place_id), None)
        if sg is not None:
            room.meet_at = sg.meet_at % 86_400

    # ---- recompute ----
    def schedule(self, room_id: str, delay: float | None = None) -> None:
        hub = self.hubs.setdefault(room_id, _Hub())
        if hub.task is not None:
            hub.task.cancel()
        hub.task = asyncio.create_task(self._recompute(room_id, hub, self.debounce_s if delay is None else delay))

    def refresh_if_stale(self, room_id: str, hub: _Hub) -> None:
        """On (re)join: recompute when the room is ready but its result is old, so the joiner sees fresh data."""
        room = self.rooms.get(room_id)
        if room is None or hub.task is not None:
            return
        has = [bool(room.slots[s] and room.slots[s].origin) for s in SIDES]
        if not any(has):
            return
        fn = self.live.delays_fn if self.live is not None else None
        if hub.computed_at is None or (all(has) and (
                hub.computed_fn is not fn or time.monotonic() - hub.computed_at > SWEEP_EVERY_S)):
            self.schedule(room_id)

    def _spawn_holding(self, fn, *args) -> asyncio.Future:
        """Start fn in a thread; the (already held) compute permit is released when the thread really ends."""
        fut = asyncio.ensure_future(asyncio.to_thread(fn, *args))

        def _done(f: asyncio.Future) -> None:
            self.compute_sem.release()
            if not f.cancelled():
                f.exception()  # retrieve, so an orphaned failure is not logged as never-retrieved

        fut.add_done_callback(_done)
        return fut

    async def _to_thread_serial(self, fn, *args):
        """Run fn in a thread, one at a time server-wide.

        A waiter cancelled in the queue never holds the permit. A holder cancelled mid-thread frees it only when
        the orphaned thread finishes, so a second thread never starts while the first still burns CPU.
        """
        await self.compute_sem.acquire()
        try:
            fut = self._spawn_holding(fn, *args)
        except BaseException:
            self.compute_sem.release()
            raise
        return await asyncio.shield(fut)

    async def _recompute(self, room_id: str, hub: _Hub, delay: float) -> None:
        try:
            await self._recompute_inner(room_id, hub, delay)
        except Exception as exc:  # a failed recompute must not leave the room stuck on "computing"
            log.error("room %s recompute_failed %s", room_id, type(exc).__name__)
            if asyncio.current_task() is hub.task:
                hub.task = None
                with contextlib.suppress(Exception):
                    await self.broadcast(room_id)

    async def _recompute_inner(self, room_id: str, hub: _Hub, delay: float) -> None:
        await asyncio.sleep(delay)
        await self.compute_sem.acquire()  # queue here; room state, clock and snapshot are read only once we hold it
        handed = False  # True once the permit's release belongs to the compute thread
        hub.running = True
        try:
            room = self.rooms.get(room_id)
            if room is None:
                hub.task = None
                return
            tt, index = self.tt, self.index
            origins = {s: (room.slots[s].origin if room.slots[s] else None) for s in SIDES}
            deadline, mode, area, place = room.deadline, room.mode, room.area, room.place
            cat = effective_cat(room.cat, index)
            suggestions: list[Suggestion] = []
            delays = self.live.delays_fn if self.live is not None else None
            started = time.monotonic()
            prep = prepare_where(tt, index, self.midnight, origins, mode, cat, area, place, deadline, self.now())
            error, target, targets, keep, idle = prep.error, prep.target, prep.targets, prep.keep, prep.idle
            lock = None  # the meeting time to lock once this result is published
            if error is None and not idle and origins["a"] and origins["b"]:
                now = self.now()
                if deadline is not None:
                    deadline = effective_deadline(deadline, now)
                fixed_at = deadline
                if target is not None and fixed_at is None and room.meet_at is not None:
                    fixed_at = effective_deadline(room.meet_at, now)
                kept, kept_stop = ({}, None) if target is None or fixed_at is None else \
                    _kept_plans(hub, target.id, fixed_at, origins, now)
                if fixed_at is not None and fixed_at < now and not kept:
                    error = {"code": "deadline_passed"}
                else:
                    try:
                        if target is not None and fixed_at is not None:
                            fut = self._spawn_holding(
                                fixed_suggestion, tt, target, fixed_at, origins, kept, kept_stop, now, delays)
                        elif target is not None:
                            fut = self._spawn_holding(
                                plans_to, tt, origins["a"], origins["b"], target, now, None, delays)
                        else:
                            fut = self._spawn_holding(
                                pick_meeting, tt, origins["a"], origins["b"], now, deadline, 3, delays, targets,
                                None, keep)
                        handed = True
                        res = await asyncio.shield(fut)
                        suggestions = ([res] if res else []) if target is not None else res
                        if target is not None and fixed_at is None and res:
                            lock = (target.id, res.meet_at % 86_400)
                    except NoStopNearby as e:
                        error = {"code": "no_stop_nearby", "who": e.who}
                    except Exception as exc:
                        log.error("room %s compute_failed %s", room_id, type(exc).__name__)
                        error = {"code": "no_connection"}
                    if error is None:
                        error = finish_outcome(suggestions, keep, mode)
        finally:
            hub.running = False
            if not handed:
                self.compute_sem.release()
        if asyncio.current_task() is not hub.task:
            return  # superseded while computing
        if lock is not None:  # Place mode's first result: its meeting time is fixed from now on
            room = self.rooms.get(room_id)
            if room is not None and room.deadline is None and room.meet_at is None and room.place \
                    and room.place["id"] == lock[0]:
                room.meet_at = lock[1]
        hub.suggestions, hub.origins_used, hub.error = suggestions, origins, error
        hub.computed_fn, hub.computed_at = delays, started
        hub.task = None
        log.info("room %s computed %d", room_id, len(suggestions))
        await self.broadcast(room_id)

    async def meet_once(self, origins: dict[str, tuple[float, float]], mode: str, cat: str, area: dict | None,
                        place: dict | None, deadline_hhmm: int | None) -> tuple[list[dict], dict | None]:
        """One stateless meet-up (POST /v1/meet), decided exactly as a room with these inputs and no kept plans
        would: (serialised suggestions, error). Queues on the rooms' compute permit for at most
        ``api_v1.MEET_QUEUE_WAIT_S`` seconds, then raises ``Busy``; also ``Busy`` when the timetable was swapped
        meanwhile (the result's stop indexes would be read against the new one)."""
        tt, index = self.tt, self.index
        cat = effective_cat(cat, index)
        delays = self.live.delays_fn if self.live is not None else None
        prep = prepare_where(tt, index, self.midnight, origins, mode, cat, area, place, deadline_hhmm, self.now())
        error, target, keep = prep.error, prep.target, prep.keep
        suggestions: list[Suggestion] = []
        if error is None and not prep.idle:
            try:
                await asyncio.wait_for(self.compute_sem.acquire(), api_v1.MEET_QUEUE_WAIT_S)
            except TimeoutError:
                raise Busy from None
            handed = False
            try:
                now = self.now()
                at = None if deadline_hhmm is None else effective_deadline(deadline_hhmm, now)
                if at is not None and at < now:
                    error = {"code": "deadline_passed"}
                else:
                    try:
                        if target is not None and at is not None:
                            fut = self._spawn_holding(fixed_suggestion, tt, target, at, origins, {}, None, now, delays)
                        elif target is not None:
                            fut = self._spawn_holding(
                                plans_to, tt, origins["a"], origins["b"], target, now, None, delays)
                        else:
                            fut = self._spawn_holding(
                                pick_meeting, tt, origins["a"], origins["b"], now, at, 3, delays, prep.targets,
                                None, keep)
                        handed = True
                        res = await asyncio.shield(fut)
                        suggestions = ([res] if res else []) if target is not None else res
                    except NoStopNearby as e:
                        error = {"code": "no_stop_nearby", "who": e.who}
                    except Exception as exc:
                        log.error("meet compute_failed %s", type(exc).__name__)
                        error = {"code": "no_connection"}
                    if error is None:
                        error = finish_outcome(suggestions, keep, mode)
            finally:
                if not handed:
                    self.compute_sem.release()
        if self.tt is not tt:  # swapped while queued or computing: stop indexes no longer match (retry)
            raise Busy
        show = frozenset(SIDES)
        return [self._suggestion(sg, origins, show) for sg in suggestions], error

    # ---- daily service-date rollover ----
    async def rollover_loop(self) -> None:
        """At 03:30 Sofia time every day, swap in a freshly built timetable."""
        # started on a later day than the timetable (e.g. the feed was down at start-up): catch up first
        while self.tt is not None and self.tt.service_date < self.today():
            if await self.rollover(self.today()):
                break
            await asyncio.sleep(ROLLOVER_RETRY_S)
        while True:
            await asyncio.sleep(max(1.0, seconds_until_rollover(self.local_now())))
            while not await self.rollover(self.today()):
                await asyncio.sleep(ROLLOVER_RETRY_S)

    async def rollover(self, service_date: date) -> bool:
        """Build the timetable for ``service_date`` off-loop and swap it in. False on failure (old one kept)."""
        try:
            if self.tt is not None and self.tt.service_date == service_date:
                return True
            new_tt = await asyncio.to_thread(self.builder, service_date)
            await self.swap_timetable(new_tt)
        except Exception as exc:
            log.error("rollover_failed %s", type(exc).__name__)
            return False
        log.info("rollover to %s", service_date.isoformat())
        return True

    async def swap_timetable(self, new_tt: Timetable) -> None:
        new_index = await asyncio.to_thread(self.build_index, new_tt)  # ~1 s on the real data: off the loop
        if new_index is None and self.index is not None:
            # keep the old timetable and its index (rollover retries later) rather than unpick every venue
            raise RuntimeError("places index rebuild failed")
        old_live, old_task = self.live, self.live_task
        new_live = self.live_factory(new_tt)
        # everything from here up to the next await is synchronous, so no request sees a mixed state
        self.tt = new_tt
        self.index = new_index
        self.midnight = service_midnight_epoch(new_tt)
        self.surface_stops = None
        self.live = new_live
        self.publish()
        self.live_task = asyncio.create_task(new_live.run())
        for room in self.rooms.live_rooms():
            # places are kept by id; one that no longer exists (a stop dropped from the feed) is unpicked
            if room.place is not None and _resolves(new_tt, new_index, room.place["id"]) is None:
                room.place = room.chosen = None
        for rid, hub in self.hubs.items():
            hub.suggestions, hub.error = [], None  # hold stop indexes of the old timetable
            hub.computed_at = None  # unwatched rooms recompute on their next join
            room = self.rooms.get(rid)
            if hub.conns and room is not None and any(room.slots[s] and room.slots[s].origin for s in SIDES):
                self.schedule(rid, delay=0)
            elif hub.task is not None:
                hub.task.cancel()
                hub.task = None
        if old_task is not None:
            old_task.cancel()
            await asyncio.gather(old_task, return_exceptions=True)
        if old_live is not None:
            with contextlib.suppress(Exception):
                await old_live.aclose()
        for rid in list(self.hubs):
            await self.broadcast(rid)

    async def maintenance(self) -> None:
        """Sweep expired rooms; recompute on new live data and once a minute."""
        last_fn = self.live.delays_fn if self.live is not None else None
        last_sweep = last_refresh = time.monotonic()
        while True:
            await asyncio.sleep(self.poll_s)
            try:
                fn = self.live.delays_fn if self.live is not None else None
                t = time.monotonic()
                stale = t - last_refresh >= SWEEP_EVERY_S
                if fn is not last_fn or stale:
                    last_fn, last_refresh = fn, t
                    for rid in list(self.hubs):
                        room = self.rooms.get(rid)
                        hub = self.hubs.get(rid)
                        if hub and hub.task is not None and not hub.running:
                            continue  # still queued: keep its place, it reads the current snapshot when it runs
                        if hub and hub.conns and room and all(room.slots[s] and room.slots[s].origin for s in SIDES):
                            self.schedule(rid, delay=0)
                            await self.broadcast(rid)
                if t - last_sweep >= SWEEP_EVERY_S:
                    last_sweep = t
                    n = self.rooms.sweep()
                    for rid in [r for r in self.hubs if self.rooms.get(r) is None]:
                        hub = self.hubs.pop(rid)
                        if hub.task:
                            hub.task.cancel()
                        for ws in list(hub.conns):
                            with contextlib.suppress(Exception):
                                await ws.close(code=4404)
                    if n:
                        log.info("swept %d rooms", n)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log.error("maintenance_failed %s", type(exc).__name__)

    # ---- state ----
    async def broadcast(self, room_id: str) -> None:
        hub = self.hubs.get(room_id)
        if hub is None:
            return
        for ws, slot in list(hub.conns.items()):
            if not await _send(ws, self.state_for(room_id, slot)):
                hub.conns.pop(ws, None)

    def state_for(self, room_id: str, viewer: str | None) -> dict:
        room: Room | None = self.rooms.get(room_id)
        hub = self.hubs.get(room_id) or _Hub()
        if room is None:
            return {"type": "state", "you": viewer, "origins": {"a": False, "b": False}, "mine": None,
                    "deadline": None, "meet_at": None,
                    "where": {"mode": "anywhere", "cat": effective_cat("any", self.index), "area": None,
                              "place": None},
                    "chosen": None, "suggestions": [], "error": None, "computing": False}
        mine = None
        if viewer is not None and room.slots[viewer] and room.slots[viewer].origin:
            mine = list(room.slots[viewer].origin)
        show = frozenset({viewer}) if viewer in SIDES else frozenset()
        shown = hub.suggestions
        if room.mode == "place":  # only plans to the place itself, never the previous where's list
            pid = room.place["id"] if room.place else None
            shown = [sg for sg in shown if sg.id == pid]
        return {
            "type": "state",
            "you": viewer,
            "origins": {s: bool(room.slots[s] and room.slots[s].origin) for s in SIDES},
            "mine": mine,
            "deadline": hhmm(room.deadline) if room.deadline is not None else None,
            "meet_at": hhmm(room.meet_at) if room.meet_at is not None and room.deadline is None else None,
            "where": {"mode": room.mode, "cat": effective_cat(room.cat, self.index), "area": room.area,
                      "place": room.place},
            "chosen": room.chosen,
            "suggestions": [self._suggestion(sg, hub.origins_used, show) for sg in shown],
            "error": hub.error,
            "computing": hub.task is not None,
        }

    def _suggestion(self, sg: Suggestion, origins: dict, show: frozenset[str]) -> dict:
        out = {"id": sg.id, "name": sg.name, "cat": sg.cat, "lat": sg.lat, "lon": sg.lon}
        index = self.index
        i = index.by_id.get(sg.id) if index is not None else None
        if i is not None and looks_like_hours(index.places[i].opening_hours):
            out["opening_hours"] = index.places[i].opening_hours
        ok, left = venue_hours(index, self.midnight, sg.id, sg.meet_at)
        out["open_at_meet"] = ok
        out["closes_at"] = hhmm(sg.meet_at + left) if left is not None and left <= CLOSES_AT_SHOWN_S else None
        out.update({
            "stop_id": self.tt.stop_ids[sg.stop] if sg.stop is not None else None,
            "meet_at": hhmm(sg.meet_at),
            "worst_min": round(sg.worst_s / 60),
        })
        for side in SIDES:
            plan = getattr(sg, side)
            out[side] = None if plan is None else self._plan(
                plan, origins.get(side) if side in show else None, sg, side in sg.frozen)
        return out

    def _plan(self, plan: Plan, origin: tuple[float, float] | None, sg: Suggestion, frozen: bool = False) -> dict:
        """``origin`` is given only when the recipient owns this plan; ``sg`` is where the plan ends."""
        legs = [self._leg(leg, origin if i == 0 else None, i == 0, sg) for i, leg in enumerate(plan.legs)]
        return {"leave_at": hhmm(plan.leave_at), "arrive_at": hhmm(plan.arrive_at), "legs": legs,
                "frozen": frozen}

    def _pt(self, s: int) -> list[float]:
        return [float(self.tt.stop_lon[s]), float(self.tt.stop_lat[s])]

    def _leg(self, leg: Leg, origin: tuple[float, float] | None, first: bool, sg: Suggestion) -> dict:
        tt = self.tt
        if leg.to_stop is not None:
            to, to_name = self._pt(leg.to_stop), tt.stop_names[leg.to_stop]
        else:  # the walk to a point place: the final leg, or the whole plan when walking there directly
            to, to_name = [float(sg.lon), float(sg.lat)], sg.name
        if leg.kind == "ride":
            p = tt.patterns[int(tt.trip_pattern[leg.trip_idx])]
            stops = p.stops.tolist()
            row = p.trips.tolist().index(leg.trip_idx)
            # a loop can visit the boarding stop twice: take the visit closest to the leg's time
            i = min((k for k, s in enumerate(stops) if s == leg.from_stop),
                    key=lambda k: abs(int(p.dep[row, k]) - leg.dep))
            j = stops.index(leg.to_stop, i + 1)
            path = [self._pt(s) for s in stops[i:j + 1]]
            from_name = tt.stop_names[leg.from_stop]
            info = tt.routes.get(leg.route_id)
            route, color, head = (info.short_name if info else leg.route_id), colour(tt, leg.route_id), tt.trip_headsign[leg.trip_idx]
        else:
            route = color = head = None
            if leg.from_stop is not None:
                path, from_name = [self._pt(leg.from_stop), to], tt.stop_names[leg.from_stop]
            elif first and origin is not None:
                path, from_name = [[origin[1], origin[0]], to], None
            else:
                path, from_name = [to], None  # someone else's origin: never sent
        return {
            "kind": leg.kind, "route": route, "color": color, "headsign": head,
            "from_name": from_name, "to_name": to_name,
            "dep": hhmm(leg.dep), "arr": hhmm(leg.arr), "path": path,
        }


def _kept_plans(hub: _Hub, place_id: str, meet_at: int, origins: dict,
                now: int) -> tuple[dict[str, Plan], int | None]:
    """The plans to keep as they are: computed for this place and meeting time from the same origin, with
    their leave time already passed (that person should be on the way). Also the platform they end at."""
    prev = next((sg for sg in hub.suggestions if sg.id == place_id and sg.meet_at == meet_at), None)
    if prev is None:
        return {}, None
    kept = {}
    for s in SIDES:
        plan = getattr(prev, s)
        if plan is not None and plan.leave_at < now and origins[s] is not None and hub.origins_used.get(s) == origins[s]:
            kept[s] = plan
    return kept, prev.stop


def fixed_suggestion(tt: Timetable, target: Target, meet_at: int, origins: dict, kept: dict[str, Plan],
                     kept_stop: int | None, now: int, delays) -> Suggestion | None:
    """Blocking: both plans to a fixed place at a fixed time. Kept plans stay; everyone else gets a fresh
    plan from ``now`` or None (cannot make it by ``meet_at``). None when nobody has a plan at all."""
    todo = {s: origins[s] for s in SIDES if s not in kept}
    stop, fresh = plans_at(tt, target, meet_at, todo, delays, platform=kept_stop if kept else None, now=now)
    if kept and target.stop is not None:
        stop = kept_stop
    plans = {s: kept.get(s) or fresh.get(s) for s in SIDES}
    have = [meet_at - p.leave_at for p in plans.values() if p is not None]
    if not have:
        return None
    return Suggestion(stop=stop, name=target.name, lat=target.lat, lon=target.lon, a=plans["a"], b=plans["b"],
                      worst_s=max(have), total_s=sum(have), meet_at=meet_at, id=target.id, cat=target.cat,
                      frozen=tuple(s for s in SIDES if s in kept))


def _resolves(tt: Timetable, index: PlaceIndex | None, pid: str) -> Target | None:
    try:
        return resolve_place(tt, index, pid)
    except Exception:  # a timetable that cannot resolve it (or a broken one) unpicks the place
        return None


def _configure_logging() -> None:
    """uvicorn only sets up its own loggers; give ``meetup.*`` an INFO handler unless one exists."""
    logger = logging.getLogger("meetup")
    if not logger.handlers and not logging.getLogger().handlers:
        h = logging.StreamHandler()
        h.setFormatter(logging.Formatter("%(levelname)s:     %(name)s %(message)s"))
        logger.addHandler(h)
        logger.setLevel(logging.INFO)


def _has_update(fn, trip: int) -> bool:
    try:
        return trip in fn
    except TypeError:  # a plain callable without __contains__: cannot tell, assume no update
        return False


def _decode(msg: dict) -> dict | None:
    text = msg.get("text")
    if text is None:
        return None
    try:
        data = json.loads(text)
    except ValueError:
        return None
    return data if isinstance(data, dict) else None


def _reclaim(room: Room, token: object) -> tuple[str | None, str | None]:
    if not isinstance(token, str) or not token.isascii():
        return None, None
    for s in SIDES:
        slot = room.slots[s]
        if slot is not None and secrets.compare_digest(slot.token, token):
            return s, slot.token
    return None, None


async def _send(ws: WebSocket, data: dict) -> bool:
    if ws.application_state != WebSocketState.CONNECTED:
        return False
    try:
        await ws.send_json(data)
        return True
    except Exception:
        return False


app = create_app()
