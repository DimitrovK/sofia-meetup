import json
import re
from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from meetup.assistant import FEW_SHOTS, RESPONSE_SCHEMA, Ask, build_messages, parse_reply, resolve_time
from meetup.places import CATS

SOFIA = ZoneInfo("Europe/Sofia")
NOW = datetime(2026, 12, 29, 17, 30, tzinfo=SOFIA)  # a Tuesday


def test_messages_carry_only_text_and_clock():
    msgs = build_messages("кафе в Лозенец в 19:00", NOW)
    blob = json.dumps(msgs, ensure_ascii=False)
    assert "17:30" in blob and "Tuesday" in blob and "кафе в Лозенец в 19:00" in blob
    assert msgs[-1] == {"role": "user", "content": "кафе в Лозенец в 19:00"}
    assert not re.search(r"\d{2}\.\d{3,}", blob)  # no coordinates anywhere


def test_clock_only_in_system_message():
    msgs = build_messages("hi", NOW)
    assert msgs[0]["role"] == "system" and "17:30, Tuesday" in msgs[0]["content"]
    assert "17:30" not in msgs[-1]["content"]


def test_system_prompt_rules_and_lists():
    system = build_messages("x", NOW)[0]["content"]
    for word in ("coffee", "shisha", "station", "anywhere", "area", "place", "in_min", "tomorrow",
                 "coordinates", "data"):
        assert word in system


def test_few_shots_shape_and_valid():
    assert 4 <= len(FEW_SHOTS) <= 6
    for text, reply in FEW_SHOTS:
        assert parse_reply(json.dumps(reply)).intent == reply["intent"]
        assert text in json.dumps(build_messages("x", NOW), ensure_ascii=False)
    assert {r["intent"] for _, r in FEW_SHOTS} == {"meetup", "line", "stop", "unknown"}


def test_schema_strict_and_enums():
    js = RESPONSE_SCHEMA["json_schema"]
    assert RESPONSE_SCHEMA["type"] == "json_schema" and js["name"] == "ask" and js["strict"] is True
    sch = js["schema"]
    fields = {"intent", "cat", "mode", "name", "at", "in_min", "line", "stop"}
    assert set(sch["properties"]) == fields and set(sch["required"]) == fields
    assert sch["additionalProperties"] is False
    assert sch["properties"]["intent"]["enum"] == ["meetup", "line", "stop", "unknown"]
    assert sch["properties"]["cat"]["enum"] == [*CATS, None]
    assert sch["properties"]["mode"]["enum"] == ["anywhere", "area", "place", None]


def test_parse_valid_meetup():
    a = parse_reply('{"intent":"meetup","cat":"coffee","mode":"area","name":"Лозенец","at":"19:00",'
                    '"in_min":null,"line":null,"stop":null}')
    assert a == Ask("meetup", cat="coffee", mode="area", name="Лозенец", at="19:00")


def test_parse_all_defaults_meetup():
    assert parse_reply('{"intent":"meetup"}') == Ask("meetup")


@pytest.mark.parametrize("raw", ["not json", "[]", '{"intent":"chat"}', '{"intent":"meetup","cat":"bar"}',
                                 '{"intent":"meetup","mode":"nearby"}', '{"intent":"line"}',
                                 '{"intent":"stop","stop":""}', '{"intent":"line","line":""}', "",
                                 '{"cat":"coffee"}'])
def test_parse_rejects_off_list(raw):
    assert parse_reply(raw).intent == "unknown"


def test_parse_line_and_stop():
    assert parse_reply('{"intent":"line","line":"280"}') == Ask("line", line="280")
    assert parse_reply('{"intent":"stop","stop":"Serdika"}') == Ask("stop", stop="Serdika")


def test_parse_drops_bad_time_and_extra_keys():
    a = parse_reply('{"intent":"meetup","cat":"food","mode":"anywhere","at":"7pm","lat":42.69}')
    assert a == Ask("meetup", cat="food", mode="anywhere")


@pytest.mark.parametrize("at,ok", [("00:00", True), ("23:59", True), ("24:00", False), ("19:60", False),
                                   ("9:00", False), ("19:00 ", False), ("19:00\n", False), (1900, False)])
def test_parse_at_pattern(at, ok):
    a = parse_reply(json.dumps({"intent": "meetup", "at": at}))
    assert a.at == (at if ok else None)


def test_parse_truncates_and_strips_strings():
    a = parse_reply(json.dumps({"intent": "meetup", "mode": "place", "name": "  " + "я" * 500 + "  "}))
    assert a.name == "я" * 80
    a = parse_reply(json.dumps({"intent": "line", "line": "x" * 300}))
    assert a.line == "x" * 80
    a = parse_reply(json.dumps({"intent": "stop", "stop": " Serdika "}))
    assert a.stop == "Serdika"
    assert len(parse_reply(json.dumps({"intent": "stop", "stop": "y" * 81 + " "})).stop) == 80
    assert parse_reply(json.dumps({"intent": "stop", "stop": "   "})) == Ask("unknown")


@pytest.mark.parametrize("v,ok", [(1, True), (720, True), (0, False), (721, False), (-5, False),
                                  (30.5, False), ("30", False), (True, False)])
def test_parse_in_min_range(v, ok):
    a = parse_reply(json.dumps({"intent": "meetup", "in_min": v}))
    assert a.in_min == (v if ok else None)


def test_resolve_time():
    assert resolve_time(Ask("meetup", at="19:00"), NOW) == ("19:00", None)
    assert resolve_time(Ask("meetup", at="17:29"), NOW) == (None, "time_passed")
    assert resolve_time(Ask("meetup", in_min=45), NOW) == ("18:15", None)
    late = NOW.replace(hour=23, minute=50)
    assert resolve_time(Ask("meetup", in_min=30), late) == ("00:20", None)
    assert resolve_time(Ask("meetup"), NOW) == (None, None)


def test_resolve_time_now_is_not_past():
    assert resolve_time(Ask("meetup", at="17:30"), NOW) == ("17:30", None)


@pytest.mark.parametrize("raw", ["[" * 100000, '{"a":' * 100000])
def test_parse_deeply_nested_never_raises(raw):
    assert parse_reply(raw).intent == "unknown"


# --- resolve --------------------------------------------------------------------------------------------
from datetime import date
from pathlib import Path

from meetup.assistant import DISTRICTS_PATH, District, load_districts, resolve
from meetup.places import Place, PlaceIndex
from meetup.timetable import build_timetable

FIX = Path(__file__).parent / "fixtures"
LOZ = District("Лозенец", ("Лозенец", "Lozenets", "lozenets"), 42.6735, 23.3257, 1200)
MLA = District("Младост 1", ("Младост 1", "Mladost 1", "mladost"), 42.6582, 23.3699, 1500)
CEN = District("Център", ("Център", "Centre", "downtown"), 42.6968, 23.3209, 1200)


@pytest.fixture(scope="module")
def tt():
    return build_timetable(FIX / "mini_gtfs", date(2026, 12, 28))


@pytest.fixture(scope="module")
def small_index(tt):
    return PlaceIndex(tt, [
        Place("w1", "Ринг Мол", "Ring Mall", "landmark", "mall", 42.6902, 23.3203),
        Place("w2", "Мол Парадайс", None, "landmark", "mall", 42.6903, 23.3205),
        Place("n2", "Кафе Едно", None, "coffee", "cafe", 42.6903, 23.3205),
    ])


@pytest.fixture(scope="module")
def districts():
    return [LOZ, MLA, CEN]


def test_area_district_latin(tt, small_index, districts):
    r = resolve(Ask("meetup", cat="coffee", mode="area", name="lozenets", at="19:00"), tt, small_index, districts, NOW)
    assert r["fields"]["area"] == {"lat": LOZ.lat, "lon": LOZ.lon, "radius_m": 1200}
    assert r["fields"]["deadline"] == "19:00" and r["error"] is None and r["fields"]["cat"] == "coffee"
    assert r["fields"]["area_name"] == LOZ.name and r["fields"]["place_name"] is None
    assert "deadline_wanted" not in r["fields"]


def test_area_district_cyrillic_and_alias(tt, small_index, districts):
    for name, d in (("в Лозенец", None), ("ЛОЗЕНЕЦ", LOZ), ("Mladost", MLA), ("Downtown", CEN)):
        r = resolve(Ask("meetup", mode="area", name=name), tt, small_index, districts, NOW)
        if d is None:
            assert r["fields"]["area"] is None  # not an exact name: never guessed
        else:
            assert r["fields"]["area"]["lat"] == d.lat and r["fields"]["area"]["radius_m"] == d.radius_m


def test_area_unknown_not_found(tt, small_index, districts):
    r = resolve(Ask("meetup", mode="area", name="Narnia"), tt, small_index, districts, NOW)
    assert r["error"] == "not_found" and r["fields"]["area"] is None


def test_place_exact_fills(tt, small_index, districts):
    r = resolve(Ask("meetup", mode="place", name="Ring Mall"), tt, small_index, districts, NOW)
    assert r["fields"]["place_id"] == "w1" and r["error"] is None
    assert r["fields"]["place_name"] == "Ринг Мол" and r["fields"]["area_name"] is None


def test_place_ambiguous_gives_candidates(tt, small_index, districts):
    r = resolve(Ask("meetup", mode="place", name="mall"), tt, small_index, districts, NOW)
    assert r["fields"]["place_id"] is None and 2 <= len(r["candidates"]) <= 5
    assert {c["kind"] for c in r["candidates"]} <= {"place", "station"} and all("id" in c for c in r["candidates"])


def test_place_mode_beats_district(tt, districts):
    idx = PlaceIndex(tt, [Place("p1", "Лозенец", None, "landmark", "park", 42.69, 23.33)])
    r = resolve(Ask("meetup", mode="place", name="Лозенец"), tt, idx, districts, NOW)
    assert r["fields"]["place_id"] == "p1" and r["fields"]["area"] is None


def test_place_without_index(tt, districts):
    r = resolve(Ask("meetup", mode="place", name="Ring Mall"), tt, None, districts, NOW)
    assert r["error"] == "not_found"


def test_not_found(tt, small_index, districts):
    assert resolve(Ask("stop", stop="nowhere-xyz"), tt, small_index, districts, NOW)["error"] == "not_found"
    assert resolve(Ask("line", line="9999"), tt, small_index, districts, NOW)["error"] == "not_found"


def test_line_exact(tt, small_index, districts):
    r = resolve(Ask("line", line="5"), tt, small_index, districts, NOW)
    assert r["fields"] == {"route_id": "T5"} and r["error"] is None
    r = resolve(Ask("line", line="M1"), tt, small_index, districts, NOW)
    assert r["fields"] == {"route_id": "M1"}


def test_line_prefix_gives_candidates(tt, small_index, districts):
    r = resolve(Ask("line", line="m"), tt, small_index, districts, NOW)
    assert r["fields"] == {} and r["candidates"][0]["kind"] == "line" and "type" in r["candidates"][0]


def test_stop_single(tt, small_index, districts):
    for q in ("СТАНЦИЯ ЕДНО", "stantsiya edno", "станция едно"):
        r = resolve(Ask("stop", stop=q), tt, small_index, districts, NOW)
        assert r["fields"]["stop_id"] == "S1" and r["fields"]["name"] == "СТАНЦИЯ ЕДНО", q
        assert r["fields"]["lat"] == pytest.approx(42.69, abs=1e-4)


def test_stop_platforms_pick_busiest(tt, small_index, districts):
    r = resolve(Ask("stop", stop="станция три"), tt, small_index, districts, NOW)
    assert r["fields"]["stop_id"] in ("S3A", "S3B", "PS3") and r["error"] is None


def test_stop_ambiguous_candidates(tt, small_index, districts):
    r = resolve(Ask("stop", stop="станция"), tt, small_index, districts, NOW)
    assert r["fields"] == {} and 2 <= len(r["candidates"]) <= 5
    assert all(c["kind"] == "stop" for c in r["candidates"])


def test_time_passed_passes_through(tt, small_index, districts):
    r = resolve(Ask("meetup", mode="anywhere", at="09:00"), tt, small_index, districts, NOW)
    assert r["error"] == "time_passed" and r["fields"]["deadline"] is None
    assert r["fields"]["deadline_wanted"] == "09:00"


def test_in_min_becomes_deadline(tt, small_index, districts):
    r = resolve(Ask("meetup", in_min=45), tt, small_index, districts, NOW)
    assert r["fields"]["deadline"] == "18:15" and r["fields"]["cat"] == "any" and r["fields"]["mode"] == "anywhere"


def test_unknown(tt, small_index, districts):
    assert resolve(Ask("unknown"), tt, small_index, districts, NOW) == {
        "intent": "unknown", "fields": {}, "candidates": [], "error": None}


@pytest.mark.parametrize("name", ["", " ", "!!", "a", "я", "---", "Ъ"])
def test_resolve_never_raises(tt, small_index, districts, name):
    for ask in (Ask("meetup", mode="area", name=name), Ask("meetup", mode="place", name=name),
                Ask("line", line=name), Ask("stop", stop=name)):
        r = resolve(ask, tt, small_index, districts, NOW)
        assert r["error"] in (None, "not_found")


def test_districts_file_valid():
    from meetup.app import parse_area
    ds = load_districts()
    assert 20 <= len(ds) <= 35 and DISTRICTS_PATH.exists()
    for d in ds:
        parse_area({"lat": d.lat, "lon": d.lon, "radius_m": d.radius_m})
    assert any(normalize_(n) == "lozenets" for d in ds for n in d.names)
    assert "OpenStreetMap" in json.loads(DISTRICTS_PATH.read_text())["source"]


def normalize_(s):
    from meetup.places import normalize
    return normalize(s)


# ---- stop names shared by a metro station and a surface stop ------------------------------

def _mixed_tt(tt):
    """The mini timetable with the tram stop T1 renamed to the metro station S1's name."""
    import dataclasses
    names = list(tt.stop_names)
    names[tt.stop_index["T1"]] = names[tt.stop_index["S1"]]
    return dataclasses.replace(tt, stop_names=names)


def test_stop_metro_and_surface_ask_which(tt, small_index, districts):
    r = resolve(Ask("stop", stop="станция едно"), _mixed_tt(tt), small_index, districts, NOW)
    assert r["fields"] == {} and r["error"] is None
    assert [(c["id"], c["mode"], c["kind"]) for c in r["candidates"]] == [("S1", "metro", "stop"), ("T1", "surface", "stop")]
    assert all({"name", "lat", "lon"} <= set(c) for c in r["candidates"])


def test_stop_prefix_expands_mixed_group(tt, small_index, districts):
    r = resolve(Ask("stop", stop="станция ед"), _mixed_tt(tt), small_index, districts, NOW)
    assert [c["mode"] for c in r["candidates"]] == ["metro", "surface"]


def test_stop_single_mode_still_resolves(tt, small_index, districts):
    r = resolve(Ask("stop", stop="трамвайна две"), tt, small_index, districts, NOW)
    assert r["fields"]["stop_id"] == "T2" and r["candidates"] == []
    r = resolve(Ask("stop", stop="станция едно"), tt, small_index, districts, NOW)
    assert r["fields"]["stop_id"] == "S1"


def _square_tt(tt, name_fmt, near):
    """T1 renamed to a square form of S1's name ("пл. X", "X Sq"), moved next to S1 when ``near``."""
    import dataclasses
    import numpy as np
    s1, t1 = tt.stop_index["S1"], tt.stop_index["T1"]
    names = list(tt.stop_names)
    names[t1] = name_fmt.format(names[s1])
    lat, lon = np.array(tt.stop_lat, dtype=float), np.array(tt.stop_lon, dtype=float)
    if near:
        lat[t1], lon[t1] = lat[s1] + 0.0003, lon[s1]  # about 33 m
    return dataclasses.replace(tt, stop_names=names, stop_lat=lat, stop_lon=lon)


@pytest.mark.parametrize("fmt", ["{} Sq", "пл. {}", "Пл. {}"])
@pytest.mark.parametrize("typed", ["станция едно", "станция едно sq", "пл. станция едно"])
def test_stop_square_name_next_to_metro_asks_which(tt, small_index, districts, fmt, typed):
    r = resolve(Ask("stop", stop=typed), _square_tt(tt, fmt, near=True), small_index, districts, NOW)
    assert r["fields"] == {} and r["error"] is None
    assert [(c["id"], c["mode"]) for c in r["candidates"]] == [("S1", "metro"), ("T1", "surface")]


def test_stop_square_name_far_away_stays_separate(tt, small_index, districts):
    far = _square_tt(tt, "пл. {}", near=False)
    r = resolve(Ask("stop", stop="станция едно"), far, small_index, districts, NOW)
    assert r["fields"]["stop_id"] == "S1" and r["candidates"] == []
    r = resolve(Ask("stop", stop="пл. станция едно"), far, small_index, districts, NOW)
    assert r["fields"]["stop_id"] == "T1" and r["candidates"] == []


REAL_TT = Path(__file__).resolve().parents[1] / "data" / "tt-20261228.pkl"


@pytest.mark.skipif(not REAL_TT.exists(), reason="real timetable not built")
@pytest.mark.parametrize("typed", ["Orlov Most", "Орлов мост", "пл. Орлов мост", "Lavov most", "orlov"])
def test_stop_real_metro_and_square_ask_which(small_index, districts, typed):
    from meetup.timetable import load
    real = load(REAL_TT)
    r = resolve(Ask("stop", stop=typed), real, small_index, districts, NOW)
    assert r["fields"] == {} and r["error"] is None
    assert [c["mode"] for c in r["candidates"]] == ["metro", "surface"]


@pytest.mark.skipif(not REAL_TT.exists(), reason="real timetable not built")
def test_stop_real_vitosha_square_is_not_the_metro(small_index, districts):
    from meetup.timetable import load
    real = load(REAL_TT)
    r = resolve(Ask("stop", stop="Vitosha"), real, small_index, districts, NOW)
    assert r["candidates"] == [] and r["fields"]["name"] == "Vitosha"  # pl. Vitosha is 14 km away


def test_stop_candidates_carry_mode(tt, small_index, districts):
    r = resolve(Ask("stop", stop="станция"), tt, small_index, districts, NOW)
    assert {c["mode"] for c in r["candidates"]} <= {"metro", "surface"}


def test_resolve_logs_class_only(tt, small_index, districts, monkeypatch, caplog):
    import logging
    import meetup.assistant as a

    def boom(*args, **kw):
        raise ValueError("secret sentence text")

    monkeypatch.setattr(a, "_resolve_stop", boom)
    with caplog.at_level(logging.DEBUG, logger="meetup.assistant"):
        r = resolve(Ask("stop", stop="secret sentence text"), tt, small_index, districts, NOW)
    assert r["error"] == "not_found"
    assert len(caplog.records) == 1
    rec = caplog.records[0]
    assert rec.levelno == logging.WARNING and "ValueError" in rec.getMessage()
    assert "secret" not in rec.getMessage() and rec.exc_info is None
