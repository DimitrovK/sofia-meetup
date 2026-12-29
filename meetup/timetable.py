"""GTFS -> compact, RAPTOR-friendly timetable for one service date.

Layout notes for the router:
  * stop indices cover every row of stops.txt (stations, entrances too); only
    stops that appear in ``stop_patterns`` are boardable.
  * times are int32 seconds since service-date midnight. Trips from the
    previous service day that run past 24:00 are included, shifted by -86400,
    so their ids carry an ``@prev`` suffix (ids stay unique per trip index).
  * within a pattern, trips are sorted by first departure and never overtake
    each other (non-FIFO trips are split into their own pattern).
"""
from __future__ import annotations

import csv
import math
import pickle
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, timedelta
from pathlib import Path

import numpy as np

DAY = 86400
PARENT_FOOTPATH_SECONDS = 60
PREV_SUFFIX = "@prev"


@dataclass
class RouteInfo:
    short_name: str
    type: int
    color: str


@dataclass
class Pattern:
    route_id: str
    stops: np.ndarray  # int32 (n_stops,)
    trips: np.ndarray  # int32 (n_trips,) global trip idx, sorted by first departure
    arr: np.ndarray  # int32 (n_trips, n_stops)
    dep: np.ndarray  # int32 (n_trips, n_stops)


@dataclass
class Timetable:
    service_date: date
    stop_ids: list[str]
    stop_names: list[str]
    stop_lat: np.ndarray
    stop_lon: np.ndarray
    stop_index: dict[str, int]
    parent: np.ndarray
    routes: dict[str, RouteInfo]
    patterns: list[Pattern]
    stop_patterns: list[list[tuple[int, int]]]
    footpaths: list[list[tuple[int, int]]]
    trip_ids: list[str]
    trip_pattern: np.ndarray
    trip_headsign: list[str]
    metro_shapes: dict[str, list[list[float]]]
    metro_stations: list[int]
    # route_id -> one simplified [lon, lat] line per direction (longest shape of that direction). Pickles built
    # before 2026-12-28 lack it: read with getattr(tt, "route_shapes", None).
    route_shapes: dict[str, list[list[list[float]]]] = field(default_factory=dict)


def _rows(path: Path):
    if not path.exists():
        return
    with path.open(newline="", encoding="utf-8-sig") as f:
        yield from csv.DictReader(f)


def parse_time(s: str) -> int:
    h, m, sec = s.strip().split(":")
    return int(h) * 3600 + int(m) * 60 + int(sec)


def _active_services(gtfs_dir: Path, day: date) -> set[str]:
    key = day.strftime("%Y%m%d")
    active: set[str] = set()
    removed: set[str] = set()
    for r in _rows(gtfs_dir / "calendar_dates.txt"):
        if r["date"] != key:
            continue
        (active if r["exception_type"] == "1" else removed).add(r["service_id"])
    return active - removed


def _translations(gtfs_dir: Path) -> tuple[dict[str, str], dict[str, str]]:
    stops: dict[str, str] = {}
    heads: dict[str, str] = {}
    for r in _rows(gtfs_dir / "translations.txt"):
        if r["language"] != "en" or not r["field_value"]:
            continue
        if r["table_name"] == "stops" and r["field_name"] == "stop_name":
            stops[r["field_value"]] = r["translation"]
        elif r["table_name"] == "trips" and r["field_name"] == "trip_headsign":
            heads[r["field_value"]] = r["translation"]
    return stops, heads


def _read_stop_times(path: Path, wanted: set[str], stop_index: dict[str, int]):
    """trip_id -> (stop idx list, arr list, dep list) in stop_sequence order."""
    raw: dict[str, list] = defaultdict(list)
    for r in _rows(path):
        tid = r["trip_id"]
        if tid not in wanted:
            continue
        si = stop_index.get(r["stop_id"])
        if si is None:
            continue
        a, d = r["arrival_time"].strip(), r["departure_time"].strip()
        raw[tid].append(
            (int(r["stop_sequence"]), si, parse_time(a) if a else None, parse_time(d) if d else None)
        )
    out = {}
    for tid, rows in raw.items():
        rows.sort(key=lambda x: x[0])
        stops, arr, dep = [], [], []
        last = None
        for _, si, a, d in rows:
            a = a if a is not None else (d if d is not None else last)
            d = d if d is not None else a
            if a is None:  # leading stop without any time
                continue
            stops.append(si)
            arr.append(a)
            dep.append(d)
            last = d
        if len(stops) >= 2:
            out[tid] = (stops, arr, dep)
    return out


def _split_non_overtaking(order, arr, dep):
    """Greedy split of trips (sorted by first dep) into groups without overtaking."""
    groups: list[list[int]] = []
    for k in order:
        for g in groups:
            last = g[-1]
            if np.all(arr[k] >= arr[last]) and np.all(dep[k] >= dep[last]):
                g.append(k)
                break
        else:
            groups.append([k])
    return groups


def _metro_shapes(gtfs_dir: Path, metro_routes: set[str]) -> dict[str, list[list[float]]]:
    shape_route: dict[str, str] = {}
    for r in _rows(gtfs_dir / "trips.txt"):
        if r["route_id"] in metro_routes and r.get("shape_id"):
            shape_route[r["shape_id"]] = r["route_id"]
    pts: dict[str, list] = defaultdict(list)
    for r in _rows(gtfs_dir / "shapes.txt"):
        sid = r["shape_id"]
        if sid in shape_route:
            pts[sid].append((int(r["shape_pt_sequence"]), float(r["shape_pt_lon"]), float(r["shape_pt_lat"])))

    def length(line):
        return sum(abs(b[0] - a[0]) + abs(b[1] - a[1]) for a, b in zip(line, line[1:]))

    best: dict[str, list[list[float]]] = {}
    for sid, p in pts.items():
        line = [[lon, lat] for _, lon, lat in sorted(p)]
        rid = shape_route[sid]
        if rid not in best or length(line) > length(best[rid]):
            best[rid] = line
    return dict(sorted(best.items()))


def simplify(line: list[list[float]], tol_m: float = 5.0) -> list[list[float]]:
    """Ramer-Douglas-Peucker on [lon, lat] points (local metric projection), keeping both ends."""
    if len(line) < 3:
        return [list(p) for p in line]
    a = np.asarray(line, dtype=np.float64)
    k = math.cos(math.radians(float(a[:, 1].mean())))
    xy = np.column_stack((a[:, 0] * k * 111_320.0, a[:, 1] * 110_540.0))
    keep = np.zeros(len(a), dtype=bool)
    keep[0] = keep[-1] = True
    stack = [(0, len(a) - 1)]
    while stack:
        i, j = stack.pop()
        if j <= i + 1:
            continue
        p, q = xy[i], xy[j]
        seg = q - p
        n = float(np.hypot(*seg))
        mid = xy[i + 1:j]
        if n == 0:
            d = np.hypot(*(mid - p).T)
        else:
            d = np.abs(seg[0] * (mid[:, 1] - p[1]) - seg[1] * (mid[:, 0] - p[0])) / n
        m = int(np.argmax(d))
        if d[m] > tol_m:
            keep[i + 1 + m] = True
            stack += [(i, i + 1 + m), (i + 1 + m, j)]
    return [[round(float(x), 5), round(float(y), 5)] for x, y in a[keep]]


def _route_shapes(gtfs_dir: Path, wanted: set[str]) -> dict[str, list[list[list[float]]]]:
    """Per route: its longest shape, plus the longest one that starts > 300 m away (the other direction; the
    Sofia feed has no direction_id). Simplified to ~5 m."""
    shape_route: dict[str, str] = {}
    for r in _rows(gtfs_dir / "trips.txt"):
        if r["route_id"] in wanted and r.get("shape_id"):
            shape_route.setdefault(r["shape_id"], r["route_id"])
    pts: dict[str, list] = defaultdict(list)
    for r in _rows(gtfs_dir / "shapes.txt"):
        sid = r["shape_id"]
        if sid in shape_route:
            pts[sid].append((int(r["shape_pt_sequence"]), float(r["shape_pt_lon"]), float(r["shape_pt_lat"])))

    def metres(a, b):
        k = math.cos(math.radians((a[1] + b[1]) / 2))
        return math.hypot((b[0] - a[0]) * k * 111_320.0, (b[1] - a[1]) * 110_540.0)

    def length(line):
        return sum(metres(a, b) for a, b in zip(line, line[1:]))

    by_route: dict[str, list[list[list[float]]]] = defaultdict(list)
    for sid in sorted(pts):
        by_route[shape_route[sid]].append([[lon, lat] for _, lon, lat in sorted(pts[sid])])
    out: dict[str, list[list[list[float]]]] = {}
    for rid in sorted(by_route):
        kept: list[list[list[float]]] = []
        for line in sorted(by_route[rid], key=length, reverse=True):
            if len(kept) == 2:
                break
            if all(metres(line[0], k[0]) > 300 for k in kept):
                kept.append(line)
        out[rid] = [simplify(line) for line in kept]
    return out


def build_timetable(gtfs_dir: Path, service_date: date) -> Timetable:
    gtfs_dir = Path(gtfs_dir)
    en_stops, en_heads = _translations(gtfs_dir)

    # stops
    stop_ids, stop_names, lat, lon, parent_id, boardable = [], [], [], [], [], []
    for r in _rows(gtfs_dir / "stops.txt"):
        stop_ids.append(r["stop_id"])
        name = r["stop_name"]
        stop_names.append(en_stops.get(name, name))
        lat.append(float(r["stop_lat"]))
        lon.append(float(r["stop_lon"]))
        parent_id.append(r.get("parent_station") or "")
        boardable.append((r.get("location_type") or "0") == "0")
    stop_index = {s: i for i, s in enumerate(stop_ids)}
    parent = np.array([stop_index.get(p, -1) if p else -1 for p in parent_id], dtype=np.int32)

    # routes
    routes = {
        r["route_id"]: RouteInfo(r["route_short_name"], int(r["route_type"]), r.get("route_color") or "")
        for r in _rows(gtfs_dir / "routes.txt")
    }

    # trips active today / yesterday
    svc_today = _active_services(gtfs_dir, service_date)
    svc_prev = _active_services(gtfs_dir, service_date - timedelta(days=1))
    trip_meta: dict[str, tuple[str, str]] = {}
    today_trips: set[str] = set()
    prev_trips: set[str] = set()
    for r in _rows(gtfs_dir / "trips.txt"):
        tid, sid = r["trip_id"], r["service_id"]
        if r["route_id"] not in routes:
            continue
        if sid in svc_today:
            today_trips.add(tid)
        if sid in svc_prev:
            prev_trips.add(tid)
        if sid in svc_today or sid in svc_prev:
            head = r.get("trip_headsign", "")
            trip_meta[tid] = (r["route_id"], en_heads.get(head, head))

    times = _read_stop_times(gtfs_dir / "stop_times.txt", today_trips | prev_trips, stop_index)

    # collect (id, route, headsign, stops, arr, dep)
    entries = []
    for tid in sorted(times):
        stops, arr, dep = times[tid]
        route_id, head = trip_meta[tid]
        if tid in today_trips:
            entries.append((tid, route_id, head, stops, arr, dep))
        if tid in prev_trips and max(arr + dep) >= DAY:
            entries.append(
                (tid + PREV_SUFFIX, route_id, head, stops, [t - DAY for t in arr], [t - DAY for t in dep])
            )

    # patterns
    keyed: dict[tuple, list[int]] = defaultdict(list)
    for e, (_, route_id, _, stops, _, _) in enumerate(entries):
        keyed[(route_id, tuple(stops))].append(e)

    patterns: list[Pattern] = []
    trip_ids: list[str] = []
    trip_headsign: list[str] = []
    trip_pattern: list[int] = []
    for (route_id, stops), members in sorted(keyed.items(), key=lambda kv: (kv[0][0], kv[0][1])):
        members.sort(key=lambda e: (entries[e][5][0], entries[e][0]))
        arr = np.array([entries[e][4] for e in members], dtype=np.int32)
        dep = np.array([entries[e][5] for e in members], dtype=np.int32)
        for group in _split_non_overtaking(range(len(members)), arr, dep):
            idxs = []
            for k in group:
                e = entries[members[k]]
                idxs.append(len(trip_ids))
                trip_ids.append(e[0])
                trip_headsign.append(e[2])
                trip_pattern.append(len(patterns))
            patterns.append(
                Pattern(route_id, np.array(stops, dtype=np.int32), np.array(idxs, dtype=np.int32), arr[group], dep[group])
            )

    n = len(stop_ids)
    stop_patterns: list[list[tuple[int, int]]] = [[] for _ in range(n)]
    for pi, p in enumerate(patterns):
        for pos, s in enumerate(p.stops.tolist()):
            stop_patterns[s].append((pi, pos))

    # footpaths: transfers.txt + 60 s between boardable platforms of one parent
    fp: list[dict[int, int]] = [dict() for _ in range(n)]

    def add(a: int, b: int, secs: int):
        if a != b and (b not in fp[a] or secs < fp[a][b]):
            fp[a][b] = secs

    for r in _rows(gtfs_dir / "transfers.txt"):
        if r.get("transfer_type") == "3" or not r.get("min_transfer_time"):
            continue
        a, b = stop_index.get(r["from_stop_id"]), stop_index.get(r["to_stop_id"])
        if a is not None and b is not None:
            add(a, b, int(r["min_transfer_time"]))
    children: dict[int, list[int]] = defaultdict(list)
    for i in range(n):
        if parent[i] >= 0 and boardable[i]:
            children[int(parent[i])].append(i)
    for kids in children.values():
        for a in kids:
            for b in kids:
                add(a, b, PARENT_FOOTPATH_SECONDS)
    footpaths = [sorted(d.items()) for d in fp]

    # metro
    metro_routes = {rid for rid, ri in routes.items() if ri.type == 1}
    metro_stops: set[int] = set()
    for p in patterns:
        if p.route_id in metro_routes:
            for s in p.stops.tolist():
                metro_stops.add(int(parent[s]) if parent[s] >= 0 else s)

    return Timetable(
        service_date=service_date,
        stop_ids=stop_ids,
        stop_names=stop_names,
        stop_lat=np.array(lat, dtype=np.float32),
        stop_lon=np.array(lon, dtype=np.float32),
        stop_index=stop_index,
        parent=parent,
        routes=routes,
        patterns=patterns,
        stop_patterns=stop_patterns,
        footpaths=footpaths,
        trip_ids=trip_ids,
        trip_pattern=np.array(trip_pattern, dtype=np.int32),
        trip_headsign=trip_headsign,
        metro_shapes=_metro_shapes(gtfs_dir, metro_routes),
        metro_stations=sorted(metro_stops),
        route_shapes=_route_shapes(gtfs_dir, {p.route_id for p in patterns}),
    )


def save(tt: Timetable, path: Path) -> None:
    with Path(path).open("wb") as f:
        pickle.dump(tt, f, protocol=pickle.HIGHEST_PROTOCOL)


def load(path: Path) -> Timetable:
    with Path(path).open("rb") as f:
        return pickle.load(f)
