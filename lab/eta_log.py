"""Record live predictions and actual departures, to measure how far "the bus leaves in N min" can be trusted.

uv run python -m lab.eta_log --hours 19 --every 20 --out results/eta-20261228

Every ``--every`` seconds it fetches trip-updates and vehicle-positions straight from the public feed and appends to
two CSV files (no coordinates are written, only ids and times):

- ``<out>-pred.csv``: obs_ts, trip_id, stop_id, pred_ts for stops whose predicted departure is 0-20 min ahead,
  for a fixed ~1/8 sample of stop ids (hash), at most once a minute per (trip, stop).
- ``<out>-veh.csv``: obs_ts, veh_ts, trip_id, vehicle_id, stop_id, status whenever a vehicle's (trip, stop, status)
  changes.
- ``<out>-left.csv`` (with ``--tt``): obs_ts, veh_ts, trip_id, stop_id, dist_at_switch_m, dist_m. The feed always
  says IN_TRANSIT_TO and moves a vehicle's stop_id to the next stop around ARRIVAL, so the switch is not a
  departure. After a vehicle's stop switches away from a sampled stop X, the first poll that puts it more than
  LEFT_M from X is written: an independent, GPS-based departure time (between that poll and the previous one).
  Only distances are written, never a position. A vehicle that stops reporting stop X and starts reporting a later stop has left X: that is the actual
  departure used by ``lab.eta_accuracy``.

Fetch errors are counted and skipped; the run never stops on one.
"""
from __future__ import annotations

import argparse
import asyncio
import csv
import math
import time
import zlib
from pathlib import Path

import httpx
from google.transit import gtfs_realtime_pb2 as pb

BASE = "https://gtfs.sofiatraffic.bg/api/v1"
HORIZON_S = 20 * 60
LEFT_M = 40.0
WATCH_S = 600  # stop watching a stop the vehicle never left after this long
SAMPLE_MOD = 8


def metres(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    k = math.cos(math.radians((lat1 + lat2) / 2))
    return math.hypot((lon2 - lon1) * k * 111_320.0, (lat2 - lat1) * 110_540.0)


def sampled(stop_id: str) -> bool:
    return zlib.crc32(stop_id.encode()) % SAMPLE_MOD == 0


async def fetch(client: httpx.AsyncClient, name: str) -> pb.FeedMessage | None:
    try:
        r = await client.get(f"{BASE}/{name}")
        r.raise_for_status()
        m = pb.FeedMessage()
        m.ParseFromString(r.content)
        return m if m.header.timestamp else None
    except Exception:
        return None


async def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--hours", type=float, default=19)
    ap.add_argument("--every", type=float, default=20)
    ap.add_argument("--out", default="results/eta")
    ap.add_argument("--tt", help="timetable pickle: enables the GPS near-stop log")
    a = ap.parse_args()
    stop_xy = {}
    if a.tt:
        from meetup.timetable import load
        tt = load(Path(a.tt))
        stop_xy = {sid: (float(tt.stop_lat[i]), float(tt.stop_lon[i])) for sid, i in tt.stop_index.items() if sampled(sid)}
    near_f = open(f"{a.out}-left.csv", "a", newline="") if stop_xy else None
    nw = csv.writer(near_f) if near_f else None
    if near_f and near_f.tell() == 0:
        nw.writerow(["obs_ts", "veh_ts", "trip_id", "stop_id", "dist_at_switch_m", "dist_m"])
    watch: dict[str, tuple[str, str, float, int]] = {}  # vehicle -> (trip, stop it switched away from, dist then, since)
    Path(a.out).parent.mkdir(parents=True, exist_ok=True)
    pred_f = open(f"{a.out}-pred.csv", "a", newline="")
    veh_f = open(f"{a.out}-veh.csv", "a", newline="")
    pw, vw = csv.writer(pred_f), csv.writer(veh_f)
    if pred_f.tell() == 0:
        pw.writerow(["obs_ts", "trip_id", "stop_id", "pred_ts"])
    if veh_f.tell() == 0:
        vw.writerow(["obs_ts", "veh_ts", "trip_id", "vehicle_id", "stop_id", "status"])
    last_pred: dict[tuple[str, str], int] = {}
    last_veh: dict[str, tuple[str, str, int]] = {}
    errors = polls = 0
    end = time.time() + a.hours * 3600
    async with httpx.AsyncClient(timeout=15) as client:
        while time.time() < end:
            t0 = time.time()
            tu, vp = await asyncio.gather(fetch(client, "trip-updates"), fetch(client, "vehicle-positions"))
            now = int(time.time())
            polls += 1
            if tu is None or vp is None:
                errors += 1
            if tu is not None:
                for e in tu.entity:
                    if not e.HasField("trip_update"):
                        continue
                    trip = e.trip_update.trip.trip_id
                    for u in e.trip_update.stop_time_update:
                        if not u.stop_id or not sampled(u.stop_id):
                            continue
                        t = u.departure.time or u.arrival.time
                        if not t or not 0 <= t - now <= HORIZON_S:
                            continue
                        key = (trip, u.stop_id)
                        if now - last_pred.get(key, 0) < 60:
                            continue
                        last_pred[key] = now
                        pw.writerow([now, trip, u.stop_id, t])
            if vp is not None:
                for e in vp.entity:
                    if not e.HasField("vehicle"):
                        continue
                    v = e.vehicle
                    vid = v.vehicle.id or e.id
                    state = (v.trip.trip_id, v.stop_id, int(v.current_status))
                    prev = last_veh.get(vid)
                    if prev != state:
                        last_veh[vid] = state
                        vw.writerow([now, int(v.timestamp), state[0], vid, state[1], state[2]])
                    if nw is not None and v.HasField("position"):
                        lat, lon = v.position.latitude, v.position.longitude
                        if prev and prev[0] == state[0] and prev[1] != state[1] and prev[1] in stop_xy:
                            xy = stop_xy[prev[1]]
                            watch[vid] = (state[0], prev[1], metres(xy[0], xy[1], lat, lon), now)
                        w = watch.get(vid)
                        if w and w[0] == state[0]:
                            xy = stop_xy[w[1]]
                            d = metres(xy[0], xy[1], lat, lon)
                            if d > LEFT_M:
                                nw.writerow([now, int(v.timestamp), w[0], w[1], round(w[2], 1), round(d, 1)])
                                del watch[vid]
                            elif now - w[3] > WATCH_S:
                                del watch[vid]
                        elif w:
                            del watch[vid]
            pred_f.flush(); veh_f.flush()
            if near_f:
                near_f.flush()
            if polls % 180 == 0:
                cutoff = now - 2 * HORIZON_S
                last_pred = {k: t for k, t in last_pred.items() if t > cutoff}
                print(f"{time.strftime('%H:%M')} polls={polls} errors={errors}", flush=True)
            await asyncio.sleep(max(0.0, a.every - (time.time() - t0)))
    pred_f.close(); veh_f.close()
    print(f"done polls={polls} errors={errors}", flush=True)


if __name__ == "__main__":
    asyncio.run(main())
