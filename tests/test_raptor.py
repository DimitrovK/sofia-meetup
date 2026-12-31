from datetime import date
from pathlib import Path

import pytest

from meetup.raptor import INF, Leg, earliest_arrival, latest_departure
from meetup.timetable import build_timetable

FIXTURE = Path(__file__).parent / "fixtures" / "mini_gtfs"
D = date(2026, 12, 28)


def hms(h, m, s=0):
    return h * 3600 + m * 60 + s


@pytest.fixture(scope="module")
def tt():
    return build_timetable(FIXTURE, D)


def trip(tt, trip_id):
    return tt.trip_ids.index(trip_id)


def assert_consistent(legs, ride_order=True):
    for a, b in zip(legs, legs[1:]):
        assert a.to_stop == b.from_stop
        assert a.arr <= b.dep
    for leg in legs:
        assert leg.dep <= leg.arr or not ride_order


def test_direct_ride_arrival(tt):
    ix = tt.stop_index
    r = earliest_arrival(tt, [(ix["S1"], 60)], hms(7, 0))
    assert r.best[ix["S1"]] == hms(7, 1)
    assert r.best[ix["S2"]] == hms(7, 15)
    assert r.best[ix["S4"]] == hms(7, 25)
    legs = r.journey(ix["S4"])
    assert legs == [Leg("ride", ix["S1"], ix["S4"], hms(7, 10), hms(7, 25), "M1", trip(tt, "M1_a"))]


def test_transfer_uses_footpath_time(tt):
    ix = tt.stop_index
    r = earliest_arrival(tt, [(ix["S1"], 0)], hms(7, 0))
    assert r.best[ix["T1"]] == hms(7, 20) + 120
    assert r.best[ix["T2"]] == hms(7, 50)
    legs = r.journey(ix["T2"])
    assert [(l.kind, l.from_stop, l.to_stop) for l in legs] == [
        ("ride", ix["S1"], ix["S3A"]),
        ("walk", ix["S3A"], ix["T1"]),
        ("ride", ix["T1"], ix["T2"]),
    ]
    walk = legs[1]
    assert walk.arr - walk.dep == 120
    assert walk.route_id is None and walk.trip_idx is None
    assert legs[2].route_id == "T5" and legs[2].trip_idx == trip(tt, "T5_b")


def test_unreachable_is_inf(tt):
    ix = tt.stop_index
    r = earliest_arrival(tt, [(ix["S1"], 0)], hms(9, 0))  # last M1 from S1 left at 08:10
    assert r.best[ix["S4"]] == INF
    assert r.best.dtype.name == "int32"
    with pytest.raises(ValueError):
        r.journey(ix["S4"])
    # from S4 the tram is out of reach: S3B -> S3A -> T1 would need two footpaths
    r = earliest_arrival(tt, [(ix["S4"], 0)], hms(7, 0))
    assert r.best[ix["S3B"]] == hms(9, 5)
    assert r.best[ix["S3A"]] == hms(9, 5) + 60
    assert r.best[ix["T1"]] == INF


def test_max_rounds_limits_trips(tt):
    ix = tt.stop_index
    r = earliest_arrival(tt, [(ix["S1"], 0)], hms(7, 0), max_rounds=1)
    assert r.best[ix["T1"]] == hms(7, 22)  # ride + footpath is still one trip
    assert r.best[ix["T2"]] == INF


def test_source_journeys(tt):
    ix = tt.stop_index
    r = earliest_arrival(tt, [(ix["S3A"], 30)], hms(7, 0))
    assert r.journey(ix["S3A"]) == []
    # footpaths from source stops apply in round 0
    assert r.best[ix["S3B"]] == hms(7, 0) + 30 + 60
    assert r.journey(ix["S3B"]) == [Leg("walk", ix["S3A"], ix["S3B"], hms(7, 0, 30), hms(7, 1, 30), None, None)]


def test_journey_legs_are_consistent(tt):
    ix = tt.stop_index
    r = earliest_arrival(tt, [(ix["S1"], 0), (ix["S2"], 400)], hms(7, 0))
    for s in range(len(tt.stop_ids)):
        if r.best[s] == INF:
            continue
        legs = r.journey(s)
        assert_consistent(legs)
        if legs:
            assert legs[-1].to_stop == s
            assert legs[-1].arr == r.best[s]


def test_latest_departure(tt):
    ix = tt.stop_index
    deadline = hms(8, 0)
    r = latest_departure(tt, [(ix["T2"], 0)], deadline)
    assert r.best[ix["T2"]] == deadline
    assert r.best[ix["T1"]] == hms(7, 40)
    assert r.best[ix["S3A"]] == hms(7, 40) - 120
    assert r.best[ix["S1"]] == hms(7, 10)
    assert r.best[ix["S3B"]] == -INF  # would need two chained footpaths
    assert r.best[ix["S4"]] == -INF
    legs = r.journey(ix["S1"])
    assert [(l.kind, l.from_stop, l.to_stop, l.dep, l.arr) for l in legs] == [
        ("ride", ix["S1"], ix["S3A"], hms(7, 10), hms(7, 20)),
        ("walk", ix["S3A"], ix["T1"], hms(7, 38), hms(7, 40)),
        ("ride", ix["T1"], ix["T2"], hms(7, 40), hms(7, 50)),
    ]
    assert r.journey(ix["T2"]) == []
    with pytest.raises(ValueError):
        r.journey(ix["S4"])


def test_latest_departure_target_walk_and_footpath(tt):
    ix = tt.stop_index
    r = latest_departure(tt, [(ix["S3B"], 100)], hms(8, 0))
    assert r.best[ix["S3B"]] == hms(8, 0) - 100
    # S3A -> S3B footpath (60 s) in round 0
    assert r.best[ix["S3A"]] == hms(8, 0) - 160
    assert r.journey(ix["S3A"]) == [Leg("walk", ix["S3A"], ix["S3B"], hms(8, 0) - 160, hms(8, 0) - 100, None, None)]


def test_latest_departure_mirrors_earliest_arrival(tt):
    ix = tt.stop_index
    for target, deadline in [("T2", hms(8, 0)), ("T2", hms(9, 0)), ("S4", hms(8, 30)), ("S1", hms(10, 0))]:
        t = ix[target]
        rev = latest_departure(tt, [(t, 0)], deadline)
        reached = 0
        for s in range(len(tt.stop_ids)):
            ld = int(rev.best[s])
            if ld == -INF or s == t:
                continue
            reached += 1
            assert_consistent(rev.journey(s))
            fwd = earliest_arrival(tt, [(s, 0)], ld)
            assert fwd.best[t] <= deadline
            assert earliest_arrival(tt, [(s, 0)], ld + 1).best[t] > deadline  # tight
        assert reached > 0


def test_delay_applied(tt):
    ix = tt.stop_index
    m1a = trip(tt, "M1_a")

    def late(minutes, which=m1a):
        return lambda ti, pos: minutes * 60 if ti == which else 0

    r = earliest_arrival(tt, [(ix["S1"], 0)], hms(7, 0), delays=late(5))
    assert r.best[ix["S4"]] == hms(7, 30)
    leg = r.journey(ix["S4"])[0]
    assert (leg.dep, leg.arr, leg.trip_idx) == (hms(7, 15), hms(7, 30), m1a)

    # 07:12 misses M1_a on schedule, but it is 5 min late: still catchable
    assert earliest_arrival(tt, [(ix["S1"], 0)], hms(7, 12)).best[ix["S4"]] == hms(8, 25)
    r = earliest_arrival(tt, [(ix["S1"], 0)], hms(7, 12), delays=late(5))
    assert r.best[ix["S4"]] == hms(7, 30)

    # running 15 min early: M1_a left at 06:55, so the next trip (M1_b) it is
    r = earliest_arrival(tt, [(ix["S1"], 0)], hms(7, 0), delays=late(-15))
    assert r.best[ix["S4"]] == hms(8, 25)
    assert r.journey(ix["S4"])[0].trip_idx == trip(tt, "M1_b")

    # delays are clamped to +-1 h: at 08:11 M1_b is gone and M1_a "2 h late" counts as 1 h late (08:10), also gone
    assert earliest_arrival(tt, [(ix["S1"], 0)], hms(8, 11), delays=late(120)).best[ix["S4"]] == INF
    assert earliest_arrival(tt, [(ix["S1"], 0)], hms(8, 8), delays=late(59)).best[ix["S4"]] == hms(8, 24)


def test_delay_overtaking_finds_earlier_arrival(tt):
    # M1_a is 55 min late after leaving S1; M1_b leaves later (08:10) but makes up 10 min before S4
    ix = tt.stop_index
    a, b = trip(tt, "M1_a"), trip(tt, "M1_b")

    def delays(ti, pos):
        return 3300 if ti == a and pos > 0 else (-600 if ti == b and pos == 3 else 0)

    r = earliest_arrival(tt, [(ix["S1"], 0)], hms(7, 0), delays=delays)
    assert r.best[ix["S2"]] == hms(8, 10)  # M1_a still first to S2
    assert r.best[ix["S4"]] == hms(8, 15)
    leg = r.journey(ix["S4"])[0]
    assert (leg.trip_idx, leg.dep, leg.arr) == (b, hms(8, 10), hms(8, 15))
    # reverse: to be at S4 by 08:15, leave S1 on M1_b at 08:10
    rev = latest_departure(tt, [(ix["S4"], 0)], hms(8, 15), delays=delays)
    assert rev.best[ix["S1"]] == hms(8, 10)
    assert rev.journey(ix["S1"])[0].trip_idx == b


def test_delay_applied_reverse(tt):
    ix = tt.stop_index
    t5b = trip(tt, "T5_b")
    r = latest_departure(tt, [(ix["T2"], 0)], hms(8, 0), delays=lambda ti, pos: 300 if ti == t5b else 0)
    assert r.best[ix["T1"]] == hms(7, 45)
    assert r.journey(ix["T1"])[0].arr == hms(7, 55)
    # 15 min late: arrives 08:05, after the deadline; only last night's tram is left
    r = latest_departure(tt, [(ix["T2"], 0)], hms(8, 0), delays=lambda ti, pos: 900 if ti == t5b else 0)
    assert r.best[ix["T1"]] == hms(23, 55) - 86400
    assert r.journey(ix["T1"])[0].trip_idx == trip(tt, "T5_late@prev")
    assert r.best[ix["S1"]] == -INF


def bruteforce(tt, sources, depart, max_trips, delays=None):
    """Every journey of <= max_trips rides; one footpath allowed after a ride or at the source.

    ``delays`` (clamped to +-1 h) shift each trip's arr/dep per stop position.
    """

    def shift(p, row, pos):
        if delays is None:
            return 0
        return max(-3600, min(3600, int(delays(int(p.trips[row]), pos))))

    best = [INF] * len(tt.stop_ids)
    seen = {}

    def visit(stop, t, n, can_walk):
        key = (stop, n, can_walk)
        if t >= seen.get(key, INF):
            return
        seen[key] = t
        best[stop] = min(best[stop], t)
        if can_walk:
            for to, secs in tt.footpaths[stop]:
                visit(to, t + secs, n, False)
        if n == max_trips:
            return
        for p in tt.patterns:
            stops = p.stops.tolist()
            for pos, s in enumerate(stops):
                if s != stop:
                    continue
                for row in range(len(p.trips)):
                    if p.dep[row, pos] + shift(p, row, pos) >= t:
                        for later in range(pos + 1, len(stops)):
                            visit(stops[later], int(p.arr[row, later]) + shift(p, row, later), n + 1, True)

    for s, w in sources:
        visit(s, depart + w, 0, True)
    return best


def test_matches_bruteforce_on_mini(tt):
    boardable = [s for s in range(len(tt.stop_ids)) if tt.stop_patterns[s] or tt.footpaths[s]]
    departs = [-3600, 0, hms(7, 0), hms(7, 15), hms(7, 21), hms(8, 0), hms(8, 55), hms(23, 0)]
    for src in boardable:
        for dep in departs:
            for walk in (0, 90):
                sources = [(src, walk)]
                got = earliest_arrival(tt, sources, dep, max_rounds=3).best.tolist()
                assert got == bruteforce(tt, sources, dep, 3), (tt.stop_ids[src], dep, walk)
                zero = earliest_arrival(tt, sources, dep, max_rounds=3, delays=lambda ti, pos: 0)
                assert zero.best.tolist() == got


def random_timetable(seed, n_stops=9, n_patterns=6):
    """Small synthetic timetable: random patterns, non-overtaking trips, random asymmetric footpaths."""
    import random

    import numpy as np

    from meetup.timetable import Pattern, Timetable

    rng = random.Random(seed)
    patterns, trip_ids, trip_pattern = [], [], []
    for pi in range(n_patterns):
        stops = rng.sample(range(n_stops), rng.randint(2, 5))
        if rng.random() < 0.2:
            stops.append(stops[0])  # loop: a stop visited twice
        hops = [rng.randint(60, 900) for _ in stops[1:]]
        dwell = [rng.choice([0, 0, 30]) for _ in stops]
        first = sorted(rng.randint(0, 7200) for _ in range(rng.randint(1, 4)))
        arr, dep = [], []
        for f in first:
            a, d, t = [], [], f
            for i in range(len(stops)):
                if i:
                    t += hops[i - 1]
                a.append(t)
                t += dwell[i]
                d.append(t)
            arr.append(a)
            dep.append(d)
        idxs = list(range(len(trip_ids), len(trip_ids) + len(first)))
        trip_ids += [f"p{pi}t{j}" for j in range(len(first))]
        trip_pattern += [pi] * len(first)
        patterns.append(Pattern(f"R{pi}", np.array(stops, np.int32), np.array(idxs, np.int32),
                                np.array(arr, np.int32), np.array(dep, np.int32)))
    stop_patterns = [[] for _ in range(n_stops)]
    for pi, p in enumerate(patterns):
        for pos, s in enumerate(p.stops.tolist()):
            stop_patterns[s].append((pi, pos))
    footpaths = []
    for a in range(n_stops):
        links = {b: rng.randint(30, 600) for b in rng.sample(range(n_stops), 3) if b != a}
        footpaths.append(sorted(links.items()))
    z = np.zeros(n_stops, np.float32)
    return Timetable(D, [f"s{i}" for i in range(n_stops)], [""] * n_stops, z, z, {}, np.full(n_stops, -1, np.int32),
                     {}, patterns, stop_patterns, footpaths, trip_ids, np.array(trip_pattern, np.int32),
                     [""] * len(trip_ids), {}, [])


def random_delays(rt, seed):
    """Independent random delay per (trip, stop position) within +-1 h; trips may overtake."""
    import random

    rng = random.Random(1000 + seed)
    table = {}
    for p in rt.patterns:
        for t in p.trips.tolist():
            for pos in range(len(p.stops)):
                table[t, pos] = rng.choice([0, 0, rng.randint(-3600, 3600)])
    return lambda ti, pos: table[ti, pos]


@pytest.mark.parametrize("delayed", [False, True])
def test_matches_bruteforce_on_random_timetables(delayed):
    for seed in range(300):
        rt = random_timetable(seed)
        delays = random_delays(rt, seed) if delayed else None
        for src in range(len(rt.stop_ids)):
            for dep in (0, 1800):
                sources = [(src, 0)]
                for rounds in (1, 2, 3):
                    got = earliest_arrival(rt, sources, dep, max_rounds=rounds, delays=delays).best.tolist()
                    assert got == bruteforce(rt, sources, dep, rounds, delays), (seed, src, dep, rounds)


@pytest.mark.parametrize("delayed", [False, True])
def test_reverse_mirrors_forward_on_random_timetables(delayed):
    for seed in range(300):
        rt = random_timetable(seed)
        kw = {"max_rounds": 3, "delays": random_delays(rt, seed) if delayed else None}
        for target in range(len(rt.stop_ids)):
            deadline = 6000
            rev = latest_departure(rt, [(target, 0)], deadline, **kw)
            for s in range(len(rt.stop_ids)):
                ld = int(rev.best[s])
                if s == target:
                    continue
                if ld != -INF:
                    # independent per-stop delays can make a trip "arrive before it left"; skip dep <= arr then
                    assert_consistent(rev.journey(s), ride_order=not delayed)
                    assert earliest_arrival(rt, [(s, 0)], ld, **kw).best[target] <= deadline, (seed, target, s)
                    assert earliest_arrival(rt, [(s, 0)], ld + 1, **kw).best[target] > deadline
                else:
                    assert earliest_arrival(rt, [(s, 0)], -10**6, **kw).best[target] > deadline


def test_concurrent_first_queries_build_once(monkeypatch):
    from concurrent.futures import ThreadPoolExecutor

    import meetup.raptor as raptor

    fresh = build_timetable(FIXTURE, D)
    calls = []
    real = raptor._build_side

    def counting(*a):
        calls.append(a[-1])
        return real(*a)

    monkeypatch.setattr(raptor, "_build_side", counting)
    delays = lambda ti, pos: 60  # noqa: E731
    s1 = fresh.stop_index["S1"]
    with ThreadPoolExecutor(8) as ex:
        out = list(ex.map(lambda i: earliest_arrival(fresh, [(s1, 0)], hms(7, 0), delays=delays if i % 2 else None).best.tolist(), range(16)))
    assert sorted(calls) == [False, False]  # one plain + one delayed forward side
    assert len({tuple(o) for o in out}) == 2


def test_first_slack_forward_misses_a_tight_first_boarding(tt):
    ix = tt.stop_index
    src = [(ix["S1"], 60)]
    r = earliest_arrival(tt, src, hms(7, 8))  # at S1 07:09, M1_a leaves 07:10
    assert r.best[ix["S4"]] == hms(7, 25)
    r = earliest_arrival(tt, src, hms(7, 8), first_slack=120)  # must be there 2 min early: next is M1_b
    assert r.best[ix["S4"]] == hms(8, 25)
    assert r.best[ix["S1"]] == hms(7, 9)  # the walk itself is not delayed
    assert r.rode[ix["S4"]] and not r.rode[ix["S1"]]


def test_first_slack_reverse_is_an_arrival_margin(tt):
    ix = tt.stop_index
    r = latest_departure(tt, [(ix["S4"], 0)], hms(7, 25))
    assert r.best[ix["S1"]] == hms(7, 10)
    r = latest_departure(tt, [(ix["S4"], 0)], hms(7, 25), first_slack=60)  # M1_a reaches S4 at 07:25 > 07:24
    assert r.best[ix["S1"]] == -INF
    assert r.best[ix["S4"]] == hms(7, 25) and not r.rode[ix["S4"]]  # walk-only labels keep the deadline
    r = latest_departure(tt, [(ix["S4"], 0)], hms(8, 30), first_slack=180)  # M1_b at 08:25 <= 08:27
    assert r.best[ix["S1"]] == hms(8, 10) and r.rode[ix["S1"]]
