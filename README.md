# sofia-meetup

Two people in Sofia enter where they are. The app finds the stop where both can meet with the fairest travel time and tells each of them when to leave. The map shows the metro network, plus live trams, buses and trolleybuses. Metro is timetable-only: the city's live feed has no metro predictions.

![Map overview with the metro lines and live vehicles](article/img/map-overview.jpg)

![Meet-up suggestions with leave-at times for both people](article/img/meetup-cards.jpg)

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

Self-hosting limits: `MAX_ROOMS` (default 200) caps open rooms, and `POST /api/rooms` returns 503 once it is reached; `MAX_ROOM_CONNECTIONS` (default 8) caps WebSocket connections per room.

## How it works

- `meetup/timetable.py` turns the GTFS feed into arrays per stop pattern for one service date.
- `meetup/raptor.py` is a [RAPTOR](https://www.microsoft.com/en-us/research/publication/round-based-public-transit-routing/) implementation: earliest arrival forward from each person, latest departure backward from a candidate stop.
- `meetup/fair.py` ranks candidate stops by the longer of the two journeys, then by their sum, and returns the three fairest, so neither person pays for the other's shortcut.
- `meetup/live.py` polls the GTFS-Realtime feed every 30 seconds for trip delays and vehicle positions; delays feed straight into the planner.
- `meetup/app.py` is a FastAPI app: a small JSON API for the map and a WebSocket per room. `web/` is a plain JavaScript client using MapLibre.

## Measurements

How fair the suggested stops are against simple rules, router latency in process and on a 1 vCPU App Platform instance (before and after the watched-room fix), and how much of Sofia's surface fleet the live feed covers: numbers, method and caveats in [`lab/notes.md`](lab/notes.md), charts in [`charts/`](charts/), raw results in `results/`. Regenerate the charts with `uv run --with matplotlib python -m lab.charts`.

## Privacy

- Rooms live in memory only and expire after 60 minutes of inactivity. There is no database and no account.
- Coordinates and room tokens are never logged; logs carry the room id and event type.
- Your origin is sent only to you. The other person gets the meeting stop and your route from the first stop, never where you started.
- The browser requests map tiles from OpenFreeMap and loads the MapLibre library from a CDN. Those are third-party requests.

## Data and attribution

Data: Urban Mobility Center Sofia (Sofia Traffic), CC-BY-4.0.
Map: [OpenFreeMap](https://openfreemap.org), © [OpenMapTiles](https://openmaptiles.org), data © [OpenStreetMap contributors](https://www.openstreetmap.org/copyright).

## Licence

MIT, see `LICENSE`.
