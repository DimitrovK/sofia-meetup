"""Pure helpers behind the lab measurement scripts."""
import random
from datetime import date
from pathlib import Path

import numpy as np
import pytest

from lab.common import OriginSampler, metro_bbox, pctl
from lab.fairness import DEPARTURES, RULES, baselines, best_simple, place_worst, summarise
from lab.live_coverage import active_trips, aggregate, delay_summary, mode_name, next_stop_delay, usable_polls
from meetup.raptor import INF
from meetup.timetable import build_timetable
from meetup.walk import haversine_m, nearby_stops

FIXTURE = Path(__file__).parent / "fixtures" / "mini_gtfs"


@pytest.fixture(scope="module")
def tt():
    return build_timetable(FIXTURE, date(2026, 12, 28))


def test_pctl():
    assert pctl([], 50) is None
    assert pctl([1, 2, 3, 4, 5], 50) == 3
    assert pctl([0, 10], 90) == pytest.approx(9)


def test_sampler_points_have_a_stop_and_rejections_counted(tt):
    s = OriginSampler(tt, random.Random(1))
    s.bbox = (42.60, 42.78, 23.20, 23.45)  # much bigger than the tiny fixture: forces rejections
    for _ in range(5):
        assert nearby_stops(tt, *s.point())
    assert s.rejections > 0
    la0, la1, lo0, lo1 = metro_bbox(tt)
    assert la0 < la1 and lo0 < lo1


def _arrs(tt, now, reach_a, reach_b):
    n = len(tt.stop_ids)
    arr_a, arr_b = np.full(n, INF, dtype=np.int64), np.full(n, INF, dtype=np.int64)
    for name, t in reach_a.items():
        arr_a[tt.stop_index[name]] = now + t
    for name, t in reach_b.items():
        arr_b[tt.stop_index[name]] = now + t
    return arr_a, arr_b


def test_place_worst_scores_best_platform(tt):
    now = 8 * 3600
    # S3A and S3B are platforms of one parent place; the place is scored at its better platform
    arr_a, arr_b = _arrs(tt, now, {"S3A": 900, "S3B": 600}, {"S3A": 700, "S3B": 1000})
    pw = place_worst(tt, arr_a, arr_b, now)
    place = int(tt.parent[tt.stop_index["S3A"]])
    assert place == int(tt.parent[tt.stop_index["S3B"]]) and place >= 0
    assert pw[place] == 900  # min(max(900,700), max(600,1000)) = 900
    arr_a2, arr_b2 = _arrs(tt, now, {"S3A": 3 * 3600}, {"S3A": 100})
    assert place not in place_worst(tt, arr_a2, arr_b2, now)  # beyond the 2 h horizon


def test_naive_baseline_picks_the_stop_nearest_the_midpoint(tt):
    now = 8 * 3600
    a, b = (42.6900, 23.3200), (42.7050, 23.3500)  # S1 and S4; S2 (42.695, 23.33) lies nearest the midpoint
    names = ["S1", "S2", "S4"]
    arr_a, arr_b = _arrs(tt, now, dict.fromkeys(names, 600), dict.fromkeys(names, 600))
    base = baselines(tt, a, b, arr_a, arr_b, now, metro_places=[])
    assert base["naive"][0] == tt.stop_index["S2"]
    assert base["metro"] is None  # no metro place -> rule has no candidate
    # S2 unreachable for b: the nearer of S1 / S4 wins instead, never the far stop
    b = (42.7050, 23.3600)  # midpoint moves east: S4 now clearly nearer than S1
    names2 = ["S1", "S4"]
    arr_a, arr_b = _arrs(tt, now, dict.fromkeys(names, 600), dict.fromkeys(names2, 600))
    mlat, mlon = (a[0] + b[0]) / 2, (a[1] + b[1]) / 2
    d = {n: haversine_m(mlat, mlon, tt.stop_lat[tt.stop_index[n]], tt.stop_lon[tt.stop_index[n]]) for n in names2}
    assert base_place(tt, baselines(tt, a, b, arr_a, arr_b, now, metro_places=[])["naive"]) == min(d, key=d.get) == "S4"
    # nothing reachable: no candidates at all
    arr_a, arr_b = _arrs(tt, now, {}, {})
    assert all(v is None for v in baselines(tt, a, b, arr_a, arr_b, now).values())


def base_place(tt, v):
    return next(n for n, i in tt.stop_index.items() if i == v[0] and n in ("S1", "S2", "S4"))


def test_near_rule_prefers_lowest_worst_within_radius_then_falls_back(tt):
    now = 8 * 3600
    a = b = (42.6950, 23.3300)  # midpoint at S2
    arr_a, arr_b = _arrs(tt, now, {"S2": 900, "S1": 300, "S4": 100}, {"S2": 900, "S1": 300, "S4": 100})
    near = baselines(tt, a, b, arr_a, arr_b, now, metro_places=[])["near"]
    # S1 is ~700 m away (outside 500 m, inside 1 km); only S2 qualifies at 500 m
    assert near[0] == tt.stop_index["S2"]
    arr_a, arr_b = _arrs(tt, now, {"S1": 300}, {"S1": 300})  # S2 unreachable: widen to 1 km, find S1
    near = baselines(tt, a, b, arr_a, arr_b, now, metro_places=[])["near"]
    assert near is not None and near[0] == tt.stop_index["S1"]


def test_best_simple_takes_min_of_three_rules():
    base = {"naive": (1, 100), "metro": (2, 900), "near": (3, 700), "serdica": None}
    assert best_simple(base) == ("near", 700)
    assert best_simple({"naive": (1, 1), "metro": None, "near": None, "serdica": None}) is None


def test_fairness_summary_gain_bands_and_threshold():
    def rec(dist, gain, metro=False):
        r = {"has_suggestion": True, "fair_is_metro": metro, "fair_worst_min": 20.0, "depart": "08:00", "origin_dist_m": dist}
        for k in ("best", *RULES):
            r[f"{k}_gain_min"] = gain
        r["best_rule"] = "near"
        return r
    rs = [rec(1000, 1.0), rec(3000, 2.0), rec(3500, 10.0, True), rec(12000, 30.0), {"has_suggestion": False, "depart": "18:00"}]
    s = summarise(rs, {})
    assert s["records_with_no_suggestion"] == 1
    o = s["overall"]
    assert o["n"] == 4 and o["best"]["share_gain_gt_2min"] == 0.5  # exactly 2.0 is not "more than 2"
    assert o["share_fairest_is_metro"] == 0.25 and o["best"]["negative_gain"] == 0
    assert [v["n"] for v in s["by_distance_band"].values()] == [1, 2, 0, 1]
    assert s["by_distance_band"]["2-5 km"]["best"]["gain_min_median"] == 6.0
    assert set(s["by_departure"]) == set(DEPARTURES)


def test_delay_summary():
    d = delay_summary([-90, 0, 30, 130, 300])
    assert d["n"] == 5 and d["p50_s"] == 30
    assert d["share_late_gt_2min"] == 0.4 and d["share_early_gt_1min"] == 0.2
    assert delay_summary([])["p50_s"] is None


def test_mode_names():
    assert [mode_name(t) for t in (0, 3, 11, 1, 2, None)] == ["tram", "bus", "trolleybus", "metro", "other", "unknown"]


def test_active_trips_and_aggregate(tt):
    # find any trip, query at the middle of its run
    p = next(p for p in tt.patterns if len(p.trips))
    now = (int(p.dep[0, 0]) + int(p.arr[0, -1])) // 2
    act = active_trips(tt, now)
    ti = int(p.trips[0])
    assert any(ti == t[0] for ts in act.values() for t in ts)
    assert not any(ti == t[0] for ts in active_trips(tt, int(p.arr[0, -1]) + 1).values() for t in ts)

    class Snap(dict):
        def __call__(self, ti, k):
            return self.get(ti, 0)

    snap = Snap({ti: 0})
    pi = next(i for i, q in enumerate(tt.patterns) if q is p)
    assert next_stop_delay(tt, snap, ti, pi, 0, now) == 0
    agg = aggregate(tt, snap, [], now)
    total_active = sum(m["active_trips"] for m in agg.values())
    assert total_active == sum(len(v) for v in act.values())
    assert sum(m["with_updates"] for m in agg.values()) == 1
    for m in agg.values():
        assert m["share_with_updates"] is None or 0 <= m["share_with_updates"] <= 1


def test_usable_polls_excludes_fetch_errors_and_failed_polls():
    rs = [{"modes": {}, "fetch_errors_this_poll": 0}, {"modes": {}, "fetch_errors_this_poll": 1},
          {"error": "ValueError"}, {"modes": {}, "fetch_errors_this_poll": 0, "error": "X"}]
    assert usable_polls(rs) == [rs[0]]


def test_by_rooms_splits_no_connection_from_failures():
    from lab.bench import by_rooms
    samples = [
        {"rooms_before": 1, "outcome": "suggestions", "ms": 1300.0},
        {"rooms_before": 2, "outcome": "no_connection", "ms": 1200.0},
        {"rooms_before": 3, "outcome": "http_504", "ms": None},
        {"rooms_before": 4, "outcome": "exception:TimeoutError", "ms": None},
        {"rooms_before": 5, "outcome": "timeout", "ms": 20000.0},
        {"rooms_before": 40, "outcome": "no_connection", "ms": 1100.0},
        {"rooms_before": None, "outcome": "http_504", "ms": None},
    ]
    got = by_rooms(samples)
    assert got["0-9 rooms"] == {"samples": 5, "with_suggestions": 1, "no_connection": 1, "failed": 3,
                                "median_ms": 1300.0, "max_ms": 1300.0, "answered": 2,
                                "answered_median_ms": 1250.0, "answered_max_ms": 1300.0}
    assert got["30+ rooms"]["no_connection"] == 1 and got["30+ rooms"]["failed"] == 0
    assert got["10-29 rooms"]["samples"] == 0
