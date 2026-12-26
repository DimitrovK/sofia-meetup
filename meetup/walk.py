"""Walking access from a coordinate to nearby boardable stops."""
from __future__ import annotations

import numpy as np

from meetup.timetable import Timetable

EARTH_RADIUS_M = 6_371_000.0
WALK_SPEED_KMH = 5.0
DETOUR_FACTOR = 1.3  # straight-line distance -> street distance


def haversine_m(lat1, lon1, lat2, lon2):
    """Great-circle distance in metres; works on scalars and numpy arrays."""
    p1, p2 = np.radians(lat1), np.radians(lat2)
    dphi = p2 - p1
    dlam = np.radians(np.asarray(lon2) - lon1)
    a = np.sin(dphi / 2) ** 2 + np.cos(p1) * np.cos(p2) * np.sin(dlam / 2) ** 2
    d = 2 * EARTH_RADIUS_M * np.arcsin(np.sqrt(a))
    return float(d) if np.ndim(d) == 0 else d


def walk_seconds(dist_m: float) -> int:
    return round(dist_m * DETOUR_FACTOR / (WALK_SPEED_KMH * 1000 / 3600))


def nearby_stops(tt: Timetable, lat: float, lon: float, radius_m: float = 800) -> list[tuple[int, int]]:
    """Boardable stops within ``radius_m`` straight-line metres, as (stop idx, walk seconds).

    Only stops that some pattern serves are returned: parent stations, entrances
    and unused stops are excluded. Result is sorted by walk time.
    """
    d = haversine_m(lat, lon, tt.stop_lat.astype(np.float64), tt.stop_lon.astype(np.float64))
    boardable = np.fromiter((len(p) > 0 for p in tt.stop_patterns), dtype=bool, count=len(tt.stop_patterns))
    idx = np.flatnonzero((d <= radius_m) & boardable)
    idx = idx[np.argsort(d[idx], kind="stable")]
    return [(int(i), walk_seconds(float(d[i]))) for i in idx]
