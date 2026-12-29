# Contributing

Thanks for looking. This is a small project: a Python server (FastAPI) and a plain JavaScript client (MapLibre), with no build step and no framework. You can usually read the whole path of a feature in two or three files.

## Setup

You need Python 3.12 and [uv](https://docs.astral.sh/uv/).

```
uv run python -m meetup.build --date today --out data   # download GTFS, build today's timetable (10–30 s)
uv run uvicorn meetup.app:app --reload                  # http://127.0.0.1:8000
uv run pytest                                           # about 20 s, no network needed
```

`uv run pytest -m live` also runs the few tests that hit the real Sofia GTFS-Realtime feed.

## Where things are

| Path | What it does |
|---|---|
| `meetup/timetable.py` | GTFS to per-pattern arrays for one service date, route shapes |
| `meetup/raptor.py` | the RAPTOR router |
| `meetup/live.py` | GTFS-Realtime polling: vehicles every 5 s, trip updates and alerts every 30 s |
| `meetup/app.py` | the HTTP API, the WebSocket rooms, departures and hurry verdicts, line search |
| `meetup/fair.py`, `places.py`, `hours.py` | the meet-up planner: scoring, OSM places, opening hours |
| `web/app.js` | map setup, stops, vehicles and their animation, departures popup, rooms |
| `web/transit.js` | locate me, near me, show my bus, line search |
| `lab/` | measurement scripts behind the numbers in `lab/notes.md` (not used by the app) |

## Feed facts worth knowing

The Sofia feed does not always match the GTFS-Realtime spec, and some of the code exists because of that:

- vehicle positions have no bearing, so the server derives direction from movement;
- `speed` is in km/h, not m/s;
- every vehicle reports `IN_TRANSIT_TO`, and `stop_id` switches to the next stop when the vehicle *arrives*, not when it leaves;
- there is no `direction_id` in the static feed;
- the metro has no live data at all.

## Rules

- **Privacy first.** A user's position stays in the browser. The server may receive walking times, never coordinates for the live map. Never log coordinates or room tokens.
- **Tests with the change.** New server behaviour gets a test in `tests/`. The client has no test runner yet; describe how you checked it in the pull request (browser, phone size, what you clicked).
- **Keep it plain.** No frontend framework or bundler. New Python dependencies need a reason in the pull request.
- **Attribution stays.** Transit data is CC-BY-4.0 (Sofia Traffic), places are ODbL (OpenStreetMap contributors).

## Pull requests

Small and focused is easiest to review. Say what changed and how you checked it; a screenshot helps for anything you can see. If you plan something large, open an issue first so we can agree on the shape.
