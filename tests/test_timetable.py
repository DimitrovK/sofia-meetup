from datetime import date
from pathlib import Path

import numpy as np

from meetup.timetable import build_timetable, load, save

FIXTURE = Path(__file__).parent / "fixtures" / "mini_gtfs"
D = date(2026, 12, 28)


def pattern_for(tt, route_id, first_stop_id):
    first = tt.stop_index[first_stop_id]
    found = [p for p in tt.patterns if p.route_id == route_id and p.stops[0] == first]
    assert len(found) == 1
    return found[0]


def test_patterns_group_identical_stop_sequences():
    tt = build_timetable(FIXTURE, D)
    m1 = [p for p in tt.patterns if p.route_id == "M1"]
    assert len(m1) == 2  # forward and reverse
    fwd = pattern_for(tt, "M1", "S1")
    assert len(fwd.trips) == 2
    # sorted by first departure: M1_a (07:10) before M1_b (08:10)
    assert [tt.trip_ids[i] for i in fwd.trips] == ["M1_a", "M1_b"]
    assert fwd.dep[:, 0].tolist() == [7 * 3600 + 600, 8 * 3600 + 600]
    assert fwd.arr.shape == (2, 4)
    assert len(tt.patterns) == 3  # + the tram pattern


def test_times_are_seconds_since_midnight_and_past_midnight_kept():
    tt = build_timetable(FIXTURE, D)
    tram = pattern_for(tt, "T5", "T1")
    late = [i for i, t in enumerate(tram.trips) if tt.trip_ids[t] == "T5_late"]
    assert len(late) == 1
    assert tram.arr[late[0], 1] == 87000  # 24:10:00


def test_previous_day_overlap_shifted_back():
    tt = build_timetable(FIXTURE, D)
    tram = pattern_for(tt, "T5", "T1")
    prev = [i for i, t in enumerate(tram.trips) if tt.trip_ids[t] == "T5_late@prev"]
    assert len(prev) == 1
    assert tram.arr[prev[0], 1] == 600  # 24:10 yesterday = 00:10 today
    assert tram.dep[prev[0], 0] == 23 * 3600 + 55 * 60 - 86400
    # trips of yesterday that do not run past midnight are not included
    assert "T5_a@prev" not in tt.trip_ids
    assert tram.trips[0] == tram.trips[prev[0]]  # earliest first departure


def test_only_trips_active_on_service_date():
    assert len(build_timetable(FIXTURE, D).trip_ids) > 0
    tt = build_timetable(FIXTURE, date(2026, 12, 30))
    assert tt.trip_ids == []
    assert tt.patterns == []


def test_day_after_last_service_only_has_overlap():
    tt = build_timetable(FIXTURE, date(2026, 12, 29))
    assert tt.trip_ids == ["T5_late@prev"]  # S1 ran on the 28th, nothing today


def test_exception_type_2_removes_service():
    tt = build_timetable(FIXTURE, D)
    assert all(not t.startswith("S9") for t in tt.trip_ids)


def test_footpaths_from_transfers_and_parent_station():
    tt = build_timetable(FIXTURE, D)
    ix = tt.stop_index
    assert (ix["T1"], 120) in tt.footpaths[ix["S3A"]]
    a, b = ix["S3A"], ix["S3B"]
    assert (b, 60) in tt.footpaths[a]
    assert (a, 60) in tt.footpaths[b]
    assert tt.parent[a] == ix["PS3"] and tt.parent[ix["S1"]] == -1


def test_english_names_used():
    tt = build_timetable(FIXTURE, D)
    assert tt.stop_names[tt.stop_index["S4"]] == "STATION FOUR"
    assert tt.stop_names[tt.stop_index["S1"]] == "СТАНЦИЯ ЕДНО"  # no translation
    fwd = pattern_for(tt, "M1", "S1")
    assert tt.trip_headsign[fwd.trips[0]] == "STATION FOUR"


def test_stop_patterns_and_routes():
    tt = build_timetable(FIXTURE, D)
    fwd_idx = tt.patterns.index(pattern_for(tt, "M1", "S1"))
    assert (fwd_idx, 1) in tt.stop_patterns[tt.stop_index["S2"]]
    assert tt.routes["M1"].type == 1 and tt.routes["M1"].color == "EB2227"
    assert tt.routes["T5"].short_name == "5"


def test_metro_shapes_and_stations():
    tt = build_timetable(FIXTURE, D)
    assert list(tt.metro_shapes) == ["M1"]
    assert tt.metro_shapes["M1"][0] == [23.32, 42.69]  # [lon, lat]
    assert len(tt.metro_shapes["M1"]) == 4
    ix = tt.stop_index
    # S3A/S3B collapse to their parent station
    assert tt.metro_stations == sorted({ix["S1"], ix["S2"], ix["PS3"], ix["S4"]})


def test_trips_do_not_overtake_within_pattern():
    tt = build_timetable(FIXTURE, D)
    for p in tt.patterns:
        assert np.all(np.diff(p.arr, axis=0) >= 0)
        assert np.all(np.diff(p.dep, axis=0) >= 0)


def test_save_load_roundtrip(tmp_path):
    tt = build_timetable(FIXTURE, D)
    path = tmp_path / "tt.pkl"
    save(tt, path)
    back = load(path)
    assert back.service_date == D
    assert back.stop_ids == tt.stop_ids
    assert back.trip_ids == tt.trip_ids
    assert np.array_equal(back.patterns[0].dep, tt.patterns[0].dep)
    assert back.footpaths == tt.footpaths



def test_simplify_keeps_ends_and_corners():
    from meetup.timetable import simplify
    line = [[23.30, 42.70], [23.3001, 42.70000001], [23.302, 42.70], [23.302, 42.702]]
    out = simplify(line, tol_m=5)
    assert out[0] == [23.3, 42.7] and out[-1] == [23.302, 42.702]
    assert [23.302, 42.7] in out and len(out) == 3


def test_route_shapes_per_direction():
    from datetime import date as _d
    tt = build_timetable(Path(__file__).parent / "fixtures" / "mini_gtfs", _d(2026, 12, 28))
    assert list(tt.route_shapes) == ["M1"] and len(tt.route_shapes["M1"]) == 1
