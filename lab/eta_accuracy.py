"""How far can "the bus leaves in N min" be trusted? Reads the CSVs written by lab.eta_log.

uv run python -m lab.eta_accuracy --in results/eta-20261228 --out results/eta-20261228-summary.json

Actual departure of trip T from stop X: the vehicle on T reported X as its stop, then (same trip) a different stop.
eta_log writes a row only when that changes, so the switch happened between the previous poll and this one:
departure = obs - every/2, uncertainty ±every/2.

For each prediction made h minutes before that departure, error = actual - predicted (positive: the vehicle left
later than predicted; negative: it left earlier, the case that makes you miss it). Reported per horizon
bucket: n, median and p90 of |error|, share within 1 and 2 minutes, share earlier than predicted by more than 60 s.
Also split by hour band (peak 07-10 and 16-19 vs the rest) and by mode (from the timetable when --tt is given,
else from the trip id prefix: A bus, TM tram, TB trolleybus).

"early_by" answers the app's question: if you reach the stop m seconds before the predicted time, how often has the
vehicle already gone? That is the share of errors below -m, for the margins the hurry verdicts use.

The GPS truth is biased late: the vehicle is first seen > 40 m past the stop, so it pulled away some seconds before
the crossing. --shift-s moves every departure earlier by that many seconds to show how much it matters.
"""
from __future__ import annotations

import argparse
import csv
import json
from collections import defaultdict
from pathlib import Path

import numpy as np

BUCKETS = [(0, 2), (2, 5), (5, 10), (10, 15), (15, 20)]
MARGINS = [0, 30, 60, 120, 180]
PREFIX_MODE = (("TM", "tram"), ("TB", "trolleybus"), ("A", "bus"))


def mode_from_trip(trip_id: str) -> str:
    return next((m for p, m in PREFIX_MODE if trip_id.startswith(p)), "unknown")


def actual_departures(veh_csv: Path, every: float) -> dict[tuple[str, str], tuple[float, float]]:
    """(trip_id, stop_id) -> (departure epoch, uncertainty seconds)."""
    last: dict[str, tuple[str, str]] = {}  # vehicle -> (trip, stop)
    out: dict[tuple[str, str], tuple[float, float]] = {}
    with veh_csv.open() as f:
        for r in csv.DictReader(f):
            vid, trip, stop, obs = r["vehicle_id"], r["trip_id"], r["stop_id"], int(r["obs_ts"])
            prev = last.get(vid)
            if prev and prev[0] == trip and prev[1] and stop and prev[1] != stop:
                out.setdefault((trip, prev[1]), (obs - every / 2, every / 2))
            last[vid] = (trip, stop)
    return out


def gps_departures(left_csv: Path, every: float) -> dict[tuple[str, str], tuple[float, float]]:
    """From eta_log's GPS log: the vehicle was first seen > 40 m past the stop at obs_ts, so it left within the
    preceding poll interval."""
    out: dict[tuple[str, str], tuple[float, float]] = {}
    with left_csv.open() as f:
        for r in csv.DictReader(f):
            out.setdefault((r["trip_id"], r["stop_id"]), (int(r["obs_ts"]) - every / 2, every / 2))
    return out


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--in", dest="inp", required=True, help="prefix given to lab.eta_log --out")
    ap.add_argument("--out", required=True)
    ap.add_argument("--every", type=float, default=20, help="eta_log poll interval (bounds the departure time)")
    ap.add_argument("--tt", help="timetable pickle, to split by mode")
    ap.add_argument("--truth", choices=["gps", "switch"], default="gps",
                    help="gps: first poll > 40 m past the stop (departure); switch: the feed moving to the next "
                         "stop, which happens on ARRIVAL in the Sofia feed (kept for comparison)")
    ap.add_argument("--shift-s", type=float, default=0, help="move every departure this much earlier")
    a = ap.parse_args()
    dep = (gps_departures(Path(f"{a.inp}-left.csv"), a.every) if a.truth == "gps"
           else actual_departures(Path(f"{a.inp}-veh.csv"), a.every))
    mode_of = {}
    if a.tt:
        from meetup.timetable import load
        tt = load(Path(a.tt))
        names = {0: "tram", 3: "bus", 11: "trolleybus"}
        for ti, tid in enumerate(tt.trip_ids):
            info = tt.routes.get(tt.patterns[tt.trip_pattern[ti]].route_id)
            if info:
                mode_of[tid] = names.get(info.type, "other")
    rows = defaultdict(list)   # (group, bucket) -> errors
    uncertain = []
    n_pred = matched = 0
    with open(f"{a.inp}-pred.csv") as f:
        for r in csv.DictReader(f):
            n_pred += 1
            key = (r["trip_id"], r["stop_id"])
            if key not in dep:
                continue
            actual, half = dep[key]
            actual -= a.shift_s
            obs, pred = int(r["obs_ts"]), int(r["pred_ts"])
            h = actual - obs
            b = next((bk for bk in BUCKETS if bk[0] * 60 <= h < bk[1] * 60), None)
            if b is None:
                continue
            matched += 1
            err = actual - pred
            hour = (int(actual) // 3600 + 2) % 24  # Europe/Sofia in winter is UTC+2
            band = "peak" if 7 <= hour < 10 or 16 <= hour < 19 else "offpeak"
            for g in ("all", band, mode_of.get(r["trip_id"]) or mode_from_trip(r["trip_id"])):
                if g:
                    rows[(g, b)].append(err)
            uncertain.append(half)

    def stats(errs):
        e = np.asarray(errs, dtype=float)
        ae = np.abs(e)
        return {"n": int(len(e)), "median_abs_s": round(float(np.median(ae)), 1),
                "p90_abs_s": round(float(np.percentile(ae, 90)), 1),
                "within_60s": round(float((ae <= 60).mean()), 3), "within_120s": round(float((ae <= 120).mean()), 3),
                "left_earlier_60s": round(float((e < -60).mean()), 3),
                "left_later_60s": round(float((e > 60).mean()), 3),
                "median_signed_s": round(float(np.median(e)), 1),
                "p5_signed_s": round(float(np.percentile(e, 5)), 1),
                "early_by": {f"{m}s": round(float((e < -m).mean()), 4) for m in MARGINS}}

    summary = {"truth": a.truth, "shift_s": a.shift_s, "predictions": n_pred, "matched": matched, "departures_observed": len(dep),
               "median_timing_uncertainty_s": round(float(np.median(uncertain)), 1) if uncertain else None,
               "by": {}}
    for (g, b), errs in sorted(rows.items(), key=lambda kv: (kv[0][0], kv[0][1])):
        if len(errs) >= 20:
            summary["by"].setdefault(g, {})[f"{b[0]}-{b[1]} min"] = stats(errs)
    Path(a.out).write_text(json.dumps(summary, indent=2, ensure_ascii=False))
    print(json.dumps(summary, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()
