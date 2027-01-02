"""Pure helpers behind the lab measurement scripts."""
import json
import random
from datetime import date
from pathlib import Path

import numpy as np
import pytest

from lab.common import OriginSampler, metro_bbox, pctl
from lab.fairness import DEPARTURES, RULES, baselines, best_simple, place_worst, summarise
from lab.live_coverage import active_trips, aggregate, delay_summary, mode_name, next_stop_delay, usable_polls
from meetup.raptor import INF
from meetup.timetable import build_timetable
from meetup.walk import haversine_m, nearby_stops

FIXTURE = Path(__file__).parent / "fixtures" / "mini_gtfs"


@pytest.fixture(scope="module")
def tt():
    return build_timetable(FIXTURE, date(2026, 12, 28))


def test_pctl():
    assert pctl([], 50) is None
    assert pctl([1, 2, 3, 4, 5], 50) == 3
    assert pctl([0, 10], 90) == pytest.approx(9)


def test_sampler_points_have_a_stop_and_rejections_counted(tt):
    s = OriginSampler(tt, random.Random(1))
    s.bbox = (42.60, 42.78, 23.20, 23.45)  # much bigger than the tiny fixture: forces rejections
    for _ in range(5):
        assert nearby_stops(tt, *s.point())
    assert s.rejections > 0
    la0, la1, lo0, lo1 = metro_bbox(tt)
    assert la0 < la1 and lo0 < lo1


def _arrs(tt, now, reach_a, reach_b):
    n = len(tt.stop_ids)
    arr_a, arr_b = np.full(n, INF, dtype=np.int64), np.full(n, INF, dtype=np.int64)
    for name, t in reach_a.items():
        arr_a[tt.stop_index[name]] = now + t
    for name, t in reach_b.items():
        arr_b[tt.stop_index[name]] = now + t
    return arr_a, arr_b


def test_place_worst_scores_best_platform(tt):
    now = 8 * 3600
    # S3A and S3B are platforms of one parent place; the place is scored at its better platform
    arr_a, arr_b = _arrs(tt, now, {"S3A": 900, "S3B": 600}, {"S3A": 700, "S3B": 1000})
    pw = place_worst(tt, arr_a, arr_b, now)
    place = int(tt.parent[tt.stop_index["S3A"]])
    assert place == int(tt.parent[tt.stop_index["S3B"]]) and place >= 0
    assert pw[place] == 900  # min(max(900,700), max(600,1000)) = 900
    arr_a2, arr_b2 = _arrs(tt, now, {"S3A": 3 * 3600}, {"S3A": 100})
    assert place not in place_worst(tt, arr_a2, arr_b2, now)  # beyond the 2 h horizon


def test_naive_baseline_picks_the_stop_nearest_the_midpoint(tt):
    now = 8 * 3600
    a, b = (42.6900, 23.3200), (42.7050, 23.3500)  # S1 and S4; S2 (42.695, 23.33) lies nearest the midpoint
    names = ["S1", "S2", "S4"]
    arr_a, arr_b = _arrs(tt, now, dict.fromkeys(names, 600), dict.fromkeys(names, 600))
    base = baselines(tt, a, b, arr_a, arr_b, now, metro_places=[])
    assert base["naive"][0] == tt.stop_index["S2"]
    assert base["metro"] is None  # no metro place -> rule has no candidate
    # S2 unreachable for b: the nearer of S1 / S4 wins instead, never the far stop
    b = (42.7050, 23.3600)  # midpoint moves east: S4 now clearly nearer than S1
    names2 = ["S1", "S4"]
    arr_a, arr_b = _arrs(tt, now, dict.fromkeys(names, 600), dict.fromkeys(names2, 600))
    mlat, mlon = (a[0] + b[0]) / 2, (a[1] + b[1]) / 2
    d = {n: haversine_m(mlat, mlon, tt.stop_lat[tt.stop_index[n]], tt.stop_lon[tt.stop_index[n]]) for n in names2}
    assert base_place(tt, baselines(tt, a, b, arr_a, arr_b, now, metro_places=[])["naive"]) == min(d, key=d.get) == "S4"
    # nothing reachable: no candidates at all
    arr_a, arr_b = _arrs(tt, now, {}, {})
    assert all(v is None for v in baselines(tt, a, b, arr_a, arr_b, now).values())


def base_place(tt, v):
    return next(n for n, i in tt.stop_index.items() if i == v[0] and n in ("S1", "S2", "S4"))


def test_near_rule_prefers_lowest_worst_within_radius_then_falls_back(tt):
    now = 8 * 3600
    a = b = (42.6950, 23.3300)  # midpoint at S2
    arr_a, arr_b = _arrs(tt, now, {"S2": 900, "S1": 300, "S4": 100}, {"S2": 900, "S1": 300, "S4": 100})
    near = baselines(tt, a, b, arr_a, arr_b, now, metro_places=[])["near"]
    # S1 is ~700 m away (outside 500 m, inside 1 km); only S2 qualifies at 500 m
    assert near[0] == tt.stop_index["S2"]
    arr_a, arr_b = _arrs(tt, now, {"S1": 300}, {"S1": 300})  # S2 unreachable: widen to 1 km, find S1
    near = baselines(tt, a, b, arr_a, arr_b, now, metro_places=[])["near"]
    assert near is not None and near[0] == tt.stop_index["S1"]


def test_best_simple_takes_min_of_three_rules():
    base = {"naive": (1, 100), "metro": (2, 900), "near": (3, 700), "serdica": None}
    assert best_simple(base) == ("near", 700)
    assert best_simple({"naive": (1, 1), "metro": None, "near": None, "serdica": None}) is None


def test_fairness_summary_gain_bands_and_threshold():
    def rec(dist, gain, metro=False):
        r = {"has_suggestion": True, "fair_is_metro": metro, "fair_worst_min": 20.0, "depart": "08:00", "origin_dist_m": dist}
        for k in ("best", *RULES):
            r[f"{k}_gain_min"] = gain
        r["best_rule"] = "near"
        return r
    rs = [rec(1000, 1.0), rec(3000, 2.0), rec(3500, 10.0, True), rec(12000, 30.0), {"has_suggestion": False, "depart": "18:00"}]
    s = summarise(rs, {})
    assert s["records_with_no_suggestion"] == 1
    o = s["overall"]
    assert o["n"] == 4 and o["best"]["share_gain_gt_2min"] == 0.5  # exactly 2.0 is not "more than 2"
    assert o["share_fairest_is_metro"] == 0.25 and o["best"]["negative_gain"] == 0
    assert [v["n"] for v in s["by_distance_band"].values()] == [1, 2, 0, 1]
    assert s["by_distance_band"]["2-5 km"]["best"]["gain_min_median"] == 6.0
    assert set(s["by_departure"]) == set(DEPARTURES)


def test_delay_summary():
    d = delay_summary([-90, 0, 30, 130, 300])
    assert d["n"] == 5 and d["p50_s"] == 30
    assert d["share_late_gt_2min"] == 0.4 and d["share_early_gt_1min"] == 0.2
    assert delay_summary([])["p50_s"] is None


def test_mode_names():
    assert [mode_name(t) for t in (0, 3, 11, 1, 2, None)] == ["tram", "bus", "trolleybus", "metro", "other", "unknown"]


def test_active_trips_and_aggregate(tt):
    # find any trip, query at the middle of its run
    p = next(p for p in tt.patterns if len(p.trips))
    now = (int(p.dep[0, 0]) + int(p.arr[0, -1])) // 2
    act = active_trips(tt, now)
    ti = int(p.trips[0])
    assert any(ti == t[0] for ts in act.values() for t in ts)
    assert not any(ti == t[0] for ts in active_trips(tt, int(p.arr[0, -1]) + 1).values() for t in ts)

    class Snap(dict):
        def __call__(self, ti, k):
            return self.get(ti, 0)

    snap = Snap({ti: 0})
    pi = next(i for i, q in enumerate(tt.patterns) if q is p)
    assert next_stop_delay(tt, snap, ti, pi, 0, now) == 0
    agg = aggregate(tt, snap, [], now)
    total_active = sum(m["active_trips"] for m in agg.values())
    assert total_active == sum(len(v) for v in act.values())
    assert sum(m["with_updates"] for m in agg.values()) == 1
    for m in agg.values():
        assert m["share_with_updates"] is None or 0 <= m["share_with_updates"] <= 1


def test_usable_polls_excludes_fetch_errors_and_failed_polls():
    rs = [{"modes": {}, "fetch_errors_this_poll": 0}, {"modes": {}, "fetch_errors_this_poll": 1},
          {"error": "ValueError"}, {"modes": {}, "fetch_errors_this_poll": 0, "error": "X"}]
    assert usable_polls(rs) == [rs[0]]


def test_by_rooms_splits_no_connection_from_failures():
    from lab.bench import by_rooms
    samples = [
        {"rooms_before": 1, "outcome": "suggestions", "ms": 1300.0},
        {"rooms_before": 2, "outcome": "no_connection", "ms": 1200.0},
        {"rooms_before": 3, "outcome": "http_504", "ms": None},
        {"rooms_before": 4, "outcome": "exception:TimeoutError", "ms": None},
        {"rooms_before": 5, "outcome": "timeout", "ms": 20000.0},
        {"rooms_before": 40, "outcome": "no_connection", "ms": 1100.0},
        {"rooms_before": None, "outcome": "http_504", "ms": None},
    ]
    got = by_rooms(samples)
    assert got["0-9 rooms"] == {"samples": 5, "with_suggestions": 1, "no_connection": 1, "failed": 3,
                                "median_ms": 1300.0, "max_ms": 1300.0, "answered": 2,
                                "answered_median_ms": 1250.0, "answered_max_ms": 1300.0}
    assert got["30+ rooms"]["no_connection"] == 1 and got["30+ rooms"]["failed"] == 0
    assert got["10-29 rooms"]["samples"] == 0


# --- lab/fairness_places.py pure helpers ---------------------------------------------------------

def test_venue_scores_marks_unreachable_and_beyond_horizon():
    from lab.fairness_places import venue_scores
    now = 8 * 3600
    a = np.array([now + 600, INF, now + 100, now + 7300])
    b = np.array([now + 900, now + 60, now + 100, now + 10])
    worst, total, ok = venue_scores(a, b, now)
    assert worst[0] == 900 and total[0] == 1500 and ok.tolist() == [True, False, True, False]
    assert worst[1] == INF and total[1] == INF  # no INF arithmetic leaking into scores


def _grid():
    # four venues on a line east of (42.70, 23.30): 0 m, ~400 m, ~800 m, ~1600 m
    lat = np.array([42.70, 42.70, 42.70, 42.70])
    lon = np.array([23.30, 23.3049, 23.3098, 23.3196])
    return lat, lon


def test_anywhere_rules_midpoint_near_metro_serdica():
    from lab.fairness_places import anywhere_rules
    lat, lon = _grid()
    worst = np.array([900, 600, 300, 100])
    total = np.array([1000, 1000, 600, 200])
    ok = np.array([True, True, True, True])
    mid = (42.70, 23.30)
    p = anywhere_rules(lat, lon, worst, total, ok, mid, serdica_venue=3, metro_xy=[(42.70, 23.3196), (42.70, 23.3100)])
    assert p["midpoint"] == 0  # nearest the midpoint
    assert p["near"] == 1  # lowest worst within 500 m (venue 2 at ~800 m is outside)
    assert p["metro"] == 2  # metro station nearest the midpoint is the 2nd one; venue 2 is within 300 m of it
    assert p["serdica"] == 3
    # venue 0 and 1 unreachable: near falls back to 1 km, serdica venue unreachable -> None
    ok2 = np.array([False, False, True, False])
    p = anywhere_rules(lat, lon, worst, total, ok2, mid, serdica_venue=3, metro_xy=[])
    assert p == {"midpoint": 2, "near": 2, "metro": None, "serdica": None}
    assert all(v is None for v in anywhere_rules(lat, lon, worst, total, ok & False, mid, 3, []).values())


def test_near_rule_breaks_worst_ties_by_total():
    from lab.fairness_places import anywhere_rules
    lat, lon = _grid()
    worst = np.array([600, 600, 1, 1])
    total = np.array([1100, 700, 1, 1])
    ok = np.array([True, True, True, True])
    assert anywhere_rules(lat, lon, worst, total, ok, (42.70, 23.30), None, [])["near"] == 1


def test_centre_rules_nearest_random_and_average():
    from lab.fairness_places import centre_rules
    lat, lon = _grid()
    worst = np.array([900, 600, 300, 100])
    ok = np.array([False, True, True, True])
    area = np.array([True, True, True, False])
    rng = np.random.default_rng(1)
    picks, avg = centre_rules(lat, lon, worst, ok, area, (42.70, 23.30), rng)
    assert picks["centre"] == 1  # venue 0 is nearer but unreachable; venue 3 is outside the area
    assert picks["random"] in (1, 2) and avg == 450.0
    picks, avg = centre_rules(lat, lon, worst, ok & False, area, (42.70, 23.30), rng)
    assert picks == {"centre": None, "random": None} and avg is None


def test_places_best_simple_and_gain_block():
    from lab.fairness_places import best_simple, dist_block, gain_block
    assert best_simple({"midpoint": 1, "near": 700, "metro": 900, "serdica": None}) == ("near", 700)
    assert best_simple({"midpoint": 1, "near": None, "metro": None, "serdica": None}) is None
    g = gain_block([0.0, 0.0, 2.0, 5.0])
    assert g["n"] == 4 and g["share_gain_gt_2min"] == 0.25 and g["share_gain_zero"] == 0.5
    assert g["gain_min_median"] == 1.0 and g["gain_min_mean"] == 1.75 and g["negative_gain"] == 0
    assert gain_block([])["gain_min_median"] is None
    assert dist_block([1, 2, 3])["median"] == 2 and dist_block([])["max"] is None


# --- assistant eval -------------------------------------------------------------------------------------------------
from lab import assistant_eval as ae
from lab.common import TT_PATH
from meetup.assistant import FEW_SHOTS, INTENTS, Ask
from meetup.places import CATS


def test_score_matches_and_all():
    exp = {"intent": "meetup", "cat": "coffee", "mode": "area", "name": "Лозенец", "at": "19:00"}
    s = ae.score(exp, Ask("meetup", cat="coffee", mode="area", name="lozenets", at="19:00"))
    assert s == {"intent": True, "cat": True, "mode": True, "name": True, "at": True, "all": True}


def test_score_names_normalised_at_exact():
    exp = {"intent": "stop", "stop": "Orlov most"}
    assert ae.score(exp, Ask("stop", stop="ОРЛОВ МОСТ"))["all"]
    assert not ae.score(exp, Ask("stop", stop="Orlov most metro"))["stop"]
    assert not ae.score({"intent": "meetup", "at": "19:00"}, Ask("meetup", at="19:01"))["at"]
    assert ae.score({"intent": "line", "line": "M2"}, Ask("line", line="m2"))["line"]


def test_score_unexpected_field_fails_all_only():
    s = ae.score({"intent": "meetup", "cat": "food", "mode": "anywhere"}, Ask("meetup", cat="food", mode="anywhere", at="19:00"))
    assert s["cat"] and s["mode"] and not s["all"]
    assert ae.score({"intent": "unknown"}, Ask("unknown"))["all"]


def test_score_unknown_is_intent_only():
    # the app ignores the fields of an unknown reply, so extra fields do not count against it
    assert ae.score({"intent": "unknown"}, Ask("unknown", cat="coffee", line="5"))["all"]
    assert ae.score({"intent": "unknown"}, Ask("unknown", cat="coffee"))["intent"]
    s = ae.score({"intent": "unknown"}, Ask("meetup", cat="coffee"))
    assert not s["intent"] and not s["all"]


def test_rescore_uses_current_rules_without_touching_rows():
    row = {"model": "m", "case": "c1", "ask": {"intent": "unknown", "cat": "coffee"}, "score": {"intent": True, "all": False}}
    err = {"model": "m", "case": "c1", "ask": None, "score": None}
    cases = [{"id": "c1", "expect": {"intent": "unknown"}}]
    out = ae.rescore([row, err], cases)
    assert out[0]["score"]["all"] is True and row["score"]["all"] is False and out[1] is err


def test_score_wrong_intent_and_in_min():
    assert not ae.score({"intent": "line", "line": "5"}, Ask("stop", stop="5"))["all"]
    assert ae.score({"intent": "meetup", "in_min": 45}, Ask("meetup", in_min=45))["in_min"]
    assert not ae.score({"intent": "meetup", "in_min": 45}, Ask("meetup", in_min=40))["all"]


def test_estimate_arithmetic():
    ref = {"id": "x", "text": ae.REF_TEXT, "lang": "bg", "expect": {"intent": "unknown"}}
    est = ae.estimate([ref, ref], ["openai-gpt-5.4-nano", "mistral-3-14B"], 3)
    n = ae.TOKENS_PER_CALL["openai-gpt-5.4-nano"]
    p = ae.PRICES["openai-gpt-5.4-nano"]
    want = 6 * (n[0] * p[0] + n[1] * p[1]) / 1e6
    assert est["models"]["openai-gpt-5.4-nano"]["usd"] == pytest.approx(want)
    assert est["models"]["openai-gpt-5.4-nano"]["calls"] == 6
    assert est["total_usd"] == pytest.approx(sum(m["usd"] for m in est["models"].values()))


def test_estimate_longer_text_costs_more():
    short = {"id": "a", "text": ae.REF_TEXT, "lang": "bg", "expect": {}}
    long_ = {**short, "text": ae.REF_TEXT + " " * 90}
    m = ["deepseek-v4.1-flash"]
    assert ae.estimate([long_], m, 1)["total_usd"] > ae.estimate([short], m, 1)["total_usd"]


def test_prices_cover_token_table():
    assert set(ae.PRICES) == set(ae.TOKENS_PER_CALL)


def _cases():
    return [json.loads(l) for l in (Path(ae.__file__).parent / "assistant_cases.jsonl").read_text(encoding="utf-8").splitlines()]


def test_case_file_shape():
    rows = _cases()
    assert len(rows) == 60 and len({r["id"] for r in rows}) == 60
    fields = {"cat", "mode", "name", "at", "in_min", "line", "stop"}
    for r in rows:
        assert r["lang"] in {"bg", "bg-latin", "en"} and r["text"].strip()
        e = r["expect"]
        assert e["intent"] in INTENTS and set(e) <= fields | {"intent"}
        assert "cat" not in e or e["cat"] in CATS
        assert ("at" in e and "in_min" in e) is False
    by = {i: sum(r["expect"]["intent"] == i for r in rows) for i in INTENTS}
    assert by == {"meetup": 36, "line": 10, "stop": 10, "unknown": 4}
    assert {r["lang"] for r in rows if r["lang"] == "bg"} and sum(r["lang"] == "bg" for r in rows) == 30


def test_case_file_disjoint_from_few_shots():
    texts = [r["text"].casefold() for r in _cases()]
    for shot, _ in FEW_SHOTS:
        s = shot.casefold()
        assert not any(s in t or t in s for t in texts), shot


def test_case_file_covers_required_cases():
    rows = {r["text"]: r["expect"] for r in _cases()}
    assert rows["next tram from Orlov Most"] == {"intent": "stop", "stop": ["Orlov most", "Орлов мост"]}
    assert any(e["intent"] == "unknown" and "ignore" in t.lower() for t, e in rows.items())
    assert any(e["intent"] == "unknown" and "утре" in t for t, e in rows.items())


def test_summarise_and_chart_input_shape():
    calls = [
        {"model": "m", "case": "a", "rep": 0, "intent": "line", "ms": 100, "prompt_tokens": 10, "completion_tokens": 5,
         "score": {"intent": True, "line": True, "all": True}, "error": None},
        {"model": "m", "case": "b", "rep": 0, "intent": "line", "ms": 300, "prompt_tokens": 10, "completion_tokens": 5,
         "score": {"intent": True, "line": False, "all": False}, "error": None},
        {"model": "m", "case": "c", "rep": 0, "intent": "stop", "ms": None, "prompt_tokens": None, "completion_tokens": None,
         "score": None, "error": "boom"},
    ]
    s = ae.summarise(calls)["m"]
    assert s["calls"] == 3 and s["errors"] == 1
    assert s["accuracy"]["all"] == pytest.approx(1 / 3)  # an errored call counts as wrong
    assert s["by_intent"]["line"] == pytest.approx(0.5) and s["by_intent"]["stop"] == 0.0
    assert s["by_field"]["line"] == pytest.approx(0.5)
    assert s["ms_p50"] == pytest.approx(200)
    assert s["tokens_mean"] == {"prompt": 10, "completion": 5}


def _reply(**kw):
    base = {"intent": "line", "cat": None, "mode": None, "name": None, "at": None, "in_min": None, "line": "5", "stop": None}
    return {"choices": [{"message": {"content": json.dumps({**base, **kw})}}], "usage": {"prompt_tokens": 7, "completion_tokens": 3}}


def _drive(handler, n=1, monkeypatch=None):
    import asyncio
    import httpx
    from meetup.inference import InferenceClient

    async def go():
        client = InferenceClient("k", "m", transport=httpx.MockTransport(handler))
        sem, stop = asyncio.Semaphore(4), asyncio.Event()
        case = {"id": "c", "text": "трамвай 5", "expect": {"intent": "line", "line": "5"}}
        rows = [await ae._one(client, "m", case, 0, sem, stop) for _ in range(n)]
        await client.aclose()
        return rows, stop

    return asyncio.run(go())


def test_one_retries_5xx_then_scores(monkeypatch):
    import httpx

    async def nosleep(_):
        return None

    monkeypatch.setattr(ae.asyncio, "sleep", nosleep)
    seen = []

    def handler(req):
        seen.append(1)
        return httpx.Response(529) if len(seen) < 3 else httpx.Response(200, json=_reply())

    (row,), _ = _drive(handler)
    assert len(seen) == 3 and row["error"] is None and row["score"]["all"] and row["prompt_tokens"] == 7


def test_one_402_stops_everything():
    import httpx

    rows, stop = _drive(lambda req: httpx.Response(402), n=2)
    assert stop.is_set() and "402" in rows[0]["error"] and rows[1] is None


def test_assistant_chart_draws_from_a_tiny_summary(tmp_path, monkeypatch):
    pytest.importorskip("matplotlib")
    from lab import charts

    models = {m: {"accuracy": {"all": 0.8}, "by_intent": {"meetup": 0.9, "line": 1.0, "stop": 0.8, "unknown": 0.5}} for m in ae.MODELS}
    (tmp_path / "assistant-eval.json").write_text(json.dumps({"cases": 60, "reps": 3, "models": models}))
    monkeypatch.setattr(charts, "RES", tmp_path)
    monkeypatch.setattr(charts, "OUT", tmp_path)
    assert charts.assistant_eval().stat().st_size > 1000


def test_main_refuses_over_budget_before_any_call(capsys):
    assert ae.main(["--max-usd", "0.01"]) == 1
    assert ae.main(["--models", "nope"]) == 2


def test_score_accepts_any_listed_alias():
    exp = {"intent": "meetup", "mode": "place", "name": ["Ring Mall", "Sofia Ring Mall", "Ринг Мол"]}
    for got in ("Sofia Ring Mall", "ring mall", "РИНГ МОЛ"):
        assert ae.score(exp, Ask("meetup", mode="place", name=got))["name"]
    assert not ae.score(exp, Ask("meetup", mode="place", name="Paradise Center"))["name"]
    assert not ae.score(exp, Ask("meetup", mode="place"))["name"]


def test_case_names_exist_in_repo_data():
    """Every alias resolves to exactly one repo entry: a stop (one stop_id, or the metro/surface pair of one place), a place
    (one exact-normalized PlaceIndex.search hit, or no exact hit and exactly one hit), a district (listed in that district's names)."""
    import datetime

    from meetup.assistant import Ask, _district, load_districts, resolve
    from meetup.places import PlaceIndex, load_places, normalize
    from meetup.timetable import load

    tt_path = Path(__file__).parent.parent / TT_PATH
    if not tt_path.exists():
        pytest.skip("no timetable pickle")
    tt = load(str(tt_path))
    index = PlaceIndex(tt, load_places())
    districts = load_districts()
    now = datetime.datetime(2026, 12, 29, 17, 30)
    al = lambda v: v if isinstance(v, list) else [v]
    for r in _cases():
        e = r["expect"]
        for a in al(e.get("stop", [])):
            out = resolve(Ask("stop", stop=a), tt, index, districts, now)
            pair = [c["mode"] for c in out["candidates"]] == ["metro", "surface"]  # one place, two sides
            assert out["fields"].get("stop_id") or pair, (r["id"], a, "stop does not resolve to one stop")
        if e.get("mode") == "place":
            for a in al(e["name"]):
                hits = index.search(a, 10)
                exact = [h for h in hits if normalize(h["name"]) == normalize(a)]
                assert len(exact) == 1 or (not exact and len(hits) == 1), (r["id"], a, [h["name"] for h in hits])
        if e.get("mode") == "area":
            d = _district(al(e["name"])[0], districts)
            assert d is not None, r["id"]
            names = {normalize(x) for x in d.names}
            for a in al(e["name"]):
                assert normalize(a) in names, (r["id"], a, d.name)


def test_spend_guard_sets_stop():
    import asyncio

    stop = asyncio.Event()
    sp = ae.Spend(0.0001, stop)
    sp.add("mistral-3-14B", {"prompt_tokens": 100, "completion_tokens": 10})
    assert not stop.is_set()
    sp.add("mistral-3-14B", {"prompt_tokens": 1000, "completion_tokens": 100})
    assert stop.is_set() and sp.usd == pytest.approx(0.000242)


def test_run_sinks_rows_survive_a_crashing_call(monkeypatch):
    import asyncio

    calls = {"n": 0}

    async def fake_one(client, model, case, rep, sem, stop, spend=None):
        calls["n"] += 1
        if calls["n"] == 2:
            raise RuntimeError("boom")
        return {"model": model, "case": case["id"], "rep": rep, "intent": "unknown", "error": None}

    monkeypatch.setattr(ae, "_one", fake_one)
    rows = []
    cases = ae.load_cases()[:3]
    stopped, spent = asyncio.run(ae.run("k", ["mistral-3-14B"], cases, 1, 8.0, rows.append))
    assert len(rows) == 3 and not stopped
    assert [r["error"] for r in rows].count("harness: RuntimeError") == 1


def test_summary_from_calls_file(tmp_path, monkeypatch):
    monkeypatch.setattr(ae, "OUT_CALLS", tmp_path / "calls.jsonl")
    monkeypatch.setattr(ae, "OUT", tmp_path / "sum.json")
    rows = [{"model": "mistral-3-14B", "case": f"c{i}", "rep": r, "intent": "line", "ms": 100, "prompt_tokens": 10,
             "completion_tokens": 5, "score": {"intent": True, "all": True}, "error": None} for i in range(2) for r in range(2)]
    ae.OUT_CALLS.write_text("".join(json.dumps(x) + "\n" for x in rows))
    assert ae.main(["--summarise-only"]) == 0
    d = json.loads(ae.OUT.read_text())
    assert d["cases"] == 2 and d["reps"] == 2 and d["models"]["mistral-3-14B"]["calls"] == 4


def test_summarise_only_keeps_run_settings(tmp_path, monkeypatch):
    """Re-scoring has no run of its own: the paid pass's timeout, estimate and stop flag stay as recorded."""
    monkeypatch.setattr(ae, "OUT_CALLS", tmp_path / "calls.jsonl")
    monkeypatch.setattr(ae, "OUT", tmp_path / "sum.json")
    rows = [{"model": "mistral-3-14B", "case": "c0", "rep": 0, "intent": "line", "ms": 100, "prompt_tokens": 10,
             "completion_tokens": 5, "score": {"intent": True, "all": True}, "error": None}]
    ae.OUT_CALLS.write_text(json.dumps(rows[0]) + "\n")
    ae.OUT.write_text(json.dumps({"timeout_s": 8.0, "estimate_usd": 0.357108, "stopped_early": True}))
    assert ae.main(["--summarise-only"]) == 0
    d = json.loads(ae.OUT.read_text())
    assert (d["timeout_s"], d["estimate_usd"], d["stopped_early"]) == (8.0, 0.357108, True)


def test_real_run_refuses_to_overwrite_calls_file(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(ae, "OUT_CALLS", tmp_path / "calls.jsonl")
    monkeypatch.setattr(ae, "OUT", tmp_path / "sum.json")
    monkeypatch.setenv("DO_INFERENCE_KEY", "k")
    ae.OUT_CALLS.write_text('{"model": "m"}\n')
    assert ae.main(["--models", "mistral-3-14B", "--reps", "1"]) == 2
    assert "--overwrite" in capsys.readouterr().err and ae.OUT_CALLS.read_text() == '{"model": "m"}\n'


def test_stop_during_retry_marks_row_stopped(monkeypatch):
    import asyncio
    import httpx
    from meetup.inference import InferenceClient

    async def go():
        stop = asyncio.Event()

        async def sleep(_):
            stop.set()

        monkeypatch.setattr(ae.asyncio, "sleep", sleep)
        client = InferenceClient("k", "m", transport=httpx.MockTransport(lambda r: httpx.Response(529)))
        case = {"id": "c", "text": "x", "expect": {"intent": "unknown"}}
        row = await ae._one(client, "m", case, 0, asyncio.Semaphore(1), stop)
        await client.aclose()
        return row

    assert asyncio.run(go())["error"] == "stopped"


def test_api_bench_percentile_and_args():
    from lab import api_bench

    assert api_bench.percentile([1, 2, 3, 4], 0.5) == 2.5
    assert api_bench.percentile([5], 0.95) == 5
    assert api_bench.percentile([0, 10], 0.95) == pytest.approx(9.5)
    a = api_bench.parse_args(["--base", "http://127.0.0.1:8765", "--minutes", "2", "--rate", "30"])
    assert (a.base, a.minutes, a.rate, a.label) == ("http://127.0.0.1:8765", 2.0, 30.0, "local")
    assert api_bench.parse_args(["--base", "http://x", "--minutes", "1"]).rate == 20.0
    # the fixed origins are made-up points inside the API's Sofia box
    assert all(42.4 <= la <= 43.0 and 23.0 <= lo <= 23.7 for la, lo in api_bench.MADE_UP_ORIGINS)
