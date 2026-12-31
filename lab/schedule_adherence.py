"""Do Sofia's buses keep to the timetable? GPS departures from lab.eta_log against the static GTFS.

uv run python -m lab.schedule_adherence --in results/eta-20261228 --gtfs data/static-20261226.zip \
    --out results/eta-20261228-schedule.json

A trip planner that says "leave at 18:31" assumes the bus leaves the stop at its scheduled time. This measures
deviation = GPS departure - scheduled departure for every (trip, stop) departure eta_log saw (positive: late).

GPS departure: the first poll that saw the vehicle > 40 m past the stop, minus half the poll interval (same rule as
lab.eta_accuracy, biased a few seconds late; --shift-s shows how much that matters). Scheduled departure: the
stop_times departure_time on the service date that is active for the trip and lies nearest the GPS time (the
recording crosses midnight, and GTFS times past 24:00 belong to the previous service date). Departures more than an
hour from any active scheduled time, and stops a trip visits twice, are left out.

"missed_if_at_stop" answers the planner's question: if you are at the stop m seconds before the scheduled time,
how often has the vehicle already gone? "late_by" is the other side: how often it leaves later than m seconds, which
at the stop you get off at is roughly how late you arrive. The first stop of a trip (the terminus) is reported apart,
because drivers wait there for the scheduled time.
"""
from __future__ import annotations

import argparse
import csv
import gzip
import io
import json
import zipfile
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import numpy as np

from lab.eta_accuracy import mode_from_trip

SOFIA = timezone(timedelta(hours=2))  # winter, no DST change inside the recording
MISS_MARGINS = [0, 30, 60, 90, 120, 180]
LATE_MARGINS = [60, 120, 300, 600]
MAX_DEV_S = 3600


def _open_csv(path: Path):
    if path.suffix == ".gz":
        return io.TextIOWrapper(gzip.open(path), encoding="utf-8")
    return path.open(encoding="utf-8")


def _zip_rows(z: zipfile.ZipFile, name: str):
    with z.open(name) as f:
        yield from csv.DictReader(io.TextIOWrapper(f, encoding="utf-8-sig"))


def _secs(s: str) -> int:
    h, m, sec = s.strip().split(":")
    return int(h) * 3600 + int(m) * 60 + int(sec)


def midnight_epoch(d: date) -> int:
    return int(datetime(d.year, d.month, d.day, tzinfo=SOFIA).timestamp())


def nearest_scheduled(gps_ts: float, secs: int, service_id: str, active: dict[date, set[str]]) -> tuple[float, date] | None:
    """Scheduled epoch on whichever active service date puts it nearest ``gps_ts``."""
    best = None
    for d, svcs in active.items():
        if service_id not in svcs:
            continue
        t = midnight_epoch(d) + secs
        if best is None or abs(gps_ts - t) < abs(gps_ts - best[0]):
            best = (t, d)
    return best


def summarise(devs: list[float]) -> dict:
    if not devs:
        return {"n": 0}
    a = np.asarray(devs)
    return {
        "n": int(a.size),
        "median_s": round(float(np.median(a)), 1),
        "p10_s": round(float(np.percentile(a, 10)), 1),
        "p90_s": round(float(np.percentile(a, 90)), 1),
        "within_60s": round(float(np.mean(np.abs(a) <= 60)), 4),
        "missed_if_at_stop": {str(m): round(float(np.mean(a < -m)), 4) for m in MISS_MARGINS},
        "late_by": {str(m): round(float(np.mean(a > m)), 4) for m in LATE_MARGINS},
    }


def measure(inp: str, gtfs: str, every: float = 20, shift_s: float = 0) -> dict:
    """Deviations (GPS - scheduled, seconds) per group, plus counts. Groups: all, terminus, peak/offpeak,
    bus/tram/trolleybus, along_q1..q4 (quarter of the trip the stop is in)."""
    left = Path(f"{inp}-left.csv")
    if not left.exists():
        left = Path(f"{inp}-left.csv.gz")
    gps: dict[tuple[str, str], float] = {}
    with _open_csv(left) as f:
        for r in csv.DictReader(f):
            gps.setdefault((r["trip_id"], r["stop_id"]), int(r["obs_ts"]) - every / 2 - shift_s)
    trips_wanted = {t for t, _ in gps}
    t0, t1 = min(gps.values()), max(gps.values())
    days = {datetime.fromtimestamp(t, SOFIA).date() for t in (t0, t1)}
    days |= {d - timedelta(days=1) for d in days}

    z = zipfile.ZipFile(gtfs)
    keys = {d.strftime("%Y%m%d"): d for d in days}
    active: dict[date, set[str]] = {d: set() for d in days}
    removed: dict[date, set[str]] = defaultdict(set)
    for r in _zip_rows(z, "calendar_dates.txt"):
        d = keys.get(r["date"])
        if d:
            (active[d] if r["exception_type"] == "1" else removed[d]).add(r["service_id"])
    for d in active:
        active[d] -= removed[d]
    service_of = {r["trip_id"]: r["service_id"] for r in _zip_rows(z, "trips.txt") if r["trip_id"] in trips_wanted}

    sched: dict[tuple[str, str], int] = {}
    first_stop: dict[str, tuple[int, str]] = {}
    seqs: dict[str, list[tuple[int, str]]] = defaultdict(list)
    dup: set[tuple[str, str]] = set()
    for r in _zip_rows(z, "stop_times.txt"):
        tid = r["trip_id"]
        if tid not in trips_wanted:
            continue
        key, seq = (tid, r["stop_id"]), int(r["stop_sequence"])
        if key in sched:
            dup.add(key)
        sched[key] = _secs(r["departure_time"] or r["arrival_time"])
        seqs[tid].append((seq, r["stop_id"]))
        if tid not in first_stop or seq < first_stop[tid][0]:
            first_stop[tid] = (seq, r["stop_id"])

    rank: dict[tuple[str, str], float] = {}  # (trip, stop) -> position along the trip, 0 first .. 1 last
    for tid, lst in seqs.items():
        lst.sort()
        for i, (_, sid) in enumerate(lst):
            rank[(tid, sid)] = i / max(1, len(lst) - 1)
    groups: dict[str, list[float]] = defaultdict(list)
    unmatched = {"trip_not_in_gtfs": 0, "stop_not_in_trip": 0, "repeated_stop": 0, "no_active_date": 0, "over_1h": 0}
    trips_seen: set[str] = set()
    for (tid, sid), g in gps.items():
        if tid not in service_of:
            unmatched["trip_not_in_gtfs"] += 1
            continue
        if (tid, sid) not in sched:
            unmatched["stop_not_in_trip"] += 1
            continue
        if (tid, sid) in dup:
            unmatched["repeated_stop"] += 1
            continue
        hit = nearest_scheduled(g, sched[(tid, sid)], service_of[tid], active)
        if hit is None:
            unmatched["no_active_date"] += 1
            continue
        dev = g - hit[0]
        if abs(dev) > MAX_DEV_S:
            unmatched["over_1h"] += 1
            continue
        trips_seen.add(tid)
        terminus = first_stop[tid][1] == sid
        hour = datetime.fromtimestamp(g, SOFIA).hour
        band = "peak" if 7 <= hour < 10 or 16 <= hour < 19 else "offpeak"
        groups["terminus" if terminus else "all"].append(dev)
        if not terminus:
            groups[band].append(dev)
            groups[mode_from_trip(tid)].append(dev)
            q = min(3, int(rank[(tid, sid)] * 4))
            groups[f"along_q{q + 1}"].append(dev)

    return {
        "gps_departures": len(gps),
        "matched": sum(len(v) for k, v in groups.items() if k in ("all", "terminus")),
        "trips": len(trips_seen),
        "unmatched": unmatched,
        "shift_s": shift_s,
        "window": [datetime.fromtimestamp(t0, SOFIA).isoformat(), datetime.fromtimestamp(t1, SOFIA).isoformat()],
        "gtfs": Path(gtfs).name,
        "devs": groups,
    }


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--in", dest="inp", required=True, help="prefix given to lab.eta_log --out")
    ap.add_argument("--gtfs", required=True, help="static GTFS zip")
    ap.add_argument("--out", required=True)
    ap.add_argument("--every", type=float, default=20)
    ap.add_argument("--shift-s", type=float, default=0, help="move every GPS departure this much earlier")
    a = ap.parse_args()
    m = measure(a.inp, a.gtfs, a.every, a.shift_s)
    groups = m.pop("devs")
    out = {**m, "groups": {k: summarise(v) for k, v in sorted(groups.items())}}
    Path(a.out).write_text(json.dumps(out, indent=1) + "\n")
    print(json.dumps(out, indent=1))


if __name__ == "__main__":
    main()
