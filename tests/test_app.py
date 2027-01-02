import asyncio
import json
import logging
import threading
import time
from datetime import date
from pathlib import Path

import numpy as np
import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from meetup import app as app_mod
from meetup.app import _startup_timetable, create_app, seconds_until_rollover
from meetup.live import DelaySnapshot, service_midnight_epoch
from meetup.places import load_places
from meetup.rooms import RoomStore
from meetup.timetable import build_timetable

FIXTURE = Path(__file__).parent / "fixtures" / "mini_gtfs"
D = date(2026, 12, 28)

# a: ~60 m from S1, b: ~50 m from S4 (distinct from the stop coordinates on purpose)
A = (42.6905, 23.3205)
B = (42.7046, 23.3496)
FAR = (42.0, 23.0)


def hms(h, m, s=0):
    return h * 3600 + m * 60 + s


@pytest.fixture(scope="module")
def tt():
    return build_timetable(FIXTURE, D)


@pytest.fixture(scope="module")
def places():
    return load_places(Path(__file__).parent / "fixtures" / "places_mini.json")


@pytest.fixture(autouse=True)
def _no_network_builder(tt, monkeypatch):
    """Tests that omit ``builder=`` must never reach the real network build (fixture date D goes stale)."""
    monkeypatch.setattr("meetup.build.build_for", lambda d: tt)


class StubLive:
    def __init__(self):
        self.delays_fn = None
        self._vehicles = []
        self.closed = False

    def vehicles(self):
        return list(self._vehicles)

    def vehicle_for_trip(self, rt_trip_id):
        return next((v for v in self._vehicles if v.get("trip_id") == rt_trip_id), None)

    def stats(self):
        return {"rt_age_s": 7, "trips_with_updates": 0, "unknown_trip_ids": 0,
                "unknown_stop_ids": 0, "metro_updates": 0, "fetch_errors": 0}

    async def run(self):
        try:
            await asyncio.Event().wait()
        finally:
            self.closed = True

    async def aclose(self):
        self.closed = True


def stub_factory(_tt):
    """Never build a real LiveFeed (it polls the network) from a test."""
    return StubLive()


class Clock:
    def __init__(self, tt, secs):
        self.base = service_midnight_epoch(tt)
        self.secs = secs

    def __call__(self):
        return self.base + self.secs


@pytest.fixture
def env(tt):
    live = StubLive()
    clock = Clock(tt, hms(7, 30))
    rooms = RoomStore()
    app = create_app(tt, live, rooms, clock, debounce_s=0.05, poll_s=0.05, live_factory=stub_factory)
    with TestClient(app) as client:
        yield client, live, clock, rooms


def new_room(client):
    r = client.post("/api/rooms")
    assert r.status_code == 200
    return r.json()["id"]


def join(ws, token=None):
    ws.send_json({"type": "join", "token": token})
    hello = ws.receive_json()
    assert hello["type"] == "hello"
    return hello


def until(ws, pred, limit=30):
    for _ in range(limit):
        m = ws.receive_json()
        if pred(m):
            return m
    raise AssertionError("expected message never arrived")


def settled(m):
    return m["type"] == "state" and not m["computing"]


def settled_with(m):
    return settled(m) and m["origins"] == {"a": True, "b": True}


# ---- HTTP -------------------------------------------------------------------


def test_health(env):
    client, *_ = env
    new_room(client)
    r = client.get("/api/health").json()
    assert r == {"ok": True, "service_date": "2026-12-28", "rt_age_s": 7, "rooms": 1, "ask": False}


def test_metro_geojson_has_four_lines_with_colours(env, tt):
    client, *_ = env
    fc = client.get("/api/metro").json()
    assert fc["type"] == "FeatureCollection"
    lines = [f for f in fc["features"] if f["geometry"]["type"] == "LineString"]
    points = [f for f in fc["features"] if f["geometry"]["type"] == "Point"]
    assert len(lines) == 1  # mini fixture has only M1
    assert lines[0]["properties"] == {"route": "M1", "color": "#EB2227"}
    assert lines[0]["geometry"]["coordinates"][0] == [23.32, 42.69]
    ids = sorted(p["properties"]["stop_id"] for p in points)
    assert ids == ["PS3", "S1", "S2", "S4"]
    assert all(p["properties"]["name"] for p in points)


def test_surface_stops_geojson(env, tt):
    client, *_ = env
    r = client.get("/api/stops")
    assert r.headers["cache-control"] == "public, max-age=3600"
    fc = r.json()
    assert fc["type"] == "FeatureCollection"
    props = {f["properties"]["stop_id"]: f["properties"] for f in fc["features"]}
    assert "T1" in props and props["T1"]["type"] == 0 and props["T1"]["name"]
    assert all(f["geometry"]["type"] == "Point" for f in fc["features"])
    # metro-only stops are not listed (they come from /api/metro)
    assert "S1" not in props
    for sid, p in props.items():
        assert p["type"] in (0, 3, 11)


def test_vehicles_add_type_and_colour(env):
    client, live, *_ = env
    live._vehicles = [{"id": "v1", "route_id": "T5", "type": 0, "lat": 42.7, "lon": 23.33, "bearing": None, "ts": 1}]
    r = client.get("/api/vehicles").json()
    assert isinstance(r["ts"], int)
    v = r["vehicles"][0]
    assert v["type"] == 0 and v["color"] == "#F7941D" and v["route"] == "5"


def test_departures_marks_metro_scheduled(env, tt):
    client, live, clock, _ = env
    clock.secs = hms(7, 0)
    # a live delay on the metro trip must be ignored (metro is scheduled-only)
    m1a = tt.trip_ids.index("M1_a")
    live.delays_fn = DelaySnapshot({m1a: np.array([120, 120, 120, 120], dtype=np.int32)})
    r = client.get("/api/stops/S1/departures?n=6")
    assert r.status_code == 200
    deps = r.json()
    assert [d["scheduled"] for d in deps] == ["07:10", "08:10"]
    for d in deps:
        assert d["route"] == "M1" and d["type"] == 1 and d["color"] == "#EB2227"
        assert d["live"] is False and d["predicted"] is None and d["pred_s"] is None
        assert d["headsign"] == "STATION FOUR"
    assert deps[0]["sched_s"] == hms(7, 10)


def test_departures_parent_collapses_and_n(env):
    client, _, clock, _ = env
    clock.secs = hms(7, 0)
    deps = client.get("/api/stops/PS3/departures?n=6").json()
    assert [d["scheduled"] for d in deps] == ["07:20", "08:20", "09:05"]
    assert len(client.get("/api/stops/PS3/departures?n=1").json()) == 1
    # last stop of every trip: nothing departs from S4 before 09:00 except M1_c
    assert [d["scheduled"] for d in client.get("/api/stops/S4/departures").json()] == ["09:00"]


def test_departures_bus_tram_live_prediction(env, tt):
    client, live, clock, _ = env
    clock.secs = hms(7, 30)
    t5b = tt.trip_ids.index("T5_b")
    live.delays_fn = DelaySnapshot({t5b: np.array([180, 180], dtype=np.int32)})
    deps = client.get("/api/stops/T1/departures").json()
    first = deps[0]
    assert first["route"] == "5" and first["type"] == 0
    assert first["scheduled"] == "07:40" and first["predicted"] == "07:43" and first["live"] is True
    assert first["pred_s"] == hms(7, 43)
    second = deps[1]
    assert second["scheduled"] == "08:40" and second["live"] is False and second["predicted"] is None


def test_departures_unknown_stop_404(env):
    client, *_ = env
    assert client.get("/api/stops/NOPE/departures").status_code == 404


def test_static_and_room_page(env):
    client, *_ = env
    assert client.get("/").status_code == 200
    rid = new_room(client)
    assert client.get(f"/r/{rid}").status_code == 200
    assert client.get("/r/doesnotexist").status_code == 404


# ---- WebSocket ----------------------------------------------------------------


def test_room_flow_two_clients_get_suggestions(env, tt):
    client, *_ = env
    rid = new_room(client)
    with client.websocket_connect(f"/ws/{rid}") as wa, client.websocket_connect(f"/ws/{rid}") as wb:
        ha, hb = join(wa), join(wb)
        assert (ha["slot"], hb["slot"]) == ("a", "b")
        assert ha["token"] and hb["token"] and ha["token"] != hb["token"]
        wa.send_json({"type": "origin", "token": ha["token"], "lat": A[0], "lon": A[1]})
        wb.send_json({"type": "origin", "token": hb["token"], "lat": B[0], "lon": B[1]})
        sa = until(wa, settled_with)
        sb = until(wb, settled_with)
        for s, me in ((sa, "a"), (sb, "b")):
            assert s["you"] == me and s["error"] is None and s["chosen"] is None and s["deadline"] is None
            assert 1 <= len(s["suggestions"]) <= 3
        assert sa["mine"] == list(A) and sb["mine"] == list(B)
        top = sa["suggestions"][0]
        assert top["stop_id"] == "S4" and top["meet_at"] == "08:25"
        assert isinstance(top["worst_min"], int)
        assert top["a"]["leave_at"] and top["a"]["arrive_at"] == "08:25"
        ride = [leg for leg in top["a"]["legs"] if leg["kind"] == "ride"][0]
        assert ride["route"] == "M1" and ride["color"] == "#EB2227" and ride["headsign"] == "STATION FOUR"
        assert ride["dep"] == "08:10" and ride["arr"] == "08:25"
        assert len(ride["path"]) == 4  # S1, S2, S3A, S4 along the pattern
        own_walk = top["a"]["legs"][0]
        assert own_walk["kind"] == "walk" and own_walk["path"][0] == [A[1], A[0]] and len(own_walk["path"]) == 2


def test_other_side_plan_has_no_origin_coordinate(env):
    client, *_ = env
    rid = new_room(client)
    with client.websocket_connect(f"/ws/{rid}") as wa, client.websocket_connect(f"/ws/{rid}") as wb:
        ha, hb = join(wa), join(wb)
        wa.send_json({"type": "origin", "token": ha["token"], "lat": A[0], "lon": A[1]})
        wb.send_json({"type": "origin", "token": hb["token"], "lat": B[0], "lon": B[1]})
        sa = until(wa, settled_with)
        sb = until(wb, settled_with)
        assert sa["suggestions"]
        for state, other, own in ((sa, B, A), (sb, A, B)):
            mine = state.pop("mine")
            assert mine == list(own)
            text = json.dumps(state)
            assert str(other[0]) not in text and str(other[1]) not in text
            side = "b" if state["you"] == "a" else "a"
            for sg in state["suggestions"]:
                walk = sg[side]["legs"][0]
                assert walk["kind"] == "walk" and walk["from_name"] is None and len(walk["path"]) == 1


def test_third_client_read_only(env):
    client, *_ = env
    rid = new_room(client)
    with client.websocket_connect(f"/ws/{rid}") as wa, client.websocket_connect(f"/ws/{rid}") as wb, \
            client.websocket_connect(f"/ws/{rid}") as wc:
        ha, hb, hc = join(wa), join(wb), join(wc)
        assert hc == {"type": "hello", "slot": None, "token": None}
        wa.send_json({"type": "origin", "token": ha["token"], "lat": A[0], "lon": A[1]})
        wb.send_json({"type": "origin", "token": hb["token"], "lat": B[0], "lon": B[1]})
        sc = until(wc, settled_with)
        assert sc["you"] is None and sc["mine"] is None and sc["suggestions"]
        text = json.dumps(sc)
        for v in (*A, *B):
            assert str(v) not in text
        for sg in sc["suggestions"]:
            for side in ("a", "b"):
                assert sg[side]["legs"][0]["from_name"] is None
        # read-only viewer cannot change anything
        wc.send_json({"type": "origin", "token": None, "lat": 42.7, "lon": 23.33})
        assert until(wc, lambda m: m["type"] == "error")["code"] == "forbidden"


def test_reconnect_with_token_reclaims_slot(env):
    client, *_ = env
    rid = new_room(client)
    with client.websocket_connect(f"/ws/{rid}") as wa:
        ha = join(wa)
        wa.send_json({"type": "origin", "token": ha["token"], "lat": A[0], "lon": A[1]})
        until(wa, lambda m: settled(m) and m["origins"]["a"])
    with client.websocket_connect(f"/ws/{rid}") as wa2:
        h2 = join(wa2, ha["token"])
        assert h2["slot"] == "a" and h2["token"] == ha["token"]
        s = until(wa2, settled)
        assert s["you"] == "a" and s["mine"] == list(A)
    with client.websocket_connect(f"/ws/{rid}") as wb:
        hb = join(wb, "not-a-token")
        assert hb["slot"] == "b" and hb["token"] != ha["token"]


def test_missing_room_closes_4404(env):
    client, *_ = env
    with pytest.raises(WebSocketDisconnect) as e:
        with client.websocket_connect("/ws/nope") as ws:
            ws.receive_json()
    assert e.value.code == 4404


def test_bad_messages_do_not_kill_socket(env):
    client, *_ = env
    rid = new_room(client)
    with client.websocket_connect(f"/ws/{rid}") as wa:
        wa.send_text("not json")
        assert wa.receive_json() == {"type": "error", "code": "bad_message"}
        ha = join(wa)
        for bad in ([1, 2], {"type": "origin", "token": ha["token"], "lat": "x", "lon": 1},
                    {"type": "origin", "token": ha["token"], "lat": 999, "lon": 1},
                    {"type": "deadline", "token": ha["token"], "hhmm": "25:99"},
                    {"type": "choose", "token": ha["token"], "stop_id": "NOPE"}, {"type": "zzz"}):
            wa.send_text(json.dumps(bad))
            assert until(wa, lambda m: m["type"] == "error")["code"] == "bad_message"
        wa.send_json({"type": "origin", "token": "wrong", "lat": A[0], "lon": A[1]})
        assert until(wa, lambda m: m["type"] == "error")["code"] == "forbidden"
        wa.send_json({"type": "origin", "token": ha["token"], "lat": A[0], "lon": A[1]})
        assert until(wa, settled)["mine"] == list(A)


def test_no_stop_nearby_error_message(env):
    client, *_ = env
    rid = new_room(client)
    with client.websocket_connect(f"/ws/{rid}") as wa, client.websocket_connect(f"/ws/{rid}") as wb:
        ha, hb = join(wa), join(wb)
        wa.send_json({"type": "origin", "token": ha["token"], "lat": A[0], "lon": A[1]})
        wb.send_json({"type": "origin", "token": hb["token"], "lat": FAR[0], "lon": FAR[1]})
        s = until(wa, settled_with)
        assert s["error"] == {"code": "no_stop_nearby", "who": "b"} and s["suggestions"] == []


def test_deadline_passed(env):
    client, *_ = env
    rid = new_room(client)
    with client.websocket_connect(f"/ws/{rid}") as wa, client.websocket_connect(f"/ws/{rid}") as wb:
        ha, hb = join(wa), join(wb)
        wa.send_json({"type": "origin", "token": ha["token"], "lat": A[0], "lon": A[1]})
        wb.send_json({"type": "origin", "token": hb["token"], "lat": B[0], "lon": B[1]})
        wa.send_json({"type": "deadline", "token": ha["token"], "hhmm": "07:00"})  # now is 07:30
        s = until(wa, lambda m: settled_with(m) and m["deadline"] == "07:00")
        assert s["error"] == {"code": "deadline_passed"} and s["suggestions"] == []
        wa.send_json({"type": "deadline", "token": ha["token"], "hhmm": "09:30"})
        s = until(wa, lambda m: settled_with(m) and m["deadline"] == "09:30")
        assert s["error"] is None and s["suggestions"]
        assert all(sg["meet_at"] == "09:30" for sg in s["suggestions"])
        wa.send_json({"type": "deadline", "token": ha["token"], "hhmm": None})
        s = until(wa, lambda m: settled_with(m) and m["deadline"] is None)
        assert s["suggestions"][0]["meet_at"] == "08:25"


def test_no_connection(env):
    client, _, clock, _ = env
    clock.secs = hms(10, 0)  # last trip is over
    rid = new_room(client)
    with client.websocket_connect(f"/ws/{rid}") as wa, client.websocket_connect(f"/ws/{rid}") as wb:
        ha, hb = join(wa), join(wb)
        wa.send_json({"type": "origin", "token": ha["token"], "lat": A[0], "lon": A[1]})
        wb.send_json({"type": "origin", "token": hb["token"], "lat": B[0], "lon": B[1]})
        s = until(wa, settled_with)
        assert s["error"] == {"code": "no_connection"} and s["suggestions"] == []


def test_chosen_stop_stays_fixed_after_origin_change(env):
    client, *_ = env
    rid = new_room(client)
    with client.websocket_connect(f"/ws/{rid}") as wa, client.websocket_connect(f"/ws/{rid}") as wb:
        ha, hb = join(wa), join(wb)
        wa.send_json({"type": "origin", "token": ha["token"], "lat": A[0], "lon": A[1]})
        wb.send_json({"type": "origin", "token": hb["token"], "lat": B[0], "lon": B[1]})
        s = until(wa, settled_with)
        pick = s["suggestions"][-1]["id"]
        wb.send_json({"type": "choose", "token": hb["token"], "id": pick})
        s = until(wa, lambda m: settled(m) and m["chosen"] == pick)
        assert [sg["id"] for sg in s["suggestions"]] == [pick]
        assert s["where"]["mode"] == "place" and s["where"]["place"]["id"] == pick
        # a moves next to S4: the fair pick would change, the chosen place must not
        wa.send_json({"type": "origin", "token": ha["token"], "lat": B[0], "lon": B[1] + 0.0003})
        s = until(wa, lambda m: settled(m) and m["mine"] == [B[0], B[1] + 0.0003])
        assert s["chosen"] == pick and [sg["id"] for sg in s["suggestions"]] == [pick]
        # a second choose is refused, and so is a where change
        wa.send_json({"type": "choose", "token": ha["token"], "stop_id": "S1"})
        assert until(wa, lambda m: m["type"] == "error")["code"] == "forbidden"
        wa.send_json({"type": "where", "token": ha["token"], "mode": "anywhere", "cat": "station"})
        assert until(wa, lambda m: m["type"] == "error")["code"] == "forbidden"


def test_legacy_choose_by_stop_id(env):
    client, *_ = env
    rid = new_room(client)
    with client.websocket_connect(f"/ws/{rid}") as wa, client.websocket_connect(f"/ws/{rid}") as wb:
        ha, hb = join(wa), join(wb)
        wa.send_json({"type": "origin", "token": ha["token"], "lat": A[0], "lon": A[1]})
        wb.send_json({"type": "origin", "token": hb["token"], "lat": B[0], "lon": B[1]})
        until(wa, settled_with)
        wb.send_json({"type": "choose", "token": hb["token"], "stop_id": "S4"})
        s = until(wa, lambda m: settled(m) and m["chosen"] == "stop:S4")
        assert [(sg["id"], sg["stop_id"], sg["cat"]) for sg in s["suggestions"]] == [("stop:S4", "S4", "station")]


def test_live_refresh_triggers_recompute(env, tt):
    client, live, *_ = env
    rid = new_room(client)
    with client.websocket_connect(f"/ws/{rid}") as wa, client.websocket_connect(f"/ws/{rid}") as wb:
        ha, hb = join(wa), join(wb)
        wa.send_json({"type": "origin", "token": ha["token"], "lat": A[0], "lon": A[1]})
        wb.send_json({"type": "origin", "token": hb["token"], "lat": B[0], "lon": B[1]})
        s = until(wa, settled_with)
        assert s["suggestions"][0]["meet_at"] == "08:25"
        m1b = tt.trip_ids.index("M1_b")
        live.delays_fn = DelaySnapshot({m1b: np.array([300, 300, 300, 300], dtype=np.int32)})
        s = until(wa, lambda m: settled_with(m) and m["suggestions"] and m["suggestions"][0]["meet_at"] != "08:25")
        assert s["suggestions"][0]["meet_at"] == "08:30"


def test_logs_have_no_coordinates(env, caplog):
    client, *_ = env
    caplog.set_level(logging.DEBUG)
    rid = new_room(client)
    with client.websocket_connect(f"/ws/{rid}") as wa, client.websocket_connect(f"/ws/{rid}") as wb:
        ha, hb = join(wa), join(wb)
        caplog.clear()
        wa.send_json({"type": "origin", "token": ha["token"], "lat": A[0], "lon": A[1]})
        wb.send_json({"type": "origin", "token": hb["token"], "lat": B[0], "lon": B[1]})
        until(wa, settled_with)
    text = "\n".join(r.getMessage() for r in caplog.records)
    assert any(rid in r.getMessage() for r in caplog.records)  # events are logged by room id
    assert "42." not in text and "23." not in text
    assert ha["token"] not in text and hb["token"] not in text


# ---- review fixes -------------------------------------------------------------


def test_parse_hhmm_rejects_trailing_newline():
    from meetup.app import parse_hhmm
    assert parse_hhmm("07:05") == 7 * 3600 + 5 * 60
    for bad in ("07:05\n", " 07:05", "7:05", "24:00", "07:60", 705):
        with pytest.raises(ValueError):
            parse_hhmm(bad)


def test_has_update_defaults_false_for_plain_callable():
    from meetup.app import _has_update
    assert _has_update(lambda trip, pos: 60, 3) is False
    assert _has_update(DelaySnapshot({3: np.array([0], dtype=np.int32)}), 3) is True
    assert _has_update(DelaySnapshot({3: np.array([0], dtype=np.int32)}), 4) is False


def test_recompute_failure_clears_computing_and_logs_type_only(env, tt, monkeypatch, caplog):
    client, *_ = env
    st = client.app.state.meetup
    rid = new_room(client)

    def boom(*a, **k):
        raise RuntimeError("secret 42.69 23.32")

    monkeypatch.setattr("meetup.app.nearby_stops", boom)
    with caplog.at_level(logging.ERROR, logger="meetup.app"):
        with client.websocket_connect(f"/ws/{rid}") as wa:
            ha = join(wa)
            wa.send_json({"type": "origin", "token": ha["token"], "lat": A[0], "lon": A[1]})
            until(wa, lambda m: settled(m) and m["mine"] == list(A))  # failed recompute still ends computing=false
    assert any("recompute_failed RuntimeError" in r.getMessage() for r in caplog.records)
    assert "42.69" not in caplog.text and "secret" not in caplog.text
    assert all(h.task is None for h in st.hubs.values())


# ---- daily rollover -----------------------------------------------------------


def test_seconds_until_rollover():
    from datetime import datetime, timezone
    from zoneinfo import ZoneInfo
    z = ZoneInfo("Europe/Sofia")
    assert seconds_until_rollover(datetime(2026, 12, 26, 3, 0, tzinfo=z)) == 1800
    assert seconds_until_rollover(datetime(2026, 12, 26, 3, 30, tzinfo=z)) == 24 * 3600
    assert seconds_until_rollover(datetime(2026, 12, 26, 23, 30, tzinfo=z)) == 4 * 3600
    # fall-back night (2027-10-31, 04:00 EEST -> 03:00 EET at 01:00 UTC): 03:30 occurs twice; the first is used
    assert seconds_until_rollover(datetime(2027, 10, 31, 0, 30, tzinfo=z)) == 3 * 3600
    # past the first 03:30 (01:10 UTC = 03:10 EET, second pass): next is tomorrow 03:30 EET = 01:30 UTC
    assert seconds_until_rollover(datetime(2027, 10, 31, 1, 10, tzinfo=timezone.utc)) == 24 * 3600 + 20 * 60
    assert seconds_until_rollover(datetime(2027, 10, 31, 3, 0, tzinfo=z, fold=1)) == 24 * 3600 + 30 * 60
    for h, m in ((1, 0), (1, 10), (1, 29), (1, 31)):
        assert seconds_until_rollover(datetime(2027, 10, 31, h, m, tzinfo=timezone.utc)) > 0
    # spring-forward night (2027-03-28): 03:30 does not exist; the first valid reading is used
    assert seconds_until_rollover(datetime(2027, 3, 28, 0, 30, tzinfo=z)) == 3 * 3600
    assert seconds_until_rollover(datetime(2027, 3, 28, 1, 10, tzinfo=timezone.utc)) == 20 * 60


class FakeTT:
    """Just enough of a Timetable for swap_timetable when no room has origins."""

    def __init__(self, ids, date_, dead=()):
        self.service_date = date_
        self.stop_ids = list(ids)
        self.stop_index = {s: i for i, s in enumerate(ids)}
        self.stop_patterns = [[] if s in dead else [(0, 0)] for s in ids]


def test_swap_keeps_chosen_place_by_id(tt, places):
    d2 = date(2026, 12, 27)
    new_tt = build_timetable(FIXTURE, d2)
    lives = []

    def factory(t):
        lives.append(StubLive())
        return lives[-1]

    rooms = RoomStore()
    old_live = StubLive()
    app = create_app(tt, old_live, rooms, Clock(tt, hms(7, 30)), debounce_s=0.05, poll_s=0.05,
                     builder=lambda d: new_tt, live_factory=factory, places=places)
    with TestClient(app) as client:
        st = client.app.state.meetup
        old_index = st.index
        chosen = {}
        for pid in ("pin:42.7,23.33", "n3", "stop:S1"):
            r = rooms.create()
            _, token = rooms.join(r.id)
            assert rooms.choose(r.id, token, {"id": pid})
            chosen[r.id] = pid
        old_task = st.live_task
        assert client.portal.call(st.rollover, d2) is True
        assert st.tt is new_tt and st.live is lives[0]
        assert st.index is not old_index and st.index.tt is new_tt
        for rid, pid in chosen.items():
            assert rooms.get(rid).chosen == pid and rooms.get(rid).place == {"id": pid}
        assert old_live.closed and old_task.done()
        assert st.live_task is not old_task and not st.live_task.done()
        assert st.midnight == service_midnight_epoch(new_tt)
        assert client.get("/api/health").json()["service_date"] == "2026-12-27"


def _fixture_without_s1(tmp_path):
    """The mini feed with S1 unserved (no stop_times): stop:S1 no longer resolves."""
    import shutil
    dst = tmp_path / "gtfs"
    shutil.copytree(FIXTURE, dst)
    st = dst / "stop_times.txt"
    st.write_text("".join(ln for ln in st.read_text().splitlines(keepends=True) if ",S1," not in ln))
    return dst


def test_swap_clears_chosen_stop_that_no_longer_exists(tt, tmp_path):
    new_tt = build_timetable(_fixture_without_s1(tmp_path), date(2026, 12, 27))
    rooms = RoomStore()
    app = create_app(tt, StubLive(), rooms, Clock(tt, hms(7, 30)), builder=lambda d: new_tt,
                     live_factory=lambda t: StubLive())
    with TestClient(app) as client:
        st = client.app.state.meetup
        r = rooms.create()
        _, token = rooms.join(r.id)
        rooms.choose(r.id, token, {"id": "stop:S1"})
        r2 = rooms.create()
        _, token2 = rooms.join(r2.id)
        rooms.choose(r2.id, token2, {"id": "stop:S2"})
        client.portal.call(st.rollover, date(2026, 12, 27))
        assert st.tt is new_tt
        assert rooms.get(r.id).chosen is None and rooms.get(r.id).place is None
        assert rooms.get(r2.id).chosen == "stop:S2"


def test_rollover_recomputes_rooms_with_origins(tt):
    d2 = date(2026, 12, 27)
    tt2 = build_timetable(FIXTURE, d2)
    rooms = RoomStore()
    live1, live2 = StubLive(), StubLive()
    clock = Clock(tt, hms(7, 30))
    app = create_app(tt, live1, rooms, clock, debounce_s=0.05, poll_s=0.05,
                     builder=lambda d: tt2, live_factory=lambda t: live2)
    with TestClient(app) as client:
        st = client.app.state.meetup
        rid = client.post("/api/rooms").json()["id"]
        with client.websocket_connect(f"/ws/{rid}") as wa, client.websocket_connect(f"/ws/{rid}") as wb:
            ha, hb = join(wa), join(wb)
            wa.send_json({"type": "origin", "token": ha["token"], "lat": A[0], "lon": A[1]})
            wb.send_json({"type": "origin", "token": hb["token"], "lat": B[0], "lon": B[1]})
            until(wa, settled_with)
            assert st.hubs[rid].suggestions
            clock.base = service_midnight_epoch(tt2)  # the wall clock has moved to the new service date
            client.portal.call(st.rollover, d2)
            msg = until(wa, lambda m: settled_with(m) and m["suggestions"])
            assert msg["suggestions"]
            assert st.tt is tt2 and st.hubs[rid].suggestions[0].stop in range(len(tt2.stop_ids))
        assert live1.closed


def test_rollover_failure_keeps_old_timetable_and_logs_type_only(tt, caplog):
    def bad(d):
        raise ConnectionError("https://example.invalid/leak")

    live = StubLive()
    app = create_app(tt, live, RoomStore(), Clock(tt, hms(7, 30)), builder=bad, live_factory=lambda t: StubLive())
    with TestClient(app) as client:
        st = client.app.state.meetup
        with caplog.at_level(logging.ERROR, logger="meetup.app"):
            assert client.portal.call(st.rollover, date(2026, 12, 29)) is False
        assert st.tt is tt and st.live is live and not live.closed
    assert "rollover_failed ConnectionError" in caplog.text and "invalid" not in caplog.text


def test_rollover_same_date_is_noop(tt):
    called = []
    app = create_app(tt, StubLive(), RoomStore(), Clock(tt, hms(7, 30)),
                     builder=lambda d: called.append(d), live_factory=stub_factory)
    with TestClient(app) as client:
        assert client.portal.call(client.app.state.meetup.rollover, D) is True
    assert called == []


def test_startup_builds_on_the_fly_when_no_pickle_matches_today(tt, tmp_path, monkeypatch):
    monkeypatch.delenv("TT_PATH", raising=False)
    built = []
    got, source = _startup_timetable(lambda d: built.append(d) or tt, tmp_path)
    assert got is tt and len(built) == 1 and source.startswith("built ")


def test_startup_prefers_todays_pickle_and_falls_back_to_newest(tt, tmp_path, monkeypatch):
    from meetup import timetable as tm
    monkeypatch.delenv("TT_PATH", raising=False)
    today = D.strftime("%Y%m%d")  # the app passes the day from its injected clock
    tm.save(tt, tmp_path / f"tt-{today}.pkl")
    got, source = _startup_timetable(lambda d: pytest.fail("must not build"), tmp_path, today=D)
    assert source == f"tt-{today}.pkl"
    # build fails -> newest existing pickle
    (tmp_path / f"tt-{today}.pkl").rename(tmp_path / "tt-20200101.pkl")

    def bad(d):
        raise OSError("offline")

    got, source = _startup_timetable(bad, tmp_path, today=D)
    assert source == "tt-20200101.pkl"


def test_rollover_loop_catches_up_when_started_on_a_later_day(tt, monkeypatch):
    import time
    monkeypatch.setattr("meetup.app.ROLLOVER_RETRY_S", 0.05)
    today = D  # the injected clock's day, not the wall clock's
    tt_today = build_timetable(FIXTURE, today)
    calls = []

    def flaky(d):
        calls.append(d)
        if len(calls) < 3:
            raise ConnectionError("feed down")
        return tt_today

    stale = build_timetable(FIXTURE, date(2026, 12, 20))
    app = create_app(stale, StubLive(), RoomStore(), Clock(tt, hms(7, 30)), builder=flaky,
                     live_factory=lambda t: StubLive())
    with TestClient(app) as client:
        st = client.app.state.meetup
        for _ in range(100):
            if st.tt is tt_today:
                break
            time.sleep(0.05)
        assert st.tt is tt_today and len(calls) == 3
        assert client.get("/api/health").json()["service_date"] == today.isoformat()


def test_surface_stops_cache_follows_the_timetable(tt):
    tt2 = build_timetable(FIXTURE, date(2026, 12, 27))
    app = create_app(tt, StubLive(), RoomStore(), Clock(tt, hms(7, 30)), builder=lambda d: tt2,
                     live_factory=lambda t: StubLive())
    with TestClient(app) as client:
        st = client.app.state.meetup
        client.get("/api/stops")
        assert st.surface_stops[0] is tt
        client.portal.call(st.rollover, date(2026, 12, 27))
        client.get("/api/stops")
        assert st.surface_stops[0] is tt2


# ---- load: only watched rooms recompute, compute is serialised --------------------


def _count_picks(monkeypatch, delay=0.0):
    real = app_mod.pick_meeting
    calls = {"n": 0, "active": 0, "max": 0}
    lock = threading.Lock()

    def counting(*a, **k):
        with lock:
            calls["n"] += 1
            calls["active"] += 1
            calls["max"] = max(calls["max"], calls["active"])
        try:
            if delay:
                time.sleep(delay)
            return real(*a, **k)
        finally:
            with lock:
                calls["active"] -= 1

    monkeypatch.setattr("meetup.app.pick_meeting", counting)
    return calls


def _ready_room(client, wa, wb):
    ha, hb = join(wa), join(wb)
    wa.send_json({"type": "origin", "token": ha["token"], "lat": A[0], "lon": A[1]})
    wb.send_json({"type": "origin", "token": hb["token"], "lat": B[0], "lon": B[1]})
    until(wa, settled_with)
    until(wb, settled_with)
    return ha, hb


def _new_delays(tt):
    m1b = tt.trip_ids.index("M1_b")
    return DelaySnapshot({m1b: np.array([300, 300, 300, 300], dtype=np.int32)})


def test_maintenance_skips_rooms_without_connections(env, tt, monkeypatch):
    client, live, *_ = env
    calls = _count_picks(monkeypatch)
    r1, r2 = new_room(client), new_room(client)
    with client.websocket_connect(f"/ws/{r2}") as wa, client.websocket_connect(f"/ws/{r2}") as wb:
        _ready_room(client, wa, wb)
    with client.websocket_connect(f"/ws/{r1}") as wa, client.websocket_connect(f"/ws/{r1}") as wb:
        _ready_room(client, wa, wb)
        # r2 now has origins but no open connection
        before = calls["n"]
        live.delays_fn = _new_delays(tt)
        until(wa, lambda m: settled_with(m) and m["suggestions"][0]["meet_at"] == "08:30")
        time.sleep(0.3)  # several maintenance polls
        assert calls["n"] == before + 1  # only the connected room


def test_join_recomputes_stale_room(env, tt, monkeypatch):
    client, live, *_ = env
    calls = _count_picks(monkeypatch)
    rid = new_room(client)
    with client.websocket_connect(f"/ws/{rid}") as wa, client.websocket_connect(f"/ws/{rid}") as wb:
        ha, _ = _ready_room(client, wa, wb)
    live.delays_fn = _new_delays(tt)
    time.sleep(0.2)
    before = calls["n"]
    with client.websocket_connect(f"/ws/{rid}") as wa:
        wa.send_json({"type": "join", "token": ha["token"]})
        assert wa.receive_json()["type"] == "hello"
        first = wa.receive_json()
        assert first["type"] == "state" and first["computing"] is True
        s = until(wa, settled_with)
        assert s["suggestions"][0]["meet_at"] == "08:30"
    assert calls["n"] == before + 1


def test_join_fresh_room_no_recompute(env, tt, monkeypatch):
    client, *_ = env
    calls = _count_picks(monkeypatch)
    rid = new_room(client)
    with client.websocket_connect(f"/ws/{rid}") as wa, client.websocket_connect(f"/ws/{rid}") as wb:
        ha, _ = _ready_room(client, wa, wb)
    before = calls["n"]
    with client.websocket_connect(f"/ws/{rid}") as wa:
        wa.send_json({"type": "join", "token": ha["token"]})
        assert wa.receive_json()["type"] == "hello"
        st = wa.receive_json()
        assert st["computing"] is False and st["suggestions"]
        time.sleep(0.3)
    assert calls["n"] == before


def test_swap_timetable_defers_unconnected_rooms(tt, monkeypatch):
    d2 = date(2026, 12, 27)
    tt2 = build_timetable(FIXTURE, d2)
    rooms = RoomStore()
    clock = Clock(tt, hms(7, 30))
    app = create_app(tt, StubLive(), rooms, clock, debounce_s=0.05, poll_s=0.05,
                     builder=lambda d: tt2, live_factory=lambda t: StubLive())
    calls = _count_picks(monkeypatch)
    with TestClient(app) as client:
        st = client.app.state.meetup
        r1 = client.post("/api/rooms").json()["id"]
        r2 = client.post("/api/rooms").json()["id"]
        with client.websocket_connect(f"/ws/{r2}") as wa, client.websocket_connect(f"/ws/{r2}") as wb:
            _ready_room(client, wa, wb)
        with client.websocket_connect(f"/ws/{r1}") as wa, client.websocket_connect(f"/ws/{r1}") as wb:
            ha, hb = _ready_room(client, wa, wb)
            clock.base = service_midnight_epoch(tt2)
            before = calls["n"]
            client.portal.call(st.rollover, d2)
            until(wa, lambda m: settled_with(m) and m["suggestions"])
            time.sleep(0.2)
            assert calls["n"] == before + 1
            assert st.hubs[r2].suggestions == [] and st.hubs[r2].computed_at is None
        # the unconnected room recomputes on its next join
        with client.websocket_connect(f"/ws/{r2}") as wa:
            wa.send_json({"type": "join", "token": None})
            assert wa.receive_json()["type"] == "hello"
            assert wa.receive_json()["computing"] is True
            until(wa, lambda m: settled_with(m) and m["suggestions"])
        assert calls["n"] == before + 2


def test_compute_is_serialised(env, tt, monkeypatch):
    client, *_ = env
    calls = _count_picks(monkeypatch, delay=0.15)
    ids = [new_room(client) for _ in range(3)]
    with client.websocket_connect(f"/ws/{ids[0]}") as a0, client.websocket_connect(f"/ws/{ids[0]}") as b0, \
            client.websocket_connect(f"/ws/{ids[1]}") as a1, client.websocket_connect(f"/ws/{ids[1]}") as b1, \
            client.websocket_connect(f"/ws/{ids[2]}") as a2, client.websocket_connect(f"/ws/{ids[2]}") as b2:
        toks = [(join(a), join(b)) for a, b in ((a0, b0), (a1, b1), (a2, b2))]
        for (a, b), (ha, hb) in zip(((a0, b0), (a1, b1), (a2, b2)), toks):
            a.send_json({"type": "origin", "token": ha["token"], "lat": A[0], "lon": A[1]})
            b.send_json({"type": "origin", "token": hb["token"], "lat": B[0], "lon": B[1]})
        for a, _ in ((a0, b0), (a1, b1), (a2, b2)):
            until(a, settled_with)
    assert calls["n"] >= 3 and calls["max"] == 1
    st = client.app.state.meetup
    assert not st.compute_sem.locked()  # nothing leaked


def test_queued_rooms_keep_their_place_across_snapshots(env, tt):
    client, live, *_ = env
    st = client.app.state.meetup
    ids = [new_room(client) for _ in range(2)]
    with client.websocket_connect(f"/ws/{ids[0]}") as a0, client.websocket_connect(f"/ws/{ids[0]}") as b0, \
            client.websocket_connect(f"/ws/{ids[1]}") as a1, client.websocket_connect(f"/ws/{ids[1]}") as b1:
        toks = [(join(a), join(b)) for a, b in ((a0, b0), (a1, b1))]
        client.portal.call(st.compute_sem.acquire)  # hold the permit: everything queues
        for (a, b), (ha, hb) in zip(((a0, b0), (a1, b1)), toks):
            a.send_json({"type": "origin", "token": ha["token"], "lat": A[0], "lon": A[1]})
            b.send_json({"type": "origin", "token": hb["token"], "lat": B[0], "lon": B[1]})
        time.sleep(0.3)
        queued = {r: st.hubs[r].task for r in ids}
        assert all(t is not None and not st.hubs[r].running for r, t in queued.items())
        for i in range(4):  # several new snapshots while queued
            live.delays_fn = DelaySnapshot({})
            time.sleep(0.2)
        assert all(st.hubs[r].task is queued[r] for r in ids)  # not cancelled and re-created
        client.portal.call(lambda: st.compute_sem.release())
        for a, _ in ((a0, b0), (a1, b1)):
            s = until(a, settled_with)
            assert s["suggestions"]
        assert all(st.hubs[r].computed_fn is live.delays_fn for r in ids)  # computed with the current snapshot


def test_serial_helper_cancel_waiter_and_holder():
    async def scenario():
        app = create_app(None, StubLive(), RoomStore(), lambda: 0.0, live_factory=stub_factory)
        st = app.state.meetup
        gate, started = threading.Event(), []

        def blocker(tag):
            started.append(tag)
            gate.wait(5)
            return tag

        holder = asyncio.create_task(st._to_thread_serial(blocker, "h"))
        await asyncio.sleep(0.1)
        waiter1 = asyncio.create_task(st._to_thread_serial(blocker, "w1"))
        waiter2 = asyncio.create_task(st._to_thread_serial(blocker, "w2"))
        await asyncio.sleep(0.1)
        waiter1.cancel()  # cancelled while queued: never holds the permit
        await asyncio.gather(waiter1, return_exceptions=True)
        holder.cancel()  # cancelled mid-thread: the thread keeps running and keeps the permit
        await asyncio.gather(holder, return_exceptions=True)
        await asyncio.sleep(0.2)
        assert started == ["h"] and st.compute_sem.locked()  # w2 has not started
        gate.set()
        assert await asyncio.wait_for(waiter2, 5) == "w2"
        await asyncio.sleep(0.05)
        assert started == ["h", "w2"]
        assert not st.compute_sem.locked()

    asyncio.run(scenario())


def test_join_reevaluates_single_origin_room_after_swap(tt):
    d2 = date(2026, 12, 27)
    tt2 = build_timetable(FIXTURE, d2)
    rooms = RoomStore()
    app = create_app(tt, StubLive(), rooms, Clock(tt, hms(7, 30)), debounce_s=0.05, poll_s=0.05,
                     builder=lambda d: tt2, live_factory=lambda t: StubLive())
    with TestClient(app) as client:
        st = client.app.state.meetup
        rid = new_room(client)
        with client.websocket_connect(f"/ws/{rid}") as wa:
            ha = join(wa)
            wa.send_json({"type": "origin", "token": ha["token"], "lat": FAR[0], "lon": FAR[1]})
            until(wa, lambda m: settled(m) and m["error"] and m["error"]["code"] == "no_stop_nearby")
        client.portal.call(st.rollover, d2)
        assert st.hubs[rid].error is None and st.hubs[rid].computed_at is None
        with client.websocket_connect(f"/ws/{rid}") as wa:
            wa.send_json({"type": "join", "token": ha["token"]})
            assert wa.receive_json()["type"] == "hello"
            assert wa.receive_json()["computing"] is True
            s = until(wa, settled)
            assert s["error"]["code"] == "no_stop_nearby"


# ---- the app takes "today" from its injected clock, never the wall clock -----------


def test_real_date_past_fixture_uses_no_real_livefeed_or_network(tt, monkeypatch):
    """Regression: once the real date passes D, nothing may poll the network or build a real LiveFeed."""
    import datetime as _dt
    import meetup.live

    class FakeDT(_dt.datetime):
        @classmethod
        def now(cls, tz=None):
            return _dt.datetime(2027, 1, 10, 12, 0, tzinfo=tz)

    monkeypatch.setattr(app_mod, "datetime", FakeDT)
    monkeypatch.setattr("meetup.build.datetime", FakeDT)
    real = []
    monkeypatch.setattr(meetup.live.LiveFeed, "__init__", lambda self, *a, **k: real.append(1) or None)
    built = []
    monkeypatch.setattr("meetup.build.build_for", lambda d: built.append(d) or tt)
    live = StubLive()
    rooms = RoomStore()
    app = create_app(tt, live, rooms, Clock(tt, hms(7, 30)), debounce_s=0.05, poll_s=0.05,
                     live_factory=lambda t: StubLive())
    with TestClient(app) as client:
        new_room(client)
        time.sleep(0.2)
        r = client.get("/api/health").json()
        assert r == {"ok": True, "service_date": "2026-12-28", "rt_age_s": 7, "rooms": 1, "ask": False}
        st = client.app.state.meetup
        assert st.tt is tt and st.live is live
    assert real == [] and built == []


def test_state_today_follows_the_clock(tt):
    app = create_app(tt, StubLive(), RoomStore(), Clock(tt, hms(2, 0)), live_factory=lambda t: StubLive())
    assert app.state.meetup.today() == D
    app = create_app(tt, StubLive(), RoomStore(), Clock(tt, hms(25, 0)), live_factory=lambda t: StubLive())
    assert app.state.meetup.today() == date(2026, 12, 29)


# ---- meet-by after midnight -------------------------------------------------------


def test_effective_deadline_is_the_next_occurrence():
    from meetup.app import effective_deadline
    assert effective_deadline(hms(0, 30), hms(23, 0)) == hms(24, 30)
    assert effective_deadline(hms(1, 0), hms(24, 20)) == hms(25, 0)
    assert effective_deadline(hms(13, 0), hms(14, 0)) == hms(13, 0)  # passed
    assert effective_deadline(hms(9, 30), hms(7, 30)) == hms(9, 30)
    assert effective_deadline(hms(23, 50), hms(24, 20)) == hms(23, 50)  # 30 min ago: passed


@pytest.mark.parametrize("now, hhmm_, passed", [
    (hms(23, 0), "00:30", False),
    (hms(24, 20), "01:00", False),
    (hms(14, 0), "13:00", True),
])
def test_deadline_across_midnight(env, now, hhmm_, passed):
    client, _, clock, _ = env
    clock.secs = now
    rid = new_room(client)
    with client.websocket_connect(f"/ws/{rid}") as wa, client.websocket_connect(f"/ws/{rid}") as wb:
        ha, hb = join(wa), join(wb)
        wa.send_json({"type": "origin", "token": ha["token"], "lat": A[0], "lon": A[1]})
        wb.send_json({"type": "origin", "token": hb["token"], "lat": B[0], "lon": B[1]})
        wa.send_json({"type": "deadline", "token": ha["token"], "hhmm": hhmm_})
        s = until(wa, lambda m: settled_with(m) and m["deadline"] == hhmm_)
        assert (s["error"] == {"code": "deadline_passed"}) is passed


# ---- abuse caps for self-hosting ----------------------------------------------------


def test_room_cap_returns_503(tt):
    app = create_app(tt, StubLive(), RoomStore(), Clock(tt, hms(7, 30)), live_factory=lambda t: StubLive(),
                     max_rooms=2)
    with TestClient(app) as client:
        new_room(client)
        new_room(client)
        r = client.post("/api/rooms")
        assert r.status_code == 503 and r.json() == {"error": "too_many_rooms"}


def test_room_cap_reads_env(tt, monkeypatch):
    monkeypatch.setenv("MAX_ROOMS", "1")
    app = create_app(tt, StubLive(), RoomStore(), Clock(tt, hms(7, 30)), live_factory=lambda t: StubLive())
    with TestClient(app) as client:
        new_room(client)
        assert client.post("/api/rooms").status_code == 503


def test_room_cap_default_is_200(tt, monkeypatch):
    monkeypatch.delenv("MAX_ROOMS", raising=False)
    monkeypatch.delenv("MAX_ROOM_CONNECTIONS", raising=False)
    st = create_app(tt, StubLive(), RoomStore(), live_factory=lambda t: StubLive()).state.meetup
    assert st.max_rooms == 200 and st.max_conns == 8


def test_connection_cap_per_room(tt):
    app = create_app(tt, StubLive(), RoomStore(), Clock(tt, hms(7, 30)), live_factory=lambda t: StubLive(),
                     max_conns=2)
    with TestClient(app) as client:
        rid = new_room(client)
        with client.websocket_connect(f"/ws/{rid}") as wa, client.websocket_connect(f"/ws/{rid}") as wb:
            join(wa), join(wb)
            with client.websocket_connect(f"/ws/{rid}") as wc:
                assert wc.receive_json() == {"type": "error", "code": "room_full"}
                with pytest.raises(WebSocketDisconnect) as e:
                    wc.receive_json()
                assert e.value.code == 4429
        # slots free again once the sockets close
        with client.websocket_connect(f"/ws/{rid}") as wa:
            assert join(wa)["type"] == "hello"


# ---- v2: where (anywhere / area / place), categories, place search -----------------

N2 = (42.6903, 23.3205)  # "Кафе Едно", ~20 m from A
VENUES = {"n2", "n3", "n4", "n5", "n6"}  # n7 has no stop within 500 m; w1, w8 are landmarks


@pytest.fixture
def penv(tt, places):
    clock = Clock(tt, hms(7, 30))
    app = create_app(tt, StubLive(), RoomStore(), clock, debounce_s=0.05, poll_s=0.05,
                     live_factory=stub_factory, places=places)
    with TestClient(app) as client:
        yield client


def _two(client, rid):
    wa, wb = client.websocket_connect(f"/ws/{rid}"), client.websocket_connect(f"/ws/{rid}")
    wa.__enter__(), wb.__enter__()
    ha, hb = join(wa), join(wb)
    wa.send_json({"type": "origin", "token": ha["token"], "lat": A[0], "lon": A[1]})
    wb.send_json({"type": "origin", "token": hb["token"], "lat": B[0], "lon": B[1]})
    until(wa, settled_with), until(wb, settled_with)
    return wa, wb, ha, hb


def _where(ws, h, **kw):
    ws.send_json({"type": "where", "token": h["token"], **kw})


def _close(*wss):
    for ws in wss:
        ws.__exit__(None, None, None)


def test_places_search_endpoint(penv):
    for q in ("ring mall", "Ринг Мол", "RING", "ring mol"):
        r = penv.get("/api/places/search", params={"q": q})
        assert r.status_code == 200 and r.json()[0] == {
            "id": "w1", "name": "Ринг Мол", "cat": "landmark", "lat": 42.6902, "lon": 23.3203,
            "area": "СТАНЦИЯ ЕДНО"}
    stations = penv.get("/api/places/search", params={"q": "станция"}).json()
    assert stations and all(s["id"].startswith("stop:") and s["cat"] == "station" for s in stations)
    assert len(stations) <= 8
    for bad in ({"q": "r"}, {"q": "x" * 61}, {}):
        assert penv.get("/api/places/search", params=bad).status_code == 422
    assert penv.get("/api/places/search", params={"q": "x" * 60}).json() == []


def test_without_places_search_is_stations_only_and_cat_forced(env):
    client, *_ = env
    assert client.get("/api/places/search", params={"q": "ring"}).json() == []
    assert client.get("/api/places/search", params={"q": "stantsiya edno"}).json()[0]["id"] == "stop:S1"
    rid = new_room(client)
    with client.websocket_connect(f"/ws/{rid}") as wa:
        ha = join(wa)
        s = until(wa, lambda m: m["type"] == "state")
        assert s["where"] == {"mode": "anywhere", "cat": "station", "area": None, "place": None}
        _where(wa, ha, mode="anywhere", cat="coffee")
        s = until(wa, lambda m: m["type"] == "state")
        assert s["where"]["cat"] == "station"
        _where(wa, ha, mode="place", cat="any", place_id="n2")  # venue ids do not resolve without places
        assert until(wa, lambda m: m["type"] == "error")["code"] == "bad_message"


def test_where_validation(penv):
    rid = new_room(penv)
    with penv.websocket_connect(f"/ws/{rid}") as wa:
        ha = join(wa)
        s = until(wa, lambda m: m["type"] == "state")
        assert s["where"] == {"mode": "anywhere", "cat": "any", "area": None, "place": None}
        centre = {"lat": 42.6977, "lon": 23.3219, "radius_m": 1200}
        for bad in (dict(mode="near", cat="any"), dict(mode="anywhere", cat="tea"), dict(cat="any"),
                    dict(mode=["anywhere"], cat="any"), dict(mode="area", cat="any"),
                    dict(mode="area", cat="any", area={**centre, "radius_m": 299}),
                    dict(mode="area", cat="any", area={**centre, "radius_m": 3001}),
                    dict(mode="area", cat="any", area={**centre, "lat": 41.9}),
                    dict(mode="area", cat="any", area={**centre, "lon": float("nan")}),
                    dict(mode="area", cat="any", area={**centre, "radius_m": True}),
                    dict(mode="area", cat="any", area=[42.69, 23.32, 1000]),
                    dict(mode="place", cat="any", place_id="n999"),
                    dict(mode="place", cat="any", place_id="stop:NOPE"),
                    dict(mode="place", cat="any", place_id="pin:41.0,23.3"),
                    dict(mode="place", cat="any", place_id="pin:abc"),
                    dict(mode="place", cat="any", place_id="pin:42.7,23.3,1"),
                    dict(mode="place", cat="any", place_id=7),
                    dict(mode="place", cat="any", place_id="n" * 65)):
            wa.send_text(json.dumps({"type": "where", "token": ha["token"], **bad}))
            assert until(wa, lambda m: m["type"] == "error")["code"] == "bad_message", bad
        _where(wa, {"token": "wrong"}, mode="anywhere", cat="food")
        assert until(wa, lambda m: m["type"] == "error")["code"] == "forbidden"
        _where(wa, ha, mode="area", cat="shisha", area=centre, place_id="stop:S3A")
        s = until(wa, lambda m: m["type"] == "state" and m["where"]["mode"] == "area")
        assert s["where"] == {"mode": "area", "cat": "shisha", "area": centre, "place": {
            "id": "stop:PS3", "name": "СТАНЦИЯ ТРИ", "cat": "station",
            "lat": pytest.approx(42.7), "lon": pytest.approx(23.34)}}
        _where(wa, ha, mode="place", cat="any", place_id="pin:42.70000001,23.335")
        s = until(wa, lambda m: m["type"] == "state" and m["where"]["mode"] == "place")
        assert s["where"]["place"] == {"id": "pin:42.7,23.335", "name": "Dropped pin", "cat": "pin",
                                       "lat": 42.7, "lon": 23.335}


def test_anywhere_suggests_venues_with_final_walk(penv, places):
    rid = new_room(penv)
    wa, wb, ha, hb = _two(penv, rid)
    try:
        _where(wa, ha, mode="anywhere", cat="any")
        s = until(wa, lambda m: settled_with(m) and m["suggestions"])
        assert s["error"] is None and s["chosen"] is None
        by_id = {p.id: p for p in places}
        for sg in s["suggestions"]:
            assert sg["id"] in VENUES and sg["stop_id"] is None and sg["cat"] == by_id[sg["id"]].cat
            assert ("opening_hours" in sg) == (by_id[sg["id"]].opening_hours is not None)
            assert "address" not in sg
            for side in ("a", "b"):
                last = sg[side]["legs"][-1]
                assert last["kind"] == "walk" and last["to_name"] == sg["name"]
                assert last["path"][-1] == [sg["lon"], sg["lat"]]
        _where(wa, ha, mode="anywhere", cat="coffee")
        s = until(wa, lambda m: settled_with(m) and m["where"]["cat"] == "coffee")
        assert s["suggestions"] and all(sg["cat"] == "coffee" for sg in s["suggestions"])
        _where(wa, ha, mode="anywhere", cat="station")
        s = until(wa, lambda m: settled_with(m) and m["where"]["cat"] == "station")
        top = s["suggestions"][0]
        assert top["id"] == "stop:S4" and top["stop_id"] == "S4" and top["cat"] == "station"
        assert top["meet_at"] == "08:25"  # v1 result
    finally:
        _close(wa, wb)


def test_area_with_no_venues_reports_no_places_in_area(penv):
    rid = new_room(penv)
    with penv.websocket_connect(f"/ws/{rid}") as wa:
        ha = join(wa)
        field = {"lat": 42.75, "lon": 23.45, "radius_m": 300}
        _where(wa, ha, mode="area", cat="any", area=field)  # reported before any origin is set
        s = until(wa, lambda m: settled(m) and m["where"]["mode"] == "area")
        assert s["error"] == {"code": "no_places_in_area"} and s["suggestions"] == []
        # a shisha bar inside the circle, but no coffee: the category counts too
        zoe = {"lat": 42.6951, "lon": 23.3302, "radius_m": 300}
        _where(wa, ha, mode="area", cat="drinks", area=zoe)
        s = until(wa, lambda m: settled(m) and m["where"]["cat"] == "drinks")
        assert s["error"] == {"code": "no_places_in_area"}
        _where(wa, ha, mode="area", cat="station", area=field)
        s = until(wa, lambda m: settled(m) and m["where"]["cat"] == "station")
        assert s["error"] == {"code": "no_places_in_area"}


def test_area_limits_suggestions_to_the_circle(penv):
    rid = new_room(penv)
    wa, wb, ha, hb = _two(penv, rid)
    try:
        zoe = {"lat": 42.6951, "lon": 23.3302, "radius_m": 300}
        _where(wa, ha, mode="area", cat="any", area=zoe)
        s = until(wa, lambda m: settled_with(m) and m["where"]["mode"] == "area")
        assert s["error"] is None and {sg["id"] for sg in s["suggestions"]} <= {"n3", "n4"}
        assert s["suggestions"]
        _where(wa, ha, mode="area", cat="station", area=zoe)
        s = until(wa, lambda m: settled_with(m) and m["where"]["cat"] == "station")
        assert [sg["id"] for sg in s["suggestions"]] == ["stop:S2"]
    finally:
        _close(wa, wb)


def test_place_mode_by_place_stop_and_pin(penv):
    rid = new_room(penv)
    wa, wb, ha, hb = _two(penv, rid)
    try:
        _where(wb, hb, mode="place", cat="any", place_id=None)  # nothing picked yet: idle, no error
        s = until(wa, lambda m: settled_with(m) and m["where"]["mode"] == "place")
        assert s["suggestions"] == [] and s["error"] is None
        _where(wb, hb, mode="place", cat="any", place_id="n5")
        s = until(wa, lambda m: settled_with(m) and m["where"]["place"] and m["suggestions"])
        assert [sg["id"] for sg in s["suggestions"]] == ["n5"] and s["chosen"] is None
        assert s["suggestions"][0]["name"] == "Ресторант Четири"
        _where(wb, hb, mode="place", cat="any", place_id="stop:S3A")
        s = until(wa, lambda m: settled_with(m) and m["suggestions"] and m["suggestions"][0]["id"] == "stop:PS3")
        assert s["suggestions"][0]["stop_id"] in ("S3A", "S3B")
        _where(wb, hb, mode="place", cat="any", place_id="pin:42.7,23.335")
        s = until(wa, lambda m: settled_with(m) and m["suggestions"] and m["suggestions"][0]["cat"] == "pin")
        sg = s["suggestions"][0]
        assert (sg["id"], sg["name"], sg["lat"], sg["lon"]) == ("pin:42.7,23.335", "Dropped pin", 42.7, 23.335)
        assert sg["a"]["legs"][-1]["to_name"] == "Dropped pin"
        # the landmark is not suggestable but is a valid Place; n7 (no stop in 500 m) uses 800 m
        _where(wb, hb, mode="place", cat="any", place_id="w1")
        s = until(wa, lambda m: settled_with(m) and m["suggestions"] and m["suggestions"][0]["id"] == "w1")
        assert s["error"] is None
        # choose fixes it
        wb.send_json({"type": "choose", "token": hb["token"], "id": "w1"})
        s = until(wa, lambda m: settled_with(m) and m["chosen"] == "w1")
        assert [sg["id"] for sg in s["suggestions"]] == ["w1"]
        wa.send_json({"type": "choose", "token": ha["token"], "id": "n7"})
        assert until(wa, lambda m: m["type"] == "error")["code"] == "forbidden"
    finally:
        _close(wa, wb)


def test_choose_rejects_unknown_ids(penv):
    rid = new_room(penv)
    with penv.websocket_connect(f"/ws/{rid}") as wa:
        ha = join(wa)
        for bad in ({"id": "n999"}, {"id": None}, {"id": 5}, {"stop_id": "NOPE"}, {}):
            wa.send_json({"type": "choose", "token": ha["token"], **bad})
            assert until(wa, lambda m: m["type"] == "error")["code"] == "bad_message"
        wa.send_json({"type": "choose", "token": ha["token"], "id": "n3"})
        s = until(wa, lambda m: m["type"] == "state" and m["chosen"])
        assert s["chosen"] == "n3" and s["where"]["mode"] == "place" and s["where"]["place"]["name"] == "Café Zoë"


def test_privacy_walk_only_and_final_walk(penv):
    """a is ~20 m from n2: a's plan is one direct walk leg; it is legs[0], so b and viewers get only the
    place's coordinate. b's plan ends with a walk to the café (to_stop None)."""
    rid = new_room(penv)
    wa, wb, ha, hb = _two(penv, rid)
    wc = penv.websocket_connect(f"/ws/{rid}")
    wc.__enter__()
    try:
        join(wc)
        _where(wb, hb, mode="place", cat="any", place_id="n2")
        pick = lambda m: settled_with(m) and m["suggestions"] and m["suggestions"][0]["id"] == "n2"
        sa, sb, sc = until(wa, pick), until(wb, pick), until(wc, pick)
        target = [N2[1], N2[0]]
        own = sa["suggestions"][0]["a"]["legs"]
        assert len(own) == 1 and own[0]["kind"] == "walk" and own[0]["from_name"] is None
        assert own[0]["path"] == [[A[1], A[0]], target] and own[0]["to_name"] == "Кафе Едно"
        assert sa["suggestions"][0]["opening_hours"] == "Mo-Su 08:00-22:00"
        for state, side in ((sb, "a"), (sc, "a"), (sc, "b"), (sa, "b")):
            legs = state["suggestions"][0][side]["legs"]
            assert legs[0]["from_name"] is None and len(legs[0]["path"]) == 1
        assert sb["suggestions"][0]["a"]["legs"][0]["path"] == [target]
        b_legs = sa["suggestions"][0]["b"]["legs"]
        assert b_legs[-1]["kind"] == "walk" and b_legs[-1]["to_name"] == "Кафе Едно"
        assert b_legs[-1]["from_name"] and b_legs[-1]["path"][-1] == target and len(b_legs[-1]["path"]) == 2
        # A's longitude equals the café's: check A's latitude and that no path holds A's point
        for state, others in ((sb, [A]), (sc, [A, B]), (sa, [B])):
            state = dict(state)
            state.pop("mine")
            text = json.dumps(state)
            points = [pt for sg in state["suggestions"] for side in "ab"
                      for leg in sg[side]["legs"] for pt in leg["path"]]
            for o in others:
                assert str(o[0]) not in text and [o[1], o[0]] not in points
    finally:
        _close(wc, wa, wb)


# ---- final-review fixes (places branch) -------------------------------------------------------


def _bump(live):
    """A new (empty) delays snapshot: the maintenance loop recomputes every watched room."""
    live.delays_fn = DelaySnapshot({})


def test_where_to_a_place_never_shows_the_previous_list(penv):
    """Finding 1: the computing state after a where/choose must not carry another place's plans."""
    rid = new_room(penv)
    wa, wb, ha, hb = _two(penv, rid)
    try:
        _where(wa, ha, mode="anywhere", cat="any")
        s = until(wa, lambda m: settled_with(m) and len(m["suggestions"]) >= 2)
        second = s["suggestions"][1]
        _where(wa, ha, mode="place", cat="any", place_id="w1")
        s = until(wa, lambda m: m["type"] == "state" and m["where"]["mode"] == "place")
        assert s["computing"] and s["suggestions"] == [] and s["error"] is None
        s = until(wa, lambda m: settled(m) and m["suggestions"])
        assert [sg["id"] for sg in s["suggestions"]] == ["w1"]
        # choose card #2 from the list: the first state already shows only that place, with the plan seen
        _where(wa, ha, mode="anywhere", cat="any")
        s = until(wa, lambda m: settled_with(m) and m["where"]["mode"] == "anywhere" and len(m["suggestions"]) >= 2)
        second = s["suggestions"][1]
        wb.send_json({"type": "choose", "token": hb["token"], "id": second["id"]})
        s = until(wa, lambda m: m["type"] == "state" and m["chosen"])
        assert [sg["id"] for sg in s["suggestions"]] == [second["id"]]
        assert s["suggestions"][0]["meet_at"] == second["meet_at"] == s["meet_at"]
    finally:
        _close(wa, wb)


def test_where_clears_a_stale_error(penv):
    rid = new_room(penv)
    with penv.websocket_connect(f"/ws/{rid}") as wa:
        ha = join(wa)
        _where(wa, ha, mode="area", cat="any", area={"lat": 42.75, "lon": 23.45, "radius_m": 300})
        s = until(wa, lambda m: settled(m) and m["where"]["mode"] == "area")
        assert s["error"] == {"code": "no_places_in_area"}
        _where(wa, ha, mode="anywhere", cat="any")
        s = until(wa, lambda m: m["type"] == "state" and m["where"]["mode"] == "anywhere")
        assert s["error"] is None


def test_fixed_place_keeps_a_plan_whose_leave_time_passed(env, tt):
    """Finding 2: S1 vs S4 at stop S4 by 09:00. A leaves ~08:09, B ~08:59. At 08:12 the room must keep
    A's plan (frozen) and B's, not turn into no_connection."""
    client, live, clock, _ = env
    rid = new_room(client)
    with client.websocket_connect(f"/ws/{rid}") as wa, client.websocket_connect(f"/ws/{rid}") as wb:
        ha, hb = _ready_room(client, wa, wb)
        wa.send_json({"type": "deadline", "token": ha["token"], "hhmm": "09:00"})
        wa.send_json({"type": "choose", "token": ha["token"], "id": "stop:S4"})
        s = until(wa, lambda m: settled(m) and m["chosen"] and m["deadline"] == "09:00" and m["suggestions"])
        sg = s["suggestions"][0]
        a_leave, b_leave = sg["a"]["leave_at"], sg["b"]["leave_at"]
        assert a_leave < "08:10" < b_leave and not sg["a"]["frozen"] and not sg["b"]["frozen"]
        clock.secs = hms(8, 12)
        _bump(live)
        s = until(wa, lambda m: settled(m) and m["suggestions"] and m["suggestions"][0]["a"]
                  and m["suggestions"][0]["a"]["frozen"])
        sg = s["suggestions"][0]
        assert s["error"] is None and sg["meet_at"] == "09:00"
        assert sg["a"]["leave_at"] == a_leave and [l["kind"] for l in sg["a"]["legs"]] == ["walk", "ride"]
        assert sg["b"]["leave_at"] == b_leave and not sg["b"]["frozen"]
        # B (still at home) sees A's plan too, without A's origin
        sb = until(wb, lambda m: settled(m) and m["suggestions"] and m["suggestions"][0]["a"]["frozen"])
        assert sb["suggestions"][0]["a"]["legs"][0]["path"] and len(sb["suggestions"][0]["a"]["legs"][0]["path"]) == 1
        # A changes their start after leaving: planned afresh from now, and can no longer make it by 09:00;
        # B's plan stays and the room has no error
        wa.send_json({"type": "origin", "token": ha["token"], "lat": A[0] + 0.0002, "lon": A[1]})
        s = until(wa, lambda m: settled(m) and m["mine"] == [A[0] + 0.0002, A[1]])
        sg = s["suggestions"][0]
        assert s["error"] is None and sg["a"] is None and sg["b"]["leave_at"] == b_leave


def test_fixed_place_locks_the_meeting_time_without_deadline(env, tt):
    """Finding 3: chosen at 07:30 -> meet 08:25. Later refreshes keep 08:25 (A, on the train, stays frozen);
    a "Be there at" replaces the lock and clearing it locks a fresh time."""
    client, live, clock, rooms = env
    rid = new_room(client)
    with client.websocket_connect(f"/ws/{rid}") as wa, client.websocket_connect(f"/ws/{rid}") as wb:
        ha, hb = _ready_room(client, wa, wb)
        wb.send_json({"type": "choose", "token": hb["token"], "id": "stop:S4"})
        s = until(wa, lambda m: settled(m) and m["chosen"] == "stop:S4")
        assert s["meet_at"] == "08:25" and s["deadline"] is None
        assert s["suggestions"][0]["meet_at"] == "08:25"
        a_leave = s["suggestions"][0]["a"]["leave_at"]
        assert rooms.get(rid).meet_at == hms(8, 25)
        clock.secs = hms(8, 15)  # A is on the train; without the lock nothing reaches S4 any more
        _bump(live)
        s = until(wa, lambda m: settled(m) and m["suggestions"] and m["suggestions"][0]["a"]["frozen"])
        sg = s["suggestions"][0]
        assert s["error"] is None and sg["meet_at"] == "08:25" and s["meet_at"] == "08:25"
        assert sg["a"]["leave_at"] == a_leave
        wa.send_json({"type": "deadline", "token": ha["token"], "hhmm": "09:30"})
        s = until(wa, lambda m: settled(m) and m["deadline"] == "09:30")
        assert s["meet_at"] is None and rooms.get(rid).meet_at is None
        assert s["suggestions"][0]["meet_at"] == "09:30"
        assert s["suggestions"][0]["a"] is None  # A changed nothing but the time moved: no train left for A
        clock.secs = hms(7, 30)
        wa.send_json({"type": "deadline", "token": ha["token"], "hhmm": None})
        s = until(wa, lambda m: settled(m) and m["deadline"] is None and m["meet_at"])
        assert s["meet_at"] == "08:25"


def test_place_mode_locks_and_another_place_unlocks(penv):
    rid = new_room(penv)
    wa, wb, ha, hb = _two(penv, rid)
    try:
        _where(wa, ha, mode="place", cat="any", place_id="n5")
        s = until(wa, lambda m: settled_with(m) and m["suggestions"] and m["meet_at"])
        assert s["meet_at"] == s["suggestions"][0]["meet_at"]
        st = penv.app.state.meetup
        assert st.rooms.get(rid).meet_at is not None
        _where(wa, ha, mode="place", cat="any", place_id="n6")
        s = until(wa, lambda m: m["type"] == "state" and m["where"]["place"]["id"] == "n6")
        assert s["meet_at"] is None
        s = until(wa, lambda m: settled(m) and m["suggestions"] and m["meet_at"])
        assert s["suggestions"][0]["id"] == "n6"
    finally:
        _close(wa, wb)


def test_huge_integers_are_bad_messages_not_disconnects(penv):
    """Finding 5: math.isfinite(10**400) raises OverflowError."""
    rid = new_room(penv)
    with penv.websocket_connect(f"/ws/{rid}") as wa:
        ha = join(wa)
        huge = 10 ** 400
        for bad in ({"type": "where", "mode": "area", "cat": "any",
                     "area": {"lat": huge, "lon": 23.3, "radius_m": 1000}},
                    {"type": "where", "mode": "area", "cat": "any",
                     "area": {"lat": 42.7, "lon": 23.3, "radius_m": huge}},
                    {"type": "origin", "lat": huge, "lon": 23.3}):
            wa.send_text(json.dumps({**bad, "token": ha["token"]}))
            assert until(wa, lambda m: m["type"] == "error")["code"] == "bad_message"
        wa.send_json({"type": "origin", "token": ha["token"], "lat": A[0], "lon": A[1]})
        assert until(wa, settled)["mine"] == list(A)
    assert not app_mod._is_number(huge) and app_mod._is_number(42.7) and not app_mod._is_number(True)


def test_index_rebuild_failure_keeps_old_timetable_and_index(tt, places, caplog):
    """Finding 6: a failed index build at the swap must not unpick every chosen venue."""
    d2 = date(2026, 12, 27)
    new_tt = build_timetable(FIXTURE, d2)
    rooms = RoomStore()
    app = create_app(tt, StubLive(), rooms, Clock(tt, hms(7, 30)), builder=lambda d: new_tt,
                     live_factory=stub_factory, places=places)
    with TestClient(app) as client:
        st = client.app.state.meetup
        old_index = st.index
        r = rooms.create()
        _, token = rooms.join(r.id)
        rooms.choose(r.id, token, {"id": "n3"})
        real = st.build_index
        st.build_index = lambda t: None if t is new_tt else real(t)
        assert client.portal.call(st.rollover, d2) is False
        assert st.tt is tt and st.index is old_index
        assert rooms.get(r.id).chosen == "n3" and rooms.get(r.id).place == {"id": "n3"}
        st.build_index = real  # the retry succeeds
        assert client.portal.call(st.rollover, d2) is True
        assert st.tt is new_tt and st.index is not old_index and rooms.get(r.id).chosen == "n3"
    assert any("rollover_failed RuntimeError" in r.getMessage() for r in caplog.records)


def test_opening_hours_only_when_it_looks_like_a_schedule(tt, places):
    from dataclasses import replace
    from meetup.app import looks_like_hours
    for v in ("Mo-Su 08:00-22:00", "24/7", "Sa-Su", "PH off", "10:00+"):
        assert looks_like_hours(v), v
    for v in (None, "", "yes", "by appointment", "Monday", "closed", 7):
        assert not looks_like_hours(v), v
    odd = [replace(p, opening_hours="yes") if p.id == "n2" else p for p in places]
    app = create_app(tt, StubLive(), RoomStore(), Clock(tt, hms(7, 30)), debounce_s=0.05, poll_s=0.05,
                     live_factory=stub_factory, places=odd)
    with TestClient(app) as client:
        rid = new_room(client)
        wa, wb, ha, hb = _two(client, rid)
        try:
            _where(wa, ha, mode="place", cat="any", place_id="n2")
            s = until(wa, lambda m: settled_with(m) and m["suggestions"])
            assert "opening_hours" not in s["suggestions"][0]
        finally:
            _close(wa, wb)


# ---- opening hours at the meeting time ----------------------------------------------------------


def _hours_env(tt, places, hours: dict):
    from dataclasses import replace
    ps = [replace(p, opening_hours=hours[p.id]) if p.id in hours else p for p in places]
    return create_app(tt, StubLive(), RoomStore(), Clock(tt, hms(7, 30)), debounce_s=0.05, poll_s=0.05,
                      live_factory=stub_factory, places=ps)


def test_open_at_meet_flags_and_closed_venues_are_dropped(tt, places):
    # D is a Monday; the meetings land around 08:00-09:00
    app = _hours_env(tt, places, {"n2": "Mo-Su 18:00-02:00", "n3": "24/7", "n4": "Mo-Fr 07:00-20:00; Sa,Su off"})
    with TestClient(app) as client:
        rid = new_room(client)
        wa, wb, ha, hb = _two(client, rid)
        try:
            _where(wa, ha, mode="anywhere", cat="any")
            s = until(wa, lambda m: settled_with(m) and m["suggestions"])
            ids = {sg["id"]: sg for sg in s["suggestions"]}
            assert "n2" not in ids  # closed until 18:00
            assert all(sg["open_at_meet"] is {"n3": True, "n4": True}.get(sg["id"]) for sg in s["suggestions"])
            _where(wa, ha, mode="anywhere", cat="coffee")
            s = until(wa, lambda m: settled_with(m) and m["where"]["cat"] == "coffee")
            assert [sg["id"] for sg in s["suggestions"]] == ["n3"]  # n7 is stopless, n2 closed
            # a deadline: every venue is judged at the deadline instead
            wa.send_json({"type": "deadline", "token": ha["token"], "hhmm": "19:00"})
            s = until(wa, lambda m: settled_with(m) and m["deadline"] == "19:00" and m["suggestions"])
            assert all(sg["open_at_meet"] is True for sg in s["suggestions"])
        finally:
            _close(wa, wb)


def test_place_mode_never_drops_a_closed_place_only_flags_it(tt, places):
    app = _hours_env(tt, places, {"n5": "Mo-Su 18:00-23:00", "n6": "Mo-Su 18:00-23:00 \"maybe\""})
    with TestClient(app) as client:
        rid = new_room(client)
        wa, wb, ha, hb = _two(client, rid)
        try:
            _where(wa, ha, mode="place", cat="any", place_id="n5")
            s = until(wa, lambda m: settled_with(m) and m["suggestions"])
            assert s["error"] is None and s["suggestions"][0]["open_at_meet"] is False
            _where(wa, ha, mode="place", cat="any", place_id="n6")
            s = until(wa, lambda m: settled_with(m) and m["suggestions"] and m["suggestions"][0]["id"] == "n6")
            assert s["suggestions"][0]["open_at_meet"] is None  # unparsable: unknown, never guessed
            _where(wa, ha, mode="place", cat="any", place_id="stop:S1")
            s = until(wa, lambda m: settled_with(m) and m["suggestions"] and m["suggestions"][0]["id"] == "stop:S1")
            assert s["suggestions"][0]["open_at_meet"] is None
        finally:
            _close(wa, wb)


def test_area_where_everything_is_closed(tt, places):
    zoe = {"lat": 42.6951, "lon": 23.3302, "radius_m": 300}  # n3 and n4
    app = _hours_env(tt, places, {"n3": "Mo-Su 18:00-23:00", "n4": "Tu-Su 08:00-23:00"})
    with TestClient(app) as client:
        rid = new_room(client)
        with client.websocket_connect(f"/ws/{rid}") as w1:
            h1 = join(w1)
            # with a deadline the meeting time is known before anyone has an origin
            w1.send_json({"type": "deadline", "token": h1["token"], "hhmm": "12:00"})
            _where(w1, h1, mode="area", cat="any", area=zoe)
            s = until(w1, lambda m: settled(m) and m["where"]["mode"] == "area" and m["deadline"])
            assert s["error"] == {"code": "no_places_in_area", "reason": "closed"}
            w1.send_json({"type": "deadline", "token": h1["token"], "hhmm": "19:00"})
            s = until(w1, lambda m: settled(m) and m["deadline"] == "19:00")
            assert s["error"] is None  # n3 is open at 19:00
        rid = new_room(client)
        wa, wb, ha, hb = _two(client, rid)
        try:
            _where(wa, ha, mode="area", cat="any", area=zoe)
            s = until(wa, lambda m: settled_with(m) and m["where"]["mode"] == "area")
            # as soon as we both can (a Monday morning): nothing in the circle is open
            assert s["error"] == {"code": "no_places_in_area", "reason": "closed"} and s["suggestions"] == []
        finally:
            _close(wa, wb)


def test_search_labels_over_http(penv):
    st = penv.get("/api/places/search", params={"q": "станция три"}).json()
    assert st[0]["id"] == "stop:PS3" and st[0]["lines"] == [{"name": "M1", "type": 1}]
    assert penv.get("/api/places/search", params={"q": "ring"}).json()[0]["area"] == "СТАНЦИЯ ЕДНО"


def test_closing_soon_is_dropped_unless_picked_and_closes_at_is_shown(tt, places):
    # coffee on a Monday morning: n3 meets ~09:10, n2 ~09:15 (see the hours-less run)
    app = _hours_env(tt, places, {"n3": "Mo-Su 08:00-09:45", "n2": "Mo-Su 08:00-10:30"})
    with TestClient(app) as client:
        rid = new_room(client)
        wa, wb, ha, hb = _two(client, rid)
        try:
            _where(wa, ha, mode="anywhere", cat="coffee")
            s = until(wa, lambda m: settled_with(m) and m["where"]["cat"] == "coffee")
            assert [sg["id"] for sg in s["suggestions"]] == ["n2"]  # n3 closes within the hour
            sg = s["suggestions"][0]
            assert sg["open_at_meet"] is True and sg["closes_at"] == "10:30"  # within 2 h of meet_at
            _where(wa, ha, mode="place", cat="any", place_id="n3")
            s = until(wa, lambda m: settled_with(m) and m["suggestions"] and m["suggestions"][0]["id"] == "n3")
            sg = s["suggestions"][0]
            assert s["error"] is None and sg["open_at_meet"] is True and sg["closes_at"] == "09:45"
            _where(wa, ha, mode="place", cat="any", place_id="w1")
            s = until(wa, lambda m: settled_with(m) and m["suggestions"] and m["suggestions"][0]["id"] == "w1")
            assert s["suggestions"][0]["closes_at"] is None
        finally:
            _close(wa, wb)


# ---- live map: verdicts, vehicle matching, lines -------------------------------------------------

def test_verdict_thresholds():
    from meetup.app import verdict
    assert [verdict(x) for x in (-31, -30, 0, 59, 60, 179, 180, 900)] == \
        ["missed", "run", "run", "run", "go", "go", "spare", "spare"]


def test_stops_away(tt):
    from meetup.app import stops_away
    pi = tt.trip_pattern[tt.trip_ids.index("M1_a")]
    stops = [tt.stop_ids[s] for s in tt.patterns[pi].stops.tolist()]
    assert stops_away(tt, pi, 3, stops[1]) == 2
    assert stops_away(tt, pi, 3, stops[3]) == 0
    assert stops_away(tt, pi, 1, stops[3]) is None  # already past the stop
    assert stops_away(tt, pi, 3, "NOSUCH") is None and stops_away(tt, pi, 3, None) is None


def test_departures_walk_verdict_and_vehicle(env):
    client, live, clock, _ = env
    clock.secs = hms(7, 30)  # T5_b left T1 at 07:40 -> 10 min away
    live._vehicles = [{"id": "V9", "trip_id": "T5_b", "stop_id": "T1", "route_id": "T5", "type": 0,
                       "lat": 42.7, "lon": 23.33, "bearing": None, "ts": 1}]
    rows = client.get("/api/stops/T1/departures?n=3&walk_s=480").json()
    t5 = next(r for r in rows if r["trip_id"] == "T5_b")
    assert t5["in_s"] == 600 and t5["spare_s"] == 120 and t5["verdict"] == "go"
    assert t5["vehicle_id"] == "V9" and t5["stops_away"] == 0 and t5["stop_id"] == "T1" and t5["route_id"] == "T5"
    plain = client.get("/api/stops/T1/departures?n=3").json()
    assert "verdict" not in plain[0] and plain[0]["in_s"] >= 0
    assert client.get("/api/stops/T1/departures?walk_s=-1").status_code == 422


def test_early_allowance():
    from meetup.app import early_allowance
    assert early_allowance(600, True) == 120 and early_allowance(60, True) == 12
    assert early_allowance(1800, True) == 150          # capped
    assert early_allowance(600, False) == 0             # timetable times: no allowance
    assert early_allowance(-5, True) == 0


def test_departures_live_prediction_keeps_allowance(env, tt):
    client, live, clock, _ = env
    clock.secs = hms(7, 30)
    sched = next(r for r in client.get("/api/stops/T1/departures?n=3&walk_s=480").json() if r["trip_id"] == "T5_b")
    assert sched["allow_s"] == 0 and sched["walk_s"] == 480 and sched["spare_s"] == 120
    t5b = tt.trip_ids.index("T5_b")
    live.delays_fn = DelaySnapshot({t5b: np.array([180, 180], dtype=np.int32)})  # due 07:43: 780 s away
    pred = next(r for r in client.get("/api/stops/T1/departures?n=3&walk_s=480").json() if r["trip_id"] == "T5_b")
    assert pred["in_s"] == 780 and pred["allow_s"] == 150 and pred["spare_s"] == 780 - 480 - 150
    assert pred["verdict"] == "go"   # 150 s in hand: leave now, not "2 min spare"


def test_departures_metro_never_matches_vehicle(env, tt):
    client, live, clock, _ = env
    clock.secs = hms(7, 0)
    live._vehicles = [{"id": "X", "trip_id": "M1_a", "stop_id": "S1", "route_id": "M1", "type": 1,
                       "lat": 42.7, "lon": 23.33, "bearing": None, "ts": 1}]
    rows = client.get("/api/stops/S1/departures?n=3").json()
    assert all(r["vehicle_id"] is None for r in rows)


def test_line_search(env):
    client, *_ = env
    r = client.get("/api/lines?q=5").json()
    assert r[0] == {"route_id": "T5", "name": "5", "type": 0, "color": "#F7941D"}
    assert client.get("/api/lines?q=tm 5").json()[0]["route_id"] == "T5"
    assert client.get("/api/lines?q=трамвай 5").json()[0]["route_id"] == "T5"
    assert client.get("/api/lines?q=тм5").json()[0]["route_id"] == "T5"
    assert client.get("/api/lines?q=bus 5").json() == []
    assert client.get("/api/lines?q=м1").json()[0]["route_id"] == "M1"
    assert client.get("/api/lines?q=").status_code == 422


def test_line_geojson_shapes_and_fallback(env, tt):
    client, *_ = env
    m1 = client.get("/api/lines/M1").json()
    lines = [f for f in m1["features"] if f["properties"]["kind"] == "line"]
    assert lines and lines[0]["geometry"]["coordinates"][0] == [23.32, 42.69]  # from shapes.txt
    t5 = client.get("/api/lines/T5").json()  # no shape in the fixture: straight lines through the stops
    t5_lines = [f for f in t5["features"] if f["properties"]["kind"] == "line"]
    t5_stops = {f["properties"]["stop_id"] for f in t5["features"] if f["properties"]["kind"] == "stop"}
    assert t5_lines and t5_stops == {"T1", "T2"} and t5["name"] == "5"
    assert client.get("/api/lines/NOPE").status_code == 404


def test_web_app_manifest_and_icons(env):
    client, *_ = env
    room_id = new_room(client)
    for url in ("/", f"/r/{room_id}"):
        page = client.get(url)
        assert page.status_code == 200
        assert 'rel="manifest" href="/static/manifest.webmanifest"' in page.text
        assert 'rel="apple-touch-icon" href="/static/icon-192.png"' in page.text
        assert 'name="theme-color" content="#0b6bcb"' in page.text

    manifest = client.get("/static/manifest.webmanifest")
    assert manifest.status_code == 200
    assert manifest.headers["content-type"].split(";")[0] == "application/manifest+json"
    assert manifest.headers["cache-control"] == "no-cache"
    data = manifest.json()
    assert data["name"] == "Sofia live transit"
    assert data["short_name"]
    assert data["id"] == data["start_url"] == data["scope"] == "/"
    assert data["display"] == "standalone"
    assert data["theme_color"] == "#0b6bcb"
    sizes = set()
    for icon in data["icons"]:
        size = int(icon["sizes"].split("x")[0])
        assert icon["sizes"] == f"{size}x{size}"
        assert icon["type"] == "image/png"
        response = client.get(icon["src"])
        assert response.status_code == 200
        assert response.headers["content-type"] == "image/png"
        assert response.headers["cache-control"] == "no-cache"
        # PNG signature and IHDR contain the exact width and height.
        assert response.content[:8] == bytes.fromhex("89504e470d0a1a0a")
        assert response.content[12:16] == b"IHDR"
        assert int.from_bytes(response.content[16:20], "big") == size
        assert int.from_bytes(response.content[20:24], "big") == size
        sizes.add(size)
    assert sizes == {192, 512}


def test_page_and_scripts_revalidate(env):
    client, *_ = env
    assert client.get("/").headers["cache-control"] == "no-cache"
    r = client.get("/static/transit.js")
    assert r.status_code == 200 and r.headers["cache-control"] == "no-cache"


# ---- POST /api/ask ---------------------------------------------------------------

from meetup.inference import ModelUnavailable, RateLimit  # noqa: E402

MEETUP_REPLY = json.dumps({"intent": "meetup", "cat": "coffee", "mode": "anywhere", "name": None, "at": "18:30",
                           "in_min": None, "line": None, "stop": None})


class FakeAsk:
    def __init__(self, reply=MEETUP_REPLY, exc=None):
        self.reply, self.exc, self.calls = reply, exc, []
        self.closed = False

    async def complete(self, messages, schema):
        self.calls.append(messages)
        if self.exc:
            raise self.exc
        return self.reply, "fake-model", {"prompt_tokens": 1, "completion_tokens": 1}

    async def aclose(self):
        self.closed = True


def ask_client(tt, places, ask=None, limit=None, trust=True):
    app = create_app(tt, StubLive(), RoomStore(), Clock(tt, hms(7, 30)), debounce_s=0.05, poll_s=0.05,
                     live_factory=stub_factory, places=places, ask_model=ask, ask_limit=limit, trust_proxy_headers=trust)
    return TestClient(app)


def post_ask(c, text, ip="1.1.1.1"):
    return c.post("/api/ask", json={"text": text}, headers={"do-connecting-ip": ip})


def test_ask_meetup_resolves(tt, places):
    fake = FakeAsk()
    with ask_client(tt, places, fake) as c:
        r = post_ask(c, "coffee at 18:30")
        assert r.status_code == 200
        body = r.json()
        assert body["intent"] == "meetup" and body["model"] == "fake-model" and isinstance(body["ms"], int)
        assert body["fields"]["cat"] == "coffee" and body["fields"]["deadline"] == "18:30"
        assert {"candidates", "error"} <= set(body)
        assert c.get("/api/health").json()["ask"] is True
    assert fake.closed


def test_ask_text_validation(tt, places):
    with ask_client(tt, places, FakeAsk()) as c:
        for bad in ("", "   ", "x" * 201):
            assert post_ask(c, bad).status_code == 422
        assert c.post("/api/ask", json={"nope": 1}).status_code == 422
        assert c.post("/api/ask", json={"text": 5}).status_code == 422
        assert c.post("/api/ask", content=b"not json").status_code == 422
        assert post_ask(c, "  " + "x" * 200 + "  ").status_code == 200


def test_ask_body_too_large_is_413(tt, places):
    fake = FakeAsk()
    with ask_client(tt, places, fake) as c:
        big = json.dumps({"text": "coffee", "pad": "z" * 5000})
        r = c.post("/api/ask", content=big, headers={"content-type": "application/json"})
        assert r.status_code == 413 and r.json() == {"error": "too_large"} and "coffee" not in r.text
        r = c.post("/api/ask", content=b"x" * 4097)
        assert r.status_code == 413 and r.json() == {"error": "too_large"}
        assert fake.calls == []
        ok = json.dumps({"text": "coffee", "pad": "z" * 3000})
        assert c.post("/api/ask", content=ok, headers={"content-type": "application/json"}).status_code == 200


def test_ask_body_limit_without_content_length(tt, places):
    with ask_client(tt, places, FakeAsk()) as c:
        def gen():
            yield b'{"text": "coffee", "pad": "'
            yield b"z" * 5000
            yield b'"}'
        r = c.post("/api/ask", content=gen())  # chunked: no content-length
        assert r.status_code == 413 and r.json() == {"error": "too_large"}


def test_ask_without_model_is_503(tt, places):
    with ask_client(tt, places) as c:
        assert post_ask(c, "coffee").status_code == 503
        assert c.get("/api/health").json()["ask"] is False


def test_ask_rate_limit_per_ip(tt, places):
    with ask_client(tt, places, FakeAsk()) as c:
        assert [post_ask(c, "coffee").status_code for _ in range(10)] == [200] * 10
        assert post_ask(c, "coffee").status_code == 429
        assert post_ask(c, "coffee", ip="2.2.2.2").status_code == 200
        codes = [c.post("/api/ask", json={"text": "coffee"}, headers={"x-forwarded-for": f"3.3.3.{i}"}).status_code
                 for i in range(11)]
        assert codes == [200] * 10 + [429]  # x-forwarded-for is never trusted: all one peer


def test_ask_proxy_header_trust(tt, places):
    with ask_client(tt, places, FakeAsk(), trust=False) as c:  # header ignored: every call is the one peer
        assert [post_ask(c, "coffee", ip=f"10.0.0.{i}").status_code for i in range(11)] == [200] * 10 + [429]
    with ask_client(tt, places, FakeAsk(), trust=True) as c:
        assert [post_ask(c, "coffee", ip=f"10.0.0.{i}").status_code for i in range(11)] == [200] * 11
        for _ in range(9):
            post_ask(c, "coffee", ip="  7.7.7.7 ")  # stripped: one client
        assert post_ask(c, "coffee", ip="7.7.7.7").status_code == 200  # 10th for 7.7.7.7
        assert post_ask(c, "coffee", ip="7.7.7.7").status_code == 429
        # a blank header falls back to the peer, which has made no call yet on this client
        assert c.post("/api/ask", json={"text": "coffee"}, headers={"do-connecting-ip": "  "}).status_code == 200


def test_ask_day_cap(tt, places):
    with ask_client(tt, places, FakeAsk(), RateLimit(per_day=3)) as c:
        assert [post_ask(c, "coffee", ip=f"10.0.0.{i}").status_code for i in range(4)] == [200, 200, 200, 429]


def test_ask_model_unavailable_is_502(tt, places):
    with ask_client(tt, places, FakeAsk(exc=ModelUnavailable("x"))) as c:
        r = post_ask(c, "coffee")
        assert r.status_code == 502 and r.json() == {"error": "model_unavailable"}


def test_ask_never_logs_the_text(tt, places, caplog):
    secret = "zebrafish-konditoria-8841"
    caplog.set_level(logging.DEBUG)
    for fake in (FakeAsk(), FakeAsk(exc=ModelUnavailable("boom")), FakeAsk(reply="garbage")):
        with ask_client(tt, places, fake) as c:
            post_ask(c, f"coffee {secret}")
    assert secret not in caplog.text and "zebrafish" not in caplog.text
    assert "ask intent=meetup model=fake-model" in caplog.text
    assert "status=502" in caplog.text


def _ask_records(caplog):
    return [r for r in caplog.records if r.getMessage().startswith("ask")]


def test_ask_one_log_line_per_outcome(tt, places, caplog):
    import httpx
    from meetup.inference import InferenceClient

    secret = "zebrafish-konditoria-8841"
    caplog.set_level(logging.DEBUG)
    ok = {"choices": [{"message": {"content": MEETUP_REPLY}}], "usage": {}}

    def flaky(req):
        return httpx.Response(500) if json.loads(req.content)["model"] == "m1" else httpx.Response(200, json=ok)

    cases = [(FakeAsk(), "status=200", "model=fake-model"),
             (InferenceClient("k", "m1", "m2", transport=httpx.MockTransport(flaky)), "status=200", "model=m2"),
             (FakeAsk(exc=ModelUnavailable("x")), "status=502", "model=-")]
    for ask, status, model in cases:
        caplog.clear()
        with ask_client(tt, places, ask) as c:
            post_ask(c, f"coffee {secret}")
        recs = _ask_records(caplog)
        assert len(recs) == 1, [r.getMessage() for r in recs]
        assert status in recs[0].getMessage() and model in recs[0].getMessage()
        assert secret not in caplog.text


# ---- prepare_where / finish_outcome: the meet-up checks shared by rooms and /v1 ----
from meetup.app import finish_outcome, prepare_where  # noqa: E402


def test_prepare_where_no_stop_nearby_names_the_side(tt):
    p = prepare_where(tt, None, 0, {"a": A, "b": FAR}, "anywhere", "station", None, None, None, hms(7, 30))
    assert p.error == {"code": "no_stop_nearby", "who": "b"}


def test_prepare_where_place_mode_without_place_is_idle(tt):
    p = prepare_where(tt, None, 0, {"a": A, "b": B}, "place", "station", None, None, None, hms(7, 30))
    assert p.idle and p.error is None


def test_finish_outcome_empty_is_no_connection():
    assert finish_outcome([], None, "anywhere") == {"code": "no_connection"}
