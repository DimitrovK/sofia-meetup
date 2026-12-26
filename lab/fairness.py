"""Fairest meeting place vs simple rules for choosing one, over random origin pairs.

uv run python -m lab.fairness     # results/fairness.jsonl + results/fairness-summary.json

Service date 2027-01-05 (Tuesday), seed 1226, 500 pairs, depart 08:00 and 18:00, no deadline.
Sample: random served points in the metro bbox + 3 km (a point needs a stop within 800 m); NOT population- or
trip-weighted; 999 records from 500 pairs at two departure times (not independent).

Every baseline is a PLACE (parent station or lone stop) scored at its BEST platform:
worst = min over its platforms of max(arrA, arrB) - depart (same forward searches as the fairest stop).
  naive   stop nearest the geographic midpoint (among places both can reach)
  metro   metro station nearest the midpoint (reachable by both)
  near    reachable place with the lowest worst trip within 500 m of the midpoint (1 km if none within 500 m)
  serdica fixed meeting point: Serdica (parent place 828, metro M1/M4 in this feed)
best simple rule = the lowest worst trip among metro / near / serdica (naive kept as its own column).
gain vs a rule = rule worst - fairest worst: how much shorter the longer of the two trips is.
"""
from __future__ import annotations

import json
import multiprocessing as mp
import random
import time
from pathlib import Path

import numpy as np

from lab.common import SEED, SERVICE_DATE, TT_PATH, OriginSampler, pctl
from meetup.fair import MAX_HORIZON_S, _place, pick_meeting
from meetup.raptor import INF, earliest_arrival
from meetup.timetable import Timetable, load
from meetup.walk import haversine_m, nearby_stops

DEPARTURES = {"08:00": 8 * 3600, "18:00": 18 * 3600}
N_PAIRS = 500
OUT = Path("results")
SERDICA_PLACE = 828
RULES = ("naive", "metro", "near", "serdica")
BEST_OF = ("metro", "near", "serdica")
BANDS = (("<2 km", 0, 2000), ("2-5 km", 2000, 5000), ("5-10 km", 5000, 10000), (">10 km", 10000, 1e12))
GAIN_MIN = 2.0  # "meaningful" gain threshold, minutes

_tt: Timetable | None = None


def place_index(tt: Timetable) -> np.ndarray:
    par = tt.parent.astype(np.int64)
    return np.where(par >= 0, par, np.arange(len(par)))


def place_worst(tt: Timetable, arr_a, arr_b, now: int) -> dict[int, int]:
    """place -> best (minimum) worst trip in seconds over its platforms both can reach within the horizon."""
    worst = np.maximum(arr_a, arr_b) - now
    ok = (arr_a < INF) & (arr_b < INF) & (worst <= MAX_HORIZON_S)
    idx = np.flatnonzero(ok)
    pl = place_index(tt)[idx]
    out: dict[int, int] = {}
    for p, w in zip(pl.tolist(), worst[idx].tolist()):
        if p not in out or w < out[p]:
            out[p] = w
    return out


def _nearest(tt, places, lat, lon):
    pl = np.fromiter(places, dtype=np.int64)
    d = haversine_m(lat, lon, tt.stop_lat[pl].astype(np.float64), tt.stop_lon[pl].astype(np.float64))
    return pl, d


def baselines(tt: Timetable, a, b, arr_a, arr_b, now: int, metro_places=None) -> dict[str, tuple[int, int] | None]:
    """rule -> (place, worst seconds) or None when the rule has no candidate."""
    pw = place_worst(tt, arr_a, arr_b, now)
    out: dict[str, tuple[int, int] | None] = {r: None for r in RULES}
    if not pw:
        return out
    mlat, mlon = (a[0] + b[0]) / 2, (a[1] + b[1]) / 2
    # naive: nearest reachable platform's place (platform distance decides the place)
    ok_plat = np.flatnonzero((arr_a < INF) & (arr_b < INF) & (np.maximum(arr_a, arr_b) - now <= MAX_HORIZON_S))
    d = haversine_m(mlat, mlon, tt.stop_lat[ok_plat].astype(np.float64), tt.stop_lon[ok_plat].astype(np.float64))
    p = int(place_index(tt)[ok_plat[int(np.argmin(d))]])
    out["naive"] = (p, pw[p])
    metro_places = tt.metro_stations if metro_places is None else metro_places
    cand = [m for m in metro_places if m in pw]
    if cand:
        pl, d = _nearest(tt, cand, mlat, mlon)
        p = int(pl[int(np.argmin(d))])
        out["metro"] = (p, pw[p])
    pl, d = _nearest(tt, pw.keys(), mlat, mlon)
    for radius in (500, 1000):
        sel = pl[d <= radius]
        if sel.size:
            p = min(sel.tolist(), key=lambda x: (pw[x], x))
            out["near"] = (p, pw[p])
            break
    if SERDICA_PLACE in pw:
        out["serdica"] = (SERDICA_PLACE, pw[SERDICA_PLACE])
    return out


def best_simple(base: dict) -> tuple[str, int] | None:
    c = [(base[r][1], r) for r in BEST_OF if base.get(r)]
    if not c:
        return None
    w, r = min(c)
    return r, w


def _init(path: str) -> None:
    global _tt
    _tt = load(path)


def evaluate(args) -> dict:
    pair_id, depart, a, b = args
    tt, now = _tt, DEPARTURES[depart]
    rec = {"pair": pair_id, "depart": depart, "origin_dist_m": round(haversine_m(a[0], a[1], b[0], b[1]), 1)}
    sugg = pick_meeting(tt, a, b, now)
    if not sugg:
        rec.update(has_suggestion=False)
        return rec
    arr_a = earliest_arrival(tt, nearby_stops(tt, *a), now).best.astype(np.int64)
    arr_b = earliest_arrival(tt, nearby_stops(tt, *b), now).best.astype(np.int64)
    top = sugg[0]
    fp = _place(tt, top.stop)
    metro = set(tt.metro_stations)
    rec.update(has_suggestion=True, fair_stop=tt.stop_ids[fp], fair_name=tt.stop_names[fp],
               fair_worst_min=round(top.worst_s / 60, 2), fair_is_metro=bool(fp in metro))
    base = baselines(tt, a, b, arr_a, arr_b, now)
    for r in RULES:
        v = base[r]
        rec[f"{r}_name"] = tt.stop_names[v[0]] if v else None
        rec[f"{r}_worst_min"] = round(v[1] / 60, 2) if v else None
        rec[f"{r}_gain_min"] = round((v[1] - top.worst_s) / 60, 2) if v else None
        rec[f"{r}_same_place"] = bool(v and v[0] == fp) if v else None
    bs = best_simple(base)
    rec["best_rule"] = bs[0] if bs else None
    rec["best_worst_min"] = round(bs[1] / 60, 2) if bs else None
    rec["best_gain_min"] = round((bs[1] - top.worst_s) / 60, 2) if bs else None
    return rec


def _block(rs: list[dict]) -> dict:
    out = {"n": len(rs), "share_fairest_is_metro": (sum(r["fair_is_metro"] for r in rs) / len(rs)) if rs else None,
           "fair_worst_min_median": pctl([r["fair_worst_min"] for r in rs], 50)}
    for key in ("best", *RULES):
        g = [r[f"{key}_gain_min"] for r in rs if r.get(f"{key}_gain_min") is not None]
        out[key] = {
            "n": len(g),
            "share_gain_gt_2min": (sum(x > GAIN_MIN for x in g) / len(g)) if g else None,
            "gain_min_median": pctl(g, 50), "gain_min_p90": pctl(g, 90),
            "negative_gain": sum(x < 0 for x in g),
        }
    out["best_rule_wins"] = {r: sum(1 for x in rs if x.get("best_rule") == r) for r in BEST_OF}
    return out


def summarise(records: list[dict], meta: dict) -> dict:
    ok = [r for r in records if r.get("has_suggestion")]
    return {
        **meta,
        "records": len(records),
        "records_with_no_suggestion": len(records) - len(ok),
        "overall": _block(ok),
        "by_departure": {d: _block([r for r in ok if r["depart"] == d]) for d in DEPARTURES},
        "by_distance_band": {n: _block([r for r in ok if lo <= r["origin_dist_m"] < hi]) for n, lo, hi in BANDS},
    }


def main() -> None:
    t0 = time.perf_counter()
    tt = load(TT_PATH)
    assert str(tt.service_date) == SERVICE_DATE, tt.service_date
    assert tt.stop_names[SERDICA_PLACE] == "Serdica" and SERDICA_PLACE in tt.metro_stations
    sampler = OriginSampler(tt, random.Random(SEED))
    pairs = [sampler.pair() for _ in range(N_PAIRS)]
    jobs = [(i, d, a, b) for i, (a, b) in enumerate(pairs) for d in DEPARTURES]
    workers = min(mp.cpu_count(), 8)
    with mp.get_context("spawn").Pool(workers, _init, (TT_PATH,)) as pool:
        records = pool.map(evaluate, jobs, chunksize=8)
    OUT.mkdir(exist_ok=True)
    with (OUT / "fairness.jsonl").open("w") as f:
        for r in records:
            f.write(json.dumps(r) + "\n")
    meta = {
        "service_date": SERVICE_DATE, "seed": SEED, "pairs": N_PAIRS, "departures": list(DEPARTURES),
        "sample": "random served points in the metro bbox + 3 km, not population- or trip-weighted; "
                  "records are 500 pairs at two departure times (not independent)",
        "bbox_lat_lon": [round(x, 5) for x in sampler.bbox],
        "origin_rejections_no_stop_within_800m": sampler.rejections,
        "runtime_s": round(time.perf_counter() - t0, 1), "workers": workers,
        "definitions": "worst = max(arrA, arrB) - depart, both leave at depart, no deadline, meeting within 2 h; "
                       "every baseline place is scored at its best platform; gain = baseline worst - fairest worst "
                       "(how much shorter the longer of the two trips is); best = lowest worst of metro/near/serdica; "
                       "near = best place within 500 m of the midpoint (1 km if none); serdica = parent place 828 (M1/M4)",
    }
    summary = summarise(records, meta)
    (OUT / "fairness-summary.json").write_text(json.dumps(summary, indent=2) + "\n")
    print(json.dumps({k: summary[k] for k in ("records", "records_with_no_suggestion", "runtime_s")}))
    print(json.dumps(summary["overall"], indent=1))


if __name__ == "__main__":
    main()
