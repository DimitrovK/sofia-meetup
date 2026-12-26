from datetime import date
from pathlib import Path

import pytest

from meetup.fair import NoStopNearby, Plan, Suggestion, _rank_key, pick_meeting, plans_to
from meetup.timetable import build_timetable
from meetup.walk import nearby_stops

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
