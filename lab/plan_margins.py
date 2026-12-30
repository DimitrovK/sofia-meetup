"""What the planner's timetable margins cost and buy: the Ring Mall "be there at 19:00" case, with and without them.

uv run python -m lab.plan_margins --in results/eta-20261228 --gtfs data/static-20261226.zip
    -> results/plan-margins.json

Same 500 pairs, place, time and service date as lab/fairness_places.py's ringmall variant (plans computed from 17:00).
Each person's plan is built twice: margins off (BOARD_EARLY_S = ARRIVE_EARLY_S = 0, the engine before 2026-12-30) and
on (the values in meetup.fair).

Risk is an estimate, not a replay: for each plan that rides, the deviations measured by lab.schedule_adherence
(GPS departure - scheduled, 2026-12-28/29) are applied to its first boarding and its last vehicle.
  missed first vehicle  P(dev < -(scheduled departure - time you reach that stop))
  late at the door      P(dev > 19:00 - planned arrival)   (the last vehicle's lateness carries to the door)
  on time               (1 - missed) x (1 - late)          (missing the first vehicle counts as late: the plan is
                                                            already the latest departure that makes it)
Transfers are not modelled (each one is another chance to miss), and the two deviations are treated as independent
and drawn from the same pool; "along_q4" (stops in the last quarter of a trip, where vehicles run later) is reported
next to "all" for the arrival side.
"""
from __future__ import annotations

import argparse
import json
import multiprocessing as mp
import random
from pathlib import Path

import numpy as np

import meetup.fair as fair
from lab import fairness_places as fp
from lab.common import SEED, SERVICE_DATE, TT_PATH, OriginSampler
from lab.schedule_adherence import measure
from meetup.timetable import load

OUT = Path("results/plan-margins.json")


def pctl(xs) -> dict:
    a = np.asarray(xs, dtype=float)
    return {"n": int(a.size), "p10": round(float(np.percentile(a, 10)), 2), "median": round(float(np.median(a)), 2),
            "p90": round(float(np.percentile(a, 90)), 2), "max": round(float(a.max()), 2)}


def _init(path: str, board: int, arrive: int) -> None:
    fp._init(path)
    fair.BOARD_EARLY_S = board
    fair.ARRIVE_EARLY_S = arrive


def _person(p, deadline: int) -> dict:
    rides = [i for i, leg in enumerate(p.legs) if leg.kind == "ride"]
    rec = {"leave": p.leave_at, "arrive": p.arrive_at, "rides": len(rides), "wait_s": deadline - p.arrive_at}
    if rides:
        first = rides[0]
        at_stop = p.legs[first - 1].arr if first > 0 else p.leave_at
        rec["board_slack_s"] = p.legs[first].dep - at_stop
    return rec


def plan_pair(args) -> dict | None:
    i, a, b = args
    s = fair.plans_to(fp._w["tt"], a, b, fp._w["ring"], fp.RING_NOW, deadline=fp.RING_DEADLINE)
    if s is None:
        return None
    return {"pair": i, "a": _person(s.a, fp.RING_DEADLINE), "b": _person(s.b, fp.RING_DEADLINE)}


def run(pairs, board: int, arrive: int) -> dict[int, dict]:
    jobs = [(i, a, b) for i, (a, b) in enumerate(pairs)]
    with mp.get_context("spawn").Pool(min(mp.cpu_count(), 8), _init, (TT_PATH, board, arrive)) as pool:
        return {r["pair"]: r for r in pool.map(plan_pair, jobs, chunksize=8) if r}


def risk(people: list[dict], board_devs: np.ndarray, arrive_devs: np.ndarray) -> dict:
    riders = [p for p in people if p["rides"]]
    miss = np.array([np.mean(board_devs < -p["board_slack_s"]) for p in riders])
    late = np.array([np.mean(arrive_devs > p["wait_s"]) for p in riders])
    on_time = (1 - miss) * (1 - late)
    return {"riders": len(riders), "missed_first_vehicle": round(float(miss.mean()), 4),
            "late_at_door": round(float(late.mean()), 4), "on_time": round(float(on_time.mean()), 4),
            "late_at_door_by_2min": round(float(np.mean([np.mean(arrive_devs > p["wait_s"] + 120) for p in riders])), 4)}


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--in", dest="inp", required=True)
    ap.add_argument("--gtfs", required=True)
    a = ap.parse_args()
    tt = load(TT_PATH)
    assert str(tt.service_date) == SERVICE_DATE
    sampler = OriginSampler(tt, random.Random(SEED))
    pairs = [sampler.pair() for _ in range(fp.N_PAIRS)]
    devs = {k: np.asarray(v) for k, v in measure(a.inp, a.gtfs)["devs"].items()}
    off = run(pairs, 0, 0)
    on = run(pairs, fair.BOARD_EARLY_S, fair.ARRIVE_EARLY_S)
    both = sorted(set(off) & set(on))
    out = {"pairs": fp.N_PAIRS, "service_date": SERVICE_DATE, "be_there": "19:00", "plans_from": "17:00",
           "margins_on": {"board_early_s": fair.BOARD_EARLY_S, "arrive_early_s": fair.ARRIVE_EARLY_S},
           "plans": {"off": len(off), "on": len(on), "both": len(both)}}
    for name, res in (("off", off), ("on", on)):
        people = [res[i][s] for i in both for s in "ab"]
        gap = [abs(res[i]["a"]["leave"] - res[i]["b"]["leave"]) / 60 for i in both]
        out[name] = {
            "leave_gap_min": pctl(gap),
            "door_to_door_min": pctl([(p["arrive"] - p["leave"]) / 60 for p in people]),
            "wait_at_door_min": pctl([p["wait_s"] / 60 for p in people]),
            "risk_all": risk(people, devs["all"], devs["all"]),
            "risk_arrive_q4": risk(people, devs["all"], devs["along_q4"]),
        }
    earlier = [(off[i][s]["leave"] - on[i][s]["leave"]) / 60 for i in both for s in "ab"]
    out["leave_earlier_by_min"] = {**pctl(earlier), "share_over_5min": round(float(np.mean(np.array(earlier) > 5.01)), 4)}
    OUT.write_text(json.dumps(out, indent=1) + "\n")
    print(json.dumps(out, indent=1))


if __name__ == "__main__":
    main()
