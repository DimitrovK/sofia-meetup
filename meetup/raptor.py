"""Round-based public transit routing (RAPTOR; Delling, Pajor, Werneck 2012).

``earliest_arrival`` is the textbook one-to-all forward search. ``latest_departure``
is the same search run on a mirrored timetable: every pattern is reversed (stops
and trips), times are negated and arrivals swap with departures, footpaths are
inverted. "Latest departure from s that still reaches a target by the deadline"
then becomes "earliest (negated) arrival at s", so both directions share one core.

Rules both directions follow:
  * round k rides at most k trips; ``max_rounds=5`` means up to 5 trips.
  * after the access walk (round 0) and after every round of rides, one footpath
    hop is relaxed; footpaths never chain.
  * changing between two trips at the same stop takes 0 s.
  * ``delays(trip_idx, stop_pos)`` (seconds, may be negative, clamped to
    +-``MAX_DELAY``) shifts that trip's arrival and departure at that position of
    its pattern. The search then runs on a delayed copy of the timetable whose
    patterns are re-split so trips never overtake, which keeps it exact. The copy
    is memoised per (timetable, delays object) for the last ``_DELAYED_KEEP``
    delays objects, so pass the same callable for queries on one feed snapshot.
"""
from __future__ import annotations

import threading
import weakref
from bisect import bisect_left
from collections import OrderedDict
from dataclasses import dataclass, field
from typing import Callable, Literal

import numpy as np

from meetup.timetable import Pattern, Timetable, _split_non_overtaking

INF = 2**31 - 1
MAX_DELAY = 3600
_DELAYED_KEEP = 2

Delays = Callable[[int, int], int]

_SRC = ("src",)


@dataclass
class Leg:
    kind: Literal["walk", "ride"]
    from_stop: int | None
    to_stop: int | None  # None: final walk to a point place (meetup.fair)
    dep: int
    arr: int
    route_id: str | None
    trip_idx: int | None


@dataclass
class _Side:
    """One direction of a timetable, laid out as Python lists for fast scanning."""

    stops: list[list[int]]  # per pattern
    trips: list[list[int]]  # per pattern, row -> global trip idx
    dep: list[list[list[int]]]  # per pattern, [pos][row], ascending in row
    arr: list[list[list[int]]]
    stop_patterns: list[list[tuple[int, int]]]
    footpaths: list[list[tuple[int, int]]]


@dataclass
class _Entry:
    tt_ref: weakref.ref
    patterns: list[Pattern]
    sides: dict  # reverse(bool) -> _Side
    delays: Delays | None = None  # held so its id() stays unique while cached
    inv_fp: list | None = None  # inverted footpaths (plain entry only)


_lock = threading.Lock()
_plain: dict[int, _Entry] = {}
_delayed: OrderedDict[tuple[int, int], _Entry] = OrderedDict()


def _side(tt: Timetable, reverse: bool, delays: Delays | None) -> _Side:
    with _lock:
        base = _plain.get(id(tt))
        if base is None or base.tt_ref() is not tt:
            base = _Entry(weakref.ref(tt, lambda _, k=id(tt): _plain.pop(k, None)), tt.patterns, {})
            _plain[id(tt)] = base
        entry = base
        if delays is not None:
            key = (id(tt), id(delays))
            entry = _delayed.get(key)
            if entry is None or entry.tt_ref() is not tt or entry.delays is not delays:
                entry = _Entry(base.tt_ref, _delayed_patterns(tt, delays), {}, delays)
                _delayed[key] = entry
                while len(_delayed) > _DELAYED_KEEP:
                    _delayed.popitem(last=False)
            _delayed.move_to_end(key)
        if reverse not in entry.sides:
            if reverse and base.inv_fp is None:
                base.inv_fp = _invert_footpaths(tt.footpaths)
            fps = base.inv_fp if reverse else tt.footpaths
            entry.sides[reverse] = _build_side(entry.patterns, fps, len(tt.stop_ids), reverse)
        return entry.sides[reverse]


def _delayed_patterns(tt: Timetable, delays: Delays) -> list[Pattern]:
    """Patterns with delays applied, re-split so trips never overtake."""
    out = []
    for p in tt.patterns:
        n_stops = len(p.stops)
        shift = np.array(
            [[max(-MAX_DELAY, min(MAX_DELAY, int(delays(t, pos)))) for pos in range(n_stops)] for t in p.trips.tolist()],
            dtype=np.int32,
        )
        arr, dep = p.arr + shift, p.dep + shift
        order = np.argsort(dep[:, 0], kind="stable").tolist()
        for group in _split_non_overtaking(order, arr, dep):
            out.append(Pattern(p.route_id, p.stops, p.trips[group], arr[group], dep[group]))
    return out


def _invert_footpaths(footpaths):
    inv: list[list[tuple[int, int]]] = [[] for _ in footpaths]
    for a, links in enumerate(footpaths):
        for b, secs in links:
            inv[b].append((a, secs))
    return inv


def _build_side(patterns: list[Pattern], footpaths, n_stops: int, reverse: bool) -> _Side:
    stop_patterns: list[list[tuple[int, int]]] = [[] for _ in range(n_stops)]
    for pi, p in enumerate(patterns):
        last = len(p.stops) - 1
        for pos, s in enumerate(p.stops.tolist()):
            stop_patterns[s].append((pi, last - pos if reverse else pos))
    if not reverse:
        return _Side(
            stops=[p.stops.tolist() for p in patterns],
            trips=[p.trips.tolist() for p in patterns],
            dep=[p.dep.T.tolist() for p in patterns],
            arr=[p.arr.T.tolist() for p in patterns],
            stop_patterns=stop_patterns,
            footpaths=footpaths,
        )
    return _Side(
        stops=[p.stops[::-1].tolist() for p in patterns],
        trips=[p.trips[::-1].tolist() for p in patterns],
        dep=[(-p.arr[::-1, ::-1]).T.tolist() for p in patterns],
        arr=[(-p.dep[::-1, ::-1]).T.tolist() for p in patterns],
        stop_patterns=stop_patterns,
        footpaths=footpaths,
    )


@dataclass
class Result:
    """``best[stop]``: earliest arrival (forward) or latest departure (reverse).

    Unreached stops hold ``INF`` (forward) or ``-INF`` (reverse).
    ``rode[stop]``: the best journey to ``stop`` includes a ride (False: walk only, or unreached).
    """

    best: np.ndarray
    _tt: Timetable = field(repr=False)
    _reverse: bool = field(repr=False)
    _ptrs: list[dict] = field(repr=False)

    @property
    def rode(self) -> np.ndarray:
        out = np.zeros(len(self.best), dtype=bool)
        for here in self._ptrs[1:]:
            out[list(here)] = True
        return out

    def journey(self, stop: int) -> list[Leg]:
        """Legs of the best journey for ``stop``.

        Forward: from the source stop reached by the access walk to ``stop``.
        Reverse: from ``stop`` to the target stop the egress walk leaves from.
        The origin/destination walk itself is not a leg (callers add it), so a stop
        that is itself a source (target) with no ride or footpath gives ``[]``. A
        source can still get a walk leg when another source reaches it sooner on foot
        (its own access walk is longer than the other's plus the footpath).
        Raises ``ValueError`` if ``stop`` was not reached.
        """
        if self.best[stop] in (INF, -INF):
            raise ValueError(f"stop {stop} not reached")
        ptrs = self._ptrs
        k = len(ptrs) - 1
        cur = stop
        back: list[tuple] = []  # (kind, from, to, dep, arr, trip) in search space, last leg first
        while True:
            while cur not in ptrs[k]:
                k -= 1
            p = ptrs[k][cur]
            if p[0] == "walk":
                _, frm, dep, arr, p = p
                back.append(("walk", frm, cur, dep, arr, None))
                cur = frm
            if p is _SRC:
                break
            _, trip, board, dep, arr = p
            back.append(("ride", board, cur, dep, arr, trip))
            cur = board
            k -= 1
        tt = self._tt

        def route(trip):
            return None if trip is None else tt.patterns[int(tt.trip_pattern[trip])].route_id

        if self._reverse:  # mirrored search: flip each leg and negate its times
            return [Leg(kind, to, frm, -arr, -dep, route(trip), trip) for kind, frm, to, dep, arr, trip in back]
        return [Leg(kind, frm, to, dep, arr, route(trip), trip) for kind, frm, to, dep, arr, trip in reversed(back)]


def earliest_arrival(
    tt: Timetable,
    sources: list[tuple[int, int]],
    depart: int,
    max_rounds: int = 5,
    delays: Delays | None = None,
    first_slack: int = 0,
) -> Result:
    """One-to-all earliest arrival leaving at ``depart``.

    ``sources`` are (stop, walk seconds from the origin), as from ``nearby_stops``;
    each source starts at ``depart + walk``. ``first_slack``: seconds to be at the stop before the
    first vehicle leaves (transfers are not affected).
    """
    side = _side(tt, False, delays)
    best, ptrs = _search(side, [(s, depart + w) for s, w in sources], max_rounds, first_slack)
    return Result(np.array(best, dtype=np.int32), tt, False, ptrs)


def latest_departure(
    tt: Timetable,
    targets: list[tuple[int, int]],
    deadline: int,
    max_rounds: int = 5,
    delays: Delays | None = None,
    first_slack: int = 0,
) -> Result:
    """All-to-one latest departure that still arrives by ``deadline``.

    ``targets`` are (stop, walk seconds to the destination); each target must be
    left by ``deadline - walk``. ``first_slack``: the last vehicle must arrive this many seconds
    earlier still (the mirror of boarding slack; a walk-only journey is not affected).
    """
    side = _side(tt, True, delays)
    best, ptrs = _search(side, [(s, w - deadline) for s, w in targets], max_rounds, first_slack)
    return Result(-np.array(best, dtype=np.int32), tt, True, ptrs)


def _search(side: _Side, starts: list[tuple[int, int]], max_rounds: int, first_slack: int = 0):
    """Forward RAPTOR on ``side``. Returns per-stop best labels and per-round back-pointers.

    Two labels per stop: ``best`` (any way of getting there; used for boarding and
    returned) and ``best_ride`` (arrived by a ride or at the start, so a footpath may
    still follow). Pruning a ride arrival against ``best`` alone would let an early
    walk-only label hide a later ride that a footpath needs.

    ``first_slack`` is added when boarding from a stop whose label is still a start label (reached on foot from
    the origin, in any round: a later round may board there further down a pattern), so the first vehicle must
    leave that much after you reach its stop; boardings after a ride (transfers) are unaffected.

    Pointers: ``_SRC``; ("ride", trip, board_stop, dep, arr);
    ("walk", from_stop, dep, arr, ride_or_src_pointer_of_from_stop).
    """
    n = len(side.footpaths)
    best = [INF] * n
    best_ride = [INF] * n
    ptrs: list[dict] = [{}]
    for s, t in starts:
        if t < best[s]:
            best[s] = best_ride[s] = t
            ptrs[0][s] = _SRC
    marked = _relax_footpaths(side, best, best_ride, ptrs[0], dict(ptrs[0]), set(ptrs[0]))
    on_foot = set(ptrs[0])  # stops whose label is still a start label

    for _ in range(max_rounds):
        if not marked:
            break
        prev = best[:]
        here: dict = {}
        ptrs.append(here)
        queue: dict[int, int] = {}
        for s in marked:
            for pi, pos in side.stop_patterns[s]:
                if pos < queue.get(pi, INF):
                    queue[pi] = pos
        rides: dict = {}  # stop -> ride pointer, for stops whose best_ride improved
        improved: set[int] = set()
        for pi, start in queue.items():
            stops, trips, depc, arrc = side.stops[pi], side.trips[pi], side.dep[pi], side.arr[pi]
            last = len(stops) - 1
            row = -1
            row_trip = board = board_dep = 0
            for pos in range(start, last + 1):
                s = stops[pos]
                if row >= 0:
                    a = arrc[pos][row]
                    if a < best_ride[s]:
                        best_ride[s] = a
                        rides[s] = ptr = ("ride", row_trip, board, board_dep, a)
                        if a < best[s]:
                            best[s] = a
                            here[s] = ptr
                            improved.add(s)
                t = prev[s]
                if t == INF or pos == last:
                    continue
                if first_slack and s in on_foot:
                    t += first_slack
                col = depc[pos]
                if row >= 0 and t > col[row]:
                    continue
                r = bisect_left(col, t)
                if r == len(col) or (row >= 0 and r >= row):
                    continue
                row, row_trip, board, board_dep = r, trips[r], s, col[r]
        marked = _relax_footpaths(side, best, best_ride, here, rides, improved)
        on_foot -= marked
    return best, ptrs


def _relax_footpaths(side: _Side, best, best_ride, here: dict, rides: dict, improved: set[int]) -> set[int]:
    """One footpath hop out of every stop whose ride (or start) label improved this round.

    Returns the stops whose ``best`` improved this round (to scan next round).
    """
    marked = set(improved)
    for s, ptr in rides.items():
        t = best_ride[s]
        for to, secs in side.footpaths[s]:
            c = t + secs
            if c < best[to]:
                best[to] = c
                here[to] = ("walk", s, t, c, ptr)
                marked.add(to)
    return marked
