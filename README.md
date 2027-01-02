# sofia-meetup: Sofia live transit

A live map of Sofia's public transport. Trams, buses and trolleybuses move on the map in near real time, and the app tells you whether you need to hurry for the next one. Planning a meet-up with a friend is a feature on top: the app finds a fair place to meet and tells each of you when to leave. The metro is timetable-only, because the city's live feed has no metro data.

## What it does

### Live map

- **Vehicles in motion.** Positions refresh every 5 seconds and the markers glide between updates. Zoomed in, each vehicle is a tram, bus or trolleybus icon with its line number and direction of travel. Tap one to see its next stop, speed and how full it is (when the feed says).
- **When live positions are missing or over a minute old**, a notice appears, vehicle markers dim and Near me uses timetable times until fresh positions arrive.
- **Locate me.** One tap centres the map on you. Your position stays in the browser; the server only ever receives a walking time in seconds.
- **Near me: do I need to hurry?** The stops within a 10-minute walk, with the next hour's departures. Each one gets a verdict against your walk time: *Too late*, *Run*, *Leave now* or *N min spare*, plus how many stops away the vehicle is.
- **Show my bus.** Tap a departure to highlight that vehicle on the map with its route and the walk to the stop.
- **Find a line.** Type "94", "tm 5", "трамвай 5" or "M2" to show only that line, its route and how many vehicles are running now.

### Meet-up planner

- **Three ways to choose the place.** *Anywhere*: the fairest café, restaurant or bar in the city. *Area*: the fairest one in the centre or inside a circle you put on the map. *Place*: you already know where (Sofia Ring Mall, a restaurant, a pin on the map) and the app works out when each of you leaves.
- **Fair** means the longer of the two door-to-door trips is as short as possible, including the walk from the last stop to the venue. If one of you can simply walk there, the plan says so.
- **Categories:** coffee, food, drinks, shisha, any venue, or a transit station.
- **Be there at** a time, or as soon as you both can. Choosing a place locks the meeting time for both of you.
- **Opening hours:** venues known to be closed at the meeting time, or closing within the hour, are not suggested; the others are marked "Open at 20:00", or "Closes at 21:15" when closing within 90 minutes. A place you pick yourself is never hidden, only flagged.
- **A ready plan for each person:** leave time, lines and changes, a live "Leave in 12 min" countdown, an "Add to calendar" file and a "Share plan" button. Live delays keep the plan current until you set off.
- **Search** in Cyrillic or Latin: "Ринг Мол", "ring mall" and "RING" all find Sofia Ring Mall; same-name stops show the lines that serve them.

![Near me: departures around a made-up position with hurry verdicts](article/img/p4/p4-near-desktop.jpg)

![Street-level view: trams, buses and trolleybuses with line numbers](article/img/p4/p4-vehicles-zoom.jpg)

![Fairest coffee in the centre: three cafés, each with both people's journeys](article/img/p3/p3-area-coffee.jpg)

![A fixed place on a phone: be there at 19:00, leave at 18:37, live countdown](article/img/p3/p3-phone-ready.jpg)

![Departures at a surface stop with live predictions](article/img/surface-stop-live.jpg)

## Run locally

Needs Python 3.12 and [uv](https://docs.astral.sh/uv/).

```
uv run python -m meetup.build --date today --out data
uv run uvicorn meetup.app:app
```

The first command downloads the static GTFS feed and builds the timetable for today (10–30 seconds: about 10 s natively, 30 s under emulation). The second starts the app on http://127.0.0.1:8000. Tests: `uv run pytest`.

With Docker: `docker build -t sofia-meetup . && docker run -p 8080:8080 sofia-meetup`.

## Deploy to DigitalOcean

[![Deploy to DO](https://www.deploytodo.com/do-btn-blue.svg)](https://cloud.digitalocean.com/apps/new?repo=https://github.com/DimitrovK/sofia-meetup/tree/main)

The button creates one App Platform service from the Dockerfile (`.do/deploy.template.yaml`: one 1 vCPU / 1 GB instance in `fra`, health check on `/api/health`). To deploy from the command line: `doctl apps create --spec .do/app.yaml`; change `github.repo` in that file to your own fork first.

The image builds the timetable at build time. The running app rebuilds it at 03:30 Europe/Sofia every day and swaps it in; a container started on a later day builds its own on start-up.

Self-hosting limits: `MAX_ROOMS` (default 200) caps open rooms, and `POST /api/rooms` returns 503 once it is reached; `MAX_ROOM_CONNECTIONS` (default 8) caps WebSocket connections per room. `MEET_PER_MIN` (default 20) and `MEET_PER_DAY` (default 2000) set the `POST /v1/meet` rate limit: per client IP per minute, per instance per day.

The Ask box (`POST /api/ask`) is off until `DO_INFERENCE_KEY` (a DigitalOcean Serverless Inference key; keep it a secret) is set. `DO_INFERENCE_MODEL` picks the model (default `deepseek-v4.1-flash`, the most accurate of four on the 60-sentence set); `DO_INFERENCE_FALLBACK` names a second model tried on a 5xx, a 429 or an 8 s timeout, and `anthropic-claude-5.5-haiku` is the one to use (numbers in `lab/notes.md`). `TRUST_PROXY_HEADERS=1` (set in the App Platform specs) makes the rate limit key on the `do-connecting-ip` header instead of the socket peer; leave it unset when the app is reachable directly, since the header is then forgeable. It allows 10 requests a minute per client IP and 500 a day per instance, and never logs the typed text.

## API

The app serves a versioned, read-only-plus-one JSON API under `/v1`. There is no public instance: run your own copy (see above) and point the examples at it. The examples assume it listens on `http://127.0.0.1:8000`, and use two made-up points in central Sofia, 42.6966,23.3214 and 42.7150,23.2600.

```
curl http://127.0.0.1:8000/v1/health
curl http://127.0.0.1:8000/v1/stops
curl http://127.0.0.1:8000/v1/metro
curl 'http://127.0.0.1:8000/v1/lines?q=65'
curl http://127.0.0.1:8000/v1/lines/A7
curl 'http://127.0.0.1:8000/v1/stops/TM1307/departures?n=3'
curl http://127.0.0.1:8000/v1/vehicles
curl 'http://127.0.0.1:8000/v1/places/search?q=serdica'
curl -X POST http://127.0.0.1:8000/v1/meet -H 'content-type: application/json' \
  -d '{"a": {"lat": 42.6966, "lon": 23.3214}, "b": {"lat": 42.7150, "lon": 23.2600}, "where": {"mode": "anywhere", "cat": "coffee"}}'
```

`/v1/stops`, `/v1/metro`, `/v1/lines` and the rest return the same data as the matching `/api/*` endpoint of the web app, with a response model for each. The `stop_id` (`TM1307`) and line id (`A7`) above come from the timetable built on the day this was written; take current ones from `/v1/stops` and `/v1/lines`. `POST /v1/meet` is stateless: it gives the same answer a room would for two origins inside Sofia (lat 42.4 to 43.0, lon 23.0 to 23.7). `where` is `anywhere`, `area` (with `area: {lat, lon, radius_m}`) or `place` (with `place_id`), and `deadline` is an optional local "HH:MM". The request coordinates are never stored or logged. It shares the rooms' compute queue, so a call that waits more than 5 seconds for it gets 503, and it allows 20 requests a minute per client IP and 2,000 a day per instance. The daily count is shared by all callers: one busy client can use the instance's whole daily budget, after which every `/v1/meet` caller gets 429 until the window rolls. A request body over 4096 bytes gets 413.

Errors have one shape, `{"error": "<code>", "detail": "<text or null>"}`, with these codes:

| Status | `error` | Meaning |
| --- | --- | --- |
| 404 | `not_found` | unknown stop, line or path |
| 405 | `method_not_allowed` | wrong method for the path (for example GET on `/v1/meet`); the `Allow` header lists the right one |
| 422 | `invalid` | the request is malformed or outside Sofia; `detail` names the field, never the value you sent |
| 422 | `unknown_place` | `place_id` does not resolve |
| 413 | `too_large` | the `/v1/meet` body is over 4096 bytes |
| 429 | `rate_limited` | `/v1/meet` limit reached |
| 503 | `busy` | the compute queue stayed full for 5 seconds; retry |
| 503 | `unavailable` | reserved; not currently returned |

`/v1/stops`, `/v1/metro` and `/v1/lines/{route_id}` are cached for an hour (`Cache-Control: public, max-age=3600`) and carry an `ETag` of the form `"tt-<service date>-<schema hash>"` (the hash changes when the API schema does, so an upgrade on the same day does not keep serving 304); send it back as `If-None-Match` and you get a bodiless 304 until the timetable rolls over at 03:30. Any origin may call `/v1/*` from a browser (GET and POST, `content-type` header, no credentials).

The machine-readable schema is committed as [`docs/api/v1.openapi.json`](docs/api/v1.openapi.json) and served at `/v1/openapi.json`. A test fails if it drifts from the code; regenerate it with `uv run python scripts/write_openapi.py`.

## How it works

- `meetup/timetable.py` turns the GTFS feed into arrays per stop pattern for one service date.
- `meetup/raptor.py` is a [RAPTOR](https://www.microsoft.com/en-us/research/publication/round-based-public-transit-routing/) implementation: earliest arrival forward from each person, latest departure backward from a candidate stop.
- `meetup/places.py` loads the OpenStreetMap snapshot of Sofia's venues and landmarks (`meetup/data/places-sofia.json.gz`, about 3,400 places), links each to the stops within 500 m, and handles search with Bulgarian transliteration. `meetup/hours.py` reads the common subset of OSM `opening_hours`.
- `meetup/fair.py` scores every candidate place by the longer of the two door-to-door journeys, then by their sum, and returns the three fairest, so neither person pays for the other's shortcut.
- `meetup/live.py` polls the GTFS-Realtime feed: vehicle positions every 5 seconds, trip delays and alerts every 30. Delays feed straight into the planner. The feed has no bearing, so each vehicle's direction comes from its last two positions; the map glides vehicles between updates.
- `meetup/app.py` is a FastAPI app: a small JSON API for the map (vehicles, departures with hurry verdicts, line search and line shapes) and a WebSocket per room. `web/` is a plain JavaScript client using MapLibre: `app.js` draws the map and the vehicles, `transit.js` holds locate me, near me, show my bus and line search, `legs.js` draws journeys.

## Measurements

How often the city's live predictions are early, measured against GPS departures (and the margin the verdicts keep because of it), how well vehicles keep to the timetable (and the margins plans keep because of it), how fair the suggested places are against simple rules (stops in v1, real venues anywhere and inside the centre in v2), router latency in process and on a 1 vCPU App Platform instance (before and after the watched-room fix), and how much of Sofia's surface fleet the live feed covers: numbers, method and caveats in [`lab/notes.md`](lab/notes.md), charts in [`charts/`](charts/), raw results in `results/`. Regenerate the charts with `uv run --with matplotlib python -m lab.charts`.

## Privacy

- Rooms live in memory only and expire after 60 minutes of inactivity. There is no database and no account.
- Coordinates and room tokens are never logged; logs carry the room id and event type.
- Your origin is sent only to you. The other person gets the meeting place and your route from the first stop, never where you started. They do see how long your first walk takes, and a pin dropped as the meeting point is visible to both.
- The browser requests map tiles from OpenFreeMap and loads the MapLibre library from a CDN. Those are third-party requests.

## Data and attribution

Transit data: Urban Mobility Center Sofia (Sofia Traffic), CC-BY-4.0.
Places: © [OpenStreetMap contributors](https://www.openstreetmap.org/copyright), ODbL. The snapshot was taken on 2026-12-27; refresh it with `uv run python scripts/fetch_places.py` (one Overpass query, no runtime calls).
District centres (`meetup/data/districts-sofia.json`): © [OpenStreetMap contributors](https://www.openstreetmap.org/copyright), ODbL; rebuild with `uv run python scripts/fetch_districts.py`.
Map: [OpenFreeMap](https://openfreemap.org), © [OpenMapTiles](https://openmaptiles.org), data © [OpenStreetMap contributors](https://www.openstreetmap.org/copyright).

## Contributing

Issues labelled [good first issue](https://github.com/DimitrovK/sofia-meetup/labels/good%20first%20issue) are a fair place to start. See [CONTRIBUTING.md](CONTRIBUTING.md) for setup, tests and the few rules (privacy first).

## Licence

MIT, see `LICENSE`.
