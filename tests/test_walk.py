from datetime import date
from pathlib import Path

from meetup.timetable import build_timetable
from meetup.walk import haversine_m, nearby_stops, walk_seconds

FIXTURE = Path(__file__).parent / "fixtures" / "mini_gtfs"
D = date(2026, 12, 28)


def test_haversine_known_distance():
    # Serdica -> NDK
    d = haversine_m(42.6977, 23.3219, 42.6851, 23.3190)
    assert abs(d - 1420) <= 30


def test_walk_seconds_uses_detour_and_5kmh():
    assert walk_seconds(1000) == 936


def test_nearby_excludes_beyond_800m():
    tt = build_timetable(FIXTURE, D)
    ix = tt.stop_index
    # standing on S1: S1 is at 0 s, S2 is roughly 1 km away
    res = nearby_stops(tt, 42.6900, 23.3200)
    assert (ix["S1"], 0) in res
    assert ix["S2"] not in [i for i, _ in res]
    assert all(s <= walk_seconds(800) for _, s in res)


def test_nearby_sorted_by_walk_seconds():
    tt = build_timetable(FIXTURE, D)
    res = nearby_stops(tt, 42.6900, 23.3200, radius_m=5000)
    secs = [s for _, s in res]
    assert secs == sorted(secs)
    assert len(res) > 1


def test_nearby_empty_far_away():
    tt = build_timetable(FIXTURE, D)
    assert nearby_stops(tt, 42.0, 23.0) == []


def test_nearby_only_boardable_stops():
    tt = build_timetable(FIXTURE, D)
    ix = tt.stop_index
    # PS3 is the parent station (location_type 1) at the exact spot of S3A/S3B
    res = [i for i, _ in nearby_stops(tt, 42.7000, 23.3400)]
    assert ix["PS3"] not in res
    assert ix["S3A"] in res
    assert all(tt.stop_patterns[i] for i in res)
