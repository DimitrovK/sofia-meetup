from datetime import date
from pathlib import Path

import pytest

from meetup.fair import (
    DIRECT_WALK_MAX_M,
    VENUE_SEPARATION_M,
    NoStopNearby,
    Plan,
    Suggestion,
    Target,
    _build_units,
    _rank_key,
    _unit_arrivals,
    pick_meeting,
    place_targets,
    plans_at,
    plans_to,
    station_target,
    station_targets,
)
from meetup.places import PlaceIndex, load_places
from meetup.raptor import INF, earliest_arrival
from meetup.timetable import build_timetable
from meetup.walk import haversine_m, nearby_stops, walk_seconds

FIXTURE = Path(__file__).parent / "fixtures" / "mini_gtfs"
D = date(2026, 12, 28)

S1 = (42.6900, 23.3200)
S2 = (42.6950, 23.3300)
S4 = (42.7050, 23.3500)


def hms(h, m, s=0):
    return h * 3600 + m * 60 + s


@pytest.fixture(scope="module")
def tt():
    return build_timetable(FIXTURE, D)


def place(tt, s):
    p = int(tt.parent[s.stop]) if hasattr(s, "stop") else int(tt.parent[s])
    return p if p >= 0 else (s.stop if hasattr(s, "stop") else s)


def test_fairest_minimises_worst_arrival(tt):
    # a at S1, b at S4 at 07:30: b's only ride goes at 09:00, so the geographic middle (S3) is bad for b.
    res = pick_meeting(tt, S1, S4, hms(7, 30), k=3)
    top = res[0]
    assert top.stop == tt.stop_index["S4"]
    assert top.worst_s == hms(0, 55)  # a rides 08:10 -> 08:25
    assert top.meet_at == hms(8, 25)
    assert top.name  # from the stop table
    s3 = [r for r in res if tt.stop_names[r.stop] == "СТАНЦИЯ ТРИ"]
    assert s3 and s3[0].worst_s > top.worst_s
    assert isinstance(top, Suggestion) and isinstance(top.a, Plan)
    # a leaves at the latest time that still makes the stop (08:10 trip), not at `now`
    assert top.a.leave_at == hms(8, 10)
    assert top.a.arrive_at == hms(8, 25)
    assert top.a.legs[0].kind == "walk" and top.a.legs[0].from_stop is None
    assert top.a.legs[-1].kind == "ride"
    # b is at the stop already: leaves as late as possible
    assert top.b.leave_at == top.meet_at


def test_ties_broken_by_sum():
    assert _rank_key(100, 150) < _rank_key(100, 180)
    assert _rank_key(90, 500) < _rank_key(100, 120)


def test_deadline_mode_minimises_longest_travel(tt):
    deadline = hms(9, 30)
    res = pick_meeting(tt, S1, S4, hms(7, 0), deadline=deadline, k=3)
    top = res[0]
    # S1: b rides 09:00 -> 09:15 (30 min before the deadline), a is already there
    assert top.stop == tt.stop_index["S1"]
    assert top.meet_at == deadline
    assert top.worst_s == deadline - top.b.leave_at == hms(0, 30)
    assert top.total_s == (deadline - top.a.leave_at) + (deadline - top.b.leave_at)
    # forward-optimal stop (S4) is worse in deadline mode
    s4 = [r for r in res if r.stop == tt.stop_index["S4"]]
    assert s4 and s4[0].worst_s > top.worst_s


def test_k_distinct_parent_stations(tt):
    res = pick_meeting(tt, S1, S4, hms(7, 30), k=10)
    places = [place(tt, r) for r in res]
    assert len(places) == len(set(places))
    assert len(res) >= 3
    s3 = [r for r in res if tt.stop_names[r.stop] == "СТАНЦИЯ ТРИ"]
    assert len(s3) == 1
    ps3 = tt.stop_index["PS3"]
    assert (s3[0].lat, s3[0].lon) == (float(tt.stop_lat[ps3]), float(tt.stop_lon[ps3]))
    assert len(pick_meeting(tt, S1, S4, hms(7, 30), k=2)) == 2


def test_no_stop_nearby_raises_with_who(tt):
    far = (43.0, 23.3)
    with pytest.raises(NoStopNearby) as e:
        pick_meeting(tt, far, S1, hms(7, 0))
    assert e.value.who == "a"
    with pytest.raises(NoStopNearby) as e:
        pick_meeting(tt, S1, far, hms(7, 0))
    assert e.value.who == "b"
    with pytest.raises(NoStopNearby) as e:
        pick_meeting(tt, far, far, hms(7, 0))
    assert e.value.who == "a"


def test_no_service_returns_empty(tt):
    assert pick_meeting(tt, S1, S4, hms(10, 0)) == []  # last trip is over
    assert pick_meeting(tt, S1, S4, hms(3, 0), deadline=hms(4, 0)) == []


def test_same_origin_walk_only_is_valid(tt):
    pin = (42.6909, 23.3200)  # ~100 m from S1, nothing else within 800 m
    near = nearby_stops(tt, *pin)
    assert [s for s, _ in near] == [tt.stop_index["S1"]]
    walk = near[0][1]
    res = pick_meeting(tt, pin, pin, hms(7, 0), k=1)
    top = res[0]
    assert top.stop == tt.stop_index["S1"]
    assert top.worst_s == walk and top.total_s == 2 * walk
    for p in (top.a, top.b):
        assert len(p.legs) == 1 and p.legs[0].kind == "walk"
        assert p.arrive_at - p.leave_at == walk
        assert p.arrive_at == top.meet_at


def test_delays_pass_through(tt):
    base = pick_meeting(tt, S1, S4, hms(7, 0), k=1)[0]
    late = pick_meeting(tt, S1, S4, hms(7, 0), k=1, delays=lambda t, p: 300)[0]
    assert late.meet_at == base.meet_at + 300


def test_no_service_tonight_returns_empty_without_deadline(tt):
    assert pick_meeting(tt, S1, S4, hms(3, 0)) == []


def test_alternatives_at_least_300m_apart(tt):
    import dataclasses

    from meetup.walk import haversine_m

    s4 = tt.stop_index["S4"]
    lat, lon = tt.stop_lat.copy(), tt.stop_lon.copy()
    lat[s4], lon[s4] = lat[tt.stop_index["S2"]] + 0.0005, lon[tt.stop_index["S2"]]  # ~55 m from S2
    tt2 = dataclasses.replace(tt, stop_lat=lat, stop_lon=lon)
    for t in (tt, tt2):
        res = pick_meeting(t, S1, S2, hms(7, 0), k=10)
        for i, x in enumerate(res):
            for y in res[:i]:
                assert haversine_m(x.lat, x.lon, y.lat, y.lon) >= 300 or t is tt
    base = {r.stop for r in pick_meeting(tt, S1, S2, hms(7, 0), k=10)}
    assert tt.stop_index["S2"] in base and s4 in base
    moved = {r.stop for r in pick_meeting(tt2, S1, S2, hms(7, 0), k=10)}
    assert not ({tt.stop_index["S2"], s4} <= moved)


def test_invariants_over_many_origins(tt):
    import itertools

    grid = [(42.6900 + dy * 0.002, 23.3200 + dx * 0.004) for dy in range(0, 9, 2) for dx in range(0, 9, 3)]
    n = 0
    for (a, b), now, dl in itertools.product(
        itertools.combinations(grid[::2], 2), (hms(6, 50), hms(7, 0), hms(8, 5)), (None, hms(9, 30))
    ):
        try:
            res = pick_meeting(tt, a, b, now, deadline=dl, k=4)
        except NoStopNearby:
            continue
        for sg in res:
            n += 1
            for p in (sg.a, sg.b):
                assert p.leave_at >= now and p.arrive_at <= sg.meet_at
                assert p.legs[0].from_stop is None
            if dl is not None:
                assert sg.meet_at == dl
    assert n > 50


def test_plans_to_fixed_stop_matches_picker(tt):
    top = pick_meeting(tt, S1, S4, hms(7, 30), k=1)[0]
    sg = plans_to(tt, S1, S4, top.stop, hms(7, 30))
    assert sg is not None and sg.stop == top.stop
    assert (sg.meet_at, sg.worst_s, sg.total_s) == (top.meet_at, top.worst_s, top.total_s)
    assert sg.a.leave_at == top.a.leave_at and sg.b.leave_at == top.b.leave_at
    assert sg.a.legs[0].from_stop is None


def test_plans_to_non_optimal_stop_and_deadline(tt):
    s1 = tt.stop_index["S1"]
    sg = plans_to(tt, S1, S4, s1, hms(7, 30))  # b must ride 09:00 -> 09:15
    assert sg.stop == s1 and sg.meet_at == hms(9, 15)
    assert sg.b.leave_at == hms(9, 0)
    dl = plans_to(tt, S1, S4, s1, hms(7, 0), deadline=hms(9, 30))
    assert dl.meet_at == hms(9, 30) and dl.worst_s == hms(9, 30) - dl.b.leave_at


def test_plans_to_unreachable_and_no_stop(tt):
    assert plans_to(tt, S1, S4, tt.stop_index["S1"], hms(10, 0)) is None
    assert plans_to(tt, S1, S4, tt.stop_index["S1"], hms(10, 0), deadline=hms(9, 0)) is None
    with pytest.raises(NoStopNearby) as e:
        plans_to(tt, S1, (43.0, 23.3), tt.stop_index["S1"], hms(7, 0))
    assert e.value.who == "b"


# --- point targets (v2 places) -----------------------------------------------------------------

PLACES = Path(__file__).parent / "fixtures" / "places_mini.json"


@pytest.fixture(scope="module")
def index(tt):
    return PlaceIndex(tt, load_places(PLACES))


@pytest.fixture(scope="module")
def venues(index):
    return place_targets(index, index.venue_mask("any"))


def by_id(targets, i):
    return next(t for t in targets if t.id == i)


def test_station_targets_v1_places(tt):
    ts = station_targets(tt)
    assert len(ts) == 6
    assert {t.id for t in ts} == {"stop:S1", "stop:S2", "stop:PS3", "stop:S4", "stop:T1", "stop:T2"}
    ps3 = by_id(ts, "stop:PS3")
    assert ps3.stop == tt.stop_index["PS3"] and ps3.cat == "station"
    assert ps3.access == [(tt.stop_index["S3A"], 0), (tt.stop_index["S3B"], 0)]
    top = pick_meeting(tt, S1, S4, hms(7, 30), k=1)[0]
    assert (top.id, top.cat, top.stop) == ("stop:S4", "station", tt.stop_index["S4"])


def test_place_targets_follow_mask(index, venues):
    assert {t.id for t in venues} == {"n2", "n3", "n4", "n5", "n6"}  # no landmarks, no stopless n7
    n2 = by_id(venues, "n2")
    assert n2.stop is None and n2.cat == "coffee" and n2.access == index.access[index.by_id["n2"]]


def test_walk_only_plan_when_origin_near_target(tt, venues):
    n2 = by_id(venues, "n2")
    a = (n2.lat + 0.0018, n2.lon)  # ~200 m north of the cafe, ~240 m from S1
    direct = walk_seconds(haversine_m(*a, n2.lat, n2.lon))
    egress = dict(n2.access)[tt.stop_index["S1"]]
    sg = pick_meeting(tt, a, S4, hms(7, 30), k=1, targets=[n2])[0]
    assert sg.id == "n2" and sg.stop is None and sg.cat == "coffee" and sg.name == n2.name
    # b: the only ride towards S1 is 09:00 from S4, arriving 09:15, then the walk to the cafe
    assert sg.meet_at == hms(9, 15) + egress
    assert sg.a.legs == [type(sg.a.legs[0])("walk", None, None, sg.meet_at - direct, sg.meet_at, None, None)]
    assert sg.a.leave_at == sg.meet_at - direct and sg.a.arrive_at == sg.meet_at
    # the walk through S1 (240 m + 50 m) would have to leave earlier: not chosen
    s1 = tt.stop_index["S1"]
    assert walk_seconds(haversine_m(*a, float(tt.stop_lat[s1]), float(tt.stop_lon[s1]))) + egress > direct
    last = sg.b.legs[-1]
    assert last.kind == "walk" and last.from_stop == tt.stop_index["S1"] and last.to_stop is None
    assert last.arr - last.dep == egress and last.arr == sg.b.arrive_at == sg.meet_at
    assert sg.b.legs[-2].kind == "ride" and sg.b.leave_at == hms(9, 0)
    assert sg.worst_s == sg.meet_at - hms(7, 30)
    # same origin for both: both just walk, nobody rides
    both = pick_meeting(tt, a, a, hms(7, 0), k=1, targets=[n2])[0]
    assert both.worst_s == direct and both.total_s == 2 * direct
    for p in (both.a, both.b):
        assert len(p.legs) == 1 and p.legs[0].from_stop is None and p.legs[0].to_stop is None


def test_final_walk_leg_counts_in_arrival(tt, venues):
    n5 = by_id(venues, "n5")  # next to S4
    egress = dict(n5.access)[tt.stop_index["S4"]]
    sg = pick_meeting(tt, S1, S4, hms(7, 30), k=1, targets=[n5])[0]
    # a rides 08:10 -> 08:25 to S4 and walks over; b (at S4) walks the same few metres directly
    assert sg.meet_at == hms(8, 25) + egress
    assert sg.worst_s == sg.meet_at - hms(7, 30)
    a_last = sg.a.legs[-1]
    assert (a_last.kind, a_last.from_stop, a_last.to_stop) == ("walk", tt.stop_index["S4"], None)
    assert a_last.arr == sg.a.arrive_at == sg.meet_at and a_last.dep == hms(8, 25)
    assert sg.a.leave_at == hms(8, 10)
    # plans_to the same target agrees with the picker
    again = plans_to(tt, S1, S4, n5, hms(7, 30))
    assert (again.meet_at, again.worst_s, again.total_s, again.id) == (sg.meet_at, sg.worst_s, sg.total_s, "n5")
    assert again.a.legs == sg.a.legs and again.b.legs == sg.b.legs


def test_unreachable_access_never_suggested(tt, venues):
    t2 = tt.stop_index["T2"]
    lost = Target(id="lost", name="Lost", cat="coffee", lat=42.7020, lon=23.3352, access=[(t2, 20)])
    n2 = by_id(venues, "n2")
    a = (42.6900, 23.3200)  # at S1 at 08:45: nothing leaves S1 any more; T2 is ~1.8 km away
    b = (42.6950, 23.3300)  # at S2: the 09:10 trip runs to S1 only
    assert haversine_m(*a, lost.lat, lost.lon) > DIRECT_WALK_MAX_M
    now = hms(8, 45)
    u = _build_units([lost, n2])
    arr, direct = _unit_arrivals(u, earliest_arrival(tt, nearby_stops(tt, *a), now).best, a, now)
    assert int(arr[0]) == INF and int(direct[0]) == -1  # no INF + walk overflow, no direct walk
    res = pick_meeting(tt, a, b, now, k=5, targets=[lost, n2])
    assert [s.id for s in res] == ["n2"]
    assert pick_meeting(tt, a, b, now, k=5, targets=[lost]) == []
    assert pick_meeting(tt, a, b, now, deadline=hms(9, 45), k=5, targets=[lost, n2])[0].id == "n2"
    assert pick_meeting(tt, a, b, now, deadline=hms(9, 45), k=5, targets=[lost]) == []
    assert plans_to(tt, a, b, lost, now) is None
    assert plans_to(tt, a, b, lost, now, deadline=hms(9, 45)) is None


def test_deadline_mode_with_places(tt, venues):
    now, dl = hms(7, 0), hms(9, 30)
    res = pick_meeting(tt, S1, S4, now, deadline=dl, k=5, targets=venues)
    assert res
    keys = [(s.worst_s, s.total_s) for s in res]
    assert keys == sorted(keys)
    for sg in res:
        assert sg.meet_at == dl and sg.stop is None
        for p in (sg.a, sg.b):
            assert now <= p.leave_at and p.arrive_at <= dl
            assert p.legs[0].from_stop is None and p.legs[-1].to_stop is None
        assert sg.worst_s == max(dl - sg.a.leave_at, dl - sg.b.leave_at)
        assert sg.total_s == (dl - sg.a.leave_at) + (dl - sg.b.leave_at)
    # the cafe next to S1: a walks over, b takes the 09:00 from S4 and walks the last metres
    top = res[0]
    assert top.id == "n2" and top.b.leave_at == hms(9, 0)
    assert len(top.a.legs) == 1 and top.a.legs[0].to_stop is None
    one = plans_to(tt, S1, S4, by_id(venues, "n2"), now, deadline=dl)
    assert (one.worst_s, one.total_s, one.meet_at) == (top.worst_s, top.total_s, top.meet_at)


def test_venue_separation_150m(tt, venues):
    n3, n4 = by_id(venues, "n3"), by_id(venues, "n4")  # ~20 m apart, next to S2
    assert haversine_m(n3.lat, n3.lon, n4.lat, n4.lon) < VENUE_SEPARATION_M
    res = pick_meeting(tt, S1, S4, hms(7, 30), k=10, targets=venues)
    ids = [s.id for s in res]
    assert len({"n3", "n4"} & set(ids)) == 1
    for i, x in enumerate(res):
        for y in res[:i]:
            assert haversine_m(x.lat, x.lon, y.lat, y.lon) >= VENUE_SEPARATION_M
    loose = [s.id for s in pick_meeting(tt, S1, S4, hms(7, 30), k=10, targets=venues, separation_m=0)]
    assert {"n3", "n4"} <= set(loose)
    # n6 (by S3A, ~10 m) and n2/n5 are far apart: kept with the default separation
    assert len(loose) == len(venues)


# --- plans_at: per-person plans to a fixed place at a locked time (review findings 2/3) ----------


def test_plans_at_is_per_person(tt):
    s4 = station_target(tt, tt.stop_index["S4"])
    stop, plans = plans_at(tt, s4, hms(9, 0), {"a": S1, "b": S4})
    assert stop == tt.stop_index["S4"]
    assert plans["a"].leave_at <= hms(8, 10) and plans["a"].arrive_at <= hms(9, 0)
    assert plans["b"].arrive_at <= hms(9, 0)
    # at 08:12 A can no longer make it, B still can: B keeps a plan (plans_to would drop both)
    stop, plans = plans_at(tt, s4, hms(9, 0), {"a": S1, "b": S4}, now=hms(8, 12))
    assert plans["a"] is None and plans["b"] is not None and plans["b"].leave_at >= hms(8, 12)
    assert plans_to(tt, S1, S4, s4, hms(8, 12), deadline=hms(9, 0)) is None
    # only the people asked for are planned
    _, plans = plans_at(tt, s4, hms(9, 0), {"b": S4})
    assert set(plans) == {"b"}
    with pytest.raises(NoStopNearby) as e:
        plans_at(tt, s4, hms(9, 0), {"b": (43.0, 23.3)})
    assert e.value.who == "b"


def test_plans_at_pins_the_platform(tt):
    ps3 = station_target(tt, tt.stop_index["PS3"])
    s3b = tt.stop_index["S3B"]
    stop, plans = plans_at(tt, ps3, hms(9, 30), {"b": S4}, platform=s3b)
    assert stop == s3b
    rides = [l for l in plans["b"].legs if l.kind == "ride"]
    assert rides and rides[-1].to_stop == s3b


@pytest.mark.margins
def test_plans_keep_timetable_margins(tt):
    from meetup.fair import ARRIVE_EARLY_S, BOARD_EARLY_S

    # same case as test_fairest_minimises_worst_arrival, with the real margins
    top = pick_meeting(tt, S1, S4, hms(7, 30), k=1)[0]
    assert top.stop == tt.stop_index["S4"]
    a, b = top.a, top.b
    rides = [l for l in a.legs if l.kind == "ride"]
    assert rides[0].dep == hms(8, 10) and rides[-1].arr == hms(8, 25)
    assert rides[0].dep - a.legs[0].arr == BOARD_EARLY_S  # at the stop 2 min before it leaves
    assert top.meet_at == hms(8, 25) + ARRIVE_EARLY_S  # the vehicle is due 3 min before the meeting
    assert top.worst_s == top.meet_at - hms(7, 30)
    # b is already at the stop: walk only, so no margins
    assert all(l.kind == "walk" for l in b.legs) and b.leave_at == top.meet_at
    # fixed place and time: both margins hold, and nobody is told to leave before now
    _, plans = plans_at(tt, station_target(tt, tt.stop_index["S4"]), hms(9, 0), {"a": S1, "b": S4}, now=hms(7, 30))
    pa = plans["a"]
    rides = [l for l in pa.legs if l.kind == "ride"]
    assert rides[0].dep - pa.legs[0].arr >= BOARD_EARLY_S and hms(9, 0) - rides[-1].arr >= ARRIVE_EARLY_S
    assert plans["b"].arrive_at == hms(9, 0)
    # at 08:09 the last 08:10 from S1 leaves no room for the 2-minute margin, so a cannot get to S4 any more
    assert pick_meeting(tt, S1, S4, hms(8, 9), k=1, targets=[station_target(tt, tt.stop_index["S4"])]) == []
