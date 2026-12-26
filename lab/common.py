"""Shared helpers for the measurement scripts (sampling, percentiles)."""
from __future__ import annotations

import math
import random
from typing import Sequence

import numpy as np

from meetup.timetable import Timetable
from meetup.walk import nearby_stops

SEED = 1226
SERVICE_DATE = "2027-01-05"
TT_PATH = "data/tt-20270105.pkl"
MARGIN_M = 3000.0


def metro_bbox(tt: Timetable, margin_m: float = MARGIN_M) -> tuple[float, float, float, float]:
    """(lat_min, lat_max, lon_min, lon_max) of the metro stations expanded by ``margin_m``."""
    lats = [float(tt.stop_lat[i]) for i in tt.metro_stations]
    lons = [float(tt.stop_lon[i]) for i in tt.metro_stations]
    lat0 = (min(lats) + max(lats)) / 2
    dlat = math.degrees(margin_m / 6_371_000.0)
    dlon = dlat / math.cos(math.radians(lat0))
    return min(lats) - dlat, max(lats) + dlat, min(lons) - dlon, max(lons) + dlon


class OriginSampler:
    """Uniform random points in the bbox, rejecting those with no stop within 800 m."""

    def __init__(self, tt: Timetable, rng: random.Random):
        self.tt, self.rng = tt, rng
        self.bbox = metro_bbox(tt)
        self.rejections = 0

    def point(self) -> tuple[float, float]:
        la0, la1, lo0, lo1 = self.bbox
        while True:
            p = (self.rng.uniform(la0, la1), self.rng.uniform(lo0, lo1))
            if nearby_stops(self.tt, *p):
                return p
            self.rejections += 1

    def pair(self):
        return self.point(), self.point()


def pctl(values: Sequence[float], q: float) -> float | None:
    """Linear-interpolation percentile (q in 0..100); None for an empty list."""
    if len(values) == 0:
        return None
    return float(np.percentile(np.asarray(values, dtype=float), q))
