"""What the public /v1 API costs: POST /v1/meet latency per mode, a rate ramp, a room's recompute with and
without /v1/meet load, and the cacheable GET endpoints with and without If-None-Match.

    uv run python -m lab.api_bench --base http://127.0.0.1:8765 --minutes 1 --rate 20 --label local

Run it against an app started with the rate limit raised (MEET_PER_MIN / MEET_PER_DAY), or the 429s are
all you measure. Writes results/api-bench-<label>.json. Every origin is one of MADE_UP_ORIGINS below;
no coordinate is printed or written to the results.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import random
import statistics
import time
from datetime import datetime, timezone
from pathlib import Path

import httpx
import websockets

OUT = Path("results")
SEED = 1227

# Made-up points in central and outer Sofia. Not anyone's position. Used only as request inputs.
MADE_UP_ORIGINS: list[tuple[float, float]] = [
    (42.6966, 23.3214), (42.7150, 23.2600), (42.6500, 23.3780), (42.6780, 23.2950),
    (42.7050, 23.3500), (42.6620, 23.2750), (42.7250, 23.3150), (42.6890, 23.3900),
    (42.6400, 23.3300), (42.7330, 23.2800), (42.6700, 23.4050), (42.7100, 23.3000),
]
MODES = ("anywhere", "area", "place")
RAMP_STEPS = (30, 60, 120, 240, 480, 960, 1920, 3840)  # calls per minute
P95_LIMIT_MS = 2000.0
BUSY_SHARE_LIMIT = 0.05


def percentile(xs: list[float], q: float) -> float:
    """Linear-interpolation percentile, q in 0..1 (0.5 = median)."""
    if not xs:
        raise ValueError("percentile of an empty list")
    s = sorted(xs)
    pos = q * (len(s) - 1)
    lo = int(pos)
    hi = min(lo + 1, len(s) - 1)
    return s[lo] + (s[hi] - s[lo]) * (pos - lo)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    ap = argparse.ArgumentParser(prog="lab.api_bench", description=__doc__.split("\n")[0])
    ap.add_argument("--base", required=True, help="app base URL, e.g. http://127.0.0.1:8765")
    ap.add_argument("--minutes", type=float, required=True, help="length of the steady /v1/meet phase")
    ap.add_argument("--rate", type=float, default=20.0, help="steady-phase calls per minute")
    ap.add_argument("--label", default="local", help="results/api-bench-<label>.json")
    ap.add_argument("--step-s", type=float, default=30.0, help="seconds per ramp step")
    ap.add_argument("--rooms", type=int, default=12, help="room recomputes per condition")
    ap.add_argument("--load-rate", type=float, default=60.0, help="background /v1/meet calls per minute during the room test")
    ap.add_argument("--fetches", type=int, default=5, help="repeats per GET in the cache test")
    return ap.parse_args(argv)


def body_for(mode: str, rng: random.Random) -> dict:
    """A /v1/meet request body from two distinct made-up origins."""
    a, b = rng.sample(MADE_UP_ORIGINS, 2)
    body: dict = {"a": {"lat": a[0], "lon": a[1]}, "b": {"lat": b[0], "lon": b[1]}, "where": {"mode": mode, "cat": "any"}}
    if mode == "area":
        c = rng.choice(MADE_UP_ORIGINS)
        body["where"]["area"] = {"lat": c[0], "lon": c[1], "radius_m": 1000}
    elif mode == "place":
        c = rng.choice(MADE_UP_ORIGINS)
        body["where"]["place_id"] = f"pin:{c[0]},{c[1]}"
    return body


def summarise(samples: list[dict]) -> dict:
    """samples: {"ms": float, "status": int|None}. p50/p95 over answered calls (200, 422...); None = transport error."""
    ms = [s["ms"] for s in samples]
    counts: dict[str, int] = {}
    for s in samples:
        k = "error" if s["status"] is None else str(s["status"])
        counts[k] = counts.get(k, 0) + 1
    n = len(samples)
    out = {"n": n, "status": counts, "n_503": counts.get("503", 0), "n_429": counts.get("429", 0), "n_errors": counts.get("error", 0)}
    if ms:
        ok = [s["ms"] for s in samples if s["status"] == 200]
        out.update(p50_ms=round(percentile(ms, 0.5), 1), p95_ms=round(percentile(ms, 0.95), 1), max_ms=round(max(ms), 1))
        if ok:
            out.update(p50_200_ms=round(percentile(ok, 0.5), 1), p95_200_ms=round(percentile(ok, 0.95), 1))
    out["share_503"] = round(counts.get("503", 0) / n, 3) if n else 0.0
    return out


async def call_meet(client: httpx.AsyncClient, base: str, body: dict) -> dict:
    t0 = time.perf_counter()
    try:
        r = await client.post(f"{base}/v1/meet", json=body)
        status = r.status_code
        ans = "suggestions" if status == 200 and r.json().get("suggestions") else None
    except Exception:
        status, ans = None, None
    return {"ms": (time.perf_counter() - t0) * 1000, "status": status, "suggestions": ans is not None}


async def open_loop(client: httpx.AsyncClient, base: str, rate_per_min: float, seconds: float, rng: random.Random,
                    modes: tuple[str, ...] = MODES) -> list[dict]:
    """Fire calls on a fixed schedule (not waiting for answers), rotating through the modes; wait for them all."""
    gap = 60.0 / rate_per_min
    total = max(1, int(seconds / gap))
    start = time.perf_counter()
    tasks = []
    for i in range(total):
        delay = start + i * gap - time.perf_counter()
        if delay > 0:
            await asyncio.sleep(delay)
        tasks.append(asyncio.create_task(call_meet(client, base, body_for(modes[i % len(modes)], rng))))
    return list(await asyncio.gather(*tasks))


async def steady(client, base, rate, minutes, rng) -> dict:
    res = await open_loop(client, base, rate, minutes * 60, rng)
    per_mode = {}
    for i, m in enumerate(MODES):
        per_mode[m] = summarise([s for j, s in enumerate(res) if j % len(MODES) == i])
    return {"rate_per_min": rate, "minutes": minutes, "all": summarise(res), "by_mode": per_mode,
            "with_suggestions": sum(s["suggestions"] for s in res)}


async def ramp(client, base, step_s, rng) -> dict:
    steps, last_ok, stopped_at = [], None, None
    for rate in RAMP_STEPS:
        res = await open_loop(client, base, rate, step_s, rng)
        summ = summarise(res)
        bad = summ.get("p95_ms", 1e9) > P95_LIMIT_MS or summ["share_503"] > BUSY_SHARE_LIMIT or summ["n_errors"] > 0
        steps.append({"rate_per_min": rate, "seconds": step_s, **summ, "over_limit": bad})
        print(f"ramp {rate}/min: n={summ['n']} p95={summ.get('p95_ms')} ms 503={summ['n_503']} over_limit={bad}", flush=True)
        if bad:
            stopped_at = rate
            break
        last_ok = rate
        await asyncio.sleep(2)
    return {"rule": f"stop at the first step with p95 > {P95_LIMIT_MS:.0f} ms or 503 share > {BUSY_SHARE_LIMIT:.0%} or any transport error",
            "steps": steps, "last_rate_below_limit_per_min": last_ok, "first_rate_over_limit_per_min": stopped_at}


async def _recv_until(ws, pred, timeout=20.0):
    end = time.perf_counter() + timeout
    while True:
        left = end - time.perf_counter()
        if left <= 0:
            return None
        msg = json.loads(await asyncio.wait_for(ws.recv(), left))
        if pred(msg):
            return msg


async def one_room(client: httpx.AsyncClient, base: str, a, b) -> tuple[float | None, str]:
    """Second origin sent -> first settled state (computing false, both origins set), in ms."""
    r = await client.post(f"{base}/api/rooms")
    if r.status_code != 200:
        return None, f"http_{r.status_code}"
    wsurl = base.replace("https://", "wss://").replace("http://", "ws://") + f"/ws/{r.json()['id']}"
    async with websockets.connect(wsurl) as wa, websockets.connect(wsurl) as wb:
        toks = []
        for w in (wa, wb):
            await w.send(json.dumps({"type": "join", "token": None}))
            toks.append((await _recv_until(w, lambda m: m.get("type") == "hello"))["token"])
        await wa.send(json.dumps({"type": "origin", "token": toks[0], "lat": a[0], "lon": a[1]}))
        await asyncio.sleep(1.5)  # let the first origin's debounce pass so only the second one is timed
        t0 = time.perf_counter()
        await wb.send(json.dumps({"type": "origin", "token": toks[1], "lat": b[0], "lon": b[1]}))
        msg = await _recv_until(wb, lambda m: m.get("type") == "state" and all(m["origins"].values()) and m["computing"] is False)
        dt = (time.perf_counter() - t0) * 1000
        if msg is None:
            return dt, "timeout"
        return dt, "suggestions" if msg["suggestions"] else (msg["error"] or {}).get("code", "empty")


async def room_series(client, base, n, rng) -> dict:
    ms, outcomes = [], {}
    for _ in range(n):
        a, b = rng.sample(MADE_UP_ORIGINS, 2)
        try:
            dt, kind = await one_room(client, base, a, b)
        except Exception as exc:
            dt, kind = None, f"exception:{type(exc).__name__}"
        outcomes[kind] = outcomes.get(kind, 0) + 1
        if dt is not None and kind in ("suggestions", "no_connection", "no_stop_nearby", "deadline_passed"):
            ms.append(dt)
        await asyncio.sleep(0.5)
    out = {"rooms": n, "outcomes": outcomes, "n_timed": len(ms)}
    if ms:
        out.update(p50_ms=round(percentile(ms, 0.5), 1), p95_ms=round(percentile(ms, 0.95), 1),
                   mean_ms=round(statistics.fmean(ms), 1), max_ms=round(max(ms), 1), all_ms=[round(x, 1) for x in ms])
    return out


async def rooms_with_and_without_load(client, base, n, load_rate, rng) -> dict:
    alone = await room_series(client, base, n, rng)
    stop = asyncio.Event()
    load_results: list[dict] = []

    async def load():
        gap = 60.0 / load_rate
        pending, i, start = [], 0, time.perf_counter()
        while not stop.is_set():
            pending.append(asyncio.create_task(call_meet(client, base, body_for(MODES[i % 3], rng))))
            i += 1
            delay = start + i * gap - time.perf_counter()
            if delay > 0:
                await asyncio.sleep(delay)
        load_results.extend(await asyncio.gather(*pending))

    bg = asyncio.create_task(load())
    await asyncio.sleep(2)
    try:
        loaded = await room_series(client, base, n, rng)
    finally:
        stop.set()
        await bg
    return {"load_rate_per_min": load_rate, "without_load": alone, "with_load": loaded, "background_calls": summarise(load_results),
            "timed": "second origin sent -> first settled state (computing false), so it includes the server's 1 s debounce"}


def _cache_headers(r: httpx.Response) -> dict:
    return {k: v for k, v in r.headers.items() if "cache" in k.lower() or k.lower().startswith("cf-")}


async def get_timed(client: httpx.AsyncClient, url: str, headers: dict | None = None) -> dict:
    t0 = time.perf_counter()
    async with client.stream("GET", url, headers=headers or {}) as r:
        body = await r.aread()
        ms = (time.perf_counter() - t0) * 1000
        return {"status": r.status_code, "ms": round(ms, 2), "body_bytes": len(body), "wire_bytes": r.num_bytes_downloaded,
                "content_encoding": r.headers.get("content-encoding"), "etag": r.headers.get("etag"), "headers": _cache_headers(r)}


async def cache_test(client, base, repeats) -> dict:
    r = await client.get(f"{base}/v1/lines", params={"q": "1"})
    lines = r.json() if r.status_code == 200 else []
    route = lines[0]["route_id"] if lines else None
    paths = {"stops": "/v1/stops", "metro": "/v1/metro"}
    if route:
        paths["line"] = f"/v1/lines/{route}"
    out = {}
    for name, path in paths.items():
        plain = [await get_timed(client, base + path) for _ in range(repeats)]
        etag = plain[0]["etag"]
        cond = [await get_timed(client, base + path, {"If-None-Match": etag}) for _ in range(repeats)] if etag else []
        out[name] = {
            "path": path if name != "line" else "/v1/lines/{route_id}",
            "without_if_none_match": {"first": plain[0], "repeat_ms": [x["ms"] for x in plain], "median_ms": round(statistics.median(x["ms"] for x in plain), 2)},
            "with_if_none_match": None if not cond else {"first": cond[0], "repeat_ms": [x["ms"] for x in cond], "median_ms": round(statistics.median(x["ms"] for x in cond), 2)},
        }
    return out


async def main_async(args: argparse.Namespace) -> dict:
    base = args.base.rstrip("/")
    rng = random.Random(SEED)
    limits = httpx.Limits(max_connections=600, max_keepalive_connections=100)
    async with httpx.AsyncClient(timeout=30, limits=limits) as client:
        health = (await client.get(f"{base}/v1/health")).json()
        t_start = time.time()
        # warm-up: the first call builds per-timetable caches; not counted
        for m in MODES:
            await call_meet(client, base, body_for(m, rng))
        res = {"label": args.label, "started": datetime.fromtimestamp(t_start, timezone.utc).isoformat(timespec="seconds"),
               "made_up_origins": len(MADE_UP_ORIGINS), "seed": SEED, "health_before": health}
        print("steady phase", flush=True)
        res["steady"] = await steady(client, base, args.rate, args.minutes, rng)
        print(json.dumps({m: {k: v for k, v in s.items() if k in ("p50_ms", "p95_ms", "n_503", "n_429")} for m, s in res["steady"]["by_mode"].items()}), flush=True)
        print("ramp", flush=True)
        res["ramp"] = await ramp(client, base, args.step_s, rng)
        await asyncio.sleep(5)  # let any ramp backlog drain
        print("rooms", flush=True)
        res["rooms"] = await rooms_with_and_without_load(client, base, args.rooms, args.load_rate, rng)
        print("cache", flush=True)
        res["cache"] = await cache_test(client, base, args.fetches)
        res["health_after"] = (await client.get(f"{base}/v1/health")).json()
        res["seconds"] = round(time.time() - t_start, 1)
    return res


def main(argv: list[str] | None = None) -> None:
    args = parse_args(argv)
    res = asyncio.run(main_async(args))
    OUT.mkdir(exist_ok=True)
    path = OUT / f"api-bench-{args.label}.json"
    path.write_text(json.dumps(res, indent=2) + "\n")
    print(f"wrote {path}")


if __name__ == "__main__":
    main()
