import hashlib
import json
import logging
import re
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from test_app import A, B, D, FIXTURE, Clock, StubLive, hms, join, new_room, settled_with, stub_factory, until

from meetup import app as app_mod
from meetup.api_v1 import (
    Departure,
    ErrorBody,
    LineGeoCollection,
    StopCollection,
    Vehicles,
)
from meetup.app import create_app
from meetup.inference import RateLimit
from meetup.rooms import RoomStore
from meetup.timetable import build_timetable


@pytest.fixture(scope="module")
def tt():
    return build_timetable(FIXTURE, D)


@pytest.fixture(autouse=True)
def _no_network_builder(tt, monkeypatch):
    monkeypatch.setattr("meetup.build.build_for", lambda d: tt)


@pytest.fixture
def env(tt):
    live = StubLive()
    clock = Clock(tt, hms(7, 30))
    app = create_app(tt, live, RoomStore(), clock, debounce_s=0.05, poll_s=0.05, live_factory=stub_factory)
    with TestClient(app) as client:
        yield client, live, clock


def test_v1_matches_api_for_every_read_endpoint(env, tt):
    client = env[0]
    stop = client.get("/api/stops").json()["features"][0]["properties"]["stop_id"]
    route = next(iter(tt.routes))
    for path in ["/metro", "/stops", "/lines?q=1", f"/lines/{route}", f"/stops/{stop}/departures?n=3",
                 f"/stops/{stop}/departures?n=3&walk_s=60", "/vehicles", "/places/search?q=ce"]:
        r1, r2 = client.get("/v1" + path), client.get("/api" + path)
        assert r1.status_code == r2.status_code == 200, path
        assert r1.json() == r2.json(), path


def test_v1_health_matches_api_health(env):
    c = env[0]
    assert c.get("/v1/health").json() == c.get("/api/health").json()


def test_v1_vehicles_with_live_vehicle(env):
    client, live, _ = env
    live._vehicles = [{"id": "v1", "route_id": next(iter(client.app.state.meetup.tt.routes)), "lat": 42.7,
                       "lon": 23.3, "bearing": None, "heading": None, "speed_kmh": None, "next_stop": None,
                       "occupancy": None, "ts": 1}]
    assert client.get("/v1/vehicles").json() == client.get("/api/vehicles").json()


def test_not_found_shapes_differ_by_prefix(env):
    c = env[0]
    assert c.get("/api/lines/nope").json() == {"detail": "unknown line"}
    assert c.get("/v1/lines/nope").json() == {"error": "not_found", "detail": "unknown line"}
    r = c.get("/v1/stops/nope/departures")
    assert r.status_code == 404 and r.json() == {"error": "not_found", "detail": "unknown stop"}


def test_v1_unknown_path_is_not_found_shape(env):
    r = env[0].get("/v1/nothing")
    assert r.status_code == 404 and r.json()["error"] == "not_found"


def test_v1_validation_error_has_no_input_echo(env):
    r = env[0].get("/v1/stops/X/departures?n=99999")
    assert r.status_code == 422 and r.json()["error"] == "invalid" and "99999" not in r.text
    assert r.json()["detail"].startswith("n: ")


def test_api_validation_error_unchanged(env):
    r = env[0].get("/api/stops/X/departures?n=99999")
    assert r.status_code == 422 and "detail" in r.json() and "error" not in r.json()


def test_openapi_describes_feature_properties(env):
    schemas = env[0].get("/openapi.json").json()["components"]["schemas"]
    def props(name):
        return set(schemas[name]["properties"])
    assert props("MetroLineProps") == {"route", "color"}
    assert props("MetroStationProps") == {"name", "stop_id"}
    assert props("StopProps") == {"stop_id", "name", "type"}
    assert props("LineGeoProps") == {"kind", "color", "stop_id", "name"}
    assert "[lon, lat]" in schemas["Point"]["properties"]["coordinates"]["description"]
    paths = env[0].get("/openapi.json").json()["paths"]
    for p, m in [("/v1/stops", "StopCollection"), ("/v1/metro", "MetroCollection"),
                 ("/v1/lines/{route_id}", "LineGeoCollection")]:
        assert m in str(paths[p]["get"]["responses"]["200"])


# ---- POST /v1/meet ------------------------------------------------------------

def _room_suggestions(client, where=None, deadline=None):
    """A real room with origins A and B (and the same where/deadline): its settled suggestions."""
    rid = new_room(client)
    with client.websocket_connect(f"/ws/{rid}") as wa, client.websocket_connect(f"/ws/{rid}") as wb:
        ha, hb = join(wa), join(wb)
        if where is not None:
            wa.send_json({"type": "where", "token": ha["token"], **where})
        if deadline is not None:
            wa.send_json({"type": "deadline", "token": ha["token"], "hhmm": deadline})
        wa.send_json({"type": "origin", "token": ha["token"], "lat": A[0], "lon": A[1]})
        wb.send_json({"type": "origin", "token": hb["token"], "lat": B[0], "lon": B[1]})
        s = until(wa, lambda m: settled_with(m) and m["deadline"] == deadline
                  and (where is None or m["where"]["mode"] == where["mode"]))
    return s


def _meet(client, where=None, deadline=None):
    body = {"a": {"lat": A[0], "lon": A[1]}, "b": {"lat": B[0], "lon": B[1]}}
    if where is not None:
        body["where"] = where
    if deadline is not None:
        body["deadline"] = deadline
    return client.post("/v1/meet", json=body)


def _key(sugs):
    return [(s["id"], s["meet_at"], s["worst_min"]) for s in sugs]


CENTRE = {"lat": 42.6977, "lon": 23.3219, "radius_m": 1200}


@pytest.mark.parametrize("where,deadline", [
    ({"mode": "anywhere", "cat": "station"}, None),
    ({"mode": "area", "cat": "station", "area": CENTRE}, None),
    ({"mode": "place", "cat": "any", "place_id": "stop:S4"}, "08:30"),
    ({"mode": "place", "cat": "any", "place_id": "stop:S4"}, None),
    ({"mode": "anywhere", "cat": "station"}, "09:30"),
])
def test_meet_matches_a_room(env, where, deadline):
    client = env[0]
    room = _room_suggestions(client, {"area": None, "place_id": None, **where}, deadline)
    r = _meet(client, where, deadline)
    assert r.status_code == 200, r.text
    got = r.json()
    assert got["suggestions"] and _key(got["suggestions"]) == _key(room["suggestions"])
    assert got["error"] is None and room["error"] is None
    assert got["meet_at"] == got["suggestions"][0]["meet_at"]
    first = got["suggestions"][0]
    assert first["a"]["legs"][0]["path"][0] == [A[1], A[0]]  # both first walks start at the origins sent
    assert first["b"]["legs"][0]["path"][0] == [B[1], B[0]]
    assert first["a"]["frozen"] is False and first["b"]["frozen"] is False


def test_meet_defaults_to_anywhere(env):
    r = _meet(env[0])
    assert r.status_code == 200 and r.json()["suggestions"]


def test_meet_deadline_passed_like_a_room(env):
    client = env[0]
    room = _room_suggestions(client, deadline="07:00")  # now is 07:30
    r = _meet(client, deadline="07:00")
    assert r.status_code == 200
    assert r.json() == {"meet_at": None, "suggestions": [], "error": {"code": "deadline_passed"}} \
        and room["error"] == {"code": "deadline_passed"}


def test_meet_far_origin_is_a_200_with_no_stop_nearby(env):
    r = env[0].post("/v1/meet", json={"a": {"lat": A[0], "lon": A[1]}, "b": {"lat": 42.41, "lon": 23.01}})
    assert r.status_code == 200 and r.json()["error"] == {"code": "no_stop_nearby", "who": "b"}
    assert r.json()["suggestions"] == [] and r.json()["meet_at"] is None


@pytest.mark.parametrize("body", [
    {"a": {"lat": 999, "lon": 23.3}, "b": {"lat": B[0], "lon": B[1]}},
    {"a": {"lat": "x", "lon": 23.3}, "b": {"lat": B[0], "lon": B[1]}},
    {"a": {"lat": "42.6905", "lon": 23.3}, "b": {"lat": B[0], "lon": B[1]}},
    {"a": {"lat": A[0], "lon": A[1]}},
    {"a": {"lat": A[0], "lon": A[1]}, "b": {"lat": B[0], "lon": B[1]}, "where": {"mode": "area"}},
    {"a": {"lat": A[0], "lon": A[1]}, "b": {"lat": B[0], "lon": B[1]}, "where": {"mode": "place"}},
    {"a": {"lat": A[0], "lon": A[1]}, "b": {"lat": B[0], "lon": B[1]},
     "where": {"mode": "area", "area": {"lat": 42.6905, "lon": 23.32, "radius_m": 99999}}},
    {"a": {"lat": A[0], "lon": A[1]}, "b": {"lat": B[0], "lon": B[1]}, "where": {"cat": "42.6905"}},
    {"a": {"lat": A[0], "lon": A[1]}, "b": {"lat": B[0], "lon": B[1]}, "deadline": "25:99"},
])
def test_meet_bad_input_is_invalid_without_echo(env, body):
    r = env[0].post("/v1/meet", json=body)
    assert r.status_code == 422 and r.json()["error"] == "invalid", r.text
    assert "999" not in r.text and "42.6905" not in r.text and "25:99" not in r.text


def test_meet_unknown_place(env):
    r = _meet(env[0], {"mode": "place", "place_id": "n0"})
    assert r.status_code == 422 and r.json()["error"] == "unknown_place" and "n0" not in r.text


def test_meet_busy_after_queue_wait(env, monkeypatch):
    client = env[0]
    monkeypatch.setattr("meetup.api_v1.MEET_QUEUE_WAIT_S", 0.2)
    sem = client.app.state.meetup.compute_sem
    client.portal.call(sem.acquire)
    try:
        t0 = time.monotonic()
        r = _meet(client)
        assert time.monotonic() - t0 < 2
    finally:
        client.portal.call(sem.release)
    assert r.status_code == 503 and r.json()["error"] == "busy"
    assert _meet(client).status_code == 200  # the permit was not leaked


def test_meet_rate_limited_after_validation(tt):
    app = create_app(tt, StubLive(), RoomStore(), Clock(tt, hms(7, 30)), debounce_s=0.05, poll_s=0.05,
                     live_factory=stub_factory, meet_limit=RateLimit(per_min=1, per_day=100))
    with TestClient(app) as client:
        assert client.post("/v1/meet", json={"a": {"lat": A[0], "lon": A[1]}}).status_code == 422
        assert _meet(client, {"mode": "place", "place_id": "n0"}).status_code == 422
        assert _meet(client).status_code == 200
        r = _meet(client)
        assert r.status_code == 429 and r.json()["error"] == "rate_limited"


def test_meet_limit_from_environment(tt, monkeypatch):
    monkeypatch.setenv("MEET_PER_MIN", "2")
    monkeypatch.setenv("MEET_PER_DAY", "oops")  # unreadable: the default stays
    app = create_app(tt, StubLive(), RoomStore(), Clock(tt, hms(7, 30)), debounce_s=0.05, poll_s=0.05,
                     live_factory=stub_factory)
    with TestClient(app) as client:
        assert [_meet(client).status_code for _ in range(3)] == [200, 200, 429]


def test_meet_logs_no_coordinates(env, caplog):
    caplog.set_level(logging.DEBUG)
    _meet(env[0], {"mode": "anywhere", "cat": "station"})
    env[0].post("/v1/meet", json={"a": {"lat": A[0], "lon": A[1]}})
    lines = [r.getMessage() for r in caplog.records if r.getMessage().startswith("meet ")]
    assert len(lines) == 2
    assert re.fullmatch(r"meet mode=anywhere cat=station status=200 ms=\d+", lines[0])
    assert re.fullmatch(r"meet mode=- cat=- status=422 ms=\d+", lines[1])
    assert "42.69" not in caplog.text and "23.32" not in caplog.text


def test_meet_is_in_openapi(env):
    doc = env[0].get("/openapi.json").json()
    op = doc["paths"]["/v1/meet"]["post"]
    assert "MeetRequest" in str(op["requestBody"]) and "MeetResponse" in str(op["responses"]["200"])
    assert set(doc["components"]["schemas"]["Leg"]["properties"]) == {
        "kind", "route", "color", "headsign", "from_name", "to_name", "dep", "arr", "path"}


def test_meet_timetable_swapped_during_compute_is_busy(env, monkeypatch):
    client = env[0]
    st = client.app.state.meetup
    real = app_mod.pick_meeting
    new_tt = build_timetable(FIXTURE, D)  # another timetable object: its stop indexes are not the result's

    def swapping(*args):
        out = real(*args)
        st.tt = new_tt  # what swap_timetable does (synchronously) at the 03:30 rollover
        return out

    monkeypatch.setattr(app_mod, "pick_meeting", swapping)
    r = _meet(client)
    assert r.status_code == 503 and r.json()["error"] == "busy"
    monkeypatch.setattr(app_mod, "pick_meeting", real)
    assert _meet(client).status_code == 200  # on the new timetable, permit not leaked


def test_committed_schema_matches(env):
    doc = env[0].get("/v1/openapi.json").json()
    assert doc == json.loads((Path(__file__).parent.parent / "docs" / "api" / "v1.openapi.json").read_text())
    assert all(p.startswith("/v1/") for p in doc["paths"])


def _expected_etag(tt):
    doc = json.loads((Path(__file__).parent.parent / "docs" / "api" / "v1.openapi.json").read_text())
    v = hashlib.sha256(json.dumps(doc, sort_keys=True, ensure_ascii=False).encode()).hexdigest()[:8]
    return f'"tt-{tt.service_date.isoformat()}-{v}"'


def test_etag_304_and_stale_etag_200(env):
    c = env[0]
    r = c.get("/v1/stops")
    tag = r.headers["etag"]
    assert r.headers["cache-control"] == "public, max-age=3600"
    not_modified = c.get("/v1/stops", headers={"if-none-match": tag})
    assert not_modified.status_code == 304 and not_modified.content == b""
    assert re.fullmatch(r'"tt-\d{4}-\d\d-\d\d-[0-9a-f]{8}"', tag)
    r2 = c.get("/v1/stops", headers={"if-none-match": '"tt-1999-01-01"'})
    assert r2.status_code == 200
    r2 = c.get("/v1/stops", headers={"if-none-match": tag.rsplit("-", 1)[0] + '"'})  # the date alone: an older build
    assert r2.status_code == 200 and r2.headers["etag"] == tag
    r2 = c.get("/v1/stops", headers={"if-none-match": '"tt-1999-01-01"'})
    assert r2.status_code == 200 and r2.headers["etag"] == tag


def test_etag_on_metro_and_line_and_not_on_api(env, tt):
    c = env[0]
    route = next(iter(tt.routes))
    for path in ["/v1/metro", f"/v1/lines/{route}"]:
        r = c.get(path)
        assert r.status_code == 200 and r.headers["etag"] == _expected_etag(tt), path
        assert r.headers["cache-control"] == "public, max-age=3600", path
        assert c.get(path, headers={"if-none-match": r.headers["etag"]}).status_code == 304, path
    assert "etag" not in c.get("/api/stops").headers
    assert "etag" not in c.get("/api/metro").headers
    assert c.get("/api/stops").headers["cache-control"] == "public, max-age=3600"
    assert c.get("/v1/lines/nope", headers={"if-none-match": c.get("/v1/stops").headers["etag"]}).status_code == 404


def test_cors_only_on_v1(env):
    c = env[0]
    h = {"origin": "https://example.org"}
    assert c.get("/v1/stops", headers=h).headers.get("access-control-allow-origin") == "*"
    assert "access-control-allow-origin" not in c.get("/api/stops", headers=h).headers


def test_cors_preflight_for_meet(env):
    r = env[0].options("/v1/meet", headers={"origin": "https://example.org", "access-control-request-method": "POST",
                                            "access-control-request-headers": "content-type"})
    assert r.status_code == 200 and r.headers["access-control-allow-origin"] == "*"
    assert "access-control-allow-credentials" not in r.headers


# ---- contract: real payloads against their models, 405/413, error codes ----

def _check_items(items, model, required):
    for it in items:
        assert set(it) <= set(model.model_fields), set(it) - set(model.model_fields)
        assert required <= set(it), required - set(it)


def test_v1_payloads_match_their_models(env, tt):
    client, live, _ = env
    stop = client.get("/v1/stops").json()["features"][0]["properties"]["stop_id"]
    route = next(iter(tt.routes))

    stops = client.get("/v1/stops").json()
    StopCollection.model_validate(stops)
    assert stops["features"]
    for f in stops["features"]:
        assert set(f["properties"]) == {"stop_id", "name", "type"}

    line = client.get(f"/v1/lines/{route}").json()
    LineGeoCollection.model_validate(line)
    assert {"route_id", "name", "line_type", "color", "features"} <= set(line) <= set(LineGeoCollection.model_fields)
    assert line["features"]
    for f in line["features"]:
        assert {"kind"} <= set(f["properties"]) <= {"kind", "color", "stop_id", "name"}

    live._vehicles = [{"id": "v1", "route_id": route, "lat": 42.7, "lon": 23.3, "bearing": None, "heading": None,
                       "speed_kmh": None, "next_stop": None, "occupancy": None, "ts": 1}]
    veh = client.get("/v1/vehicles").json()
    Vehicles.model_validate(veh)
    assert {"ts", "vehicles"} <= set(veh) <= set(Vehicles.model_fields)
    assert veh["vehicles"]  # Vehicle allows extra fields, so only the envelope is a subset check

    deps = client.get(f"/v1/stops/{stop}/departures?n=5&walk_s=60").json()
    assert deps
    for d in deps:
        Departure.model_validate(d)
    _check_items(deps, Departure, {"route", "route_id", "type", "stop_id", "scheduled", "live", "sched_s", "in_s"})


def test_get_on_meet_is_405_with_allow(env):
    r = env[0].get("/v1/meet")
    assert r.status_code == 405 and r.json()["error"] == "method_not_allowed"
    assert r.headers["allow"] == "POST"


def test_meet_body_too_large_is_413_and_free(tt, caplog):
    app = create_app(tt, StubLive(), RoomStore(), Clock(tt, hms(7, 30)), debounce_s=0.05, poll_s=0.05,
                     live_factory=stub_factory, meet_limit=RateLimit(per_min=1, per_day=100))
    caplog.set_level(logging.DEBUG)
    with TestClient(app) as client:
        big = b'{"a": {"lat": 42.6966, "lon": 23.3214}, "pad": "' + b"x" * 5000 + b'"}'
        for headers in ({"content-type": "application/json"},):
            r = client.post("/v1/meet", content=big, headers=headers)
            assert r.status_code == 413 and r.json() == {"error": "too_large", "detail": None}
        def chunks():  # no content-length: the bytes actually read are counted
            yield big[:3000]
            yield big[3000:]
        r = client.post("/v1/meet", content=chunks(), headers={"content-type": "application/json"})
        assert r.status_code == 413 and r.json()["error"] == "too_large"
        assert _meet(client).status_code == 200  # the oversize calls did not use the one-a-minute budget
    assert "42.69" not in caplog.text and "23.32" not in caplog.text


def test_error_codes_are_in_the_schema(env):
    enum = env[0].get("/v1/openapi.json").json()["components"]["schemas"]["ErrorBody"]["properties"]["error"]["enum"]
    assert set(enum) == {"invalid", "unknown_place", "not_found", "method_not_allowed", "too_large",
                         "rate_limited", "busy", "unavailable"}
    assert ErrorBody(error="too_large").detail is None
    assert "413" in env[0].get("/v1/openapi.json").json()["paths"]["/v1/meet"]["post"]["responses"]
