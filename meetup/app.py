"""HTTP API and room WebSocket for the Sofia meet-up planner.

Times on the wire are local Europe/Sofia "HH:MM"; ``*_s`` fields are seconds since
the timetable's service-date midnight (noon - 12 h, so DST days stay consistent).
Colours are "#RRGGBB". Coordinates in GeoJSON and in ``path`` arrays are [lon, lat];
``mine`` is [lat, lon] (same order the client sends).

HTTP
----
GET  /api/health                   {"ok": true, "service_date": "YYYY-MM-DD", "rt_age_s": int|null, "rooms": int}
GET  /api/metro                    GeoJSON FeatureCollection:
                                     LineString per metro route, properties {"route": "M1", "color": "#RRGGBB"}
                                     Point per metro station, properties {"name": str, "stop_id": str}
GET  /api/stops                    GeoJSON FeatureCollection of Points, one per boardable stop served by at least one
                                   non-metro pattern; properties {"stop_id", "name", "type"} (type = lowest route type
                                   serving it among 0 tram, 3 bus, 11 trolleybus). Cache-Control: public, max-age=3600.
GET  /api/vehicles                 {"ts": epoch_s, "vehicles": [{id, route_id, route, type, color, lat, lon, bearing, ts}]}
GET  /api/stops/{stop_id}/departures?n=6   (n in 1..50; a parent station covers its platforms; 404 if unknown)
                                   [{"route", "type", "color", "headsign", "scheduled": "HH:MM",
                                     "predicted": "HH:MM"|null, "live": bool, "sched_s": int, "pred_s": int|null}]
                                   sorted by predicted-else-scheduled time, all at or after now.
                                   Metro (type 1) is never live: the feed has no metro predictions.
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
     {"type": "deadline", "token", "hhmm": "HH:MM"|null}    meet-by, local time; its next occurrence
                                                            (00:30 set at 23:00 means after midnight)
     {"type": "choose",   "token", "stop_id": str}           fixes the meeting stop; only once per room
   Errors (the socket stays open): {"type": "error", "code": "bad_message"} for malformed input,
   {"type": "error", "code": "forbidden"} for a read-only viewer, a wrong token, a second choose.
3. Server -> every connection, on every change (built per recipient):
     {"type": "state",
      "you": "a"|"b"|null,
      "origins": {"a": bool, "b": bool},
      "mine": [lat, lon]|null,          only the recipient's own origin, never the other's
      "deadline": "HH:MM"|null,
      "chosen": stop_id|null,
      "suggestions": [Suggestion],      fairest first, up to 3; exactly the chosen stop once chosen
      "error": null | {"code": "no_stop_nearby", "who": "a"|"b"} | {"code": "no_connection"}
                    | {"code": "deadline_passed"},
      "computing": bool}                true while a recompute is pending; a settled state follows
   Suggestion = {"stop_id", "name", "lat", "lon", "meet_at": "HH:MM", "worst_min": int, "a": Plan, "b": Plan}
   Plan = {"leave_at": "HH:MM", "arrive_at": "HH:MM", "legs": [Leg]}
   Leg  = {"kind": "walk"|"ride", "route": str|null, "color": "#RRGGBB"|null, "headsign": str|null,
           "from_name": str|null, "to_name": str, "dep": "HH:MM", "arr": "HH:MM", "path": [[lon, lat], ...]}
   Ride path follows the trip's stops from boarding to alighting; walk path is [from, to].
   Privacy: legs[0] of a plan is the walk from that person's origin. For the OTHER person's plan
   (and for both plans when the recipient is read-only) that leg has from_name null and path
   [[to_lon, to_lat]] only, so no origin coordinate ever reaches anyone but its owner.

Recompute: debounced (1 s) after origin/deadline/choose changes, and for rooms with both origins
whenever the live feed publishes a new delays snapshot, and every 60 s so plans never go stale.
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
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Callable
from zoneinfo import ZoneInfo

from fastapi import FastAPI, HTTPException, Query, WebSocket
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from starlette.websockets import WebSocketDisconnect, WebSocketState

from meetup import timetable as timetable_mod
from meetup.fair import NoStopNearby, Plan, Suggestion, pick_meeting, plans_to
from meetup import build as build_mod
from meetup.live import LiveFeed, service_midnight_epoch
from meetup.raptor import Leg
from meetup.rooms import SIDES, Room, RoomStore
from meetup.timetable import Timetable
from meetup.walk import nearby_stops

log = logging.getLogger("meetup.app")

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


# ---- helpers ------------------------------------------------------------------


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
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)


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
) -> FastAPI:
    st = _State(tt, live, rooms if rooms is not None else RoomStore(), clock or time.time, debounce_s, poll_s,
                builder or build_mod.build_for, live_factory or LiveFeed)
    st.max_rooms = max_rooms if max_rooms is not None else _env_int("MAX_ROOMS", DEFAULT_MAX_ROOMS)
    st.max_conns = max_conns if max_conns is not None else _env_int("MAX_ROOM_CONNECTIONS", DEFAULT_MAX_CONNS)

    @contextlib.asynccontextmanager
    async def lifespan(app: FastAPI):
        if st.tt is None:  # production start-up (tests inject a timetable)
            _configure_logging()
            st.tt, source = await asyncio.to_thread(_startup_timetable, st.builder, DATA_DIR, st.today())
            log.info("timetable loaded: %s", source)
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
        }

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

    @app.get("/api/vehicles")
    def vehicles():
        tt, live_feed, _ = st.view
        out = []
        for v in live_feed.vehicles():
            info = tt.routes.get(v.get("route_id"))
            out.append({**v, "route": info.short_name if info else None,
                        "type": info.type if info else v.get("type"), "color": colour(tt, v.get("route_id"))})
        return {"ts": int(st.clock()), "vehicles": out}

    @app.get("/api/stops/{stop_id}/departures")
    def departures(stop_id: str, n: int = Query(6, ge=1, le=50)):
        view = st.view
        si = view[0].stop_index.get(stop_id)
        if si is None:
            raise HTTPException(404, "unknown stop")
        return st.departures(view, si, n)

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
        return FileResponse(WEB_DIR / "index.html")

    @app.get("/")
    def index():
        return FileResponse(WEB_DIR / "index.html")

    # -- WebSocket --
    @app.websocket("/ws/{room_id}")
    async def ws_room(ws: WebSocket, room_id: str):
        await ws.accept()
        if st.rooms.get(room_id) is None:
            await ws.close(code=4404)
            return
        await st.serve(ws, room_id)

    app.mount("/static", StaticFiles(directory=WEB_DIR, check_dir=False), name="static")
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
    def departures(self, view: tuple, si: int, n: int) -> list[dict]:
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
                    rows.append((eff, sched, trip, info, live, pred))
        rows.sort(key=lambda r: (r[0], r[1], r[2]))
        out = []
        for eff, sched, trip, info, live, pred in rows[:n]:
            out.append({
                "route": info.short_name,
                "type": info.type,
                "color": f"#{info.color.upper()}" if info.color else None,
                "headsign": tt.trip_headsign[trip],
                "scheduled": hhmm(sched),
                "predicted": hhmm(pred) if pred is not None else None,
                "live": live,
                "sched_s": sched,
                "pred_s": pred,
            })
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
        elif kind == "choose":
            si = tt.stop_index.get(data.get("stop_id")) if isinstance(data.get("stop_id"), str) else None
            if si is None or not tt.stop_patterns[si]:
                return "bad_message"
            ok = self.rooms.choose(room_id, token, si)
        else:
            return "bad_message"
        if not ok:
            return "forbidden"
        log.info("room %s %s", room_id, kind)
        self.schedule(room_id)
        await self.broadcast(room_id)  # new origins/deadline/chosen, computing=true
        return None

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
            origins = {s: (room.slots[s].origin if room.slots[s] else None) for s in SIDES}
            deadline, chosen = room.deadline, room.chosen_stop
            suggestions: list[Suggestion] = []
            error = None
            delays = self.live.delays_fn if self.live is not None else None
            started = time.monotonic()
            for s in SIDES:
                if origins[s] is not None and not nearby_stops(self.tt, *origins[s]):
                    error = {"code": "no_stop_nearby", "who": s}
                    break
            if error is None and origins["a"] and origins["b"]:
                now = self.now()
                if deadline is not None:
                    deadline = effective_deadline(deadline, now)
                if deadline is not None and deadline < now:
                    error = {"code": "deadline_passed"}
                else:
                    try:
                        if chosen is not None:
                            fut = self._spawn_holding(
                                plans_to, self.tt, origins["a"], origins["b"], chosen, now, deadline, delays)
                        else:
                            fut = self._spawn_holding(
                                pick_meeting, self.tt, origins["a"], origins["b"], now, deadline, 3, delays)
                        handed = True
                        res = await asyncio.shield(fut)
                        suggestions = ([res] if res else []) if chosen is not None else res
                    except NoStopNearby as e:
                        error = {"code": "no_stop_nearby", "who": e.who}
                    except Exception as exc:
                        log.error("room %s compute_failed %s", room_id, type(exc).__name__)
                        error = {"code": "no_connection"}
                    if error is None and not suggestions:
                        error = {"code": "no_connection"}
        finally:
            hub.running = False
            if not handed:
                self.compute_sem.release()
        if asyncio.current_task() is not hub.task:
            return  # superseded while computing
        hub.suggestions, hub.origins_used, hub.error = suggestions, origins, error
        hub.computed_fn, hub.computed_at = delays, started
        hub.task = None
        log.info("room %s computed %d", room_id, len(suggestions))
        await self.broadcast(room_id)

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
        old_tt, old_live, old_task = self.tt, self.live, self.live_task
        new_live = self.live_factory(new_tt)
        # everything up to the first await is synchronous, so no request sees a mixed state
        self.tt = new_tt
        self.midnight = service_midnight_epoch(new_tt)
        self.surface_stops = None
        self.live = new_live
        self.publish()
        self.live_task = asyncio.create_task(new_live.run())
        for room in self.rooms.live_rooms():
            if room.chosen_stop is not None:
                si = new_tt.stop_index.get(old_tt.stop_ids[room.chosen_stop])
                room.chosen_stop = si if si is not None and new_tt.stop_patterns[si] else None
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
                    "deadline": None, "chosen": None, "suggestions": [], "error": None, "computing": False}
        mine = None
        if viewer is not None and room.slots[viewer] and room.slots[viewer].origin:
            mine = list(room.slots[viewer].origin)
        return {
            "type": "state",
            "you": viewer,
            "origins": {s: bool(room.slots[s] and room.slots[s].origin) for s in SIDES},
            "mine": mine,
            "deadline": hhmm(room.deadline) if room.deadline is not None else None,
            "chosen": self.tt.stop_ids[room.chosen_stop] if room.chosen_stop is not None else None,
            "suggestions": [self._suggestion(sg, hub.origins_used, viewer) for sg in hub.suggestions],
            "error": hub.error,
            "computing": hub.task is not None,
        }

    def _suggestion(self, sg: Suggestion, origins: dict, viewer: str | None) -> dict:
        return {
            "stop_id": self.tt.stop_ids[sg.stop],
            "name": sg.name,
            "lat": sg.lat,
            "lon": sg.lon,
            "meet_at": hhmm(sg.meet_at),
            "worst_min": round(sg.worst_s / 60),
            "a": self._plan(sg.a, origins.get("a") if viewer == "a" else None),
            "b": self._plan(sg.b, origins.get("b") if viewer == "b" else None),
        }

    def _plan(self, plan: Plan, origin: tuple[float, float] | None) -> dict:
        """``origin`` is given only when the recipient owns this plan."""
        legs = [self._leg(leg, origin if i == 0 else None, first=i == 0) for i, leg in enumerate(plan.legs)]
        return {"leave_at": hhmm(plan.leave_at), "arrive_at": hhmm(plan.arrive_at), "legs": legs}

    def _pt(self, s: int) -> list[float]:
        return [float(self.tt.stop_lon[s]), float(self.tt.stop_lat[s])]

    def _leg(self, leg: Leg, origin: tuple[float, float] | None, first: bool) -> dict:
        tt = self.tt
        to = self._pt(leg.to_stop)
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
            "from_name": from_name, "to_name": tt.stop_names[leg.to_stop],
            "dep": hhmm(leg.dep), "arr": hhmm(leg.arr), "path": path,
        }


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
