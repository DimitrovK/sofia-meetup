"""Router latency: local in-process pick_meeting, and a room over the deployed app.

uv run python -m lab.bench local
uv run python -m lab.bench remote     # reads the base URL from the untracked lab/deploy.local; never printed or stored
uv run python -m lab.bench resummarise results/bench-remote.json ...   # offline: recompute by_live_rooms
"""
from __future__ import annotations

import asyncio
import json
import random
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import httpx
import websockets

from lab.common import SEED, SERVICE_DATE, TT_PATH, OriginSampler, pctl
from meetup.fair import pick_meeting
from meetup.timetable import load

OUT = Path("results")
DEADLINE_HHMM = "09:30"  # deadline mode: leave at 08:00, meet by 09:30 (same case as lab/notes.md)


def stats_ms(xs: list[float]) -> dict:
    return {"n": len(xs), "p50_ms": round(pctl(xs, 50), 1), "p90_ms": round(pctl(xs, 90), 1), "p95_ms": round(pctl(xs, 95), 1),
            "min_ms": round(min(xs), 1), "max_ms": round(max(xs), 1)}


def _local_once(tt) -> dict:
    smp = OriginSampler(tt, random.Random(SEED))
    now = 8 * 3600
    out = {}
    for name, n, dl in (("no_deadline", 200, None), ("deadline", 50, 9 * 3600 + 1800)):
        ts, empty = [], 0
        for _ in range(n):
            a, b = smp.pair()
            t0 = time.perf_counter()
            r = pick_meeting(tt, a, b, now, deadline=dl)
            ts.append((time.perf_counter() - t0) * 1000)
            empty += not r
        out[name] = {"ms": ts, "empty": empty}
    return out


def bench_local(repeats: int = 3) -> dict:
    """The same 200 + 50 seeded calls, repeated; headline = all repeats pooled, per-run p50s kept (laptop load varies)."""
    tt = load(TT_PATH)
    assert str(tt.service_date) == SERVICE_DATE
    smp = OriginSampler(tt, random.Random(SEED))
    pick_meeting(tt, *smp.pair(), 8 * 3600)  # warm the per-timetable cache (not counted)
    pick_meeting(tt, *smp.pair(), 8 * 3600, deadline=9 * 3600 + 1800)
    runs = [_local_once(tt) for _ in range(repeats)]
    res = {}
    for name in ("no_deadline", "deadline"):
        pooled = [x for r in runs for x in r[name]["ms"]]
        res[name] = {**stats_ms(pooled), "empty_results": sum(r[name]["empty"] for r in runs),
                     "per_run_p50_ms": [round(pctl(r[name]["ms"], 50), 1) for r in runs],
                     "per_run_p95_ms": [round(pctl(r[name]["ms"], 95), 1) for r in runs]}
    return {"service_date": SERVICE_DATE, "seed": SEED, "depart": "08:00", "deadline_hhmm": DEADLINE_HHMM,
            "k": 3, "in_process": True, "single_thread": True, "repeats": repeats,
            "note": "same seeded 200 (no deadline) / 50 (deadline) origin pairs per repeat; n is pooled over repeats", **res}


def _base_url() -> str:
    # lab/deploy.local: whitespace-separated, URL is the second field. Never print or persist it.
    return Path("lab/deploy.local").read_text().split()[1].strip().rstrip("/")


async def _recv_until(ws, pred, timeout=20.0):
    end = time.perf_counter() + timeout
    while True:
        left = end - time.perf_counter()
        if left <= 0:
            return None
        msg = json.loads(await asyncio.wait_for(ws.recv(), left))
        if pred(msg):
            return msg


async def _health(client: httpx.AsyncClient, base: str) -> dict:
    try:
        r = await client.get(f"{base}/api/health")
        return r.json() if r.status_code == 200 else {}
    except Exception:
        return {}


async def one_room(client: httpx.AsyncClient, base: str, a, b) -> tuple[float, str]:
    r = await client.post(f"{base}/api/rooms")
    if r.status_code != 200:
        return float("nan"), f"http_{r.status_code}"
    room = r.json()["id"]
    wsurl = base.replace("https://", "wss://").replace("http://", "ws://") + f"/ws/{room}"
    async with websockets.connect(wsurl) as wa, websockets.connect(wsurl) as wb:
        toks = []
        for w in (wa, wb):
            await w.send(json.dumps({"type": "join", "token": None}))
            hello = await _recv_until(w, lambda m: m.get("type") == "hello")
            toks.append(hello["token"])
        await wa.send(json.dumps({"type": "origin", "token": toks[0], "lat": a[0], "lon": a[1]}))
        await asyncio.sleep(0.2)
        t0 = time.perf_counter()
        await wb.send(json.dumps({"type": "origin", "token": toks[1], "lat": b[0], "lon": b[1]}))
        done = lambda m: (m.get("type") == "state" and all(m["origins"].values())  # noqa: E731
                          and (m["suggestions"] or m["error"]))
        msg = await _recv_until(wb, done)
        dt = (time.perf_counter() - t0) * 1000
        if msg is None:
            return dt, "timeout"
        return dt, "suggestions" if msg["suggestions"] else msg["error"]["code"]


def refresh_observation(samples: list[dict], slow_ms: float = 3000) -> dict:
    """Do slow samples line up with a live-feed refresh? Observation only, no causal claim.

    A sample is 'refresh_during' when /api/health rt_age_s dropped between the request before and after it
    (the feed timestamp changed). phase_s = (sample wall time - first sample wall time) mod 30.
    """
    ok = [s for s in samples if s["ms"] is not None and s.get("outcome") == "suggestions"]
    for s in ok:
        s["phase_s"] = round((s["t_epoch"] - ok[0]["t_epoch"]) % 30, 1)
        b, a = s.get("rt_age_before"), s.get("rt_age_after")
        s["refresh_during"] = None if b is None or a is None else a < b
    slow = [s for s in ok if s["ms"] > slow_ms]
    known = [s for s in ok if s["refresh_during"] is not None]

    def share(xs):
        return None if not xs else round(sum(1 for x in xs if x["refresh_during"]) / len(xs), 3)

    return {
        "slow_threshold_ms": slow_ms, "slow_samples": len(slow),
        "share_refresh_during_among_all": share(known),
        "share_refresh_during_among_slow": share([s for s in slow if s["refresh_during"] is not None]),
        "slow_phase_s_mod_30": sorted(s["phase_s"] for s in slow),
        "wording": "observation, not proof of cause",
    }


ANSWERS = ("suggestions", "no_connection", "no_stop_nearby", "deadline_passed")  # settled states: valid answers


def by_rooms(samples: list[dict]) -> dict:
    """Latency vs number of rooms alive on the server when the sample started (/api/health 'rooms').

    no_connection ("no route within 2 h") is a valid answer, not a failure; "failed" counts only HTTP errors,
    exceptions and timeouts. median_ms / max_ms are over samples with suggestions, answered_* over every answer.
    """
    out = {}
    for name, lo, hi in (("0-9 rooms", 0, 10), ("10-29 rooms", 10, 30), ("30+ rooms", 30, 10**9)):
        grp = [s for s in samples if s.get("rooms_before") is not None and lo <= s["rooms_before"] < hi]
        ok = [s["ms"] for s in grp if s["outcome"] == "suggestions" and s["ms"] is not None]
        answered = [s["ms"] for s in grp if s["outcome"] in ANSWERS and s["ms"] is not None]
        out[name] = {"samples": len(grp), "with_suggestions": len(ok),
                     "no_connection": sum(1 for s in grp if s["outcome"] == "no_connection"),
                     "failed": sum(1 for s in grp if s["outcome"] not in ANSWERS),
                     "median_ms": None if not ok else round(pctl(ok, 50), 1),
                     "max_ms": None if not ok else round(max(ok), 1),
                     "answered": len(answered),
                     "answered_median_ms": None if not answered else round(pctl(answered, 50), 1),
                     "answered_max_ms": None if not answered else round(max(answered), 1)}
    return out


async def bench_remote(n: int = 100) -> dict:
    tt = load(TT_PATH)  # only to sample plausible Sofia origins; the deployed app has its own timetable
    smp = OriginSampler(tt, random.Random(SEED))
    base = _base_url()
    samples, outcomes = [], {}
    async with httpx.AsyncClient(timeout=15) as client:
        for _ in range(n):
            a, b = smp.pair()
            before = await _health(client, base)
            t_epoch = time.time()
            try:
                dt, kind = await one_room(client, base, a, b)
            except Exception as exc:
                dt, kind = None, f"exception:{type(exc).__name__}"
            if dt is not None and dt != dt:  # nan: the room could not be created
                dt = None
            after = await _health(client, base)
            outcomes[kind] = outcomes.get(kind, 0) + 1
            samples.append({"t_wall": datetime.fromtimestamp(t_epoch, timezone.utc).isoformat(timespec="milliseconds"),
                            "t_epoch": round(t_epoch, 3), "ms": None if dt is None else round(dt, 1), "outcome": kind,
                            "rt_age_before": before.get("rt_age_s"), "rt_age_after": after.get("rt_age_s"),
                            "rooms_before": before.get("rooms")})
            await asyncio.sleep(1.0)
    ts = [s["ms"] for s in samples if s["ms"] is not None and s["outcome"] in ANSWERS]
    return {
        "rooms": n, "seed": SEED, "outcomes": outcomes, "timed": stats_ms(ts) if ts else None,
        "over_3s": f"{sum(x > 3000 for x in ts)} of {len(ts)}", "over_4s": f"{sum(x > 4000 for x in ts)} of {len(ts)}",
        "live_refresh_observation": refresh_observation(samples), "by_live_rooms": by_rooms(samples), "samples": samples,
        "note": "raw client-observed ms from sending the second origin to the first settled state with suggestions or an error; "
                "includes the server's 1 s debounce, internet RTT from the laptop, and TLS-terminating ingress; nothing subtracted. "
                "Rooms run sequentially with a 1 s pause. Deployed app: apps-s-1vcpu-1gb-fixed, fra, live clock and its own service date "
                "(2026-12-26, a holiday timetable), so not the weekday cases measured locally.",
    }


def resummarise(path: Path) -> dict:
    """Recompute by_live_rooms from the stored raw samples (offline; nothing else in the file changes)."""
    res = json.loads(path.read_text())
    res["by_live_rooms"] = by_rooms(res["samples"])
    path.write_text(json.dumps(res, indent=2) + "\n")
    return res["by_live_rooms"]


def main() -> None:
    which = sys.argv[1] if len(sys.argv) > 1 else "local"
    OUT.mkdir(exist_ok=True)
    if which == "resummarise":  # uv run python -m lab.bench resummarise results/bench-remote*.json
        for f in sys.argv[2:]:
            print(f, json.dumps(resummarise(Path(f)), indent=2))
        return
    if which == "local":
        res = bench_local()
        (OUT / "bench-local.json").write_text(json.dumps(res, indent=2) + "\n")
    else:
        res = asyncio.run(bench_remote())
        (OUT / "bench-remote.json").write_text(json.dumps(res, indent=2) + "\n")
    print(json.dumps(res, indent=2))


if __name__ == "__main__":
    main()
