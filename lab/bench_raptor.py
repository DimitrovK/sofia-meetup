"""Time 50 random one-to-all RAPTOR queries on a built timetable.

uv run python -m lab.bench_raptor data/tt-20261228.pkl
"""
import random
import statistics
import sys
import time

from meetup.raptor import INF, earliest_arrival, latest_departure
from meetup.timetable import load

tt = load(sys.argv[1])
rng = random.Random(42)
boardable = [s for s, sp in enumerate(tt.stop_patterns) if sp]
earliest_arrival(tt, [(boardable[0], 0)], 8 * 3600)  # build the per-timetable cache
latest_departure(tt, [(boardable[0], 0)], 9 * 3600)

for name, fn in [("earliest_arrival", earliest_arrival), ("latest_departure", latest_departure)]:
    times, reached = [], []
    for _ in range(50):
        s = rng.choice(boardable)
        t = rng.randint(6 * 3600, 22 * 3600)
        t0 = time.perf_counter()
        r = fn(tt, [(s, 0)], t)
        times.append(time.perf_counter() - t0)
        reached.append(int((abs(r.best[boardable].astype("int64")) != INF).sum()))
    times.sort()
    print(f"{name}: median {statistics.median(times) * 1000:.0f} ms, p90 {times[44] * 1000:.0f} ms, "
          f"max {times[-1] * 1000:.0f} ms, median stops reached {statistics.median(reached):.0f}/{len(boardable)}")

# delays: zero delays must match; then a delay on every trip (-1..+10 min, constant along the trip)
s, t = boardable[100], 8 * 3600
plain = earliest_arrival(tt, [(s, 0)], t)
zero = earliest_arrival(tt, [(s, 0)], t, delays=lambda ti, pos: 0)
print(f"zero-delay callable identical={bool((plain.best == zero.best).all())}")
late = {ti: rng.randint(-60, 600) for ti in range(len(tt.trip_ids))}
delays = lambda ti, pos: late[ti]  # noqa: E731
for name, fn in [("earliest_arrival", earliest_arrival), ("latest_departure", latest_departure)]:
    t0 = time.perf_counter()
    fn(tt, [(s, 0)], t, delays=delays)
    first = time.perf_counter() - t0
    times = []
    for _ in range(50):
        q = rng.choice(boardable)
        t0 = time.perf_counter()
        fn(tt, [(q, 0)], rng.randint(6 * 3600, 22 * 3600), delays=delays)
        times.append(time.perf_counter() - t0)
    print(f"{name} with delays: first query (builds delayed view) {first * 1000:.0f} ms, "
          f"then median {statistics.median(times) * 1000:.0f} ms")

# mirror check: latest departure from random stops really reaches the target in time
bad = 0
for _ in range(100):
    target, deadline = rng.choice(boardable), rng.randint(8 * 3600, 20 * 3600)
    rev = latest_departure(tt, [(target, 0)], deadline)
    for s in rng.sample([x for x in boardable if rev.best[x] != -INF and x != target], 5):
        fwd = earliest_arrival(tt, [(s, 0)], int(rev.best[s]))
        bad += fwd.best[target] > deadline
print(f"mirror check: {bad} violations in 500 stop/target pairs")
