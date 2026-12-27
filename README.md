# sofia-meetup

Two people in Sofia want to meet. Each sets where they are starting from, and the app plans the meet-up on public transport: where to meet, and when each of them has to leave. The map shows the metro network, plus live trams, buses and trolleybuses. Metro is timetable-only: the city's live feed has no metro predictions.

## What it does

- **Three ways to choose the place.** *Anywhere*: the fairest café, restaurant or bar in the city. *Area*: the fairest one in the centre or inside a circle you put on the map. *Place*: you already know where (Sofia Ring Mall, a restaurant, a pin on the map) and the app works out when each of you leaves.
- **Fair** means the longer of the two door-to-door trips is as short as possible, including the walk from the last stop to the venue. If one of you can simply walk there, the plan says so.
- **Categories:** coffee, food, drinks, shisha, any venue, or a transit station.
- **Be there at** a time, or as soon as you both can. Choosing a place locks the meeting time for both of you.
- **Opening hours:** venues known to be closed at the meeting time, or closing within the hour, are not suggested; the others are marked "Open at 20:00", or "Closes at 21:15" when closing within 90 minutes. A place you pick yourself is never hidden, only flagged.
- **A ready plan for each person:** leave time, lines and changes, a live "Leave in 12 min" countdown, an "Add to calendar" file and a "Share plan" button. Live delays keep the plan current until you set off.
- **Search** in Cyrillic or Latin: "Ринг Мол", "ring mall" and "RING" all find Sofia Ring Mall; same-name stops show the lines that serve them.

![Map overview with the metro lines and live vehicles](article/img/map-overview.jpg)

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

Self-hosting limits: `MAX_ROOMS` (default 200) caps open rooms, and `POST /api/rooms` returns 503 once it is reached; `MAX_ROOM_CONNECTIONS` (default 8) caps WebSocket connections per room.

## How it works

- `meetup/timetable.py` turns the GTFS feed into arrays per stop pattern for one service date.
- `meetup/raptor.py` is a [RAPTOR](https://www.microsoft.com/en-us/research/publication/round-based-public-transit-routing/) implementation: earliest arrival forward from each person, latest departure backward from a candidate stop.
- `meetup/places.py` loads the OpenStreetMap snapshot of Sofia's venues and landmarks (`meetup/data/places-sofia.json.gz`, about 3,400 places), links each to the stops within 500 m, and handles search with Bulgarian transliteration. `meetup/hours.py` reads the common subset of OSM `opening_hours`.
- `meetup/fair.py` scores every candidate place by the longer of the two door-to-door journeys, then by their sum, and returns the three fairest, so neither person pays for the other's shortcut.
- `meetup/live.py` polls the GTFS-Realtime feed every 30 seconds for trip delays and vehicle positions; delays feed straight into the planner.
- `meetup/app.py` is a FastAPI app: a small JSON API for the map and a WebSocket per room. `web/` is a plain JavaScript client using MapLibre.

## Measurements

How fair the suggested places are against simple rules (stops in v1, real venues anywhere and inside the centre in v2), router latency in process and on a 1 vCPU App Platform instance (before and after the watched-room fix), and how much of Sofia's surface fleet the live feed covers: numbers, method and caveats in [`lab/notes.md`](lab/notes.md), charts in [`charts/`](charts/), raw results in `results/`. Regenerate the charts with `uv run --with matplotlib python -m lab.charts`.

## Privacy

- Rooms live in memory only and expire after 60 minutes of inactivity. There is no database and no account.
- Coordinates and room tokens are never logged; logs carry the room id and event type.
- Your origin is sent only to you. The other person gets the meeting place and your route from the first stop, never where you started. They do see how long your first walk takes, and a pin dropped as the meeting point is visible to both.
- The browser requests map tiles from OpenFreeMap and loads the MapLibre library from a CDN. Those are third-party requests.

## Data and attribution

Transit data: Urban Mobility Center Sofia (Sofia Traffic), CC-BY-4.0.
Places: © [OpenStreetMap contributors](https://www.openstreetmap.org/copyright), ODbL. The snapshot was taken on 2026-12-27; refresh it with `uv run python scripts/fetch_places.py` (one Overpass query, no runtime calls).
Map: [OpenFreeMap](https://openfreemap.org), © [OpenMapTiles](https://openmaptiles.org), data © [OpenStreetMap contributors](https://www.openstreetmap.org/copyright).

## Licence

MIT, see `LICENSE`.
