"""Street walking vs the current detour factor. Run with python -m lab.walk_detours --help.

Only the public city extract is downloaded. All sampling and routing are local.
"""
from __future__ import annotations

import argparse
import csv
import gzip
import hashlib
import heapq
import io
import json
import math
import random
import statistics
import tempfile
import xml.etree.ElementTree as ET
from collections import Counter, defaultdict
from datetime import date, datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path

import httpx

from lab.common import SEED, TT_PATH, metro_bbox, pctl
from meetup.app import early_allowance, verdict
from meetup.build import GTFS_URL, download
from meetup.timetable import load
from meetup.walk import DETOUR_FACTOR, EARTH_RADIUS_M, WALK_SPEED_KMH, haversine_m, nearby_stops

OSM_URL = "https://download.bbbike.org/osm/bbbike/Sofia/Sofia.osm.gz"
MPS = WALK_SPEED_KMH / 3.6
CUTOFF = 600  # NEAR_MAX_WALK_S in web/transit.js
HORIZONS = (300, 600, 900)
SNAP_M = 30
NEAR_M = 200
MAX_ROUTE_M = 5000
WALKABLE = set("footway pedestrian steps path living_street residential service track unclassified road "
               "tertiary tertiary_link secondary secondary_link primary primary_link".split())


def walkable(tags):
    road = tags.get("highway")
    if not road or tags.get("area") == "yes" or road in {"construction", "proposed", "motorway", "motorway_link"}:
        return False
    foot = tags.get("foot")
    if foot in {"no", "private", "use_sidepath"}:
        return False
    if foot in {"yes", "designated", "permissive"}:
        return True
    return road in WALKABLE and tags.get("access") not in {"no", "private", "customers"}


def barrier(tags):
    if tags.get("tunnel") == "yes":
        return None
    if tags.get("railway") == "rail":
        return "rail"
    if tags.get("waterway") == "river":
        return "river"
    if tags.get("highway") in {"motorway", "motorway_link"}:
        return "motorway"
    return None


class Grid:
    """A nearest-point lookup within one cell width, in local metres."""

    def __init__(self, size):
        self.size = size
        self.cells = defaultdict(list)

    def key(self, xy):
        return (math.floor(xy[0] / self.size), math.floor(xy[1] / self.size))

    def add(self, xy, node):
        self.cells[self.key(xy)].append((xy, node))

    def nearest(self, xy):
        x, y = self.key(xy)
        best = None
        for i in range(x - 1, x + 2):
            for j in range(y - 1, y + 2):
                for point, node in self.cells.get((i, j), ()):
                    d = math.dist(point, xy)
                    if d <= self.size and (best is None or d < best[1]):
                        best = (node, d)
        return best


def read_map(path, project):
    """OSM ways connect only at shared node IDs, never at geometric crossings."""
    points, graph = {}, defaultdict(list)
    snaps = Grid(SNAP_M)
    barriers = {k: Grid(NEAR_M) for k in ("rail", "river", "motorway")}
    virtual = 0
    with gzip.open(path, "rb") as f:
        events = ET.iterparse(f, events=("start", "end"))
        _, root = next(events)
        for event, el in events:
            if event != "end" or el.tag not in {"node", "way", "relation"}:
                continue
            if el.tag == "node":
                points[int(el.get("id"))] = project(float(el.get("lat")), float(el.get("lon")))
            elif el.tag == "way":
                tags = {t.get("k"): t.get("v") for t in el.iterfind("tag")}
                group = barrier(tags)
                if group or walkable(tags):
                    ids = [int(n.get("ref")) for n in el.iterfind("nd")]
                    for a, b in zip(ids, ids[1:]):
                        if a not in points or b not in points:
                            continue
                        left, right = points[a], points[b]
                        length = math.dist(left, right)
                        # Space snap candidates at most 20 m apart even on long ways.
                        parts = max(1, math.ceil(length / 20))
                        prev = a
                        for k in range(1, parts + 1):
                            xy = tuple(u + (v - u) * k / parts for u, v in zip(left, right))
                            if group:
                                barriers[group].add(xy, True)
                                continue
                            node = b
                            if k < parts:
                                virtual -= 1
                                node = virtual
                                points[node] = xy
                            graph[prev].append((node, length / parts))
                            graph[node].append((prev, length / parts))
                            prev = node
                    if group and ids and ids[0] in points:
                        barriers[group].add(points[ids[0]], True)
            root.clear()
    for node in graph:
        snaps.add(points[node], node)
    return graph, snaps, barriers


def route(graph, origin, targets):
    """Dijkstra up to the last target or a bounded local search."""
    remaining = set(targets)
    distances = {origin: 0.0}
    queue = [(0.0, origin)]
    while queue and remaining:
        dist, u = heapq.heappop(queue)
        if dist > distances[u]:
            continue
        remaining.discard(u)
        for v, length in graph[u]:
            candidate = dist + length
            if candidate <= MAX_ROUTE_M and candidate < distances.get(v, math.inf):
                distances[v] = candidate
                heapq.heappush(queue, (candidate, v))
    return distances


def samples(tt, n, seed, osm):
    south, north, west, east = metro_bbox(tt)
    scale = math.pi / 180 * EARTH_RADIUS_M
    xscale = scale * math.cos(math.radians((north + south) / 2))

    def project(lat, lon):
        return ((float(lon) - west) * xscale, (float(lat) - south) * scale)

    graph, snaps, barriers = read_map(osm, project)
    stops = [snaps.nearest(project(lat, lon)) for lat, lon in zip(tt.stop_lat, tt.stop_lon)]
    # Include stops just outside the *current* cutoff: they can move in too.
    radius = math.ceil((CUTOFF + 0.5) * MPS)
    for group in (*barriers, "city"):
        count = n if group != "city" else n * len(barriers)
        rng = random.Random(f"{seed}/{group}")
        accepted = 0
        for _ in range(count * 10000):
            lat, lon = rng.uniform(south, north), rng.uniform(west, east)
            xy = project(lat, lon)
            if group != "city" and not barriers[group].nearest(xy):
                continue
            snap = snaps.nearest(xy)
            if not snap:
                continue
            # nearby_stops uses the server's walk_seconds and skips unserved stops.
            candidates = nearby_stops(tt, lat, lon, radius_m=radius)
            if not candidates:
                continue
            origin, start = snap
            distances = route(graph, origin, (stops[i][0] for i, _ in candidates if stops[i]))
            for i, estimate in candidates:
                direct = haversine_m(lat, lon, float(tt.stop_lat[i]), float(tt.stop_lon[i]))
                dest = stops[i]
                row = dict(group=group, point=accepted, stop=tt.stop_ids[i], direct_m=round(direct, 3),
                           estimate_s=estimate, street_m=None, street_s=None, ratio=None, status="ok")
                if not dest:
                    row["status"] = "unsnapped_stop"
                elif dest[0] not in distances:
                    row["status"] = "no_path_within_limit"
                else:
                    street = start + distances[dest[0]] + dest[1]
                    row.update(street_m=round(street, 3), street_s=round(street / MPS),
                               ratio=round(street / (direct * DETOUR_FACTOR), 5))
                yield row
            accepted += 1
            if accepted == count:
                break
        else:
            raise ValueError(f"only {accepted}/{count} origins in {group}")


def advice(seconds, horizon):
    return verdict(horizon - early_allowance(horizon, predicted=True) - seconds)


def summarize(rows):
    routed = [r for r in rows if r["status"] == "ok"]
    ratios = [r["ratio"] for r in routed]
    by_origin = defaultdict(list)
    for r in routed:
        by_origin[r["group"], r["point"]].append(r["ratio"])
    shown = [r for r in routed if r["estimate_s"] <= CUTOFF]
    both = [r for r in shown if r["street_s"] <= CUTOFF]

    def changes(pairs):
        return {str(h): sum(advice(r["estimate_s"], h) != advice(r["street_s"], h) for r in pairs)
                for h in HORIZONS}

    return {
        "origins": len({(r["group"], r["point"]) for r in rows}),
        "routed_origins": len(by_origin),
        "distinct_stops_routed": len({r["stop"] for r in routed}),
        "median_of_origin_medians": round(statistics.median(map(statistics.median, by_origin.values())), 3)
        if by_origin else None,
        "pairs": len(rows), "routing": dict(Counter(r["status"] for r in rows)),
        "street_over_estimate": {f"p{q}": round(pctl(ratios, q), 3) for q in (10, 50, 90)} if ratios else {},
        "currently_within": len(shown), "move_out": len(shown) - len(both),
        "move_in": sum(r["street_s"] <= CUTOFF < r["estimate_s"] for r in routed),
        "both_within": len(both), "flips_current": changes(shown), "flips_both": changes(both),
    }


def osm_last_modified(url):
    """Publication date from the Last-Modified header, or None when the server gives none."""
    try:
        r = httpx.head(url, follow_redirects=True, timeout=30)
        return parsedate_to_datetime(r.headers["Last-Modified"]).astimezone(timezone.utc).date()
    except (httpx.HTTPError, KeyError, TypeError, ValueError):
        return None


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--tt", type=Path, default=Path(TT_PATH))
    ap.add_argument("--gtfs-source", default=GTFS_URL, help="source of the archive used to build --tt")
    ap.add_argument("--gtfs-date", type=date.fromisoformat, help="publication date of the GTFS archive")
    ap.add_argument("--osm", type=Path, default=Path("data/Sofia.osm.gz"))
    ap.add_argument("--osm-date", type=date.fromisoformat, help="publication date of an existing extract")
    ap.add_argument("--out", type=Path, default=Path("results"))
    ap.add_argument("--seed", type=int, default=SEED)
    ap.add_argument("--n", type=int, default=100, help="origins per barrier type")
    args = ap.parse_args()
    if args.n < 1:
        ap.error("--n must be positive")
    osm_date_is_download_day = False
    if args.osm.exists() and not args.osm_date:
        ap.error("supply --osm-date YYYY-MM-DD for a cached extract")
    if not args.osm.exists():
        args.osm.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=args.osm.parent) as tmp:
            pending = Path(tmp) / "Sofia.osm.gz"
            download(OSM_URL, pending)
            pending.replace(args.osm)
        args.osm_date = args.osm_date or osm_last_modified(OSM_URL)
        if not args.osm_date:  # fallback: download day, which can be later than the extract's date
            args.osm_date = datetime.now(timezone.utc).date()
            osm_date_is_download_day = True
    tt = load(args.tt)
    rows = list(samples(tt, args.n, args.seed, args.osm))
    groups = ("rail", "river", "motorway", "barriers", "city")
    summary = {
        "osm": OSM_URL, "osm_credit": "© OpenStreetMap contributors (ODbL)",
        "osm_date": str(args.osm_date),
        "osm_date_is_download_day": osm_date_is_download_day,
        "osm_sha256": hashlib.sha256(args.osm.read_bytes()).hexdigest(),
        # TODO: record the GTFS archive SHA-256 here; this script never sees the zip, only the built --tt.
        "gtfs": args.gtfs_source, "gtfs_credit": "Sofia Traffic (CC BY 4.0)",
        "gtfs_date": str(args.gtfs_date) if args.gtfs_date else None,
        "service_date": str(tt.service_date), "seed": args.seed, "per_barrier": args.n,
        "walk_kmh": WALK_SPEED_KMH, "detour": DETOUR_FACTOR, "cutoff_s": CUTOFF,
        "near_m": NEAR_M, "max_snap_m": SNAP_M, "max_route_m": MAX_ROUTE_M,
        "allowance_s": {str(h): early_allowance(h, predicted=True) for h in HORIZONS},
        "groups": {k: summarize([r for r in rows if r["group"] == k or
                                 (k == "barriers" and r["group"] != "city")]) for k in groups},
    }
    args.out.mkdir(parents=True, exist_ok=True)
    data = io.StringIO()
    writer = csv.DictWriter(data, fieldnames=rows[0], lineterminator="\n")
    writer.writeheader()
    writer.writerows(rows)
    (args.out / "walk-detours.csv.gz").write_bytes(gzip.compress(data.getvalue().encode(), mtime=0))
    (args.out / "walk-detours.json").write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(summary["groups"]["barriers"]))
    print(json.dumps(summary["groups"]["city"]))


if __name__ == "__main__":
    main()
