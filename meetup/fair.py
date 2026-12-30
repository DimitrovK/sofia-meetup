"""Fair meeting place for two people: minimise the longer journey, then the sum.

A meeting place is a ``Target``: a point (an OSM venue, a landmark) reached through its ``access``
stops plus a final walk, or a transit station (v1 behaviour: meet at one of its platforms).
"""
from __future__ import annotations

import threading
import weakref
from dataclasses import dataclass
from typing import TYPE_CHECKING, Callable, Literal

import numpy as np

from meetup.raptor import INF, Delays, Leg, Result, earliest_arrival, latest_departure
from meetup.timetable import Timetable
from meetup.walk import DETOUR_FACTOR, WALK_SPEED_KMH, haversine_m, nearby_stops

if TYPE_CHECKING:
    from meetup.places import PlaceIndex

MAX_HORIZON_S = 7200  # no-deadline mode: ignore meetings more than 2 h after `now`
MIN_SEPARATION_M = 300  # station alternatives must be at least this far apart
VENUE_SEPARATION_M = 150  # point-place alternatives (venues are denser than stations)
DEADLINE_SHORTLIST = 30  # candidates that get an exact reverse search in deadline mode
# Walk straight from the origin to a point target only up to this straight-line distance: the
# origin walking radius (800 m, ``nearby_stops``) + the place access radius (500 m). The longest
# walk-only path through a stop is then never longer than the direct walk that replaces it.
DIRECT_WALK_MAX_M = 1300
# Margins against the timetable, measured 2026-12-28/29 against 19,665 GPS departures (lab/schedule_adherence.py):
# 23 % of departures left before their scheduled time (0.4 % more than 2 min before), and vehicles ran a median 53 s
# late, more towards the end of a trip. A plan that rides therefore has you at the first stop BOARD_EARLY_S before the
# scheduled departure and its last vehicle due ARRIVE_EARLY_S before the meeting time (both through ``first_slack``
# in the router). A walk-only plan needs neither.
BOARD_EARLY_S = 120
ARRIVE_EARLY_S = 180


class NoStopNearby(Exception):
    def __init__(self, who: Literal["a", "b"]):
        super().__init__(f"no stop near origin {who}")
        self.who = who


@dataclass
class Target:
    """A meeting place. ``access``: (stop idx, walk s) from the stop to the place.

    Station targets (``stop`` set to the collapsed station's stop idx, ``cat`` "station") keep the
    v1 rule: both people meet at the same platform, the best one; access walks are 0 and there is
    no final walk leg and no direct walk (the origin walk to the stop already covers it).
    Point targets (``stop`` None): each person reaches the place on their own way, through any access
    stop plus a final walk, or by walking there directly (up to ``DIRECT_WALK_MAX_M``).
    """

    id: str
    name: str
    cat: str
    lat: float
    lon: float
    access: list[tuple[int, int]]
    stop: int | None = None


@dataclass
class Plan:
    leave_at: int
    arrive_at: int
    # first leg is the walk from the origin (from_stop=None); a point target's plan ends with a walk
    # from the last stop to the place (to_stop=None), or is a single direct walk (both None)
    legs: list[Leg]


@dataclass
class Suggestion:
    stop: int | None  # stations: platform-level stop index (where both meet); point places: None
    name: str
    lat: float
    lon: float
    a: Plan | None  # None only for a fixed place: that person can no longer make it by meet_at
    b: Plan | None
    worst_s: int
    total_s: int
    meet_at: int
    id: str = ""  # Target.id: "stop:<stop_id>" for stations, the OSM id for places
    cat: str = "station"
    frozen: tuple[str, ...] = ()  # sides whose plan was kept because its leave time has passed


def _rank_key(worst: int, total: int) -> tuple[int, int]:
    return (worst, total)


def _place(tt: Timetable, stop: int) -> int:
    p = int(tt.parent[stop])
    return p if p >= 0 else stop


# --- targets -----------------------------------------------------------------------------------

def _station_target(tt: Timetable, p: int, platforms: list[int]) -> Target:
    return Target(
        id=f"stop:{tt.stop_ids[p]}", name=tt.stop_names[p], cat="station",
        lat=float(tt.stop_lat[p]), lon=float(tt.stop_lon[p]),
        access=[(s, 0) for s in platforms], stop=p,
    )


def station_targets(tt: Timetable) -> list[Target]:
    """v1 meeting places: one per collapsed station (parent, or a stop without one), ordered by its
    stop index; access = its boardable platforms with walk 0. Cached per timetable; do not mutate."""
    return _station_cache(tt)[0]


def station_target(tt: Timetable, stop: int) -> Target | None:
    """The station target a stop (platform or parent) belongs to; None if nothing there is boardable."""
    targets, by_place, _ = _station_cache(tt)
    i = by_place.get(_place(tt, stop))
    return None if i is None else targets[i]


def place_targets(index: PlaceIndex, mask: np.ndarray) -> list[Target]:
    """Point targets for the places selected by ``mask`` (e.g. ``index.venue_mask("coffee")``)."""
    out = []
    for i in np.flatnonzero(mask).tolist():
        p = index.places[i]
        out.append(Target(id=p.id, name=p.name, cat=p.cat, lat=float(p.lat), lon=float(p.lon),
                          access=index.access[i], stop=None))
    return out


def _fixed_platform_target(tt: Timetable, stop: int) -> Target:
    """v1 ``plans_to(stop)``: exactly that platform, named after its station."""
    return _station_target(tt, _place(tt, stop), [stop])


# --- scoring units -----------------------------------------------------------------------------

@dataclass
class _Units:
    """Flat scoring layout. A unit is one way of meeting at a target: a platform of a station target,
    or a whole point target. Rows are (unit, stop, walk) sorted by unit."""

    targets: list[Target]
    unit_target: np.ndarray  # int64, per unit
    unit_tie: np.ndarray  # int64, per unit: platform idx (stations) or target position (points)
    unit_access: list[list[tuple[int, int]]]
    row_stop: np.ndarray  # int64
    row_walk: np.ndarray  # int64
    starts: np.ndarray  # int64, first row of each non-empty unit
    nonempty: np.ndarray  # bool, per unit
    point: np.ndarray  # bool, per unit: direct walk allowed / final walk leg
    lat: np.ndarray  # float64, per unit (the target's coordinate)
    lon: np.ndarray


def _build_units(targets: list[Target]) -> _Units:
    ut, tie, acc, pt, lat, lon, lens = [], [], [], [], [], [], []
    stops: list[int] = []
    walks: list[int] = []
    for ti, t in enumerate(targets):
        if t.stop is not None:  # station: one unit per platform
            for s, w in t.access:
                ut.append(ti), tie.append(s), acc.append([(s, w)]), pt.append(False)
                lat.append(t.lat), lon.append(t.lon), lens.append(1)
                stops.append(s), walks.append(w)
        else:
            ut.append(ti), tie.append(ti), acc.append(t.access), pt.append(True)
            lat.append(t.lat), lon.append(t.lon), lens.append(len(t.access))
            for s, w in t.access:
                stops.append(s), walks.append(w)
    lens_a = np.array(lens, dtype=np.int64)
    offs = np.concatenate(([0], np.cumsum(lens_a)[:-1])) if lens else np.zeros(0, dtype=np.int64)
    nonempty = lens_a > 0
    return _Units(
        targets=targets,
        unit_target=np.array(ut, dtype=np.int64), unit_tie=np.array(tie, dtype=np.int64),
        unit_access=acc,
        row_stop=np.array(stops, dtype=np.int64), row_walk=np.array(walks, dtype=np.int64),
        starts=offs[nonempty].astype(np.int64), nonempty=nonempty,
        point=np.array(pt, dtype=bool),
        lat=np.array(lat, dtype=np.float64), lon=np.array(lon, dtype=np.float64),
    )


_cache_lock = threading.Lock()
_stations: dict[int, tuple[weakref.ref, list[Target], dict[int, int], _Units]] = {}


def _station_cache(tt: Timetable) -> tuple[list[Target], dict[int, int], _Units]:
    with _cache_lock:
        hit = _stations.get(id(tt))
        if hit is not None and hit[0]() is tt:
            return hit[1], hit[2], hit[3]
    groups: dict[int, list[int]] = {}
    for s, pats in enumerate(tt.stop_patterns):
        if pats:
            groups.setdefault(_place(tt, s), []).append(s)
    targets = [_station_target(tt, p, groups[p]) for p in sorted(groups)]
    by_place = {t.stop: i for i, t in enumerate(targets)}
    units = _build_units(targets)
    key = id(tt)
    with _cache_lock:
        _stations[key] = (weakref.ref(tt, lambda _: _stations.pop(key, None)), targets, by_place, units)
    return targets, by_place, units


def _direct_walk(origin: tuple[float, float], lat: np.ndarray, lon: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """(walk seconds, allowed) from ``origin`` straight to each point; same rounding as ``walk_seconds``."""
    d = np.atleast_1d(haversine_m(origin[0], origin[1], lat, lon))
    secs = np.rint(d * DETOUR_FACTOR / (WALK_SPEED_KMH * 1000 / 3600)).astype(np.int64)
    return secs, d <= DIRECT_WALK_MAX_M


def _unit_arrivals(
    u: _Units, best: np.ndarray, origin: tuple[float, float], now: int, rode: np.ndarray | None = None
) -> tuple[np.ndarray, np.ndarray]:
    """Earliest arrival at each unit (INF if unreachable) and the direct-walk seconds (-1 if not allowed).

    arrival = min(direct walk, min over the unit's rows of arr[stop] + walk (+ ARRIVE_EARLY_S when ``rode[stop]``)):
    a journey that rides counts as arriving when its margin is used up, as the reverse searches in ``_plans`` do."""
    n = len(u.unit_target)
    arr = np.full(n, INF, dtype=np.int64)
    if len(u.row_stop):
        at = best.astype(np.int64)[u.row_stop]
        pad = np.where(rode[u.row_stop], ARRIVE_EARLY_S, 0) if rode is not None else 0
        vals = np.where(at >= INF, INF, at + u.row_walk + pad)
        arr[u.nonempty] = np.minimum.reduceat(vals, u.starts)
    direct = np.full(n, -1, dtype=np.int64)
    if u.point.any():
        pi = np.flatnonzero(u.point)
        secs, ok = _direct_walk(origin, u.lat[pi], u.lon[pi])
        direct[pi[ok]] = secs[ok]
        arr[pi[ok]] = np.minimum(arr[pi[ok]], now + secs[ok])
    return arr, direct


def _best_unit_per_target(u: _Units, units: np.ndarray, worst: np.ndarray, total: np.ndarray) -> np.ndarray:
    """Of ``units`` (with their keys), keep the best per target; return them sorted by (worst, total, tie)."""
    if units.size == 0:
        return units
    tie = u.unit_tie[units]
    order = np.lexsort((tie, total, worst, u.unit_target[units]))
    first = np.unique(u.unit_target[units][order], return_index=True)[1]
    keep = order[first]
    keep = keep[np.lexsort((tie[keep], total[keep], worst[keep]))]
    return units[keep]


# --- plans -------------------------------------------------------------------------------------

def _plan(
    tt: Timetable,
    near: list[tuple[int, int]],
    rev: Result | None,
    meet_at: int,
    egress: dict[int, int] | None = None,
    direct_s: int = -1,
) -> Plan | None:
    """Latest departure from the origin that still reaches the target of ``rev`` by ``meet_at``.

    ``egress`` (point targets): stop -> walk seconds to the place; adds the final walk leg.
    ``direct_s`` >= 0: walking straight there is allowed and wins when it leaves at least as late.
    """
    transit = None
    if rev is not None:
        best_dep, best_s, best_w = None, None, 0
        rode = rev.rode
        for s, w in near:
            v = int(rev.best[s])
            if v == -INF:
                continue
            dep = v - w - (BOARD_EARLY_S if rode[s] else 0)
            if best_dep is None or dep > best_dep:
                best_dep, best_s, best_w = dep, s, w
        if best_dep is not None:
            walk = Leg("walk", None, best_s, best_dep, best_dep + best_w, None, None)
            legs = [walk] + rev.journey(best_s)
            if egress is not None:
                end, at = legs[-1].to_stop, legs[-1].arr
                legs.append(Leg("walk", end, None, at, at + egress[end], None, None))
            legs = _pack_walks(legs, BOARD_EARLY_S if rode[best_s] else 0)
            transit = Plan(leave_at=legs[0].dep, arrive_at=legs[-1].arr, legs=legs)
    if direct_s >= 0:
        leave = meet_at - direct_s
        if transit is None or leave >= transit.leave_at:
            return Plan(leave_at=leave, arrive_at=meet_at, legs=[Leg("walk", None, None, leave, meet_at, None, None)])
    return transit


def _pack_walks(legs: list[Leg], board_early: int) -> list[Leg]:
    """Re-time the walks around the rides: those before the first ride end ``board_early`` before it leaves (you
    wait at the stop you board at), those after the last ride start when you get off (you wait at the place, not
    on the way). The reverse search places them at its labels, which can leave the slack anywhere along the walk.
    The origin leave time is unchanged, as the walks before the first ride keep their total length."""
    rides = [i for i, leg in enumerate(legs) if leg.kind == "ride"]
    if not rides:
        return legs
    out = list(legs)
    t = out[rides[0]].dep - board_early
    for i in range(rides[0] - 1, -1, -1):
        d = out[i].arr - out[i].dep
        out[i] = Leg(out[i].kind, out[i].from_stop, out[i].to_stop, t - d, t, out[i].route_id, out[i].trip_idx)
        t -= d
    t = out[rides[-1]].arr
    for i in range(rides[-1] + 1, len(out)):
        d = out[i].arr - out[i].dep
        out[i] = Leg(out[i].kind, out[i].from_stop, out[i].to_stop, t, t + d, out[i].route_id, out[i].trip_idx)
        t += d
    return out


def _plans(tt, u: _Units, unit: int, near_a, near_b, meet_at, dir_a: int, dir_b: int, delays):
    """Both plans to ``unit`` for ``meet_at`` (one reverse search over the unit's access stops)."""
    access = u.unit_access[unit]
    point = bool(u.point[unit])
    egress = dict(access) if point else None
    rev = latest_departure(tt, access, meet_at, delays=delays, first_slack=ARRIVE_EARLY_S) if access else None
    return (_plan(tt, near_a, rev, meet_at, egress, dir_a), _plan(tt, near_b, rev, meet_at, egress, dir_b))


def _unit_direct(u: _Units, unit: int, origin: tuple[float, float]) -> int:
    """Direct-walk seconds from ``origin`` to ``unit``, -1 when not allowed (station or too far)."""
    if not u.point[unit]:
        return -1
    secs, ok = _direct_walk(origin, u.lat[unit:unit + 1], u.lon[unit:unit + 1])
    return int(secs[0]) if ok[0] else -1


def _suggestion(tt: Timetable, u: _Units, unit: int, a: Plan | None, b: Plan | None, worst, total, meet_at) -> Suggestion:
    t = u.targets[int(u.unit_target[unit])]
    return Suggestion(
        stop=int(u.unit_tie[unit]) if t.stop is not None else None,
        name=t.name, lat=t.lat, lon=t.lon,
        a=a, b=b, worst_s=int(worst), total_s=int(total), meet_at=int(meet_at), id=t.id, cat=t.cat,
    )


def _origins(tt: Timetable, a, b) -> tuple[list[tuple[int, int]], list[tuple[int, int]]]:
    near_a = nearby_stops(tt, *a)
    if not near_a:
        raise NoStopNearby("a")
    near_b = nearby_stops(tt, *b)
    if not near_b:
        raise NoStopNearby("b")
    return near_a, near_b


# --- public API --------------------------------------------------------------------------------

def pick_meeting(
    tt: Timetable,
    a: tuple[float, float],
    b: tuple[float, float],
    now: int,
    deadline: int | None = None,
    k: int = 3,
    delays: Delays | None = None,
    targets: list[Target] | None = None,
    separation_m: float | None = None,
    keep: Callable[[Target, int], bool] | None = None,
) -> list[Suggestion]:
    """Up to ``k`` meeting places among ``targets`` (default: all stations), fairest first.

    ``keep(target, meet_at)``: False drops that candidate at that meeting time (e.g. a venue closed
    then); it is asked only about reachable candidates, before alternatives are spaced out.

    No deadline: both leave their origin at ``now``; a place scores
    worst = max(arrA, arrB) - now, total = sum of the two travel times, ranked by (worst, total).
    The meeting time is max(arrA, arrB); each person's Plan is then the LATEST departure
    that still makes it, so the earlier arriver does not wait at the place.

    Arrival at a point target = min(direct walk from the origin (<= DIRECT_WALK_MAX_M),
    min over its access stops of (earliest arrival at the stop + walk)). Stations: both at the same
    platform, the best by (worst, total, platform idx) (v1).

    Deadline: everyone must be there by ``deadline``. Exact scoring needs one reverse search per
    candidate, so candidates are pruned first: a forward search at ``now`` keeps places both can
    reach by the deadline, and only the 30 best by forward worst arrival get an exact
    ``latest_departure``. Those are scored worst = max(deadline - depA, deadline - depB),
    total = the sum; meet_at = deadline. A place outside the forward top 30 is never considered.

    Raises NoStopNearby for an origin with no stop within walking range (a checked first).
    Returns [] when no place is reachable by both (no deadline: within MAX_HORIZON_S of ``now``).
    Alternatives are at least ``separation_m`` apart (default MIN_SEPARATION_M for station targets,
    VENUE_SEPARATION_M otherwise); plans leaving before ``now`` are skipped.
    """
    near_a, near_b = _origins(tt, a, b)
    if targets is None:
        u = _station_cache(tt)[2]
    else:
        u = _build_units(targets)
    if separation_m is None:
        stations_only = targets is None or all(t.stop is not None for t in targets)
        separation_m = MIN_SEPARATION_M if stations_only else VENUE_SEPARATION_M

    fa = earliest_arrival(tt, near_a, now, delays=delays, first_slack=BOARD_EARLY_S)
    fb = earliest_arrival(tt, near_b, now, delays=delays, first_slack=BOARD_EARLY_S)
    arr_a, dir_a = _unit_arrivals(u, fa.best, a, now, fa.rode)
    arr_b, dir_b = _unit_arrivals(u, fb.best, b, now, fb.rode)
    ok = (arr_a < INF) & (arr_b < INF)
    if deadline is not None:
        ok &= (arr_a <= deadline) & (arr_b <= deadline)
    units = np.flatnonzero(ok)
    if units.size == 0:
        return []
    wa, wb = arr_a[units] - now, arr_b[units] - now
    cands = _best_unit_per_target(u, units, np.maximum(wa, wb), wa + wb).tolist()

    def far_enough(sg: Suggestion, chosen: list[Suggestion]) -> bool:
        return all(haversine_m(sg.lat, sg.lon, c.lat, c.lon) >= separation_m for c in chosen)

    if deadline is None:
        chosen: list[Suggestion] = []
        for un in cands:
            if len(chosen) >= k:
                break
            ta, tb = int(arr_a[un]), int(arr_b[un])
            meet_at = max(ta, tb)
            if meet_at - now > MAX_HORIZON_S:
                break  # candidates are sorted by worst = meet_at - now: none of the rest fits either
            if keep is not None and not keep(u.targets[int(u.unit_target[un])], meet_at):
                continue
            sg0 = _suggestion(tt, u, un, None, None, *_rank_key(meet_at - now, ta + tb - 2 * now), meet_at)
            if not far_enough(sg0, chosen):
                continue
            pa, pb = _plans(tt, u, un, near_a, near_b, meet_at, int(dir_a[un]), int(dir_b[un]), delays)
            if pa is None or pb is None or pa.leave_at < now or pb.leave_at < now:
                continue
            sg0.a, sg0.b = pa, pb
            chosen.append(sg0)
        return chosen

    if keep is not None:  # before the shortlist, so dropped places do not take its slots
        cands = [un for un in cands if keep(u.targets[int(u.unit_target[un])], deadline)]
    out: list[tuple[tuple[int, int], int, Suggestion]] = []
    for un in cands[:DEADLINE_SHORTLIST]:
        pa, pb = _plans(tt, u, un, near_a, near_b, deadline, int(dir_a[un]), int(dir_b[un]), delays)
        if pa is None or pb is None or pa.leave_at < now or pb.leave_at < now:
            continue
        ta, tb = deadline - pa.leave_at, deadline - pb.leave_at
        key = _rank_key(max(ta, tb), ta + tb)
        out.append((key, int(u.unit_tie[un]), _suggestion(tt, u, un, pa, pb, key[0], key[1], deadline)))
    out.sort(key=lambda x: (x[0], x[1]))
    chosen = []
    for _, _, sg in out:
        if len(chosen) >= k:
            break
        if far_enough(sg, chosen):
            chosen.append(sg)
    return chosen


def plans_to(
    tt: Timetable,
    a: tuple[float, float],
    b: tuple[float, float],
    target: Target | int,
    now: int,
    deadline: int | None = None,
    delays: Delays | None = None,
) -> Suggestion | None:
    """Both journeys to one fixed (already chosen) ``target``, scored like ``pick_meeting``.

    ``target`` may be a platform stop index (v1 compatibility: exactly that platform). A station
    target with several platforms meets at the best one, as ``pick_meeting`` does.
    No deadline: meet_at = the later of the two earliest arrivals; each Plan is the
    latest departure that still makes it. Deadline: meet_at = ``deadline``.
    Raises NoStopNearby (a checked first). Returns None when either person cannot get there
    (no deadline: not within MAX_HORIZON_S of ``now``) or a plan would leave before ``now``.
    """
    if not isinstance(target, Target):
        target = _fixed_platform_target(tt, int(target))
    near_a, near_b = _origins(tt, a, b)
    u = _build_units([target])
    n = len(u.unit_target)
    if n == 0:
        return None

    if deadline is None:
        fa = earliest_arrival(tt, near_a, now, delays=delays, first_slack=BOARD_EARLY_S)
        fb = earliest_arrival(tt, near_b, now, delays=delays, first_slack=BOARD_EARLY_S)
        arr_a, dir_a = _unit_arrivals(u, fa.best, a, now, fa.rode)
        arr_b, dir_b = _unit_arrivals(u, fb.best, b, now, fb.rode)
        units = np.flatnonzero((arr_a < INF) & (arr_b < INF))
        if units.size == 0:
            return None
        wa, wb = arr_a[units] - now, arr_b[units] - now
        un = int(_best_unit_per_target(u, units, np.maximum(wa, wb), wa + wb)[0])
        ta, tb = int(arr_a[un]), int(arr_b[un])
        meet_at = max(ta, tb)
        if meet_at - now > MAX_HORIZON_S:
            return None
        pa, pb = _plans(tt, u, un, near_a, near_b, meet_at, int(dir_a[un]), int(dir_b[un]), delays)
        if pa is None or pb is None or pa.leave_at < now or pb.leave_at < now:
            return None
        key = _rank_key(meet_at - now, ta + tb - 2 * now)
        return _suggestion(tt, u, un, pa, pb, key[0], key[1], meet_at)

    # deadline: every platform (one for a point target) gets an exact reverse search; best one wins
    best = None
    for un in range(n):
        dir_a, dir_b = _unit_direct(u, un, a), _unit_direct(u, un, b)
        pa, pb = _plans(tt, u, un, near_a, near_b, deadline, dir_a, dir_b, delays)
        if pa is None or pb is None or pa.leave_at < now or pb.leave_at < now:
            continue
        ta, tb = deadline - pa.leave_at, deadline - pb.leave_at
        key = (*_rank_key(max(ta, tb), ta + tb), int(u.unit_tie[un]))
        if best is None or key < best[0]:
            best = (key, _suggestion(tt, u, un, pa, pb, key[0], key[1], deadline))
    return None if best is None else best[1]


def plans_at(
    tt: Timetable,
    target: Target,
    meet_at: int,
    origins: dict[str, tuple[float, float]],
    delays: Delays | None = None,
    platform: int | None = None,
    now: int | None = None,
) -> tuple[int | None, dict[str, Plan | None]]:
    """Each person's own plan to a fixed ``target`` at a fixed (locked) ``meet_at``.

    Unlike ``plans_to`` one person's plan never depends on the other's: a person who cannot make it gets
    None and the other keeps theirs. ``origins``: side -> origin of the people to plan for (a person
    whose plan is kept is left out). Each plan is the latest departure that still arrives by ``meet_at``;
    with ``now`` given, a plan that would have to leave before ``now`` counts as None.
    Station targets meet at one platform: ``platform`` when given (the kept plan's), else the best one by
    (most plans found, worst, total, platform idx).
    Returns (platform stop idx for a station target, None for a point target; {side: Plan | None}).
    Raises NoStopNearby for an origin with no stop within walking range.
    """
    near = {}
    for side, o in origins.items():
        n = nearby_stops(tt, *o)
        if not n:
            raise NoStopNearby(side)  # type: ignore[arg-type]
        near[side] = n
    if platform is not None and target.stop is not None:
        target = _station_target(tt, target.stop, [platform])
    u = _build_units([target])
    best = None
    for un in range(len(u.unit_target)):
        access = u.unit_access[un]
        egress = dict(access) if u.point[un] else None
        rev = latest_departure(tt, access, meet_at, delays=delays, first_slack=ARRIVE_EARLY_S) if access and origins else None
        plans: dict[str, Plan | None] = {}
        for side, o in origins.items():
            p = _plan(tt, near[side], rev, meet_at, egress, _unit_direct(u, un, o))
            plans[side] = None if p is None or (now is not None and p.leave_at < now) else p
        got = [meet_at - p.leave_at for p in plans.values() if p is not None]
        key = (-len(got), max(got, default=0), sum(got), int(u.unit_tie[un]))
        if best is None or key < best[0]:
            best = (key, un, plans)
    if best is None:
        return None, {side: None for side in origins}
    stop = int(u.unit_tie[best[1]]) if target.stop is not None else None
    return stop, best[2]
