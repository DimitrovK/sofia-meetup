"""Build meetup/data/places-sofia.json.gz from OpenStreetMap (Overpass).

    uv run python scripts/fetch_places.py                 # live fetch (one POST)
    uv run python scripts/fetch_places.py --raw FILE.json # convert a saved Overpass response

Data: © OpenStreetMap contributors, ODbL. Never run at app runtime or Docker build.
"""
from __future__ import annotations

import argparse
import gzip
import json
import re
import urllib.parse
import urllib.request
from pathlib import Path

URL = "https://overpass.kumi.systems/api/interpreter"
BBOX = "42.60,23.18,42.80,23.50"
QUERY = f"""[out:json][timeout:120];
(
  nwr["amenity"~"^(cafe|restaurant|bar|pub|fast_food|hookah_lounge|ice_cream|biergarten|nightclub)$"]["name"]({BBOX});
  nwr["shop"="mall"]["name"]({BBOX});
  nwr["amenity"~"^(theatre|cinema|arts_centre)$"]["name"]({BBOX});
  nwr["tourism"~"^(museum|attraction)$"]["name"]({BBOX});
  nwr["leisure"="park"]["name"]({BBOX});
  nwr["hookah"~"yes|only"]({BBOX});
);
out center tags;
"""
OUT = Path(__file__).resolve().parent.parent / "meetup" / "data" / "places-sofia.json.gz"

AMENITY_CAT = {
    "cafe": "coffee", "ice_cream": "coffee",
    "restaurant": "food", "fast_food": "food",
    "bar": "drinks", "pub": "drinks", "biergarten": "drinks", "nightclub": "drinks",
    "hookah_lounge": "shisha",
    "theatre": "landmark", "cinema": "landmark", "arts_centre": "landmark",
}
TOURISM_CAT = {"museum": "landmark", "attraction": "landmark"}
SHISHA_NAME = re.compile(r"shisha|hookah|nargil|наргиле|шиша", re.I)


def classify(tags: dict) -> tuple[str, str] | None:
    """(cat, kind) for an OSM tag set, or None if it is not a place we keep."""
    found = None
    amen = tags.get("amenity")
    if amen in AMENITY_CAT:
        found = (AMENITY_CAT[amen], amen)
    elif tags.get("shop") == "mall":
        found = ("landmark", "mall")
    elif tags.get("tourism") in TOURISM_CAT:
        found = (TOURISM_CAT[tags["tourism"]], tags["tourism"])
    elif tags.get("leisure") == "park":
        found = ("landmark", "park")
    shisha = (
        amen == "hookah_lounge"
        or tags.get("hookah") in ("yes", "only")
        or bool(SHISHA_NAME.search(tags.get("name", "")))
    )
    if shisha and (found is None or found[0] != "landmark" or amen == "hookah_lounge"):
        return ("shisha", found[1] if found else "hookah")
    if shisha and found:  # a landmark (mall, theatre...) that merely has a hookah area stays a landmark
        return found
    return found


def convert(raw: dict) -> list[dict]:
    out = {}
    for el in raw.get("elements", []):
        tags = el.get("tags") or {}
        name = (tags.get("name") or "").strip()
        c = classify(tags)
        if not name or c is None:
            continue
        lat = el.get("lat", (el.get("center") or {}).get("lat"))
        lon = el.get("lon", (el.get("center") or {}).get("lon"))
        if lat is None or lon is None:
            continue
        rec = {
            "id": f"{el['type'][0]}{el['id']}",
            "name": name,
            "name_en": (tags.get("name:en") or "").strip() or None,
            "kind": c[1],
            "cat": c[0],
            "lat": round(lat, 6),
            "lon": round(lon, 6),
        }
        if tags.get("opening_hours"):
            rec["opening_hours"] = tags["opening_hours"]
        if tags.get("cuisine"):
            rec["cuisine"] = tags["cuisine"]
        out[rec["id"]] = rec
    return [out[k] for k in sorted(out)]


def fetch() -> dict:
    req = urllib.request.Request(
        URL, data=("data=" + urllib.parse.quote(QUERY)).encode(),
        headers={"User-Agent": "sofia-meetup-places"},
    )
    with urllib.request.urlopen(req, timeout=180) as r:
        return json.load(r)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--raw", type=Path, help="convert an existing Overpass JSON instead of fetching")
    ap.add_argument("--out", type=Path, default=OUT)
    a = ap.parse_args()
    raw = json.loads(a.raw.read_text()) if a.raw else fetch()
    places = convert(raw)
    a.out.parent.mkdir(parents=True, exist_ok=True)
    with gzip.GzipFile(a.out, "wb", mtime=0) as f:
        f.write(json.dumps(places, ensure_ascii=False, separators=(",", ":")).encode())
    counts: dict[str, int] = {}
    for p in places:
        counts[p["cat"]] = counts.get(p["cat"], 0) + 1
    print(f"{len(places)} places -> {a.out} ({a.out.stat().st_size} bytes)", counts)


if __name__ == "__main__":
    main()
