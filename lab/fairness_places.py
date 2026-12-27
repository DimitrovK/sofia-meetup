"""Fairest real venue vs simple rules for choosing one, over the same random origin pairs as lab/fairness.py.

uv run python -m lab.fairness_places   # results/fairness-places.jsonl + results/fairness-places-summary.json

Sample: identical to v1 (seed 1226, 500 pairs from OriginSampler, metro bbox + 3 km, depart 08:00 and 18:00,
service date 2027-01-05, a Tuesday, k = 3). NOT population- or trip-weighted; the two departures reuse the pairs.
Venues: OSM snapshot `meetup/data/places-sofia.json.gz`, category "any" (coffee/food/drinks/shisha with a stop
within 500 m), exactly what the app offers (`PlaceIndex.venue_mask("any")`).

Variants (one record per pair x time x variant):
  anywhere  app's fairest venue (pick_meeting over every venue) vs
              midpoint  venue nearest the geographic midpoint (among venues both can reach within 2 h)
              near      reachable venue with the lowest (worst, total) within 500 m of the midpoint (1 km if none)
              metro     metro station nearest the midpoint that has a reachable venue within 300 m; the venue nearest it
              serdica   fixed: the venue nearest Serdica metro (parent place 828)
            best simple rule = lowest worst of near / metro / serdica (as v1; midpoint kept as its own column)
  centre    venues within 1200 m of Serdica (42.6977, 23.3219): app's fairest venue in the circle vs
              centre    reachable venue nearest the circle centre
              random    one reachable venue in the circle drawn at random (seeded per pair and time)
              average   mean worst over every reachable venue in the circle (the expected value of a random pick)
  ringmall  Sofia Ring Mall (OSM w170658898) as a fixed place, "be there at 19:00", plans computed from 17:00:
            each person's leave time and door-to-door minutes (illustrative only)

Every rule's venue is scored with the engine's own door-to-door arrivals (meetup.fair._unit_arrivals over the same
forward searches pick_meeting runs): arrival = min(direct walk <= 1.3 km, earliest arrival at an access stop + walk).
worst = max(arrA, arrB) - depart; total = the sum of both trips; gain = rule worst - fairest worst.
For the first CHECK_PAIRS pairs every rule venue is re-scored through plans_to and compared (summary "check").
"""
from __future__ import annotations

import json
import multiprocessing as mp
import random
import statistics
import time
from pathlib import Path

import numpy as np

from lab.common import SEED, SERVICE_DATE, TT_PATH, OriginSampler, pctl
from lab.fairness import BANDS, GAIN_MIN, SERDICA_PLACE
from meetup.fair import MAX_HORIZON_S, _build_units, _unit_arrivals, pick_meeting, place_targets, plans_to
from meetup.places import PlaceIndex, load_places
from meetup.raptor import INF, earliest_arrival
from meetup.timetable import Timetable, load
from meetup.walk import haversine_m, nearby_stops

DEPARTURES = {"08:00": 8 * 3600, "18:00": 18 * 3600}
N_PAIRS = 500
K = 3
OUT = Path("results")
CENTRE = (42.6977, 23.3219)
CENTRE_RADIUS_M = 1200
NEAR_RADII = (500, 1000)
METRO_VENUE_M = 300
RING_MALL = "w170658898"
RING_DEADLINE = 19 * 3600
RING_NOW = 17 * 3600
ANY_RULES = ("midpoint", "near", "metro", "serdica")
BEST_OF = ("near", "metro", "serdica")
CENTRE_RULES = ("centre", "random", "average")
CHECK_PAIRS = 20
TIMING_PAIRS = 100

_w: dict = {}


# --- pure helpers (unit-tested) ------------------------------------------------------------------

def venue_scores(arr_a: np.ndarray, arr_b: np.ndarray, now: int) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """(worst s, total s, ok) per venue; ok = both reach it and the later arrival is within the 2 h horizon."""
    a, b = arr_a.astype(np.int64), arr_b.astype(np.int64)
    reach = (a < INF) & (b < INF)
    worst = np.where(reach, np.maximum(a, b) - now, INF)
    total = np.where(reach, a + b - 2 * now, INF)
    return worst, total, reach & (worst <= MAX_HORIZON_S)


def _nearest(idx: np.ndarray, lat: np.ndarray, lon: np.ndarray, p: tuple[float, float]) -> tuple[np.ndarray, np.ndarray]:
    """Candidates sorted by distance from ``p`` (ties by index), with the distances."""
    d = np.atleast_1d(haversine_m(p[0], p[1], lat[idx], lon[idx]))
    o = np.lexsort((idx, d))
    return idx[o], d[o]


def anywhere_rules(lat, lon, worst, total, ok, mid: tuple[float, float], serdica_venue: int | None,
                   metro_xy: list[tuple[float, float]]) -> dict[str, int | None]:
    """rule -> chosen venue index (None when the rule has no candidate). Only reachable venues (``ok``) count,
    except ``serdica``, which is a fixed venue: None when that venue is not reachable."""
    out: dict[str, int | None] = dict.fromkeys(ANY_RULES)
    cand = np.flatnonzero(ok)
    if cand.size == 0:
        return out
    byd, d = _nearest(cand, lat, lon, mid)
    out["midpoint"] = int(byd[0])
    for r in NEAR_RADII:
        sel = byd[d <= r]
        if sel.size:
            out["near"] = int(sel[np.lexsort((sel, total[sel], worst[sel]))[0]])
            break
    if metro_xy:
        md = np.array([haversine_m(mid[0], mid[1], la, lo) for la, lo in metro_xy])
        for m in np.argsort(md, kind="stable").tolist():
            v, dv = _nearest(cand, lat, lon, metro_xy[m])
            if dv[0] <= METRO_VENUE_M:
                out["metro"] = int(v[0])
                break
    if serdica_venue is not None and ok[serdica_venue]:
        out["serdica"] = int(serdica_venue)
    return out


def centre_rules(lat, lon, worst, ok, in_area: np.ndarray, centre: tuple[float, float],
                 rng: np.random.Generator) -> tuple[dict[str, int | None], float | None]:
    """(rule -> venue index for centre/random, mean worst s over every reachable venue in the area)."""
    cand = np.flatnonzero(ok & in_area)
    if cand.size == 0:
        return {"centre": None, "random": None}, None
    byd, _ = _nearest(cand, lat, lon, centre)
    return {"centre": int(byd[0]), "random": int(cand[rng.integers(cand.size)])}, float(worst[cand].mean())


def best_simple(worst_by_rule: dict[str, float | None]) -> tuple[str, float] | None:
    c = [(worst_by_rule[r], r) for r in BEST_OF if worst_by_rule.get(r) is not None]
    if not c:
        return None
    w, r = min(c)
    return r, w


def gain_block(gains: list[float]) -> dict:
    return {
        "n": len(gains),
        "share_gain_gt_2min": (sum(x > GAIN_MIN for x in gains) / len(gains)) if gains else None,
        "share_gain_zero": (sum(x == 0 for x in gains) / len(gains)) if gains else None,
        "gain_min_median": pctl(gains, 50), "gain_min_p90": pctl(gains, 90),
        "gain_min_mean": (statistics.fmean(gains) if gains else None),
        "negative_gain": sum(x < 0 for x in gains),
    }


def dist_block(xs: list[float]) -> dict:
    return {"n": len(xs), "p10": pctl(xs, 10), "median": pctl(xs, 50), "p90": pctl(xs, 90),
            "max": (max(xs) if xs else None)}


# --- worker --------------------------------------------------------------------------------------

def _init(path: str) -> None:
    tt = load(path)
    index = PlaceIndex(tt, load_places())
    any_mask = index.venue_mask("any")
    area = any_mask & index.in_circle(*CENTRE, CENTRE_RADIUS_M)
    targets = place_targets(index, any_mask)
    vlat = np.array([t.lat for t in targets])
    vlon = np.array([t.lon for t in targets])
    sl, so = float(tt.stop_lat[SERDICA_PLACE]), float(tt.stop_lon[SERDICA_PLACE])
    serdica_venue = int(np.argmin(haversine_m(sl, so, vlat, vlon)))
    ring = place_targets(index, np.array([p.id == RING_MALL for p in index.places]))
    _w.update(
        tt=tt, index=index, targets=targets, units=_build_units(targets), lat=vlat, lon=vlon,
        in_area=area[any_mask], centre_targets=place_targets(index, area), serdica_venue=serdica_venue,
        metro_xy=[(float(tt.stop_lat[m]), float(tt.stop_lon[m])) for m in tt.metro_stations],
        ring=ring[0] if ring else None,
    )


def _m(s) -> float | None:
    return None if s is None else round(s / 60, 2)


def _base(pair_id, depart, a, b) -> dict:
    return {"pair": pair_id, "depart": depart, "origin_dist_m": round(float(haversine_m(a[0], a[1], b[0], b[1])), 1)}


def evaluate(args) -> list[dict]:
    pair_id, depart, a, b = args
    w = _w
    tt, now, u = w["tt"], DEPARTURES[depart], w["units"]
    near_a, near_b = nearby_stops(tt, *a), nearby_stops(tt, *b)
    fa = earliest_arrival(tt, near_a, now).best
    fb = earliest_arrival(tt, near_b, now).best
    arr_a, _ = _unit_arrivals(u, fa, a, now)
    arr_b, _ = _unit_arrivals(u, fb, b, now)
    worst, total, ok = venue_scores(arr_a, arr_b, now)
    names = [t.name for t in w["targets"]]
    pos = {t.id: i for i, t in enumerate(w["targets"])}

    # anywhere
    rec = {**_base(pair_id, depart, a, b), "variant": "anywhere", "reachable_venues": int(ok.sum())}
    st = pick_meeting(tt, a, b, now, k=K)
    rec["station_fair_worst_min"] = _m(st[0].worst_s) if st else None
    sugg = pick_meeting(tt, a, b, now, k=K, targets=w["targets"])
    out = [rec]
    if sugg:
        top = sugg[0]
        fi = pos[top.id]
        rec.update(has_suggestion=True, fair_id=top.id, fair_name=top.name, fair_cat=top.cat,
                   fair_worst_min=_m(top.worst_s), fair_total_min=_m(top.total_s),
                   fair_is_min_worst=bool(top.worst_s == int(worst[ok].min())),
                   fair_in_centre=bool(w["in_area"][fi]),
                   fair_direct_walk=any(len(p.legs) == 1 for p in (top.a, top.b)))
        if st:
            rec["venue_minus_station_min"] = round((top.worst_s - st[0].worst_s) / 60, 2)
        picks = anywhere_rules(w["lat"], w["lon"], worst, total, ok, ((a[0] + b[0]) / 2, (a[1] + b[1]) / 2),
                               w["serdica_venue"], w["metro_xy"])
        wr = {}
        for r in ANY_RULES:
            v = picks[r]
            wr[r] = None if v is None else int(worst[v])
            rec[f"{r}_name"] = None if v is None else names[v]
            rec[f"{r}_worst_min"] = _m(wr[r])
            rec[f"{r}_total_min"] = None if v is None else _m(int(total[v]))
            rec[f"{r}_gain_min"] = None if v is None else round((wr[r] - top.worst_s) / 60, 2)
            rec[f"{r}_same_venue"] = None if v is None else v == fi
        bs = best_simple(wr)
        rec["best_rule"] = bs[0] if bs else None
        rec["best_gain_min"] = round((bs[1] - top.worst_s) / 60, 2) if bs else None
        if pair_id < CHECK_PAIRS:  # same engine end to end: plans_to on each rule venue must agree
            n = bad = 0
            for r in ANY_RULES:
                v = picks[r]
                if v is None:
                    continue
                s = plans_to(tt, a, b, w["targets"][v], now)
                n += 1
                bad += s is None or s.worst_s != wr[r]
            rec["check_n"], rec["check_mismatch"] = n, bad
    else:
        rec["has_suggestion"] = False

    # centre
    rec = {**_base(pair_id, depart, a, b), "variant": "centre", "reachable_venues": int((ok & w["in_area"]).sum())}
    out.append(rec)
    sugg = pick_meeting(tt, a, b, now, k=K, targets=w["centre_targets"])
    if sugg:
        top = sugg[0]
        fi = pos[top.id]
        rng = np.random.default_rng([SEED, pair_id, list(DEPARTURES).index(depart)])
        picks, avg = centre_rules(w["lat"], w["lon"], worst, ok, w["in_area"], CENTRE, rng)
        rec.update(has_suggestion=True, fair_id=top.id, fair_name=top.name, fair_cat=top.cat,
                   fair_worst_min=_m(top.worst_s), fair_total_min=_m(top.total_s),
                   fair_is_min_worst=bool(top.worst_s == int(worst[ok & w["in_area"]].min())))
        for r in ("centre", "random"):
            v = picks[r]
            rec[f"{r}_name"] = None if v is None else names[v]
            rec[f"{r}_worst_min"] = None if v is None else _m(int(worst[v]))
            rec[f"{r}_gain_min"] = None if v is None else round((int(worst[v]) - top.worst_s) / 60, 2)
            rec[f"{r}_same_venue"] = None if v is None else v == fi
        rec["average_worst_min"] = _m(avg)
        rec["average_gain_min"] = None if avg is None else round((avg - top.worst_s) / 60, 2)
    else:
        rec["has_suggestion"] = False
    return out


def evaluate_ring(args) -> dict:
    pair_id, a, b = args
    tt = _w["tt"]
    rec = {"pair": pair_id, "depart": "be there 19:00", "variant": "ringmall",
           "origin_dist_m": round(float(haversine_m(a[0], a[1], b[0], b[1])), 1)}
    s = plans_to(tt, a, b, _w["ring"], RING_NOW, deadline=RING_DEADLINE)
    if s is None:
        rec["has_plan"] = False
        return rec
    rec.update(has_plan=True, gap_leave_min=_m(abs(s.a.leave_at - s.b.leave_at)),
               a_door_min=_m(s.a.arrive_at - s.a.leave_at), b_door_min=_m(s.b.arrive_at - s.b.leave_at),
               a_wait_min=_m(RING_DEADLINE - s.a.arrive_at), b_wait_min=_m(RING_DEADLINE - s.b.arrive_at),
               a_leave=_hhmm(s.a.leave_at), b_leave=_hhmm(s.b.leave_at), worst_min=_m(s.worst_s))
    return rec


def _hhmm(t: int) -> str:
    return f"{t // 3600:02d}:{t % 3600 // 60:02d}"


def timing(pairs) -> dict:
    """Single process, one call at a time: pick_meeting with stations vs venues (targets pre-built, as the app's
    where_targets list is built once per compute; that build is timed separately)."""
    w = _w
    tt, index = w["tt"], w["index"]
    res = {"stations": [], "venues_anywhere": [], "venues_centre": [], "build_targets_anywhere": []}
    for a, b in pairs[:TIMING_PAIRS]:
        for now in DEPARTURES.values():
            t0 = time.perf_counter()
            pick_meeting(tt, a, b, now, k=K)
            t1 = time.perf_counter()
            pick_meeting(tt, a, b, now, k=K, targets=w["targets"])
            t2 = time.perf_counter()
            pick_meeting(tt, a, b, now, k=K, targets=w["centre_targets"])
            t3 = time.perf_counter()
            place_targets(index, index.venue_mask("any"))
            t4 = time.perf_counter()
            for k_, v in zip(res, (t1 - t0, t2 - t1, t3 - t2, t4 - t3)):
                res[k_].append(v * 1000)
    return {k_: {"n": len(v), "p50_ms": round(pctl(v, 50), 1), "p90_ms": round(pctl(v, 90), 1)} for k_, v in res.items()}


# --- summary -------------------------------------------------------------------------------------

def _any_block(rs: list[dict]) -> dict:
    out = {"n": len(rs), "fair_worst_min_median": pctl([r["fair_worst_min"] for r in rs], 50),
           "share_fairest_in_centre_circle": (sum(r["fair_in_centre"] for r in rs) / len(rs)) if rs else None}
    for key in ("best", *ANY_RULES):
        out[key] = gain_block([r[f"{key}_gain_min"] for r in rs if r.get(f"{key}_gain_min") is not None])
    out["best_rule_wins"] = {r: sum(1 for x in rs if x.get("best_rule") == r) for r in BEST_OF}
    return out


def summarise(records: list[dict], meta: dict) -> dict:
    anyw = [r for r in records if r["variant"] == "anywhere" and r.get("has_suggestion")]
    cen = [r for r in records if r["variant"] == "centre" and r.get("has_suggestion")]
    ring = [r for r in records if r["variant"] == "ringmall" and r.get("has_plan")]
    vs = [r["venue_minus_station_min"] for r in anyw if r.get("venue_minus_station_min") is not None]
    checked = [r for r in anyw if "check_n" in r]
    s = {
        **meta,
        "records": len(records),
        "anywhere": {
            "records": sum(r["variant"] == "anywhere" for r in records),
            "no_suggestion": sum(r["variant"] == "anywhere" and not r.get("has_suggestion") for r in records),
            "fair_is_min_worst": sum(r["fair_is_min_worst"] for r in anyw),
            "fair_uses_direct_walk": sum(r["fair_direct_walk"] for r in anyw),
            "fair_cat": {c: sum(r["fair_cat"] == c for r in anyw) for c in ("coffee", "food", "drinks", "shisha")},
            "overall": _any_block(anyw),
            "by_departure": {d: _any_block([r for r in anyw if r["depart"] == d]) for d in DEPARTURES},
            "by_distance_band": {n: _any_block([r for r in anyw if lo <= r["origin_dist_m"] < hi]) for n, lo, hi in BANDS},
            "venue_minus_station_worst_min": {**dist_block(vs), "negative": sum(x < 0 for x in vs)},
            "check": {"records": len(checked), "rule_venues": sum(r["check_n"] for r in checked),
                      "mismatches": sum(r["check_mismatch"] for r in checked)},
        },
        "centre": {
            "records": sum(r["variant"] == "centre" for r in records),
            "no_suggestion": sum(r["variant"] == "centre" and not r.get("has_suggestion") for r in records),
            "fair_is_min_worst": sum(r["fair_is_min_worst"] for r in cen),
            "fair_worst_min_median": pctl([r["fair_worst_min"] for r in cen], 50),
            "reachable_venues_median": pctl([r["reachable_venues"] for r in cen], 50),
            **{k: gain_block([r[f"{k}_gain_min"] for r in cen if r.get(f"{k}_gain_min") is not None])
               for k in CENTRE_RULES},
            "by_departure": {d: {k: gain_block([r[f"{k}_gain_min"] for r in cen
                                                if r["depart"] == d and r.get(f"{k}_gain_min") is not None])
                                 for k in CENTRE_RULES} for d in DEPARTURES},
        },
        "ringmall": {
            "records": sum(r["variant"] == "ringmall" for r in records),
            "no_plan": sum(r["variant"] == "ringmall" and not r.get("has_plan") for r in records),
            "gap_leave_min": dist_block([r["gap_leave_min"] for r in ring]),
            "door_to_door_min": dist_block([x for r in ring for x in (r["a_door_min"], r["b_door_min"])]),
            "longer_door_to_door_min": dist_block([max(r["a_door_min"], r["b_door_min"]) for r in ring]),
            "wait_at_venue_min": dist_block([x for r in ring for x in (r["a_wait_min"], r["b_wait_min"])]),
            "share_gap_gt_15min": (sum(r["gap_leave_min"] > 15 for r in ring) / len(ring)) if ring else None,
        },
    }
    return s


def main() -> None:
    t0 = time.perf_counter()
    tt = load(TT_PATH)
    assert str(tt.service_date) == SERVICE_DATE, tt.service_date
    assert tt.stop_names[SERDICA_PLACE] == "Serdica"
    sampler = OriginSampler(tt, random.Random(SEED))
    pairs = [sampler.pair() for _ in range(N_PAIRS)]
    jobs = [(i, d, a, b) for i, (a, b) in enumerate(pairs) for d in DEPARTURES]
    workers = min(mp.cpu_count(), 8)
    with mp.get_context("spawn").Pool(workers, _init, (TT_PATH,)) as pool:
        nested = pool.map(evaluate, jobs, chunksize=4)
        ring = pool.map(evaluate_ring, [(i, a, b) for i, (a, b) in enumerate(pairs)], chunksize=8)
    records = [r for rs in nested for r in rs] + ring
    runtime = round(time.perf_counter() - t0, 1)
    _init(TT_PATH)
    t_timing = timing(pairs)
    w = _w
    OUT.mkdir(exist_ok=True)
    with (OUT / "fairness-places.jsonl").open("w") as f:
        for r in records:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")
    meta = {
        "service_date": SERVICE_DATE, "seed": SEED, "pairs": N_PAIRS, "departures": list(DEPARTURES), "k": K,
        "sample": "same as v1 lab/fairness.py: random served points in the metro bbox + 3 km, not population- or "
                  "trip-weighted; the two departures reuse the 500 pairs (not independent)",
        "origin_rejections_no_stop_within_800m": sampler.rejections,
        "venues_any": len(w["targets"]), "venues_in_centre_circle": len(w["centre_targets"]),
        "serdica_fixed_venue": w["targets"][w["serdica_venue"]].name,
        "serdica_fixed_venue_dist_m": round(float(haversine_m(float(tt.stop_lat[SERDICA_PLACE]), float(tt.stop_lon[SERDICA_PLACE]),
                                                               w["lat"][w["serdica_venue"]], w["lon"][w["serdica_venue"]])), 1),
        "centre": {"lat": CENTRE[0], "lon": CENTRE[1], "radius_m": CENTRE_RADIUS_M},
        "ringmall": {"id": RING_MALL, "be_there": "19:00", "plans_from": "17:00"},
        "runtime_s": runtime, "workers": workers,
        "timing_single_process": t_timing,
        "definitions": "worst = max(arrA, arrB) - depart (both leave at depart, meeting within 2 h); arrival at a venue = "
                       "min(direct walk <= 1.3 km, earliest arrival at an access stop within 500 m + walk), same engine as "
                       "pick_meeting; gain = rule worst - fairest worst; best = lowest worst of near/metro/serdica; "
                       "average = mean worst over all reachable venues in the circle minus the fairest",
    }
    summary = summarise(records, meta)
    (OUT / "fairness-places-summary.json").write_text(json.dumps(summary, indent=2, ensure_ascii=False) + "\n")
    print(json.dumps({k: summary[k] for k in ("records", "runtime_s", "timing_single_process")}, indent=1))
    for k in ("anywhere", "centre", "ringmall"):
        print(k, json.dumps({x: y for x, y in summary[k].items() if x not in ("by_departure", "by_distance_band")}, indent=1))


if __name__ == "__main__":
    main()
