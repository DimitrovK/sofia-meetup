import importlib.util
from datetime import date
from pathlib import Path

import numpy as np
import pytest

from meetup.places import DEFAULT_PATH, PlaceIndex, load_places, normalize
from meetup.timetable import build_timetable

FIX = Path(__file__).parent / "fixtures"
ROOT = Path(__file__).parent.parent


@pytest.fixture(scope="module")
def tt():
    return build_timetable(FIX / "mini_gtfs", date(2026, 12, 28))


@pytest.fixture(scope="module")
def idx(tt):
    return PlaceIndex(tt, load_places(FIX / "places_mini.json"))


def _script():
    spec = importlib.util.spec_from_file_location("fetch_places", ROOT / "scripts" / "fetch_places.py")
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


def test_category_mapping():
    c = _script().classify
    assert c({"amenity": "cafe"}) == ("coffee", "cafe")
    assert c({"amenity": "ice_cream"})[0] == "coffee"
    assert c({"amenity": "restaurant"})[0] == "food"
    assert c({"amenity": "fast_food"})[0] == "food"
    for k in ("bar", "pub", "biergarten", "nightclub"):
        assert c({"amenity": k})[0] == "drinks"
    assert c({"amenity": "hookah_lounge"})[0] == "shisha"
    assert c({"amenity": "bar", "hookah": "yes"})[0] == "shisha"
    assert c({"amenity": "cafe", "hookah": "only"})[0] == "shisha"
    assert c({"amenity": "cafe", "name": "Nargile Lounge"})[0] == "shisha"
    assert c({"amenity": "bar", "name": "Шиша Бар"})[0] == "shisha"
    assert c({"shop": "mall"}) == ("landmark", "mall")
    for t in ({"amenity": "theatre"}, {"amenity": "cinema"}, {"amenity": "arts_centre"},
              {"tourism": "museum"}, {"tourism": "attraction"}, {"leisure": "park"}):
        assert c(t)[0] == "landmark"
    assert c({"amenity": "bank"}) is None


def test_convert_uses_center_and_drops_unnamed():
    raw = {"elements": [
        {"type": "way", "id": 5, "center": {"lat": 42.7, "lon": 23.3}, "tags": {"amenity": "cafe", "name": "X"}},
        {"type": "node", "id": 6, "lat": 42.7, "lon": 23.3, "tags": {"amenity": "cafe"}},
        {"type": "relation", "id": 7, "tags": {"amenity": "cafe", "name": "NoCoord"}},
    ]}
    out = _script().convert(raw)
    assert [p["id"] for p in out] == ["w5"]
    assert out[0]["lat"] == 42.7


def test_normalize():
    assert normalize("Ринг Мол") == "ring mol"
    assert normalize("  Café  Zoë!! ") == "cafe zoe"
    assert normalize("Щастие Юли") == "shtastie yuli"
    assert normalize("Йордан") == "yordan"


def test_search_cases(idx):
    for q in ("ring mall", "Ринг Мол", "RING", "ring mol", "ринг"):
        r = idx.search(q)
        assert r and r[0]["id"] == "w1", q
    assert idx.search("cafe zoe")[0]["id"] == "n3"
    assert idx.search("zoë")[0]["id"] == "n3"
    assert idx.search("r") == []
    assert idx.search("zzzzqq") == []


def test_search_rank_and_stations(idx):
    r = idx.search("станция")
    ids = [x["id"] for x in r]
    assert "stop:S1" in ids and "stop:PS3" in ids
    assert "stop:S3A" not in ids and "stop:S3B" not in ids  # children folded into the parent
    assert all(x["cat"] == "station" for x in r)
    # word-prefix beats substring; landmark/station beats venue on ties
    assert [x["id"] for x in idx.search("pub")][0] == "n6"
    r = idx.search("bar")
    assert r[0]["id"] == "n4"
    assert set(r[0]) == {"id", "name", "cat", "lat", "lon", "area"}


def test_access_lists(tt, idx):
    i = idx.by_id["n2"]
    assert idx.access[i][0][0] == tt.stop_index["S1"]
    walks = [w for _, w in idx.access[i]]
    assert walks == sorted(walks) and walks[0] > 0
    assert idx.access[idx.by_id["n7"]] == []  # >500 m from any stop
    # flat arrays agree with the lists and are sorted by place
    assert idx.acc_place.dtype == np.int32 and idx.acc_stop.dtype == np.int32 and idx.acc_walk.dtype == np.int32
    assert len(idx.acc_place) == sum(len(a) for a in idx.access)
    assert (np.diff(idx.acc_place) >= 0).all()
    only = idx.acc_stop[idx.acc_place == i]
    assert list(only) == [s for s, _ in idx.access[i]]


def test_venue_mask(idx):
    m = idx.venue_mask("any")
    ids = {p.id for p, k in zip(idx.places, m) if k}
    assert ids == {"n2", "n3", "n4", "n5", "n6"}  # no landmark, no stopless n7
    assert {p.id for p, k in zip(idx.places, idx.venue_mask("coffee")) if k} == {"n2", "n3"}
    assert {p.id for p, k in zip(idx.places, idx.venue_mask("shisha")) if k} == {"n4"}
    assert not idx.venue_mask("food")[idx.by_id["w1"]]


def test_in_circle(idx):
    m = idx.in_circle(42.6900, 23.3200, 300)
    ids = {p.id for p, k in zip(idx.places, m) if k}
    assert ids == {"w1", "n2"}
    assert not idx.in_circle(42.0, 23.0, 300).any()


def test_snapshot_loads():
    ps = load_places(DEFAULT_PATH)
    assert len(ps) > 1000
    cats = {p.cat for p in ps}
    assert cats == {"coffee", "food", "drinks", "shisha", "landmark"}
    assert len({p.id for p in ps}) == len(ps)


# --- search folding, station dedupe, ranking (stub timetable: only stop tables matter) -----------
from types import SimpleNamespace

from meetup.places import Place
from meetup.timetable import RouteInfo


def _stub_tt(stops, dead=()):
    """stops: (id, name, lat, lon, parent_idx); every stop but a parent and those in ``dead`` has service."""
    parents = {s[4] for s in stops if s[4] >= 0}
    return SimpleNamespace(
        stop_ids=[s[0] for s in stops], stop_names=[s[1] for s in stops],
        stop_lat=np.array([s[2] for s in stops], dtype=np.float32),
        stop_lon=np.array([s[3] for s in stops], dtype=np.float32),
        parent=np.array([s[4] for s in stops], dtype=np.int32),
        stop_patterns=[[] if (s[0] in dead or i in parents) else [(0, 0)] for i, s in enumerate(stops)],
        patterns=[SimpleNamespace(route_id="r1")], routes={"r1": RouteInfo("1", 3, "")},
    )


def _pl(id, name, en, cat, kind="x", lat=42.69, lon=23.32):
    return Place(id, name, en, cat, kind, lat, lon)


@pytest.fixture(scope="module")
def sidx():
    stops = [
        ("N1", "NDK", 42.6850, 23.3190, -1), ("N2", "NDK", 42.6853, 23.3192, -1),
        ("N3", "NDK", 42.6848, 23.3188, -1),
        ("D1", "DANON SERDIKA AD", 42.7000, 23.3300, -1), ("D2", "DANON SERDIKA AD", 42.7010, 23.3310, -1),
        ("P", "SERDIKA", 42.6970, 23.3330, -1), ("PC", "SERDIKA", 42.6971, 23.3331, 5),
        ("F1", "FAR NDK", 42.7500, 23.4000, -1), ("F2", "FAR NDK", 42.7502, 23.4002, -1),
        ("G1", "NDK", 42.7300, 23.4500, -1),  # same name, > 400 m away: separate station
    ]
    places = [
        _pl("w1", "Sofia Ring Mall", None, "landmark", "mall"),
        _pl("w2", "Огърличесто бърне", "Ring Necklace Sweater", "landmark", "park"),
        _pl("w3", "Mall of Sofia", "Mall of Sofia", "landmark", "mall"),
        _pl("w4", "Serdika Center", "Serdika Center", "landmark", "mall"),
        _pl("w5", "Ринг кафе", None, "coffee", "cafe"),
    ]
    return PlaceIndex(_stub_tt(stops), places)


def test_normalize_folds_loanwords():
    assert normalize("Mall") == normalize("Мол") == "mol"
    assert normalize("Център") == normalize("Center") == normalize("Centre") == "tsentar"
    assert normalize("Сердика център") == normalize("Serdika Center")
    assert normalize("Ring Mall") == "ring mol"
    assert normalize("Park") == "park"


def test_search_ring_mall_variants_first(sidx):
    for q in ("Ринг Мол", "ring mall", "ring mol", "RING"):
        assert sidx.search(q)[0]["id"] == "w1", q
    assert sidx.search("Мол София")[0]["id"] == "w3"
    assert sidx.search("Сердика център")[0]["id"] == "w4"


def test_station_dedupe(sidx):
    ndk = [r for r in sidx.search("ndk") if r["cat"] == "station" and r["name"] == "NDK"]
    assert len(ndk) == 2  # the 3 close platforms collapse; the far one stays
    far = [r for r in sidx.search("far ndk")]
    assert len([r for r in far if r["name"] == "FAR NDK"]) == 1
    assert len([r for r in sidx.search("danon serdika")]) == 1
    # parent station wins the group
    ser = [r for r in sidx.search("serdika") if r["name"] == "SERDIKA"]
    assert [r["id"] for r in ser] == ["stop:P"]


def test_rank_primary_and_whole_word(sidx):
    ids = [r["id"] for r in sidx.search("ring")]
    assert ids.index("w1") < ids.index("w2")  # name match beats English-only match
    # whole word beats prefix: "ring" whole in "Sofia Ring Mall" vs prefix in "Ringo"
    idx2 = PlaceIndex(_stub_tt([("A", "X", 42.0, 23.0, -1)]), [
        _pl("a", "Ringo Bar", None, "landmark"), _pl("b", "Sofia Ring", None, "coffee")])
    assert [r["id"] for r in idx2.search("ring")] == ["b", "a"]


# --- review fix: no unservable stops in search --------------------------------------------------


def test_search_never_offers_stops_without_service():
    # V0 sits at the cluster centre but has no service; its served namesakes V1/V2 are close by.
    # GHOST has no service and no namesake; DEADP is a parent whose only platform is dead too.
    stops = [
        ("V1", "VITOSHA", 42.6800, 23.3000, -1), ("V0", "VITOSHA", 42.6802, 23.3002, -1),
        ("V2", "VITOSHA", 42.6804, 23.3004, -1),
        ("G", "GHOST STOP", 42.6900, 23.3100, -1),
        ("DEADP", "DEAD STATION", 42.7000, 23.3200, -1), ("DEADC", "DEAD STATION", 42.7001, 23.3201, 4),
    ]
    idx = PlaceIndex(_stub_tt(stops, dead={"V0", "G", "DEADC"}), [])
    assert [r["id"] for r in idx.search("vitosha")] in (["stop:V1"], ["stop:V2"])
    assert idx.search("ghost") == []
    assert idx.search("dead station") == []


def test_every_station_search_result_resolves(tt, tmp_path):
    import shutil

    from meetup.fair import station_target
    from meetup.timetable import build_timetable as build
    # the mini feed plus a stop without service named like S2, next to it, and one with a unique name
    dst = tmp_path / "gtfs"
    shutil.copytree(FIX / "mini_gtfs", dst)
    with (dst / "stops.txt").open("a") as f:
        f.write("S2X,9,СТАНЦИЯ ДВЕ,42.6951,23.3301,0,\nZZ,10,ПРАЗНА,42.6960,23.3310,0,\n")
    tt2 = build(dst, date(2026, 12, 28))
    idx = PlaceIndex(tt2, [])
    for q in ("станция", "stantsiya dve", "празна", "ТРАМВАЙНА"):
        for r in idx.search(q):
            si = tt2.stop_index[r["id"][5:]]
            assert station_target(tt2, si) is not None, (q, r)
    assert [r["id"] for r in idx.search("stantsiya dve")] == ["stop:S2"]
    assert idx.search("prazna") == []


# --- search labels: lines for stations, area for places -----------------------------------------


def test_station_results_carry_lines(idx):
    by_id = {r["id"]: r for r in idx.search("станция")}
    m1 = [{"name": "M1", "type": 1}]
    assert by_id["stop:PS3"]["lines"] == m1  # a parent station: its platforms' lines
    assert by_id["stop:S1"]["lines"] == m1
    assert [r["lines"] for r in idx.search("трамвайна")] == [[{"name": "5", "type": 0}]] * 2
    assert all("area" not in r for r in idx.search("станция"))


def test_place_results_carry_area(idx):
    r = idx.search("ring")[0]
    assert r["id"] == "w1" and r["area"] == "СТАНЦИЯ ЕДНО" and "lines" not in r
    assert idx.search("pub")[0]["area"] == "СТАНЦИЯ ТРИ"
    far = PlaceIndex(idx.tt, [_pl("x", "Nowhere Cafe", None, "coffee", lat=42.0, lon=23.0)])
    assert far.search("nowhere")[0]["area"] is None


def test_line_order_by_mode_then_number():
    from meetup.places import stop_lines
    names = [("b10", "10", 3), ("t1", "1", 0), ("m2", "M2", 1), ("e", "E186", 11), ("b3", "3", 3),
             ("b10tm", "10TM", 3), ("m1", "M1", 1), ("t1b", "1", 3)]
    tt = SimpleNamespace(
        patterns=[SimpleNamespace(route_id=rid) for rid, _, _ in names],
        routes={rid: RouteInfo(n, t, "") for rid, n, t in names},
        stop_patterns=[[(k, 0) for k in range(4)], [(k, 0) for k in range(4, len(names))]],
    )
    got = [(l["name"], l["type"]) for l in stop_lines(tt, [0, 1])]
    # metro, tram, trolleybus, bus; tram 1 and bus 1 stay apart
    assert got == [("M1", 1), ("M2", 1), ("1", 0), ("E186", 11), ("1", 3), ("3", 3), ("10", 3), ("10TM", 3)]
    assert [(l["name"], l["type"]) for l in stop_lines(tt, [0])] == [("M2", 1), ("1", 0), ("E186", 11), ("10", 3)]
