"""Fair meeting stop for two people: minimise the longer journey, then the sum."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

import numpy as np

from meetup.raptor import INF, Delays, Leg, Result, earliest_arrival, latest_departure
from meetup.timetable import Timetable
from meetup.walk import haversine_m, nearby_stops

MAX_HORIZON_S = 7200  # no-deadline mode: ignore meetings more than 2 h after `now`
MIN_SEPARATION_M = 300  # alternatives must be at least this far apart
DEADLINE_SHORTLIST = 30  # candidates that get an exact reverse search in deadline mode


class NoStopNearby(Exception):
    def __init__(self, who: Literal["a", "b"]):
        super().__init__(f"no stop near origin {who}")
        self.who = who


@dataclass
class Plan:
    leave_at: int
    arrive_at: int
    legs: list[Leg]  # first leg is the walk from the origin (from_stop=None)


@dataclass
class Suggestion:
    stop: int  # platform-level stop index
    name: str
    lat: float
    lon: float
    a: Plan
    b: Plan
    worst_s: int
    total_s: int
    meet_at: int


def _rank_key(worst: int, total: int) -> tuple[int, int]:
    return (worst, total)


def _place(tt: Timetable, stop: int) -> int:
    p = int(tt.parent[stop])
    return p if p >= 0 else stop


def _plan(tt: Timetable, near: list[tuple[int, int]], rev: Result, meet_at: int) -> Plan | None:
    """Latest departure from the origin that still reaches the target of ``rev`` by ``meet_at``."""
    best_dep, best_s, best_w = None, None, 0
    for s, w in near:
        v = int(rev.best[s])
        if v == -INF:
            continue
        if best_dep is None or v - w > best_dep:
            best_dep, best_s, best_w = v - w, s, w
    if best_dep is None:
        return None
    walk = Leg("walk", None, best_s, best_dep, best_dep + best_w, None, None)
    legs = [walk] + rev.journey(best_s)
    return Plan(leave_at=best_dep, arrive_at=legs[-1].arr, legs=legs)


def _suggestion(tt, stop, a: Plan, b: Plan, worst, total, meet_at) -> Suggestion:
    p = _place(tt, stop)
    return Suggestion(
        stop=stop, name=tt.stop_names[p], lat=float(tt.stop_lat[p]), lon=float(tt.stop_lon[p]),
        a=a, b=b, worst_s=int(worst), total_s=int(total), meet_at=int(meet_at),
    )


def pick_meeting(
    tt: Timetable,
    a: tuple[float, float],
    b: tuple[float, float],
    now: int,
    deadline: int | None = None,
    k: int = 3,
    delays: Delays | None = None,
) -> list[Suggestion]:
    """Up to ``k`` meeting places (distinct parent stations), fairest first.

    No deadline: both leave their origin at ``now``; a place scores
    worst = max(arrA, arrB) - now, total = sum of the two travel times, ranked by (worst, total).
    The meeting time is max(arrA, arrB); each person's Plan is then the LATEST departure
    that still makes it, so the earlier arriver does not wait at the stop.

    Deadline: everyone must be there by ``deadline``. Exact scoring needs one reverse search per
    candidate, so candidates are pruned first: a forward search at ``now`` keeps places both can
    reach by the deadline, and only the 30 best by forward worst arrival get an exact
    ``latest_departure``. Those are scored worst = max(deadline - depA, deadline - depB),
    total = the sum; meet_at = deadline. A place outside the forward top 30 is never considered.

    Raises NoStopNearby for an origin with no stop within walking range (a checked first).
    Returns [] when no place is reachable by both (no deadline: within MAX_HORIZON_S of ``now``).
    Alternatives are at least MIN_SEPARATION_M apart; plans leaving before ``now`` are skipped.
    """
    near_a = nearby_stops(tt, *a)
    if not near_a:
        raise NoStopNearby("a")
    near_b = nearby_stops(tt, *b)
    if not near_b:
        raise NoStopNearby("b")

    arr_a = earliest_arrival(tt, near_a, now, delays=delays).best.astype(np.int64)
    arr_b = earliest_arrival(tt, near_b, now, delays=delays).best.astype(np.int64)
    ok = (arr_a < INF) & (arr_b < INF)
    if deadline is not None:
        ok &= (arr_a <= deadline) & (arr_b <= deadline)
    idx = np.flatnonzero(ok)
    if idx.size == 0:
        return []

    # best platform per collapsed place, by forward (worst, total)
    best_of: dict[int, tuple[tuple[int, int, int], int]] = {}
    for s in idx.tolist():
        wa, wb = int(arr_a[s]) - now, int(arr_b[s]) - now
        key = (*_rank_key(max(wa, wb), wa + wb), s)
        p = _place(tt, s)
        if p not in best_of or key < best_of[p][0]:
            best_of[p] = (key, s)
    cands = sorted(best_of.values())

    out: list[tuple[tuple[int, int], Suggestion]] = []

    def far_enough(sg: Suggestion, chosen: list[Suggestion]) -> bool:
        return all(haversine_m(sg.lat, sg.lon, c.lat, c.lon) >= MIN_SEPARATION_M for c in chosen)

    if deadline is None:
        chosen: list[Suggestion] = []
        for key, s in cands:
            if len(chosen) >= k:
                break
            meet_at = max(int(arr_a[s]), int(arr_b[s]))
            if meet_at - now > MAX_HORIZON_S:
                continue  # e.g. waiting for the first morning trip: no connection tonight
            sg0 = _suggestion(tt, s, None, None, key[0], key[1], meet_at)
            if not far_enough(sg0, chosen):
                continue
            rev = latest_departure(tt, [(s, 0)], meet_at, delays=delays)
            pa, pb = _plan(tt, near_a, rev, meet_at), _plan(tt, near_b, rev, meet_at)
            if pa is None or pb is None or pa.leave_at < now or pb.leave_at < now:
                continue
            sg0.a, sg0.b = pa, pb
            chosen.append(sg0)
        return chosen

    for _, s in cands[:DEADLINE_SHORTLIST]:
        rev = latest_departure(tt, [(s, 0)], deadline, delays=delays)
        pa, pb = _plan(tt, near_a, rev, deadline), _plan(tt, near_b, rev, deadline)
        if pa is None or pb is None or pa.leave_at < now or pb.leave_at < now:
            continue
        ta, tb = deadline - pa.leave_at, deadline - pb.leave_at
        key = _rank_key(max(ta, tb), ta + tb)
        out.append((key, _suggestion(tt, s, pa, pb, key[0], key[1], deadline)))
    out.sort(key=lambda x: (x[0], x[1].stop))
    chosen = []
    for _, sg in out:
        if len(chosen) >= k:
            break
        if far_enough(sg, chosen):
            chosen.append(sg)
    return chosen


def plans_to(
    tt: Timetable,
    a: tuple[float, float],
    b: tuple[float, float],
    stop: int,
    now: int,
    deadline: int | None = None,
    delays: Delays | None = None,
) -> Suggestion | None:
    """Both journeys to one fixed (already chosen) platform ``stop``, scored like ``pick_meeting``.

    No deadline: meet_at = the later of the two earliest arrivals at ``stop``; each Plan is the
    latest departure that still makes it. Deadline: meet_at = ``deadline``.
    Raises NoStopNearby (a checked first). Returns None when either person cannot get there
    (no deadline: not within MAX_HORIZON_S of ``now``) or a plan would leave before ``now``.
    """
    near_a = nearby_stops(tt, *a)
    if not near_a:
        raise NoStopNearby("a")
    near_b = nearby_stops(tt, *b)
    if not near_b:
        raise NoStopNearby("b")

    if deadline is None:
        ta = int(earliest_arrival(tt, near_a, now, delays=delays).best[stop])
        tb = int(earliest_arrival(tt, near_b, now, delays=delays).best[stop])
        if ta == INF or tb == INF:
            return None
        meet_at = max(ta, tb)
        if meet_at - now > MAX_HORIZON_S:
            return None
    else:
        meet_at = deadline
    rev = latest_departure(tt, [(stop, 0)], meet_at, delays=delays)
    pa, pb = _plan(tt, near_a, rev, meet_at), _plan(tt, near_b, rev, meet_at)
    if pa is None or pb is None or pa.leave_at < now or pb.leave_at < now:
        return None
    if deadline is None:
        wa, wb = ta - now, tb - now
    else:
        wa, wb = deadline - pa.leave_at, deadline - pb.leave_at
    key = _rank_key(max(wa, wb), wa + wb)
    return _suggestion(tt, stop, pa, pb, key[0], key[1], meet_at)
