"""GTFS-Realtime polling for the Sofia feed.

The feed publishes absolute stop times (no delay field, no stop_sequence), so a
delay is ``RT time - scheduled time`` and stops are matched by walking the
trip's pattern forward (loops may repeat a stop).

Every successful trip-updates refresh builds a NEW immutable ``DelaySnapshot``
and exposes it as ``LiveFeed.delays_fn``; the router memoises derived
timetables per delays object, so snapshots are never mutated once handed out.
"""
from __future__ import annotations

import asyncio
import logging
import math
import time
from datetime import datetime, timedelta
from typing import Callable
from zoneinfo import ZoneInfo

import httpx
import numpy as np
from google.protobuf.message import DecodeError
from google.transit import gtfs_realtime_pb2 as pb

from .timetable import PREV_SUFFIX, Timetable

log = logging.getLogger("meetup.live")

MAX_DELAY = 3600
METRO = 1
MIN_MOVE_M = 8.0  # below this a position change is GPS jitter: keep the old heading
OCCUPANCY = {  # GTFS-RT OccupancyStatus -> short UI text; anything else is omitted
    pb.VehiclePosition.EMPTY: "empty",
    pb.VehiclePosition.MANY_SEATS_AVAILABLE: "many seats",
    pb.VehiclePosition.FEW_SEATS_AVAILABLE: "few seats",
    pb.VehiclePosition.STANDING_ROOM_ONLY: "standing room",
    pb.VehiclePosition.CRUSHED_STANDING_ROOM_ONLY: "crowded",
    pb.VehiclePosition.FULL: "full",
}
_TZ = ZoneInfo("Europe/Sofia")


class DelaySnapshot:
    """Immutable (trip_idx, stop_pos) -> seconds lookup."""

    __slots__ = ("_by_trip",)

    def __init__(self, by_trip: dict[int, np.ndarray]):
        for a in by_trip.values():
            a.setflags(write=False)
        self._by_trip = by_trip

    def __call__(self, trip_idx: int, stop_pos: int) -> int:
        a = self._by_trip.get(trip_idx)
        if a is None or not 0 <= stop_pos < len(a):
            return 0
        return int(a[stop_pos])

    def __len__(self) -> int:
        return len(self._by_trip)

    def __contains__(self, trip_idx: object) -> bool:
        """True when the feed carried an update for this trip (a delay of 0 is still live)."""
        return trip_idx in self._by_trip


def service_midnight_epoch(tt: Timetable) -> int:
    d = tt.service_date
    noon = datetime(d.year, d.month, d.day, 12, tzinfo=_TZ)
    return int((noon - timedelta(hours=12)).timestamp())


def heading(lat1: float, lon1: float, lat2: float, lon2: float) -> tuple[float, float]:
    """(bearing in degrees clockwise from north, distance in metres) from point 1 to point 2.

    Equirectangular approximation: exact enough over the few hundred metres a
    vehicle covers between polls.
    """
    k = math.cos(math.radians((lat1 + lat2) / 2))
    dx = (lon2 - lon1) * k * 111_320.0
    dy = (lat2 - lat1) * 110_540.0
    dist = math.hypot(dx, dy)
    return (math.degrees(math.atan2(dx, dy)) % 360.0, dist)


def _pick_text(ts) -> str:
    best = ""
    for t in ts.translation:
        if t.language == "en" and t.text:
            return t.text
        if not best and t.text:
            best = t.text
    return best


class LiveFeed:
    def __init__(
        self,
        tt: Timetable,
        base_url: str = "https://gtfs.sofiatraffic.bg/api/v1",
        interval_s: float = 30,
        *,
        vehicle_interval_s: float = 5,
        transport: httpx.AsyncBaseTransport | None = None,
        clock: Callable[[], float] = time.time,
    ):
        self.tt = tt
        self.base_url = base_url.rstrip("/")
        self.interval_s = interval_s
        self.vehicle_interval_s = min(vehicle_interval_s, interval_s)
        self._transport = transport
        self._clock = clock
        self._midnight = service_midnight_epoch(tt)
        self._locate: dict[int, tuple[int, int]] = {}
        for pi, p in enumerate(tt.patterns):
            for row, ti in enumerate(p.trips.tolist()):
                self._locate[ti] = (pi, row)
        self._by_rt_id: dict[str, list[int]] = {}
        for ti, tid in enumerate(tt.trip_ids):
            base = tid[: -len(PREV_SUFFIX)] if tid.endswith(PREV_SUFFIX) else tid
            self._by_rt_id.setdefault(base, []).append(ti)
        self.delays_fn: DelaySnapshot | None = None
        self._vehicles: list[dict] = []
        self._vehicle_by_trip: dict[str, dict] = {}
        self._vehicles_ts: int | None = None
        self._last_pos: dict[str, tuple[float, float, float | None]] = {}  # id -> (lat, lon, heading)
        self._alerts: list[dict] = []
        self._rt_ts: int | None = None
        self._trips_with_updates = 0
        self._unknown = 0
        self._metro = 0
        self._errors = 0
        self._unknown_stops = 0
        self._client: httpx.AsyncClient | None = None
        self._client_loop: asyncio.AbstractEventLoop | None = None

    # ---- public API -------------------------------------------------------
    def delay(self, trip_idx: int, stop_pos: int) -> int:
        fn = self.delays_fn
        return 0 if fn is None else fn(trip_idx, stop_pos)

    def vehicles(self) -> list[dict]:
        return list(self._vehicles)

    def vehicle_for_trip(self, rt_trip_id: str) -> dict | None:
        """The vehicle currently reporting this GTFS-RT trip id, if any."""
        return self._vehicle_by_trip.get(rt_trip_id)

    def alerts(self) -> list[dict]:
        return list(self._alerts)

    def stats(self) -> dict:
        age = None if self._rt_ts is None else max(0, int(self._clock() - self._rt_ts))
        return {
            "rt_age_s": age,
            "trips_with_updates": self._trips_with_updates,
            "unknown_trip_ids": self._unknown,
            "metro_updates": self._metro,
            "unknown_stop_ids": self._unknown_stops,
            "fetch_errors": self._errors,
        }

    @property
    def vehicles_ts(self) -> int | None:
        """Header timestamp of the vehicle-positions feed last applied."""
        return self._vehicles_ts

    async def refresh(self) -> None:
        """Poll all three endpoints; failures keep the previous state."""
        client = await self._get_client()
        msgs = await asyncio.gather(*(self._fetch(client, n) for n in ("trip-updates", "vehicle-positions", "alerts")))
        trips, vehicles, alerts = msgs
        if trips is not None:
            self._apply_trip_updates(trips)
        if vehicles is not None:
            self._apply_vehicles(vehicles)
        if alerts is not None:
            self._alerts = self._parse_alerts(alerts)

    async def refresh_vehicles(self) -> None:
        """Poll vehicle positions only (cheap; the map animates between these)."""
        client = await self._get_client()
        msg = await self._fetch(client, "vehicle-positions")
        if msg is not None:
            self._apply_vehicles(msg)

    def _apply_vehicles(self, msg: pb.FeedMessage) -> None:
        self._vehicles = self._parse_vehicles(msg)
        self._vehicle_by_trip = {v["trip_id"]: v for v in self._vehicles if v["trip_id"]}
        self._vehicles_ts = int(msg.header.timestamp)

    async def _get_client(self) -> httpx.AsyncClient:
        loop = asyncio.get_running_loop()
        if self._client is not None and self._client_loop is not loop:
            self._client = None  # belongs to a dead loop; drop it
        if self._client is None:
            self._client = httpx.AsyncClient(timeout=10, transport=self._transport)
            self._client_loop = loop
        return self._client

    async def aclose(self) -> None:
        client, self._client = self._client, None
        if client is not None:
            await client.aclose()

    async def run(self) -> None:
        try:
            await self._run()
        finally:
            await self.aclose()

    async def _run(self) -> None:
        """Full refresh every ``interval_s``; vehicle positions alone every ``vehicle_interval_s`` in between."""
        loop = asyncio.get_running_loop()
        next_full = loop.time()
        while True:
            full = loop.time() >= next_full
            try:
                if full:
                    next_full = loop.time() + self.interval_s
                    await self.refresh()
                    s = self.stats()
                    log.info(
                        "rt refresh: %d trips updated, %d unknown, %d metro, %d vehicles, %d errors total",
                        s["trips_with_updates"], s["unknown_trip_ids"], s["metro_updates"], len(self._vehicles),
                        s["fetch_errors"],
                    )
                else:
                    await self.refresh_vehicles()
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # never let the poller die
                self._errors += 1
                log.error("rt refresh failed: %s", type(exc).__name__)
            await asyncio.sleep(max(0.0, min(self.vehicle_interval_s, next_full - loop.time())))

    # ---- fetching ---------------------------------------------------------
    async def _fetch(self, client: httpx.AsyncClient, name: str) -> pb.FeedMessage | None:
        try:
            r = await client.get(f"{self.base_url}/{name}")
            r.raise_for_status()
            msg = pb.FeedMessage()
            msg.ParseFromString(r.content)
            if not msg.header.timestamp or not msg.header.gtfs_realtime_version:
                raise DecodeError("empty or truncated feed (no header)")
            return msg
        except Exception as exc:  # HTTP, protobuf decode, anything odd
            self._errors += 1
            log.warning("rt fetch %s failed: %s", name, type(exc).__name__)
        return None

    # ---- trip updates -----------------------------------------------------
    def _candidate(self, ti: int, stu_list) -> tuple[np.ndarray, int, int, int] | None:
        """(raw delay per position, score, n_matched, n_unmatched) for one timetable trip."""
        tt = self.tt
        pi, row = self._locate[ti]
        p = tt.patterns[pi]
        stops = p.stops.tolist()
        raw = np.zeros(len(stops), dtype=np.int64)
        pos = 0
        matched: list[tuple[int, int]] = []
        unmatched = 0
        for u in stu_list:
            si = tt.stop_index.get(u.stop_id)
            if si is None:
                unmatched += 1
                continue
            k = pos
            while k < len(stops) and stops[k] != si:
                k += 1
            if k == len(stops):
                unmatched += 1
                continue
            if u.HasField("arrival") and u.arrival.time:
                d = u.arrival.time - (self._midnight + int(p.arr[row, k]))
            elif u.HasField("departure") and u.departure.time:
                d = u.departure.time - (self._midnight + int(p.dep[row, k]))
            elif u.HasField("arrival") and u.arrival.HasField("delay"):
                d = u.arrival.delay
            elif u.HasField("departure") and u.departure.HasField("delay"):
                d = u.departure.delay
            else:
                continue
            matched.append((k, int(d)))
            pos = k + 1
        if not matched:
            return None if unmatched == 0 else (raw, 0, 0, unmatched)
        for i, (k, d) in enumerate(matched):
            end = matched[i + 1][0] if i + 1 < len(matched) else len(stops)
            raw[k:end] = d
        score = sum(abs(d) for _, d in matched)
        return raw, score, len(matched), unmatched

    def _finalise(self, ti: int, raw: np.ndarray) -> np.ndarray:
        pi, row = self._locate[ti]
        p = self.tt.patterns[pi]
        d = np.clip(raw, -MAX_DELAY, MAX_DELAY).astype(np.int64)
        arr, dep = p.arr[row].astype(np.int64), p.dep[row].astype(np.int64)
        for k in range(len(d) - 1):
            need = d[k] + dep[k] - arr[k + 1]
            if d[k + 1] < need:
                d[k + 1] = need
        return np.clip(d, -MAX_DELAY, MAX_DELAY).astype(np.int32)

    def _apply_trip_updates(self, msg: pb.FeedMessage) -> None:
        by_trip: dict[int, np.ndarray] = {}
        unknown: set[str] = set()
        metro = 0
        unknown_stops = 0
        for ent in msg.entity:
            if not ent.HasField("trip_update"):
                continue
            tu = ent.trip_update
            tid = tu.trip.trip_id
            cands = self._by_rt_id.get(tid)
            if not cands:
                unknown.add(tid)
                continue
            best = None
            for ti in cands:
                c = self._candidate(ti, tu.stop_time_update)
                if c is not None and (best is None or (c[2] > 0 and (best[1][2] == 0 or c[1] < best[1][1]))):
                    best = (ti, c)
            if best is None:
                continue
            ti, (raw, _, n_ok, n_bad) = best
            unknown_stops += n_bad
            if n_ok == 0:
                continue
            by_trip[ti] = self._finalise(ti, raw)
            pi, _ = self._locate[ti]
            route = self.tt.routes.get(self.tt.patterns[pi].route_id)
            if route is not None and route.type == METRO:
                metro += 1
        self.delays_fn = DelaySnapshot(by_trip)
        self._trips_with_updates = len(by_trip)
        self._unknown = len(unknown)
        self._metro = metro
        self._unknown_stops = unknown_stops
        self._rt_ts = int(msg.header.timestamp)

    # ---- vehicles / alerts --------------------------------------------------
    def _parse_vehicles(self, msg: pb.FeedMessage) -> list[dict]:
        """Vehicles with a position. The feed has no bearing, so ``heading`` comes from the
        vehicle's previous position (kept while it moves less than MIN_MOVE_M); None until
        it has moved once. ``speed_kmh`` is the feed's speed field, which Sofia sends in km/h."""
        out = []
        last: dict[str, tuple[float, float, float | None]] = {}
        stop_index = self.tt.stop_index
        for ent in msg.entity:
            if not ent.HasField("vehicle"):
                continue
            v = ent.vehicle
            if not v.HasField("position"):
                continue
            vid = v.vehicle.id or ent.id
            lat, lon = v.position.latitude, v.position.longitude
            bearing = v.position.bearing if v.position.HasField("bearing") else None
            hd = bearing
            prev = self._last_pos.get(vid)
            if prev is not None:
                plat, plon, phd = prev
                b, d = heading(plat, plon, lat, lon)
                if hd is None:
                    hd = b if d >= MIN_MOVE_M else phd
                if d < MIN_MOVE_M:
                    lat_keep, lon_keep = plat, plon  # measure the next move from where it really started
                else:
                    lat_keep, lon_keep = lat, lon
            else:
                lat_keep, lon_keep = lat, lon
            last[vid] = (lat_keep, lon_keep, hd)
            route_id = v.trip.route_id
            info = self.tt.routes.get(route_id)
            si = stop_index.get(v.stop_id) if v.stop_id else None
            out.append(
                {
                    "id": vid,
                    "trip_id": v.trip.trip_id or None,
                    "stop_id": v.stop_id or None,
                    "route_id": route_id,
                    "type": info.type if info else None,
                    "lat": lat,
                    "lon": lon,
                    "bearing": bearing,
                    "heading": None if hd is None else round(hd, 1),
                    "speed_kmh": round(v.position.speed) if v.position.HasField("speed") else None,
                    "next_stop": self.tt.stop_names[si] if si is not None else None,
                    "occupancy": OCCUPANCY.get(v.occupancy_status) if v.HasField("occupancy_status") else None,
                    "ts": int(v.timestamp),
                }
            )
        self._last_pos = last
        return out

    def _parse_alerts(self, msg: pb.FeedMessage) -> list[dict]:
        out = []
        for ent in msg.entity:
            if not ent.HasField("alert"):
                continue
            a = ent.alert
            out.append(
                {
                    "id": ent.id,
                    "route_ids": sorted({e.route_id for e in a.informed_entity if e.route_id}),
                    "stop_ids": sorted({e.stop_id for e in a.informed_entity if e.stop_id}),
                    "cause": pb.Alert.Cause.Name(a.cause),
                    "effect": pb.Alert.Effect.Name(a.effect),
                    "header": _pick_text(a.header_text),
                    "description": _pick_text(a.description_text),
                    "start": a.active_period[0].start if a.active_period else None,
                    "end": a.active_period[0].end if a.active_period else None,
                }
            )
        return out
