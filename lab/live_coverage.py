"""How much of the schedule does the Sofia GTFS-RT feed actually cover, per mode?

uv run python -m lab.live_coverage --minutes 240 --every 60 --tt data/tt-20261228.pkl --out results/live-20261228.jsonl

Each poll fetches trip-updates / vehicle-positions / alerts directly from the public feed (meetup.live.LiveFeed) and
appends ONE JSON line: per mode (tram 0, bus 3, trolleybus 11, metro 1) the number of scheduled trips active now
(first departure <= now <= last arrival), how many have a trip update, how many vehicles report, and the delay at each
active trip's next stop (p10/p50/p90 seconds, share > 2 min late, share > 1 min early). Fetch errors never stop the run.
The timetable's service date must be the day you run it (the feed carries today's trips).
"""
from __future__ import annotations

import argparse
import asyncio
import json
import time
from datetime import datetime, timezone
from pathlib import Path

from lab.common import pctl
from meetup.live import LiveFeed, service_midnight_epoch
from meetup.timetable import Timetable, load

MODES = {0: "tram", 3: "bus", 11: "trolleybus", 1: "metro"}
LATE_S, EARLY_S = 120, -60


def mode_name(route_type: int | None) -> str:
    return MODES.get(route_type, "other") if route_type is not None else "unknown"


def active_trips(tt: Timetable, now_s: int) -> dict[str, list[tuple[int, int, int]]]:
    """mode -> [(trip_idx, pattern_idx, row)] for trips with first dep <= now_s <= last arr."""
    out: dict[str, list[tuple[int, int, int]]] = {}
    for pi, p in enumerate(tt.patterns):
        if len(p.trips) == 0:
            continue
        mode = mode_name(tt.routes[p.route_id].type if p.route_id in tt.routes else None)
        first, last = p.dep[:, 0], p.arr[:, -1]
        for row in ((first <= now_s) & (last >= now_s)).nonzero()[0].tolist():
            out.setdefault(mode, []).append((int(p.trips[row]), pi, row))
    return out


def next_stop_delay(tt: Timetable, snap, ti: int, pi: int, row: int, now_s: int) -> int | None:
    """Delay (s) at the first stop the trip has not yet reached (predicted arrival >= now); None if it has none left."""
    p = tt.patterns[pi]
    for k in range(len(p.stops)):
        d = snap(ti, k)
        if int(p.arr[row, k]) + d >= now_s:
            return int(d)
    return None


def delay_summary(delays: list[int]) -> dict:
    n = len(delays)
    return {
        "n": n,
        "p10_s": pctl(delays, 10), "p50_s": pctl(delays, 50), "p90_s": pctl(delays, 90),
        "share_late_gt_2min": None if n == 0 else sum(d > LATE_S for d in delays) / n,
        "share_early_gt_1min": None if n == 0 else sum(d < EARLY_S for d in delays) / n,
    }


def usable_polls(records: list[dict]) -> list[dict]:
    """Polls to aggregate across a run: parsed fine and no fetch error in that poll (a failed fetch leaves stale state)."""
    return [r for r in records if "modes" in r and not r.get("error") and r.get("fetch_errors_this_poll", 0) == 0]


def aggregate(tt: Timetable, snap, vehicles: list[dict], now_s: int) -> dict:
    """Per-mode coverage for one poll. ``snap`` is a DelaySnapshot (or None before the first good fetch)."""
    act = active_trips(tt, now_s)
    veh: dict[str, int] = {}
    for v in vehicles:
        m = mode_name(v.get("type"))
        veh[m] = veh.get(m, 0) + 1
    out = {}
    for mode in [*MODES.values(), "other", "unknown"]:
        trips = act.get(mode, [])
        upd = [t for t in trips if snap is not None and t[0] in snap]
        delays = [d for t in upd if (d := next_stop_delay(tt, snap, *t, now_s)) is not None]
        if not trips and mode not in veh and mode in ("other", "unknown"):
            continue
        out[mode] = {
            "active_trips": len(trips), "with_updates": len(upd),
            "share_with_updates": None if not trips else len(upd) / len(trips),
            "vehicles": veh.get(mode, 0), "next_stop_delay": delay_summary(delays),
        }
    return out


async def run(tt_path: str, minutes: float, every: float, out: Path) -> None:
    if out.exists():
        raise SystemExit(f"refusing to append to existing {out}: pick a new --out (one file per run)")
    tt = load(Path(tt_path))
    midnight = service_midnight_epoch(tt)
    feed = LiveFeed(tt)
    out.parent.mkdir(parents=True, exist_ok=True)
    n_polls = max(1, int(minutes * 60 // every) + 1)
    t_start = time.monotonic()
    run_id = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    for i in range(n_polls):
        t_poll = time.time()
        rec: dict = {"run_id": run_id, "poll": i, "ts": datetime.fromtimestamp(t_poll, timezone.utc).isoformat(timespec="seconds"),
                     "service_date": str(tt.service_date), "now_s": int(t_poll - midnight)}
        try:
            err0 = feed.stats()["fetch_errors"]
            await feed.refresh()
            st = feed.stats()
            rec.update(
                fetch_errors_this_poll=st["fetch_errors"] - err0, rt_age_s=st["rt_age_s"],
                trips_with_updates_total=st["trips_with_updates"], unknown_trip_ids=st["unknown_trip_ids"],
                vehicles_total=len(feed.vehicles()), metro_updates=st["metro_updates"],
                modes=aggregate(tt, feed.delays_fn, feed.vehicles(), rec["now_s"]),
            )
        except Exception as exc:  # unattended run: record and carry on
            rec["error"] = type(exc).__name__
        with out.open("a") as f:
            f.write(json.dumps(rec) + "\n")
        if i < n_polls - 1:
            await asyncio.sleep(max(0.0, t_start + (i + 1) * every - time.monotonic()))
    await feed.aclose()


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--minutes", type=float, default=240)
    ap.add_argument("--every", type=float, default=60)
    ap.add_argument("--tt", required=True)
    ap.add_argument("--out", required=True)
    a = ap.parse_args()
    asyncio.run(run(a.tt, a.minutes, a.every, Path(a.out)))


if __name__ == "__main__":
    main()
