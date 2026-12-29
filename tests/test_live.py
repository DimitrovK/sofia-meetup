import asyncio
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import httpx
import numpy as np
import pytest
from google.transit import gtfs_realtime_pb2 as pb

from meetup.live import LiveFeed
from meetup.timetable import build_timetable

FIXTURE = Path(__file__).parent / "fixtures" / "mini_gtfs"
D = date(2026, 12, 28)
NOW = 1_798_000_000


def hms(h, m, s=0):
    return h * 3600 + m * 60 + s


def midnight_epoch(day: date) -> int:
    noon = datetime(day.year, day.month, day.day, 12, tzinfo=ZoneInfo("Europe/Sofia"))
    return int((noon - timedelta(hours=12)).timestamp())


@pytest.fixture(scope="module")
def tt():
    return build_timetable(FIXTURE, D)


def feed_bytes(entities=(), ts=NOW):
    m = pb.FeedMessage()
    m.header.gtfs_realtime_version = "2.0"
    m.header.timestamp = ts
    for e in entities:
        m.entity.add().CopyFrom(e)
    return m.SerializeToString()


def trip_update(trip_id, updates, eid=None):
    """updates: [(stop_id, epoch)] -> arrival.time and departure.time both set."""
    e = pb.FeedEntity(id=eid or trip_id)
    e.trip_update.trip.trip_id = trip_id
    for stop_id, epoch in updates:
        u = e.trip_update.stop_time_update.add()
        u.stop_id = stop_id
        u.arrival.time = epoch
        u.departure.time = epoch
    return e


def vehicle(vid, trip_id, route_id, lat, lon, bearing=None, ts=NOW - 5):
    e = pb.FeedEntity(id=vid)
    v = e.vehicle
    v.trip.trip_id = trip_id
    v.trip.route_id = route_id
    v.vehicle.id = vid
    v.position.latitude = lat
    v.position.longitude = lon
    if bearing is not None:
        v.position.bearing = bearing
    v.timestamp = ts
    return e


def make_feed(tt, trips=b"", vehicles=b"", alerts=b"", fail=None):
    """LiveFeed whose HTTP is a mock; `fail` is an exception or a (status, body)."""
    def handler(request: httpx.Request) -> httpx.Response:
        if isinstance(fail, Exception):
            raise fail
        if fail is not None:
            return httpx.Response(fail[0], content=fail[1])
        path = request.url.path
        body = {"trip-updates": trips, "vehicle-positions": vehicles, "alerts": alerts}[path.rsplit("/", 1)[1]]
        return httpx.Response(200, content=body or feed_bytes())

    return LiveFeed(tt, base_url="http://rt.test/api/v1", transport=httpx.MockTransport(handler), clock=lambda: NOW + 7)


def trip(tt, trip_id):
    return tt.trip_ids.index(trip_id)


def sched(tt, trip_id, pos, kind="arr"):
    """(scheduled epoch) of trip at position, GTFS-seconds relative to its service day."""
    ti = trip(tt, trip_id)
    p = tt.patterns[tt.trip_pattern[ti]]
    row = int(np.nonzero(p.trips == ti)[0][0])
    return midnight_epoch(D) + int(getattr(p, kind)[row, pos])


def test_delay_parsed_and_carried_forward(tt):
    data = feed_bytes([trip_update("M1_a", [("S2", sched(tt, "M1_a", 1) + 120), ("S3A", sched(tt, "M1_a", 2) + 300)])])
    feed = make_feed(tt, trips=data)
    assert feed.delays_fn is None
    asyncio.run(feed.refresh())
    ti = trip(tt, "M1_a")
    assert [feed.delay(ti, k) for k in range(4)] == [0, 120, 300, 300]
    assert feed.delay(ti, 99) == 0 and feed.delay(999, 0) == 0
    assert feed.delay(trip(tt, "M1_b"), 1) == 0
    assert feed.delays_fn(ti, 2) == 300
    assert feed.stats()["trips_with_updates"] == 1


def test_new_callable_per_refresh_and_old_one_unchanged(tt):
    ti = trip(tt, "M1_a")
    box = {"data": feed_bytes([trip_update("M1_a", [("S2", sched(tt, "M1_a", 1) + 60)])])}
    feed = LiveFeed(
        tt, base_url="http://x/api/v1", clock=lambda: NOW,
        transport=httpx.MockTransport(lambda r: httpx.Response(200, content=box["data"] if "trip" in r.url.path else feed_bytes())),
    )
    asyncio.run(feed.refresh())
    first = feed.delays_fn
    box["data"] = feed_bytes([trip_update("M1_a", [("S2", sched(tt, "M1_a", 1) + 600)])])
    asyncio.run(feed.refresh())
    assert feed.delays_fn is not first
    assert first(ti, 1) == 60 and feed.delays_fn(ti, 1) == 600


def test_trip_never_runs_backwards(tt):
    # +600 at S2 then on time at S3A: arr[S3A] must not precede dep[S2]
    data = feed_bytes([trip_update("M1_a", [("S2", sched(tt, "M1_a", 1) + 600), ("S3A", sched(tt, "M1_a", 2))])])
    feed = make_feed(tt, trips=data)
    asyncio.run(feed.refresh())
    ti = trip(tt, "M1_a")
    p = tt.patterns[tt.trip_pattern[ti]]
    row = int(np.nonzero(p.trips == ti)[0][0])
    d = [feed.delay(ti, k) for k in range(len(p.stops))]
    for k in range(len(d) - 1):
        assert p.arr[row, k + 1] + d[k + 1] >= p.dep[row, k] + d[k]
    assert d[1] == 600
    assert d[2] == 600 + (hms(7, 15, 30) - hms(7, 20))  # minimal raise: 330


def test_delay_clamped(tt):
    data = feed_bytes([trip_update("M1_a", [("S2", sched(tt, "M1_a", 1) + 99999)]),
                       trip_update("M1_b", [("S1", sched(tt, "M1_b", 0) - 99999)])])
    feed = make_feed(tt, trips=data)
    asyncio.run(feed.refresh())
    assert feed.delay(trip(tt, "M1_a"), 1) == 3600
    assert feed.delay(trip(tt, "M1_b"), 0) == -3600 and feed.delay(trip(tt, "M1_b"), 1) == -3600


def test_loop_stop_matched_forward(tt):
    # a stop repeating in the update list maps to successive positions, never backwards
    data = feed_bytes([trip_update("M1_a", [("S3A", sched(tt, "M1_a", 2) + 90), ("S4", sched(tt, "M1_a", 3) + 30)])])
    feed = make_feed(tt, trips=data)
    asyncio.run(feed.refresh())
    ti = trip(tt, "M1_a")
    assert [feed.delay(ti, k) for k in range(4)] == [0, 0, 90, 30]


def test_unknown_trip_ids_counted_not_raised(tt):
    data = feed_bytes([trip_update("NOPE_1", [("S2", NOW)]), trip_update("NOPE_2", [("S2", NOW)]),
                       trip_update("M1_a", [("S2", sched(tt, "M1_a", 1) + 5)])])
    feed = make_feed(tt, trips=data)
    asyncio.run(feed.refresh())
    s = feed.stats()
    assert s["unknown_trip_ids"] == 2
    assert s["trips_with_updates"] == 1
    assert s["fetch_errors"] == 0
    assert s["rt_age_s"] == 7


def test_metro_updates_counted(tt):
    data = feed_bytes([trip_update("M1_a", [("S2", sched(tt, "M1_a", 1) + 5)]),
                       trip_update("T5_a", [("T2", sched(tt, "T5_a", 1) + 5)])])
    feed = make_feed(tt, trips=data)
    asyncio.run(feed.refresh())
    assert feed.stats()["metro_updates"] == 1


def test_previous_day_trip_mapped_to_closest(tt):
    # T5_late runs 23:55 -> 24:10; the RT feed may refer to yesterday's run (idx "@prev")
    prev = trip(tt, "T5_late@prev")
    cur = trip(tt, "T5_late")
    p = tt.patterns[tt.trip_pattern[prev]]
    row = int(np.nonzero(p.trips == prev)[0][0])
    t = midnight_epoch(D) + int(p.arr[row, 1]) + 45
    feed = make_feed(tt, trips=feed_bytes([trip_update("T5_late", [("T2", t)])]))
    asyncio.run(feed.refresh())
    assert feed.delay(prev, 1) == 45
    assert feed.delay(cur, 1) == 0
    assert feed.stats()["trips_with_updates"] == 1
    assert feed.stats()["unknown_trip_ids"] == 0


def test_fetch_failure_keeps_last_state_and_counts_error(tt):
    ti = trip(tt, "M1_a")
    state = {"fail": False}

    def handler(request):
        if state["fail"]:
            raise httpx.ConnectTimeout("boom")
        if "trip-updates" in request.url.path:
            return httpx.Response(200, content=feed_bytes([trip_update("M1_a", [("S2", sched(tt, "M1_a", 1) + 77)])]))
        return httpx.Response(200, content=feed_bytes())

    feed = LiveFeed(tt, base_url="http://x/api/v1", clock=lambda: NOW + 1, transport=httpx.MockTransport(handler))
    asyncio.run(feed.refresh())
    snap = feed.delays_fn
    assert feed.delay(ti, 1) == 77
    state["fail"] = True
    asyncio.run(feed.refresh())  # must not raise
    assert feed.delays_fn is snap
    assert feed.delay(ti, 1) == 77
    assert feed.stats()["fetch_errors"] >= 1
    assert feed.stats()["rt_age_s"] == 1


def test_garbage_payload_counts_error(tt):
    feed = make_feed(tt, fail=(200, b"\xff\x00 definitely not protobuf \x9f"))
    asyncio.run(feed.refresh())
    assert feed.stats()["fetch_errors"] >= 1
    assert feed.delays_fn is None and feed.stats()["rt_age_s"] is None
    assert feed.vehicles() == []


def test_empty_body_is_error_and_keeps_state(tt):
    ti = trip(tt, "M1_a")
    box = {"body": feed_bytes([trip_update("M1_a", [("S2", sched(tt, "M1_a", 1) + 77)])])}
    feed = LiveFeed(tt, base_url="http://x/api/v1", clock=lambda: NOW + 3,
                    transport=httpx.MockTransport(lambda r: httpx.Response(200, content=box["body"] if "trip" in r.url.path else feed_bytes())))
    asyncio.run(feed.refresh())
    snap = feed.delays_fn
    box["body"] = b""
    asyncio.run(feed.refresh())
    assert feed.delays_fn is snap and feed.delay(ti, 1) == 77
    assert feed.stats()["fetch_errors"] == 1
    assert feed.stats()["rt_age_s"] == 3
    # empty bodies for vehicles / alerts are errors too
    f2 = make_feed(tt, fail=(200, b""))
    asyncio.run(f2.refresh())
    assert f2.stats()["fetch_errors"] == 3 and f2.vehicles() == [] and f2.alerts() == []


def test_unknown_stop_ids_counted(tt):
    e = trip_update("M1_a", [("S2", sched(tt, "M1_a", 1) + 10), ("NOSUCH", NOW), ("S1", NOW)])  # S1 is behind the cursor
    e2 = trip_update("M1_b", [("NOSUCH", NOW)])  # no stop matches at all
    feed = make_feed(tt, trips=feed_bytes([e, e2]))
    asyncio.run(feed.refresh())
    s = feed.stats()
    assert s["unknown_stop_ids"] == 3
    assert s["trips_with_updates"] == 1
    assert feed.delay(trip(tt, "M1_a"), 1) == 10


def test_http_error_counts(tt):
    feed = make_feed(tt, fail=(503, b"down"))
    asyncio.run(feed.refresh())
    assert feed.stats()["fetch_errors"] >= 1


def test_run_never_raises_and_polls(tt):
    calls = []

    def handler(request):
        calls.append(request.url.path)
        raise httpx.ConnectError("nope")

    feed = LiveFeed(tt, base_url="http://x/api/v1", interval_s=0.01, transport=httpx.MockTransport(handler))

    async def go():
        task = asyncio.create_task(feed.run())
        await asyncio.sleep(0.15)
        assert not task.done()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(go())
    assert len(calls) >= 6  # several polls of three endpoints
    assert feed.stats()["fetch_errors"] >= 2


def test_vehicles_have_route_type(tt):
    vs = feed_bytes([vehicle("V1", "M1_a", "M1", 42.69, 23.32, bearing=90.0),
                     vehicle("V2", "T5_a", "T5", 42.70, 23.33)])
    feed = make_feed(tt, vehicles=vs)
    asyncio.run(feed.refresh())
    got = {v["id"]: v for v in feed.vehicles()}
    assert got["V1"]["type"] == 1 and got["V1"]["route_id"] == "M1"
    assert got["V2"]["type"] == 0 and got["V2"]["bearing"] is None
    assert got["V1"]["bearing"] == 90.0
    assert got["V1"]["lat"] == pytest.approx(42.69) and got["V1"]["lon"] == pytest.approx(23.32)
    assert got["V1"]["ts"] == NOW - 5


def test_alerts_parsed(tt):
    e = pb.FeedEntity(id="A1")
    a = e.alert
    a.informed_entity.add().route_id = "M1"
    h = a.header_text.translation.add(); h.text = "заглавие"; h.language = "bg"
    h = a.header_text.translation.add(); h.text = "Title"; h.language = "en"
    feed = make_feed(tt, alerts=feed_bytes([e]))
    asyncio.run(feed.refresh())
    al = feed.alerts()
    assert al[0]["id"] == "A1" and al[0]["route_ids"] == ["M1"] and al[0]["header"] == "Title"


@pytest.mark.live
def test_live_smoke():
    import os

    from meetup.timetable import load as load_timetable

    path = Path(os.environ.get("LIVE_TT", "data/tt-20261228.pkl"))
    tt_live = load_timetable(path)
    feed = LiveFeed(tt_live)
    asyncio.run(feed.refresh())
    print("\nLIVE", path.name, feed.stats(), "vehicles", len(feed.vehicles()), "alerts", len(feed.alerts()))
    assert feed.stats()["fetch_errors"] == 0
    assert feed.delays_fn is not None


def test_delay_snapshot_contains_trip():
    from meetup.live import DelaySnapshot

    snap = DelaySnapshot({3: np.array([0, 60], dtype=np.int32)})
    assert 3 in snap and 4 not in snap


def test_heading_math():
    from meetup.live import heading
    b, d = heading(42.70, 23.32, 42.701, 23.32)  # due north, ~110 m
    assert b == pytest.approx(0.0, abs=0.5) and d == pytest.approx(110.5, rel=0.01)
    b, _ = heading(42.70, 23.32, 42.70, 23.321)  # due east
    assert b == pytest.approx(90.0, abs=0.5)
    b, _ = heading(42.70, 23.32, 42.699, 23.319)  # south-west
    assert 200 < b < 250


def test_vehicle_heading_from_movement(tt):
    feed = make_feed(tt)
    first = pb.FeedMessage(); first.ParseFromString(feed_bytes([vehicle("V2", "T5_a", "T5", 42.700, 23.330)]))
    assert feed._parse_vehicles(first)[0]["heading"] is None  # no history yet
    east = pb.FeedMessage(); east.ParseFromString(feed_bytes([vehicle("V2", "T5_a", "T5", 42.700, 23.331)]))
    assert feed._parse_vehicles(east)[0]["heading"] == pytest.approx(90.0, abs=0.5)
    # 3 m of jitter northwards keeps the eastward heading
    jitter = pb.FeedMessage(); jitter.ParseFromString(feed_bytes([vehicle("V2", "T5_a", "T5", 42.70003, 23.331)]))
    assert feed._parse_vehicles(jitter)[0]["heading"] == pytest.approx(90.0, abs=0.5)
    # small steps add up: measured from the last real move, not from the jitter
    for k in range(1, 4):
        m = pb.FeedMessage(); m.ParseFromString(feed_bytes([vehicle("V2", "T5_a", "T5", 42.700 + k * 0.00004, 23.331)]))
        hd = feed._parse_vehicles(m)[0]["heading"]
    assert hd == pytest.approx(0.0, abs=1.0)
    # a bearing in the feed wins over the derived one
    b = pb.FeedMessage(); b.ParseFromString(feed_bytes([vehicle("V2", "T5_a", "T5", 42.71, 23.331, bearing=200.0)]))
    assert feed._parse_vehicles(b)[0]["heading"] == 200.0


def test_vehicle_extras(tt):
    e = vehicle("V3", "T5_a", "T5", 42.70, 23.33)
    e.vehicle.position.speed = 23
    e.vehicle.stop_id = "T1"
    e.vehicle.occupancy_status = pb.VehiclePosition.FEW_SEATS_AVAILABLE
    feed = make_feed(tt, vehicles=feed_bytes([e, vehicle("V4", "T5_a", "T5", 42.70, 23.33)]))
    asyncio.run(feed.refresh())
    got = {v["id"]: v for v in feed.vehicles()}
    assert got["V3"]["speed_kmh"] == 23 and got["V3"]["occupancy"] == "few seats"
    assert got["V3"]["next_stop"] == tt.stop_names[tt.stop_index["T1"]]
    assert got["V4"]["speed_kmh"] is None and got["V4"]["occupancy"] is None and got["V4"]["next_stop"] is None
    assert feed.vehicles_ts == NOW


def test_run_polls_vehicles_more_often(tt):
    calls = []

    def handler(request):
        calls.append(request.url.path.rsplit("/", 1)[1])
        return httpx.Response(200, content=feed_bytes())

    feed = LiveFeed(tt, base_url="http://x/api/v1", interval_s=0.2, vehicle_interval_s=0.02,
                    transport=httpx.MockTransport(handler))

    async def go():
        task = asyncio.create_task(feed.run())
        await asyncio.sleep(0.5)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(go())
    assert 2 <= calls.count("trip-updates") <= 4
    assert calls.count("vehicle-positions") >= 4 * calls.count("trip-updates")
