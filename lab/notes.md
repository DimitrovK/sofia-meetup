# Lab notes

## Task 1: timetable build (real feed, static-20261226.zip, 22 MB)

Command: `uv run python -m meetup.build --date <date> --out data/ --zip data/static-20261226.zip`
(Apple silicon laptop, CPython 3.14 via uv; tracemalloc on, which slows the build somewhat.)

| service date | stops | trips | patterns | footpaths | build time | tracemalloc peak | pickle |
|---|---|---|---|---|---|---|---|
| 2026-12-28 (Mon) | 4,800 | 10,391 (145 are `@prev` overlap) | 444 | 143,158 | 9.5 s | 57 MB | 4.0 MB |
| 2027-01-05 (Tue) | 4,800 | 16,441 | 499 | 143,158 | 10.3 s | 82 MB | 5.4 MB |

- 50 metro stations (parent stations of route_type 1 patterns); shapes for M1..M4 have 727 / 218 / 799 / 995 points.
- The feed's 42,163 trips are spread over day types: only ~10.2k trips are active on 2026-12-28 and ~16.3k on a normal
  weekday (calendar_dates.txt only, ~950-1,400 service_ids per date). The ">30,000 trips" expectation in the brief
  is the whole-feed total, not one service day.
- Footpath count equals the transfers.txt row count (143,158 rows, no duplicates); parent-station 60 s links add nothing on the real feed.

## Task 3: RAPTOR (`meetup/raptor.py`)

Command: `uv run python -m lab.bench_raptor data/tt-<date>.pkl` (50 random one-to-all queries, seed 42, random
boardable stop, departure/deadline uniform 06:00-22:00, max_rounds=5, walk 0; same laptop, CPython 3.14).

| service date | earliest_arrival median / p90 / max | latest_departure median / p90 / max | stops reached (median) |
|---|---|---|---|
| 2026-12-28 (Mon) | 10 / 11 / 24 ms | 14 / 16 / 18 ms | 3,195 / 3,198 boardable |
| 2027-01-05 (Tue) | 12 / 14 / 17 ms | 16 / 19 / 23 ms | 3,243 / 3,245 boardable |

- First query on a freshly loaded timetable is ~21 ms forward / ~27 ms reverse: it builds a per-timetable cache of
  the patterns as Python lists (and the mirrored, inverted-footpath copy for the reverse search).
- Delays (fix round 1): a `delays` callable now builds a delayed copy of the timetable (shifts clamped to +-1 h,
  patterns re-split so trips never overtake) memoised per delays object (last 2 kept), then runs the ordinary
  search. The earlier "board the first-leaving trip" windowed scan missed trips that leave later but arrive
  earlier (reviewer repro on the mini fixture). With every trip delayed -1..+10 min (constant along the trip):
  the first query that builds the view costs 65 ms forward / 27 ms more for the reverse copy on 2026-12-28 (105 / 53 ms on
  2027-01-05), and the queries after that have a median of 10 ms forward / 16 ms reverse (12 / 18 ms). Building the view is about 47 ms on
  2026-12-28; 444 patterns stay 444 (Sofia headways exceed the delay spread, so nothing overtakes).
  `delays=lambda t, p: 0` gives bit-identical labels to no delays.
- Mirror check: for 100 random (target, deadline) pairs x 5 stops, leaving at `latest_departure` and running
  `earliest_arrival` always made the deadline (0 / 500 violations on both dates).
- Bug found by that check on the real feed (not by the mini fixture): with "one footpath after each ride, no
  chaining", pruning ride arrivals against the overall best label is wrong. A stop reached early on foot can't walk
  on, so it must not hide a later ride arrival that a footpath needs. Fix: keep a second label per stop (best ride
  arrival) for footpath relaxation; boarding still uses the overall best. Randomized brute-force tests on synthetic
  timetables (300 seeds) now cover it.

## Fair meeting stop (Task 4) smoke check

Real feed 2026-12-28, one origin in Lyulin and one in Mladost, now = 08:00, k = 3, warm caches:

| Mode | Top 3 (meet_at, leave a / leave b) | Time |
|---|---|---|
| no deadline | Serdica 08:24 (08:05 / 08:02); Opalchenska 08:25 (08:05 / 08:02); Opalchenska metro station 08:25 (08:05 / 08:02) | 59 ms |
| deadline 09:30 | Serdica 09:30 (09:08 / 09:04); SU Sv. Kliment Ohridski 09:30 (09:08 / 09:04); Serdica metro station 09:30 (09:08 / 09:04) | 459 ms (30 reverse searches) |

Worst/total in no-deadline mode: 24/48 min, 25/48, 25/48. Both lines meet at Serdica; the Opalchenska entries are distinct parent stations (two stations share a name root).

Fix round 1 (2 h horizon, leave_at >= now, 300 m separation) re-run, same inputs:
- no deadline (88 ms): Serdica 08:24 (08:05 / 08:02), Opalchenska 08:25 (08:05 / 08:02), SU Sv. Kliment Ohridski 08:27 (08:05 / 08:02)
- deadline 09:30 (600 ms): Serdica, SU Sv. Kliment Ohridski, Opalchenska (all meet 09:30, leave 09:08 / 09:04)

## Task 9: container and private App Platform run

- Local image (`docker build --platform linux/amd64`, Docker Desktop on Apple silicon, emulated): 45 s total, of which the
  build-time timetable step is 32 s (30 s build + feed download; tracemalloc peak 55 MB, pickle 4.0 MB).
  Running container: 115 MiB resident right after start-up and a handful of requests (`docker stats`).
- DOCR registry `sofia-meetup-lab` (Starter, fra1); image pushed as `sofia-meetup:6d0719f` in 7 s.
- App `sofia-meetup-lab`, `apps-s-1vcpu-1gb-fixed`, fra, spec in `lab/app-docr.yaml`
  (ingress URL kept only in the untracked `lab/deploy.local`).
- `doctl apps create --wait`: ACTIVE in 31 s (image pull + deploy; the "build" step is 0.2 s because the image is prebuilt;
  deploy step 18 s). Container logs: timetable loaded from the baked pickle at start-up, uvicorn up 0.15 s later, first live refresh
  within 1 s (810 trips updated, 372 vehicles).
- First requests through the default ingress from the laptop (single curl each, includes TLS): health 105 ms, metro 125 ms
  (114 KB), stops 402 ms (539 KB, 3,148 stops), vehicles 244 ms (57 KB), departures n=3 183 ms. All 200.
- Instance memory: not exposed through `doctl apps`; Insights in the control panel or the monitoring API is needed (left for Task 10).

## Measurements (2026-12-26)

Laptop (Apple silicon, 10 cores), CPython 3.12.14 via uv (`.python-version` pins 3.12, added with Task 9). The Task 1 and Task 3 sections above say
"CPython 3.14": that was written before the pin and I could not re-verify it, so treat those two version labels as unconfirmed.
Scripts: `lab/fairness.py`, `lab/bench.py`, `lab/live_coverage.py`, `lab/charts.py`; helpers in `lab/common.py`.

**Sample (applies to every fairness figure):** random served points in the metro bbox + 3 km, not population- or trip-weighted; 999 records from 500 pairs
at two departure times (not independent). 266 sampled points were rejected for having no stop within 800 m.

**Fairness study** (`results/fairness.jsonl`, `results/fairness-summary.json`; 31.9 s on 8 worker processes). Service date 2027-01-05 (Tuesday), seed 1226,
depart 08:00 and 18:00, no deadline, meeting within 2 h. 1,000 records, 1 with no suggestion (pair 366 at 18:00, 14.8 km apart), 999 analysed.
Gain = a rule's worst trip minus the fairest place's worst trip: how much shorter the longer of the two trips is. Every rule's place is scored at its best platform.
Rules: naive = stop nearest the geographic midpoint; metro = metro station nearest the midpoint that both can reach; near = reachable place with the lowest worst trip
within 500 m of the midpoint (1 km if none); serdica = always Serdica (parent place 828, M1/M4 in this feed; M2 is at "Serdica II"). "Best simple rule" = the lowest of metro / near / serdica per record
(978 records, the other 21 have no candidate from any of the three rules).

| versus | records | fairest shortens the longer trip by > 2 min | median gain | p90 gain |
|---|---|---|---|---|
| best simple rule (per record) | 978 | 74.1 % | 4.8 min | 14.8 min |
| metro station near midpoint | 973 | 90.1 % | 9.2 min | 24.0 min |
| best stop within 500 m (1 km) of midpoint | 963 | 81.3 % | 7.7 min | 22.3 min |
| always Serdica | 973 | 95.9 % | 12.3 min | 27.6 min |
| naive nearest stop to midpoint | 999 | 94.2 % | 12.0 min | 28.8 min |

Which rule was best per record: near 398, metro 294, serdica 286. The fairest place is a metro station in 32.6 % of records; the median fairest worst trip is 31.7 min.
By departure (best simple rule): 08:00 median 4.95 min, 73.8 % over 2 min; 18:00 4.78 min, 74.4 %.
By origin distance (best simple rule; n = records in the band, same sample caveat):

| distance | n | > 2 min | median gain | p90 gain | fairest is metro |
|---|---|---|---|---|---|
| < 2 km | 26 | 7.7 % | 0.0 min | 1.5 min | 0 % |
| 2-5 km | 174 | 63.6 % | 3.8 min | 12.3 min | 12.6 % |
| 5-10 km | 380 | 78.3 % | 4.8 min | 12.9 min | 31.3 % |
| > 10 km | 419 | 79.0 % | 5.6 min | 16.7 min | 44.2 % |

Gain is never negative (0 negatives in every column): that is by construction, because the fairest place is the minimum worst trip over all reachable places, so
it is not evidence of anything. The meaningful numbers are the size of the gain and how it changes with distance. The per-band figures for each rule separately are in `results/fairness-summary.json`.
The ones for close origins (< 2 km) rest on 26 records.

**Router latency** (`results/bench-local.json`, `results/bench-remote.json`). Local, in-process, one thread, 2027-01-05, depart 08:00, seed 1226, k = 3; the same seeded calls run
3 times and pooled (laptop load moves the numbers): no deadline, 600 calls, p50 74.5 ms, p90 82.3 ms, p95 86.0 ms (per-run p50s 73.8 / 75.2 / 74.6); with a 09:30 deadline, 150 calls,
p50 450.2 ms, p90 491.5 ms, p95 514.4 ms. Earlier single runs on this laptop gave 75-114 ms (no deadline) and 450-610 ms (deadline) while other work was running.

Remote (100 rooms, two WebSocket clients each, sequential, 1 s pause, from the laptop to the private App Platform deployment, `apps-s-1vcpu-1gb-fixed`, live clock 2026-12-26 holiday timetable, started with 0 rooms
alive): only 58 of 100 rooms produced suggestions; 30 room-creation calls got HTTP 504 and 12 timed out (nothing is hidden in the percentiles: they are failures, not samples). Of the 58: p50 1,412 ms, p90 2,088 ms, max 16,657 ms; 4 of 58 over 3 s, 3 of 58 over 4 s
(raw, the server's 1 s debounce included). The first 31 samples all succeeded; the first failure was sample 32, and 27 of the 58 successes came after it.
Per live-room count (`/api/health` "rooms" before each sample, `by_live_rooms`): 0-9 rooms 10 of 10 answered (median 1,377 ms); 10-29 rooms 20 of 20 (median 1,441 ms, max 13,808 ms); 30+ rooms 27 of 39 answered (12 failed; median 1,414 ms).
Observation, not proof: the server recomputes every room that has both origins on each live-feed refresh and once a minute until the room's one-hour TTL (see `maintenance` in `meetup/app.py`), so benchmark rooms pile up on a
shared 1 vCPU instance, and the first >3 s samples appeared with 19-39 rooms alive and the failures with 30 or more. A previous 100-room attempt (not kept: it started with 70 rooms left over from earlier runs) failed on 69 of 100. Whether the slow samples line up with the feed refresh itself is unclear: of 4 slow samples
(> 3 s) 1 had a refresh during it (25 %) against 22.2 % of all samples (`live_refresh_observation`), phases mod 30 s 23.5-28.5 s; too few to say anything. The 1,3xx ms floor is the 1 s debounce plus about 0.3-0.4 s of network and compute.
So the number the article should quote is "about 1.4 s typical including a 1 s debounce on a 1 vCPU instance, degrading under many live rooms", not a tail percentile.
(Superseded by the re-run after the fix, next section. That run's file is kept as `results/bench-remote-before-fix.json`.)

**Remote bench after the watched-room fix (caa564f)** (`results/bench-remote.json` after, `results/bench-remote-before-fix.json` before; same script, seed,
100 rooms, deployment size and holiday service date; chart `charts/bench-remote-before-after.png`).

What changed in the app (commits 6cf1be3 and caa564f): only rooms with at least one open WebSocket recompute on a live-feed refresh or the once-a-minute tick;
an unwatched room is marked stale and recomputes on its next join. Compute is serialised: one `pick_meeting`/`plans_to` thread at a time on the 1 vCPU
instance. A room queued for the compute permit keeps its place across new feed snapshots instead of being cancelled and re-queued, and reads its state and
the snapshot only once it holds the permit.

| run | answered | of which suggestions / no_connection | HTTP 504 | timeouts | p50 | p90 | max | over 3 s | live rooms during the run |
|---|---|---|---|---|---|---|---|---|---|
| before | 58 of 100 | 58 / 0 | 30 | 12 | 1,412 ms | 2,088 ms | 16,657 ms | 4 of 58 | 0 to 69 (31 samples have no count) |
| after | 100 of 100 | 91 / 9 | 0 | 0 | 1,303 ms | 1,632 ms | 1,925 ms | 0 of 100 | 0 to 99 |

The 9 no_connection answers in the after run are valid "no route within 2 h" answers late on a holiday evening (the run started 20:15 Sofia time), not
failures; the before run was in the afternoon (16:04 Sofia). Percentiles for the after run cover all 100 answers; before, only the 58 that answered.
By live rooms (`by_live_rooms`, re-summarised offline from the stored samples with `uv run python -m lab.bench resummarise`, which now separates
no_connection from failed): after, 0-9 rooms 10 answered (2 no_connection, median 1,334 ms with suggestions), 10-29 rooms 20 (2, 1,314 ms),
30+ rooms 70 (5, 1,306 ms, max 1,925 ms), 0 failed in every band. Before: 30+ rooms 27 of 39 answered, 12 failed; the 30 HTTP 504 samples have no
room count because `/api/health` failed too. Latency no longer grows with the number of live rooms, because idle benchmark rooms no longer recompute.
The article number: about 1.3 s typical, 1.6 s p90, under 2 s worst, including the 1 s debounce, with up to 99 live rooms.

**Live coverage, holiday service, 26 Dec 2026** (afternoon smoke: `results/live-smoke-20261226.jsonl`, 11 polls from ~12:36 UTC, 60 s apart, direct from the public feed,
0 fetch errors; produced before the `run_id` field and the refuse-to-append check existed): median share of active trips with an update: tram 100 % (about 72 active, 77 vehicles), trolleybus 100 % (about 72 active), bus 99 % (about 208 active, 215 vehicles);
metro 0 updates and 0 vehicles for about 21 active trips. Delay at the next stop (median over polls): tram p50 8 s / p90 132 s, bus 30 s / 183 s, trolleybus 48 s / 177 s;
share more than 2 min late 12 % / 20 % / 22 %, more than 1 min early 0 % / 0.9 % / 0 %. The weekday run (`--minutes 240 --every 60`, one new `--out` file per run) is still to do; the charts and `usable_polls` skip polls with fetch errors.

Charts (dpi 200, `uv run --with matplotlib python -m lab.charts`): `charts/fairness-gain-hist.png`, `charts/fairness-gain-by-distance.png`, `charts/fairness-distance-vs-worst.png`,
`charts/bench-local-vs-remote.png`, `charts/bench-remote-before-after.png`, `charts/live-holiday.png` (holiday service, 26 Dec 2026: afternoon smoke plus
the evening run `results/live-20261226-evening.jsonl`).

**Evening run** (`results/live-20261226-evening.jsonl`, 181 polls 18:14–21:14 UTC = 20:14–23:14 Sofia, 0 fetch errors, 0 unknown IDs, rt_age at most 1 s, vehicles 321 → 194): share of active trips with an update over all polls: tram 99.6 % (35–68 active), bus 98.6 % (107–178), trolleybus 99.7 % (35–65), worst single poll 95.5 %; metro 0 of 15–26 active. Next-stop delay (median over polls): tram p50 3 s / p90 162 s, bus 35 s / 168 s, trolleybus 46 s / 211 s; more than 2 min late 17 % / 18 % / 26 %, more than 1 min early about 2 % in each mode.
