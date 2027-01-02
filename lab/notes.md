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

## Fairness on real venues (v2 places, 2026-12-27)

Script `lab/fairness_places.py` (`uv run python -m lab.fairness_places`), results `results/fairness-places.jsonl` (2,500 records: one per pair x time x variant)
and `results/fairness-places-summary.json`; charts `charts/fairness-places-rules.png`, `charts/fairness-places-centre-hist.png`,
`charts/fairness-places-ringmall.png`. 108 s on 8 worker processes (the laptop was heavily loaded by other work, load average about 40).

**Sample: identical to v1** (same `OriginSampler`, seed 1226, metro bbox + 3 km, 500 pairs, 266 rejected points, depart 08:00 and 18:00, service date
2027-01-05 Tuesday, k = 3, meeting within 2 h). Same caveat: random served points, not population- or trip-weighted, and the two departures reuse the pairs
(not independent). Venues: the committed OSM snapshot, category "any" as the app offers it (`venue_mask("any")`: coffee/food/drinks/shisha with a boardable
stop within 500 m): 2,902 venues, 845 of them within 1,200 m of Serdica. Shisha has only 9 venues in the snapshot, so it is not measured separately.

**How rules are scored.** Every rule's venue is scored with the engine's own door-to-door arrival (`meetup.fair._unit_arrivals` over the same two forward
searches `pick_meeting` runs): arrival = min(direct walk if <= 1.3 km, earliest arrival at an access stop within 500 m + the walk to the door). worst =
max(arrA, arrB) - depart, total = sum of both trips, gain = rule worst - fairest worst (how much shorter the longer trip is). Cross-check: for the first 20 pairs
every rule venue was re-scored through `plans_to`: 140 venues in 38 records, 0 mismatches. In all 995 Anywhere and 973 Centre records the app's top
suggestion is the minimum worst over all reachable venues, so **gains cannot be negative by construction** (0 negatives in every column); the meaningful
numbers are the size of the gain and how often it is more than 2 min.

**(a) Anywhere, any venue** (995 of 1,000 records have a suggestion; none for pair 366 at 18:00 as in v1, and pairs 4 and 275 at both times, where
only stations far out are reachable within 2 h and no venue is). Rules: midpoint = venue nearest the geographic midpoint among venues both can reach;
near = reachable venue with the lowest (worst, total) within 500 m of the midpoint (1 km if none); metro = metro station nearest the midpoint that has a
reachable venue within 300 m, then the venue nearest that station; serdica = fixed venue nearest Serdica metro ("Golden dragon", 57 m from the station).
Best simple rule = the lowest of near / metro / serdica per record (like v1; midpoint is the analogue of v1's naive rule and kept as its own column).

| versus | records | fairest shortens the longer trip by > 2 min | median gain | p90 gain | same venue (gain 0) |
|---|---|---|---|---|---|
| best simple rule (per record) | 977 | 73.8 % | 4.8 min | 15.0 min | 10.7 % |
| best venue within 500 m (1 km) of midpoint | 891 | 83.3 % | 7.5 min | 20.5 min | 7.4 % |
| venue at the metro station nearest the midpoint | 973 | 88.4 % | 8.8 min | 22.2 min | 4.0 % |
| venue nearest the midpoint | 995 | 92.3 % | 11.1 min | 26.0 min | 4.0 % |
| venue next to Serdica | 973 | 94.1 % | 11.1 min | 24.6 min | 1.5 % |

Best rule per record: serdica 339, near 322, metro 316. The near rule has fewer records than in v1 (891 vs 963 on stops) because venues are sparser than
stops: on the outskirts there is often no venue within 1 km of the midpoint. Median fairest worst trip 32.7 min (v1, stops: 31.7). The fairest venue is food
in 724 records, coffee 223, drinks 47, shisha 1; it lies inside the 1.2 km centre circle in 14.7 %; one of the two plans is a direct walk in 57.
By departure (best rule): 08:00 n = 498, median 4.8 min, 74.6 % over 2 min; 18:00 n = 497, 4.7 min, 73.0 %.

| distance | n | > 2 min | median gain | p90 gain |
|---|---|---|---|---|
| < 2 km | 26 | 26.9 % | 0.0 min | 13.8 min |
| 2-5 km | 174 | 68.6 % | 4.3 min | 15.7 min |
| 5-10 km | 380 | 75.1 % | 4.6 min | 13.4 min |
| > 10 km | 415 | 77.8 % | 5.4 min | 17.0 min |

So the headline from v1 holds on real venues: against the best of three simple rules the fairest venue shortens the longer trip by a median 4.8 min
(v1 on stops: 4.8 min, 74.1 % over 2 min). The < 2 km band again rests on 26 records.

Meeting at a venue instead of a platform costs little: the fairest venue's worst trip minus the fairest station's (same pair, same engine run) has median
+0.85 min, p10 +0.02, p90 +3.05 (995 records). In 95 records the venue is better (a direct walk, or several access stops instead of one shared platform);
the maximum is +58 min, where the fairest station is far out and has no venue within 500 m.

**(b) Centre area, any venue** (Serdica 42.6977, 23.3219, radius 1,200 m; 973 of 1,000 records; the other 27 have an origin, mostly on the mountain
"po zhelanie" stops, from which the centre is not reachable within 2 h). Question: if we already agreed on the centre, does picking the venue matter?

| versus | records | > 2 min | median gain | p90 gain |
|---|---|---|---|---|
| venue nearest the circle centre ("Largo Di Serdika" in every record) | 973 | 92.7 % | 5.0 min | 8.8 min |
| one random venue in the circle (seeded per pair and time) | 973 | 97.4 % | 8.4 min | 12.6 min |
| average venue in the circle (mean over every reachable one) | 973 | 100 % | 8.6 min | 10.0 min |

Median fairest worst trip in the centre is 40.6 min (Anywhere: 32.7). The saving is smaller and much tighter than Anywhere (p90 8.8 vs 15.0 min), as
expected inside a 2.4 km-wide area, but it is not negligible: the venue nearest the centre is never the fairest one (0 records with gain 0). The fairest
centre venue tends to sit next to a stop both can ride to, which saves the walk across the centre. 08:00 and 18:00 give the same picture (nearest-centre
median 4.85 / 4.95 min, random 8.4 / 8.4 min). This is a gain in the longer door-to-door trip, not a claim that the fairest venue is a better venue.

**(c) Ring Mall, "be there at 19:00"** (Sofia Ring Mall, OSM w170658898, a fixed place on the south-east ring road; plans computed from 17:00, so a trip
over 2 h has no plan; Tuesday 2027-01-05; illustrative only, same 500 random pairs). 493 of 500 pairs get both plans. Gap between the two people's leave
times: median 18.4 min, p10 3.0, p90 46.5, max 94.9; 57.6 % of pairs leave more than 15 min apart. Door-to-door per person (986): median 46.9 min, p10 25.4,
p90 76.5; the longer of the two: median 59.1, p90 86.2 min. Wait at the door before 19:00: median 2.0 min, p90 6.3, max 9.3: most plans arrive on the same
last bus about 2 min early. This is the case for the ready plan: the two people should not leave at the same time.

**Per-call timing** (single process, one call at a time, 100 pairs x 2 departures = 200 calls each, interleaved, targets pre-built):

| pick_meeting over | p50 | p90 |
|---|---|---|
| stations (v1 default) | 165.0 ms | 221.5 ms |
| every venue (2,902) | 172.4 ms | 229.0 ms |
| centre venues (845) | 155.7 ms | 219.0 ms |
| building the venue target list (`venue_mask` + `place_targets`) | 2.2 ms | 2.9 ms |

The absolute numbers are inflated by the load on the laptop (load average about 40 during the run; a separate quick check of the station call gave p50
81-181 ms between repeats), so do not compare them with the v1 bench (74.5 ms). Only the ratio is usable: scoring venues costs about the same as stations
(+4 % at p50), because both are dominated by the two forward searches.

**Station results moved a little since v1.** Re-running the station default on the same 1,000 records gives a different fairest worst trip in 58 of 999
(always longer, by 0.01-10.4 min, median 0.25 min). Cause, verified by running the pre-v2 commit bfca5fa on the same pairs (it reproduces v1 exactly): v2's
`station_targets` keeps only stops with scheduled service that day (1,555 of 4,800 stops have none), while v1 could suggest an unserved stop reached on
foot (e.g. "UL. NAUM - VREMENNA"). The v1 numbers above stand for the v1 engine; the v2 rule is arguably the better one.

**Caveats.** Random points, not weighted by population or trips. Records are pairs x two departures (not independent). Gains are >= 0 by construction.
OSM coverage has gaps: venues that are missing or mis-tagged in OpenStreetMap cannot be suggested, and the snapshot was committed on 2026-12-27; opening hours are not
checked. Walks are straight-line distance x detour factor, not a street router. Shisha (9 venues) is not measured separately. The Ring Mall section is one
fixed place and one time, illustrative only.

## Live predictions vs GPS departures (2026-12-28/29)

Question: when the city's feed says a vehicle leaves a stop in N minutes, how often has it already gone, and does the app's hurry verdict need a margin?

Raw data: `results/eta-20261228-{pred,left,veh}.csv.gz` (gunzip before running the scripts; no positions anywhere).

Setup: `lab/eta_log.py --hours 18.3 --every 20 --tt data/tt-20261228.pkl`, 2026-12-28 15:52 to 2026-12-29 10:16 Europe/Sofia (the week between Christmas and New Year), 3,294 polls, 5 fetch errors. One stop in eight (crc32 of the stop id), 394 stops with predictions. A prediction 0 to 20 min ahead is logged at most once a minute per (trip, stop): 424,676 rows.

Truth: the Sofia feed moves a vehicle's `stop_id` to the next stop when it **arrives** (over this run, at the switch the vehicle is a median 10 m from the stop it just reached, three quarters within 22 m; at any moment only about 2 % of vehicles are within 25 m of the stop they report), so the switch is not a departure. Instead, after the switch, eta_log watches the vehicle and writes the first poll that puts it more than 40 m from the stop it just served (distances only, no positions). Departure = that poll - 10 s, ±10 s. 19,689 departures from 376 stops on 6,549 trips; 368,054 predictions matched. In about 1 switch in 7 the vehicle is already more than 40 m away when the switch shows up, and then that poll is the departure poll, so those departures can read up to a poll late. Bias: the vehicle pulled away a few seconds before crossing 40 m, so departures read slightly late and "left early" shares slightly low. Moving every departure 10 s earlier (`--shift-s 10`, `results/eta-20261228-summary-shift10s.json`) raises the 10-15 min "left > 60 s early" share from 20.4 % to 23.4 %.

`uv run python -m lab.eta_accuracy --in results/eta-20261228 --out results/eta-20261228-summary.json --tt data/tt-20261228.pkl` (horizon = actual departure - observation):

| ahead | predictions | median abs error | within 60 s | left > 60 s early | left > 60 s late | peak: left > 60 s early |
|---|---|---|---|---|---|---|
| 0-2 min | 29,759 | 16 s | 98 % | 1.0 % | 1 % | 1.2 % |
| 2-5 min | 58,024 | 27 s | 85 % | 6.1 % | 9 % | 8.0 % |
| 5-10 min | 96,728 | 39 s | 69 % | 14.8 % | 17 % | 19.8 % |
| 10-15 min | 96,348 | 51 s | 57 % | 20.4 % | 23 % | 27.0 % |
| 15-20 min | 87,195 | 52 s | 56 % | 13.9 % | 30 % | 17.4 % |

Peak = 07-10 and 16-19 local. Trams are later and less often early than buses and trolleybuses (10-15 min: trams 13.4 % early, buses 22.1 %, trolleybuses 19.9 %). The 15-20 min bucket is less often early than 10-15 min; I don't know why (one guess: more of those trips have not started yet and leave the terminus on schedule). Several predictions per departure, so rows are not independent; the departure count is the honest sample size.

Verdict allowance: `lab/eta_allowance.py` replays the verdicts. Someone who reaches the stop with the "Leave now" floor of 60 s spare (horizon = predicted - observed):

| ahead | gone, prediction as given | gone, with allowance | peak, with allowance |
|---|---|---|---|
| 0-2 min | 0.05 % | 0.01 % | 0.01 % |
| 2-5 min | 2.7 % | 0.2 % | 0.3 % |
| 5-10 min | 10.6 % | 0.9 % | 1.4 % |
| 10-15 min | 17.6 % | 1.5 % | 2.6 % |
| 15-20 min | 20.4 % | 3.3 % | 5.5 % |

Allowance = min(150 s, 0.2 × seconds to the predicted departure), live predictions only (`meetup.app.early_allowance`). Chosen on this same night: in-sample, and a holiday week. Charts: `charts/eta-early-by-horizon.png`, `charts/eta-allowance.png`.

## Timetable vs GPS departures, and the planner's margins (2026-12-28/29)

Question: the meet-up plans ("leave at 18:31") come from the published timetable. If you follow one, how often has the vehicle already gone, and how late does it get you there?

Data: the same GPS departures as above (`results/eta-20261228-left.csv.gz`), matched to the static GTFS of 2026-12-26 (`data/static-20261226.zip`, not committed; the trip ids still matched every departure). Scheduled time = the `stop_times` departure on whichever active service date puts it nearest the GPS time. 19,665 of 19,689 departures matched on 6,541 trips; 24 were more than an hour from any scheduled time and are left out. No departure from the first stop of a trip is in the log (eta_log only sees a departure after the feed has switched to that stop), so terminus departures, where drivers wait for the scheduled time, are not measured.

`uv run python -m lab.schedule_adherence --in results/eta-20261228 --gtfs data/static-20261226.zip --out results/eta-20261228-schedule.json` (deviation = GPS departure - scheduled; positive = late):

| | departures | median | p10 | p90 | gone if at the stop on time | gone at 1 min early | gone at 2 min early | more than 2 min late | more than 5 min late |
|---|---|---|---|---|---|---|---|---|---|
| all | 19,665 | +53 s | -31 s | +234 s | 22.7 % | 4.6 % | 0.4 % | 29 % | 5.9 % |
| peak (07-10, 16-19) | 10,343 | +68 s | -27 s | +248 s | 21.3 % | 4.3 % | 0.4 % | 31 % | 6.3 % |
| rest of the day | 9,322 | +52 s | -31 s | +229 s | 24.2 % | 4.9 % | 0.4 % | 28 % | 5.4 % |
| bus | 12,228 | +53 s | -31 s | +248 s | 23.0 % | 4.8 % | 0.5 % | 30 % | 6.4 % |
| tram | 2,443 | +52 s | -50 s | +213 s | 27.1 % | 7.3 % | 0.4 % | 27 % | 4.3 % |
| trolleybus | 4,994 | +53 s | -27 s | +233 s | 19.7 % | 2.7 % | 0.1 % | 28 % | 5.3 % |
| stops in the first quarter of a trip | 4,702 | +33 s | -31 s | +150 s | 26.0 % | 3.7 % | 0.1 % | 15 % | 2.3 % |
| last quarter | 4,766 | +72 s | -46 s | +293 s | 23.0 % | 6.3 % | 0.8 % | 36 % | 9.9 % |

So vehicles run a little late on the whole and get later along the route, but about one departure in five still leaves before its timetable time, mostly by under a minute. The GPS departure reads a few seconds late (see above): with every departure 10 s earlier (`--shift-s 10`, `results/eta-20261228-schedule-shift10s.json`) "gone if on time" is 27.0 %, at 1 min early 6.0 %, at 2 min early 0.6 %.

**Margins.** The engine used to put you at the first stop exactly at the scheduled departure and plan the last vehicle to arrive exactly when needed. Since 2026-12-30 a plan that rides has you at the first stop `BOARD_EARLY_S` = 120 s before the scheduled departure and its last vehicle due `ARRIVE_EARLY_S` = 180 s before the meeting time (`meetup/fair.py`; through `first_slack` in `meetup/raptor.py`, added to any boarding from a stop reached on foot from the origin, and in the reverse search to the last arrival). Walk-only plans and transfers are unchanged; the walks are re-timed so the wait is at the boarding stop and at the place (`_pack_walks`).

`uv run python -m lab.plan_margins --in results/eta-20261228 --gtfs data/static-20261226.zip` replays the Ring Mall case from the venue study (500 pairs, "be there at 19:00", plans from 17:00, Tuesday 2027-01-05 timetable; 493 pairs get plans either way) with margins off and on, and applies the measured deviations to each plan's first and last vehicle (`results/plan-margins.json`):

| per person with a ride (972) | margins off | margins on |
|---|---|---|
| missed the first vehicle | 22.7 % | 0.4 % |
| at the door after 19:00 (deviations from all stops / last quarter only) | 20.4 % / 25.9 % | 2.4 % / 4.1 % |
| on time, both of the above | 61.6 % / 57.3 % | 97.2 % / 95.5 % |
| door to door, median (p90) | 46.8 (76.5) min | 50.8 (75.7) min |
| wait at the door before 19:00, median (p90) | 2.0 (6.3) min | 6.3 (10.6) min |

Leaving earlier because of the margins: median 2 min, p90 17 min, max 52 min; 44 % of people leave more than 5 min earlier, because the 2 minutes at the stop push them onto the vehicle before. The gap between the two people's leave times stays large (median 16.0 min, was 18.4).

Caveats. Holiday week, one night, 1 in 8 stops. The risk numbers are an estimate, not a replay: first and last vehicle treated as independent draws from the measured deviations, transfers not modelled (each is another chance to miss), a missed first vehicle counted as late. The margins were picked on this same data, so the "on" column is in-sample. Charts: `charts/schedule-gone-by-margin.png`, `charts/plan-margins-ringmall.png`. The venue-study numbers above (section c and the fairness tables) were computed before the margins and stay as they were.

## Ask box: four models on 60 sentences (2026-12-31)

`uv run python -m lab.assistant_eval --models openai-gpt-5.4-nano anthropic-claude-5.5-haiku deepseek-v4.1-flash mistral-3-14B --reps 3` (results/assistant-eval.json, one row per call in results/assistant-eval-calls.jsonl, chart charts/assistant-accuracy.png).

Setup: 60 synthetic sentences (30 Bulgarian Cyrillic, 15 Bulgarian typed in Latin letters, 15 English; 36 meetup, 10 line, 10 stop, 4 unknown), Sofia "now" fixed at Tue 2026-12-29 17:30, 3 runs each, temperature 0, the app's own prompt and strict JSON schema, one client per model with no fallback, an 8 s timeout per call, 4 calls in flight, runs interleaved by repetition. A call counts as right only when the intent and every field the case lists are right and every other field is null; the 4 unknown cases are scored on the intent alone, because the app ignores every other field of an unknown reply and answers "Couldn't read that". Names are compared after `normalize`, against a short list of accepted spellings that each resolve to one place, stop or district in the repo data. No call failed (errors 0).

| model | all fields right | meetup | line | stop | unknown | p50 / p90 | $ per 1,000 requests |
|---|---|---|---|---|---|---|---|
| deepseek-v4.1-flash | 96.1 % | 94 % | 100 % | 97 % | 100 % | 961 / 1,499 ms | $0.41 |
| anthropic-claude-5.5-haiku | 89.4 % | 88 % | 100 % | 80 % | 100 % | 1,340 / 1,509 ms | $1.27 |
| mistral-3-14B | 81.7 % | 73 % | 100 % | 87 % | 100 % | 787 / 923 ms | $0.14 |
| openai-gpt-5.4-nano | 72.8 % | 63 % | 100 % | 70 % | 100 % | 1,263 / 1,590 ms | $0.21 |

The $ column is the real token usage times the PRICES table in lab/assistant_eval.py (DigitalOcean's pricing page, 2026-12-22; haiku at the higher tier). By field, `at` and `in_min` were right in every call for every model, and `line` too; the misses are in cat, mode, name and stop.

The failures worth knowing:
- bg-07 "среща в Парадайс Център": all four models copy the Cyrillic name, and the app's place search only knows "Paradise Center", so the resolver finds nothing. That is a gap in the app (no Cyrillic alias for the venue), not in the models; it scores wrong for everyone here because the case accepts only the name that resolves.
- "наргиле на Хиподрума след 45 минути": nano and haiku read Хиподрума as a place, deepseek and mistral as an area (the district).
- The Latin-typed sentences cause most of the misses for nano and mistral: share right is 51 % and 58 % on them, against 91 % for deepseek and 78 % for haiku (Cyrillic: 76 / 88 / 97 / 90 %; English: 89 / 93 / 100 / 100 %). For example "sreshta v Ring Mol" comes back as unknown from both, "kafe nyakyde v 18:00" gets "nyakyde" as a place name.
- lt-14 "ot NDK nyakoy tramvay?" is unknown for nano and haiku in all three runs and once for deepseek.
- bg-28 "какво има от Опълченска" is unknown for nano, haiku and mistral; deepseek reads it as a stop.
- All four models answer unknown to all four unknown cases; on bg-30 "кафе утре в 10" nano returns intent unknown with cat "coffee" filled in, which the app treats as unknown, so it counts as right (before the intent-only scoring it counted as wrong, 71.1 % overall).
- deepseek's own misses are mostly the typo case "kafe na Drizhba" (it keeps "Drizhba" instead of Druzhba) and the Paradise case above.
- The eval scores the parse, not the resolution. "next tram from Orlov Most" parses right for all four models, but Orlov most is both a metro station and a tram stop, so the app now asks which one (metro or tram/bus) rather than guessing; before this fix it showed metro departures. In the feed the two do not even share a name: the station is "Orlov most" and the tram and bus stops are "Orlov most Sq", so the resolver treats a trailing "Sq" or a leading "пл." as the same place when the stops are within 400 m. The distance check matters: "pl. Vitosha" is 14 km from Vitosha metro station. Lavov most is the only other pair it joins.

The choice: `deepseek-v4.1-flash` is the default (best accuracy, and at about $0.0004 a request far under $0.001); `anthropic-claude-5.5-haiku` is the suggested fallback (second most accurate, a different provider). It is not the fastest (p50 about 1 s, mistral is 0.8 s), but the p90 of 1.5 s is inside the 8 s timeout.

Spend: $0.3645 for 720 calls (estimate was $0.357), computed from the token usage the API reported times the list prices in the PRICES table. The account balance fell by $0.12 on the day, since billing may lag or differ.

## Part 7: /v1 cost (local)

`uv run python -m lab.api_bench --base http://127.0.0.1:8765 --minutes 1 --rate 20 --label local` (results/api-bench-local.json). The script drives `POST /v1/meet` with origins from a fixed list of 12 made-up points in Sofia (no real positions; no coordinate is written to the results). Area mode uses one of those points with a 1,000 m radius, place mode a `pin:` on one.

Setup: this Mac (Apple M4, 10 cores), one uvicorn process on 127.0.0.1:8765, the bench in a second process on the same machine. Timetable for 2027-01-02 (built by the app at start-up from the current static feed), Saturday, 10:44 to 10:50 local time. The live GTFS-RT feed was on and refreshing (about 800 trips updated per poll). Ask box off (no inference key). Rate limit raised for the run (`MEET_PER_MIN=100000 MEET_PER_DAY=10000000`), so no 429 is possible here. One run; no repeats.

Steady load, 20 calls a minute for 1 minute, modes rotating (n = 20, all 200 with suggestions):

| mode | n | p50 | p95 |
|---|---|---|---|
| anywhere | 7 | 115 ms | 180 ms |
| area | 7 | 105 ms | 114 ms |
| place | 6 | 83 ms | 161 ms |
| all | 20 | 98 ms | 185 ms |

Ramp (open loop: calls fired on a schedule whether or not the last one has answered, 30 s per step, modes rotating):

| calls/min | n | p50 (incl. 503s) | p95 (incl. 503s) | 503 |
|---|---|---|---|---|
| 30 | 15 | 88 ms | 115 ms | 0 |
| 60 | 30 | 84 ms | 127 ms | 0 |
| 120 | 60 | 89 ms | 120 ms | 0 |
| 240 | 120 | 85 ms | 115 ms | 0 |
| 480 | 240 | 81 ms | 103 ms | 0 |
| 960 | 480 | 4,508 ms | 5,143 ms | 82 (17 %) |

p50 and p95 include the 503s, which waited about 5 s before answering. The 960 row's p50 over the 200s only is 3,317 ms (`ramp.steps[5].p50_200_ms` in results/api-bench-local.json).

The last rate under the limit (p95 ≤ 2,000 ms and 503 share ≤ 5 %) was 480 calls a minute, 8 a second. At 960, 82 of 480 calls got 503 `busy` after the 5 s wait and the rest took seconds; that is consistent with the queue for the compute permit filling up, but the cause was not measured (the bench client shares the machine, so event-loop or CPU contention on either side could be part of it). The knee lies somewhere between 480 and 960; the steps in between were not run, so it is not pinned down. Latency was flat through 480 (about 80 to 90 ms p50) and over the limit at 960, with nothing measured between the two.

Room recompute (second origin sent to first settled state, 12 rooms each, over the WebSocket), with and without `/v1/meet` running in the background at 60 calls a minute (40 background calls, all 200, p95 179 ms):

| | p50 | p95 |
|---|---|---|
| alone | 1,130 ms | 1,270 ms |
| with 60 /v1/meet calls a minute | 1,124 ms | 1,140 ms |

About 1 s of each room figure is the server's 1 s debounce; the compute is the rest. 60 calls a minute made no measurable change at this load (n = 12). It is a light load, far below the knee, so this says nothing about rooms under heavy `/v1/meet` traffic (they share the same compute permit, so at the knee they would queue too; not measured).

Cacheable GETs (5 repeats each, localhost, so the times are mostly serialisation, not network):

| endpoint | 200 bytes | 200 median | 304 bytes | 304 median |
|---|---|---|---|---|
| /v1/stops | 539,062 | 6.8 ms | 0 | 5.4 ms |
| /v1/metro | 114,492 | 3.5 ms | 0 | 1.9 ms |
| /v1/lines/{route_id} | 6,997 | 1.9 ms | 0 | 2.0 ms |

Response headers containing `cache` or `cf-`: only `cache-control: public, max-age=3600`. No `cf-` header, as expected with no Cloudflare in front. No `content-encoding`: the app does not compress, so the wire bytes equal the body bytes (a CDN or proxy in front could gzip the 539 kB stops file; not measured). A 304 saves the bytes, not much time, locally.

What this shows: on a 10-core laptop, one `/v1/meet` costs about 100 ms, and the process handled 8 a second for 30 s (one 240-call step) with p95 103 ms and no 503. What it does not show: anything about App Platform (that run is later), internet latency, TLS, many client IPs, or a different time of day or a weekday timetable. The bench client shares the machine with the server, which takes some CPU from it. The 24 rooms in /v1/health before the run were left by a first, aborted pass of the script (it crashed at the last step on a bug in the bench, fixed); they were idle. Rooms in the second run: 24 more, 48 at the end.

Rate-limit ruling: the defaults stay at 20 a minute per IP and 2,000 a day per instance. The instance handled 480 a minute for 30 s, so 20 per IP is no close fit to that (about 24 IPs at full rate would be needed to reach it); 2,000 a day is an abuse cap, about 4 minutes of work at the measured rate, and nothing here says it is wrong.

## Part 7: /v1 cost (App Platform)

Setup: the same image as the branch head (b3439a5, built for linux/amd64), pushed to a Starter registry in fra1 and run as one `apps-s-1vcpu-1gb-fixed` service in `fra` with `TRUST_PROXY_HEADERS=1` and the meet-up limit raised for the run (`MEET_PER_MIN=100000`, `MEET_PER_DAY=1000000`), no inference key. Saturday 2027-01-02, about 11:24 to 11:32 Sofia time, live feed on, timetable built in the image. The bench ran from the laptop over the internet (`uv run python -m lab.api_bench --base <app> --minutes 1 --rate 20 --label app-platform`, results in `results/api-bench-app-platform.json`), one run, the same 12 made-up origins and seed as the local run. App and registry were deleted afterwards; the app ran about 11 minutes.

`POST /v1/meet`, steady 20 a minute for 1 minute (n = 20, all 200 with suggestions): p50 475 ms, p95 1,136 ms (local: 98 / 185 ms). By mode (n = 6 to 7, so p95 is close to the max): anywhere 485 / 1,197 ms, area 521 / 639 ms, place 287 / 925 ms. The times include the round trip from the laptop.

Ramp (30 s per step; p50/p95 include every answer):

| calls/min | n | p50 | p95 | 503 |
|---|---|---|---|---|
| 30 | 15 | 490 ms | 847 ms | 0 |
| 60 | 30 | 480 ms | 818 ms | 0 |
| 120 | 60 | 532 ms | 1,206 ms | 0 |
| 240 | 120 | 5,153 ms | 5,581 ms | 0 |

The last rate under the limit (p95 ≤ 2,000 ms and ≤ 5 % 503) was 120 a minute; 240 was over it, with nothing measured between (local: 480 under, 960 over). At 240 no call got 503: the calls queued for up to about 5 s and then ran, so the 5 s wait held but latency went well past it. One shared vCPU did about a quarter of the laptop's rate in this run.

Rooms (12 per condition; second origin sent to first settled state, including the 1 s debounce): alone p50 1,570 ms, p95 2,318 ms; with 60 `/v1/meet` calls a minute in the background p50 1,643 ms, p95 1,942 ms. No measurable change at this load (n = 12); the 79 background calls were all 200 (p50 517 ms).

Caching. App Platform's default domain sits behind Cloudflare (`server: cloudflare`). A `/v1/stops` response with `Cache-Control: public, max-age=3600` was a `cf-cache-status: MISS` on the first request and `HIT` with a growing `Age` after that, so the edge cached a service response on the default `ondigitalocean.app` domain. The edge compresses on request: the 539,062-byte stops file came down as 91,323 bytes with gzip and 78,430 with brotli, and it turned the strong ETag into a weak one (`W/"tt-…"`) on compressed responses; `If-None-Match` with the strong tag still got a 304 from the edge (`HIT`, 0 bytes, median 11 ms for stops against 29 ms for the cached 200). Departures, which the app sends with `Cache-Control: no-store`, were `BYPASS`. A redeploy cleared the cache: `Age: 396` before `doctl apps create-deployment`, `MISS` on the first request after it went ACTIVE, then `HIT` again.

DigitalOcean's docs (How to Configure Edge Settings in App Platform) say responses from service components are not cached by default, that `Cache-Control` tells CDN edge servers to cache, and that the cache lasts until the next deployment; they describe the edge-caching toggle as needing a custom domain. What we saw on the default domain matches the first three; a purge other than redeploying isn't documented, and compression isn't mentioned.

What this does not show: other regions or sizes, more than one instance, many client IPs, a weekday or rush-hour timetable, or repeat runs.

## Walking detours and the hurry verdict (#10, 2026-12-29)

Of routed pairs currently inside the 10-minute cutoff, 25.2% (813/3,225) moved out of it near
barriers vs 14.9% (684/4,582) citywide. That is the main result: the street walk puts noticeably
more stops beyond the cutoff near barriers than the direct × 1.3 estimate does.

Among pairs inside 10 minutes **by both estimates**, a live departure 10 minutes out changed verdict
for 859/2,412 (35.6%) near barriers and 1,263/3,898 (32.4%) citywide. That gap is within the spread
between seeds reported below (37.4% vs 32.2%; 34.1% vs 32.4%), so it is not a finding on its own.
These are disagreements between models, not observed missed buses.

| Origins | Routed pairs | Street / (direct × 1.3), p50 / p90 | Currently ≤600 s | Out / in | Flips at 5 / 10 / 15 min (pairs within the current cutoff) | Within both cutoffs | Flips at 5 / 10 / 15 min (pairs within both cutoffs) |
|---|---:|---:|---:|---:|---:|---:|---:|
| Rail | 2,484 | 1.107 / 2.021 | 1,427 | 440 / 104 | 154 / 543 / 464 | 987 | 138 / 366 / 65 |
| River | 2,526 | 1.044 / 1.494 | 1,489 | 279 / 132 | 157 / 509 / 328 | 1,210 | 149 / 400 / 106 |
| Motorway | 525 | 1.116 / 1.955 | 309 | 94 / 18 | 21 / 130 / 108 | 215 | 21 / 93 / 23 |
| All three | 5,535 | 1.075 / 1.758 | 3,225 | 813 / 254 | 332 / 1,182 / 900 | 2,412 | 308 / 859 / 194 |
| Citywide | 7,473 | 1.038 / 1.506 | 4,582 | 684 / 328 | 505 / 1,491 / 835 | 3,898 | 479 / 1,263 / 288 |

Seed 1226. Uniform draws in `lab.common.metro_bbox`, 100 within 200 m of each mapped barrier type
(rail, river, motorway including links) and 300 unrestricted, which can also be near barriers.
Keep points within 30 m of a walkable graph node and 835 m of a boardable stop. Count each
origin–stop pair once, before UI list limits. The radius includes potential new entrants.
`nearby_stops` uses `walk_seconds`. The alternative divides routed metres by the same 5 km/h.
Both use `early_allowance` (60/120/150 s) and `verdict`. With seeds 1227 and 1228 the respective
10-minute flip rates inside both cutoffs were 37.4% vs 32.2% and 34.1% vs 32.4%.

Local Dijkstra on selected OSM ways, undirected, with short straight connectors at each end.
`WALKABLE` in `lab/walk_detours.py` leaves out cycleway and trunk ways that carry no foot tag, which can
overstate detours where shared paths exist. Barrier sample points sit nearer the city edge, where stops
are sparser, and "near a barrier" does not mean the walk crosses it. Missing sidewalks, access restrictions, snapping across a barrier and station entrances can skew
the result. Proximity doesn't imply a crossing. Excluded from ratios and verdicts were 136/5,671
barrier pairs and 72/7,545 city pairs lacking a stop snap or a path within 5 km. Stops recur and
dense areas get more pairs. [Summary](../results/walk-detours.json) and [replay rows](../results/walk-detours.csv.gz)
contain aggregate counts and per-pair ratios respectively, with no coordinates. A ratio above 1 means a longer street walk.

[© OpenStreetMap contributors](https://www.openstreetmap.org/copyright) (ODbL), [BBBike Sofia](https://download.bbbike.org/osm/bbbike/Sofia/)
2026-12-27. Sofia Traffic (CC BY 4.0), MobilityData snapshot 2026-06-04, service 2027-01-05.
Both download URLs roll forward. The recorded run used the following inputs (GTFS SHA-256
`390e87d2b1ec832a2b46f9d2f8104f9a34e4d623465e4272be33580e4cbf3d3c`, OSM hash in the summary).
Use the actual snapshot dates on a rerun. Omit the OSM date for a fresh automatic download.

```sh
feed=https://storage.googleapis.com/mdb-latest/bg-sofia-city-gtfs-2848.zip
mkdir -p data
curl -fL "$feed" -o data/sofia.zip
uv run python -m meetup.build --date 2027-01-05 --out data --zip data/sofia.zip
uv run python -m lab.walk_detours --gtfs-source "$feed" --gtfs-date 2026-06-04 --osm-date 2026-12-27
```
