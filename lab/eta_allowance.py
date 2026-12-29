"""Replay the hurry verdicts against measured departures, with and without the early allowance.

uv run python -m lab.eta_allowance --in results/eta-20261228 --out results/eta-20261228-allowance.json

For each live prediction made h seconds ahead (h = predicted - observed), a person who reaches the stop with
`spare` seconds of verdict spare arrives allowance(h) + spare seconds before the predicted time. They miss the
vehicle when it left earlier than that: actual - predicted < -(allowance + spare). Reported for spare = 0 (the
edge of "Run"), 60 (the edge of "Leave now") and 180 (the edge of "N min spare"). This is in-sample: the
allowance was chosen on the same night of data.
"""
from __future__ import annotations

import argparse
import csv
import json
from pathlib import Path

import numpy as np

from lab.eta_accuracy import gps_departures
from meetup.app import EARLY_ALLOW_FRAC, EARLY_ALLOW_MAX_S

BUCKETS = [(0, 2), (2, 5), (5, 10), (10, 15), (15, 20)]
SPARES = [0, 60, 180]


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--in", dest="inp", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--every", type=float, default=20)
    a = ap.parse_args()
    dep = gps_departures(Path(f"{a.inp}-left.csv"), a.every)
    h_, e_, peak_ = [], [], []
    with open(f"{a.inp}-pred.csv") as f:
        for r in csv.DictReader(f):
            k = (r["trip_id"], r["stop_id"])
            if k not in dep:
                continue
            act, obs, pred = dep[k][0], int(r["obs_ts"]), int(r["pred_ts"])
            h = pred - obs
            if not 0 <= h < BUCKETS[-1][1] * 60:
                continue
            hour = (int(act) // 3600 + 2) % 24  # Europe/Sofia in winter is UTC+2
            h_.append(h)
            e_.append(act - pred)
            peak_.append(7 <= hour < 10 or 16 <= hour < 19)
    h, e, peak = np.asarray(h_), np.asarray(e_), np.asarray(peak_)
    rules = {"none": np.zeros_like(h, dtype=float),
             "allowance": np.minimum(EARLY_ALLOW_MAX_S, EARLY_ALLOW_FRAC * h)}
    out: dict = {"allowance": f"min({EARLY_ALLOW_MAX_S}, {EARLY_ALLOW_FRAC} * seconds ahead)", "n": int(len(h)), "by": {}}
    for name, allow in rules.items():
        for grp, m in (("all", np.ones_like(peak)), ("peak", peak)):
            for lo, hi in BUCKETS:
                s = (h >= lo * 60) & (h < hi * 60) & m
                row = {"n": int(s.sum())}
                for sp in SPARES:
                    row[f"gone_at_spare_{sp}s"] = round(float(np.mean(e[s] < -(allow[s] + sp))), 4)
                out["by"].setdefault(name, {}).setdefault(grp, {})[f"{lo}-{hi} min"] = row
    Path(a.out).write_text(json.dumps(out, indent=2))
    print(json.dumps(out, indent=2))


if __name__ == "__main__":
    main()
