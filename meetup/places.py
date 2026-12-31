"""Real venues from an OpenStreetMap snapshot, indexed against the transit stops.

Places © OpenStreetMap contributors, ODbL.
"""
from __future__ import annotations

import gzip
import json
import re
import unicodedata
from dataclasses import dataclass
from pathlib import Path

import numpy as np

from meetup.timetable import Timetable
from meetup.walk import haversine_m, nearby_stops

DEFAULT_PATH = Path(__file__).parent / "data" / "places-sofia.json.gz"
VENUE_CATS = ("coffee", "food", "drinks", "shisha")
CATS = VENUE_CATS + ("any", "station")

_TRANSLIT = {
    "а": "a", "б": "b", "в": "v", "г": "g", "д": "d", "е": "e", "ж": "zh", "з": "z", "и": "i",
    "й": "y", "к": "k", "л": "l", "м": "m", "н": "n", "о": "o", "п": "p", "р": "r", "с": "s",
    "т": "t", "у": "u", "ф": "f", "х": "h", "ц": "ts", "ч": "ch", "ш": "sh", "щ": "sht",
    "ъ": "a", "ь": "y", "ю": "yu", "я": "ya",
}
# loanwords are spelled differently in Bulgarian: fold the variants to one form (after transliteration)
_FOLD = {"mall": "mol", "center": "tsentar", "centre": "tsentar", "tsentr": "tsentar", "sofiya": "sofia"}
_NON_WORD = re.compile(r"[^0-9a-z]+")
_LEAD_NUM = re.compile(r"\d+")
_MODE_ORDER = {1: 0, 0: 1, 11: 2, 3: 3}  # GTFS route_type: metro, tram, trolleybus, bus; others after


def _line_key(name: str, rtype: int) -> tuple:
    """By mode (metro, tram, trolleybus, bus, other), then leading number ("3" < "10" < "10TM"),
    then names without one ("E186")."""
    m = _LEAD_NUM.match(name)
    return (_MODE_ORDER.get(rtype, 4), rtype, m is None, int(m.group()) if m else 0, name)


def stop_lines(tt: Timetable, stops: list[int]) -> list[dict]:
    """[{"name": route short name, "type": GTFS route_type}] serving any of ``stops``, each
    (name, type) once, sorted by ``_line_key``."""
    seen: set[tuple[str, int]] = set()
    for s in stops:
        for pat, _ in tt.stop_patterns[s]:
            rid = tt.patterns[pat].route_id
            info = tt.routes.get(rid)
            seen.add((info.short_name, info.type) if info else (rid, 3))
    return [{"name": n, "type": t} for n, t in sorted(seen, key=lambda nt: _line_key(*nt))]


@dataclass
class Place:
    id: str
    name: str
    name_en: str | None
    cat: str
    kind: str
    lat: float
    lon: float
    opening_hours: str | None = None
    cuisine: str | None = None


def load_places(path: Path = DEFAULT_PATH) -> list[Place]:
    path = Path(path)
    raw = path.read_bytes()
    if path.suffix == ".gz":
        raw = gzip.decompress(raw)
    return [
        Place(
            id=r["id"], name=r["name"], name_en=r.get("name_en"), cat=r["cat"], kind=r["kind"],
            lat=r["lat"], lon=r["lon"], opening_hours=r.get("opening_hours"), cuisine=r.get("cuisine"),
        )
        for r in json.loads(raw)
    ]


def normalize(s: str) -> str:
    """Lowercase, Bulgarian Cyrillic -> Latin, strip accents and punctuation, collapse spaces."""
    s = "".join(_TRANSLIT.get(c, c) for c in s.casefold())
    s = unicodedata.normalize("NFKD", s)
    s = "".join(c for c in s if not unicodedata.combining(c))
    words = _NON_WORD.sub(" ", s).split()
    return " ".join(_FOLD.get(w, w) for w in words)


class PlaceIndex:
    def __init__(self, tt: Timetable, places: list[Place], access_radius_m: float = 500):
        self.tt = tt
        self.places = places
        self.by_id = {p.id: i for i, p in enumerate(places)}
        self.lat = np.array([p.lat for p in places], dtype=np.float64)
        self.lon = np.array([p.lon for p in places], dtype=np.float64)
        self.cat = np.array([p.cat for p in places], dtype=object)
        self.access: list[list[tuple[int, int]]] = [
            nearby_stops(tt, p.lat, p.lon, access_radius_m) for p in places
        ]
        pl, st, wk = [], [], []
        for i, acc in enumerate(self.access):
            for s, w in acc:
                pl.append(i), st.append(s), wk.append(w)
        self.acc_place = np.array(pl, dtype=np.int32)
        self.acc_stop = np.array(st, dtype=np.int32)
        self.acc_walk = np.array(wk, dtype=np.int32)
        self.has_access = np.array([len(a) > 0 for a in self.access], dtype=bool)
        self._entries = self._build_entries()

    # --- masks -------------------------------------------------------------
    def venue_mask(self, cat: str) -> np.ndarray:
        """Places suggestable as a venue in ``cat`` (coffee/food/drinks/shisha/any): never landmarks,
        never places without a boardable stop within the access radius."""
        cats = VENUE_CATS if cat == "any" else (cat,)
        return np.isin(self.cat, cats) & self.has_access

    def in_circle(self, lat: float, lon: float, radius_m: float) -> np.ndarray:
        if not len(self.places):
            return np.zeros(0, dtype=bool)
        return haversine_m(lat, lon, self.lat, self.lon) <= radius_m

    # --- search ------------------------------------------------------------
    def _build_entries(self) -> list[dict]:
        entries = []
        tt = self.tt
        for i, p in enumerate(self.places):
            names = [normalize(p.name)]
            if p.name_en:
                names.append(normalize(p.name_en))
            entries.append({
                "id": p.id, "name": p.name, "cat": p.cat, "lat": p.lat, "lon": p.lon,
                "norm": [n for n in names if n], "station": p.cat == "landmark", "pi": i,
            })
        parents = {int(p) for p in tt.parent if p >= 0}
        # a station is listed only when it can be a meeting place: a stop with service, or a parent with a
        # served platform (the same rule as fair.station_target). A dead stop with a served namesake nearby
        # is thereby replaced by it in its name cluster.
        served = {int(p) if p >= 0 else i for i, (pats, p) in enumerate(zip(tt.stop_patterns, tt.parent)) if pats}
        groups: dict[str, list[list[int]]] = {}
        for i in range(len(tt.stop_ids)):
            if tt.parent[i] >= 0:  # platform/entrance of a station: the station itself is listed
                continue
            if i not in served:
                continue
            n = normalize(tt.stop_names[i])
            if not n:
                continue
            clusters = groups.setdefault(n, [])
            for c in clusters:
                f = c[0]
                if haversine_m(float(tt.stop_lat[i]), float(tt.stop_lon[i]),
                               float(tt.stop_lat[f]), float(tt.stop_lon[f])) < 400:
                    c.append(i)
                    break
            else:
                clusters.append([i])
        for n, clusters in groups.items():
            for c in clusters:
                lat = np.array([float(tt.stop_lat[i]) for i in c])
                lon = np.array([float(tt.stop_lon[i]) for i in c])
                d = np.atleast_1d(haversine_m(lat.mean(), lon.mean(), lat, lon))
                par = [k for k, i in enumerate(c) if i in parents]
                k = par[0] if par else int(np.argmin(d))
                i = c[k]
                entries.append({
                    "id": f"stop:{tt.stop_ids[i]}", "name": tt.stop_names[i], "cat": "station",
                    "lat": float(tt.stop_lat[i]), "lon": float(tt.stop_lon[i]),
                    "norm": [n], "station": True, "si": i,
                })
        return entries

    @staticmethod
    def _level(tokens: list[str], n: str) -> int | None:
        """0 every token is a whole word of ``n``; 1 every token starts a word; 2 every token is a substring."""
        words = n.split()
        if all(t in words for t in tokens):
            return 0
        if all(any(w.startswith(t) for w in words) for t in tokens):
            return 1
        if all(t in n for t in tokens):
            return 2
        return None

    def search(self, q: str, limit: int = 8) -> list[dict]:
        nq = normalize(q)
        if len(nq) < 2:
            return []
        tokens = nq.split()
        scored = []
        for e in self._entries:
            best = None
            for src, n in enumerate(e["norm"]):  # src 0 = primary name, 1 = English name
                lv = self._level(tokens, n)
                if lv is None:
                    continue
                # primary whole, primary prefix, English whole, English prefix, substring anywhere
                rank = 4 if lv == 2 else src * 2 + lv
                if best is None or rank < best[0]:
                    best = (rank, len(n))
            if best is None:
                continue
            scored.append(((best[0], 0 if e["station"] else 1, best[1], e["id"]), e))
        scored.sort(key=lambda t: t[0])
        return [self._result(e) for _, e in scored[:limit]]

    def _result(self, e: dict) -> dict:
        """Stations carry the ``lines`` serving them (the stop and its platforms, as station_target
        resolves it); places the ``area`` they are in: the nearest stop's name (or None)."""
        out = {"id": e["id"], "name": e["name"], "cat": e["cat"], "lat": e["lat"], "lon": e["lon"]}
        tt = self.tt
        if "si" in e:
            si = e["si"]
            out["lines"] = stop_lines(tt, [si] + [int(c) for c in np.flatnonzero(tt.parent == si)])
        else:
            out["area"] = self.area_name(e["pi"])
        return out

    def area_name(self, i: int) -> str | None:
        """The name of the stop nearest to place ``i`` (its station's, for a platform), within 800 m."""
        p = self.places[i]
        acc = self.access[i] or nearby_stops(self.tt, p.lat, p.lon, 800)
        if not acc:
            return None
        s = min(acc, key=lambda sw: sw[1])[0]
        par = int(self.tt.parent[s])
        return self.tt.stop_names[par if par >= 0 else s]
