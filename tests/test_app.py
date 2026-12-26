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
    assert r == {"ok": True, "service_date": "2026-12-28", "rt_age_s": 7, "rooms": 1}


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
        pick = s["suggestions"][-1]["stop_id"]
        wb.send_json({"type": "choose", "token": hb["token"], "stop_id": pick})
        s = until(wa, lambda m: settled(m) and m["chosen"] == pick)
        assert [sg["stop_id"] for sg in s["suggestions"]] == [pick]
        # a moves next to S4: the fair pick would change, the chosen stop must not
        wa.send_json({"type": "origin", "token": ha["token"], "lat": B[0], "lon": B[1] + 0.0003})
        s = until(wa, lambda m: settled(m) and m["mine"] == [B[0], B[1] + 0.0003])
        assert s["chosen"] == pick and [sg["stop_id"] for sg in s["suggestions"]] == [pick]
        # a second choose is refused
        wa.send_json({"type": "choose", "token": ha["token"], "stop_id": "S1"})
        assert until(wa, lambda m: m["type"] == "error")["code"] == "forbidden"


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


def test_swap_translates_chosen_stop_by_id(tt):
    d2 = date(2026, 12, 29)
    new_tt = FakeTT(["S4", "S3", "S2", "S1"], d2)
    lives = []

    def factory(t):
        lives.append(StubLive())
        return lives[-1]

    rooms = RoomStore()
    old_live = StubLive()
    app = create_app(tt, old_live, rooms, Clock(tt, hms(7, 30)), debounce_s=0.05, poll_s=0.05,
                     builder=lambda d: new_tt, live_factory=factory)
    with TestClient(app) as client:
        st = client.app.state.meetup
        r = rooms.create()
        slot, token = rooms.join(r.id)
        s1 = tt.stop_index["S1"]
        assert rooms.choose(r.id, token, s1)
        old_task = st.live_task
        assert client.portal.call(st.rollover, d2) is True
        assert st.tt is new_tt and st.live is lives[0]
        assert rooms.get(r.id).chosen_stop == new_tt.stop_index["S1"] == 3
        assert old_live.closed and old_task.done()
        assert st.live_task is not old_task and not st.live_task.done()
        assert st.midnight == service_midnight_epoch(new_tt)
        assert client.get("/api/health").json()["service_date"] == "2026-12-29"


def test_swap_clears_chosen_stop_that_no_longer_exists(tt):
    new_tt = FakeTT(["S2", "S3"], date(2026, 12, 29))
    rooms = RoomStore()
    app = create_app(tt, StubLive(), rooms, Clock(tt, hms(7, 30)), builder=lambda d: new_tt,
                     live_factory=lambda t: StubLive())
    with TestClient(app) as client:
        st = client.app.state.meetup
        r = rooms.create()
        _, token = rooms.join(r.id)
        rooms.choose(r.id, token, tt.stop_index["S1"])
        r2 = rooms.create()
        _, token2 = rooms.join(r2.id)
        rooms.choose(r2.id, token2, tt.stop_index["S2"])
        client.portal.call(st.rollover, date(2026, 12, 29))
        assert rooms.get(r.id).chosen_stop is None
        assert rooms.get(r2.id).chosen_stop == 0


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
        assert r == {"ok": True, "service_date": "2026-12-28", "rt_age_s": 7, "rooms": 1}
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
