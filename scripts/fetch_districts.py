"""Build meetup/data/districts-sofia.json from OpenStreetMap (Overpass).

    uv run python scripts/fetch_districts.py                 # live fetch (one POST)
    uv run python scripts/fetch_districts.py --raw FILE.json # convert a saved Overpass response

Queries place=suburb|quarter nodes inside Столична община, then keeps a hand-picked list of the well-known
residential districts and the centre (KEEP, by OSM node id). Coordinates come from OSM; the display name
is OSM's with the "ж.к."/"кв." prefix dropped, and ``names`` adds name:en and Latin spellings.

Data: © OpenStreetMap contributors, ODbL. Never run at app runtime or Docker build.
"""
from __future__ import annotations

import argparse
import json
import re
import urllib.parse
import urllib.request
from datetime import date
from pathlib import Path

URL = "https://overpass.kumi.systems/api/interpreter"
QUERY = """[out:json][timeout:90];
area["name"="Столична община"]["boundary"="administrative"]->.a;
node(area.a)["place"~"^(suburb|quarter)$"]["name"];
out;
"""
OUT = Path(__file__).resolve().parent.parent / "meetup" / "data" / "districts-sofia.json"
SOURCE = "© OpenStreetMap contributors, ODbL"
DEFAULT_RADIUS = 1200
BIG = 1500

# OSM node id -> (extra Latin/English spellings people type, radius_m)
KEEP: dict[int, tuple[list[str], int]] = {
    2210988160: (["centre", "center", "city centre", "city center", "downtown", "tsentar"], DEFAULT_RADIUS),
    253528701: (["lozenets", "lozenec"], DEFAULT_RADIUS),
    243841474: (["studentski grad", "student city"], DEFAULT_RADIUS),
    215427110: (["mladost", "mladost 1"], BIG),  # the bare name goes to the first of the four
    215427119: (["mladost 2"], BIG),
    215427125: (["mladost 3"], BIG),
    215427132: (["mladost 4"], BIG),
    6463746115: (["lyulin", "liulin", "lulin"], BIG),
    267391523: (["nadezhda", "nadejda", "nadezhda 1"], BIG),  # the bare name goes to Nadezhda 1
    2178229641: (["izgrev"], DEFAULT_RADIUS),
    2178229747: (["iztok"], DEFAULT_RADIUS),
    9491749733: (["druzhba"], DEFAULT_RADIUS),
    683965055: (["darvenitsa"], DEFAULT_RADIUS),
    6463746116: (["ovcha kupel"], DEFAULT_RADIUS),
    253245134: (["borovo"], DEFAULT_RADIUS),
    253245119: (["krasno selo"], DEFAULT_RADIUS),
    253244820: (["hipodruma", "hippodrome", "hipodruma"], DEFAULT_RADIUS),
    253525981: (["gotse delchev", "goce delchev"], DEFAULT_RADIUS),
    255724684: (["banishora"], DEFAULT_RADIUS),
    2178223630: (["serdika"], DEFAULT_RADIUS),
    2268195773: (["malinova dolina"], DEFAULT_RADIUS),
    685482416: (["dianabad"], DEFAULT_RADIUS),
    6463720220: (["manastirski livadi"], DEFAULT_RADIUS),
    251159479: (["hadzhi dimitar", "hadji dimitar"], DEFAULT_RADIUS),
    1699688008: (["boyana"], DEFAULT_RADIUS),
    3670418270: (["poduyane"], DEFAULT_RADIUS),
    253016513: (["zapaden park", "west park"], DEFAULT_RADIUS),
    3111679025: (["geo milev"], DEFAULT_RADIUS),
}
_PREFIX = re.compile(r"^(ж\.к\.|кв\.|в\.з\.|м\.)\s*")


def convert(raw: dict) -> list[dict]:
    by_id = {e["id"]: e for e in raw.get("elements", []) if e.get("tags") and "lat" in e}
    out = []
    for oid, (extra, radius) in KEEP.items():
        e = by_id.get(oid)
        if e is None:
            raise SystemExit(f"node {oid} missing from the Overpass response")
        name = _PREFIX.sub("", e["tags"]["name"]).strip()
        names: list[str] = []
        for n in [name, (e["tags"].get("name:en") or "").strip(), *extra]:
            if n and n not in names:
                names.append(n)
        out.append({"name": name, "names": names, "lat": round(e["lat"], 5), "lon": round(e["lon"], 5),
                    "radius_m": radius})
    return out


def fetch() -> dict:
    req = urllib.request.Request(
        URL, data=("data=" + urllib.parse.quote(QUERY)).encode(),
        headers={"User-Agent": "sofia-meetup-districts"},
    )
    with urllib.request.urlopen(req, timeout=120) as r:
        return json.load(r)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--raw", type=Path, help="convert an existing Overpass JSON instead of fetching")
    ap.add_argument("--out", type=Path, default=OUT)
    a = ap.parse_args()
    raw = json.loads(a.raw.read_text()) if a.raw else fetch()
    doc = {"source": SOURCE, "fetched": date.today().isoformat(), "districts": convert(raw)}
    a.out.parent.mkdir(parents=True, exist_ok=True)
    a.out.write_text(json.dumps(doc, ensure_ascii=False, indent=1) + "\n")
    print(f"{len(doc['districts'])} districts -> {a.out}")


if __name__ == "__main__":
    main()
