"""Build a pickled Timetable: python -m meetup.build --date YYYY-MM-DD|today --out data/"""
from __future__ import annotations

import argparse
import tempfile
import time
import tracemalloc
import zipfile
from datetime import date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import httpx

from meetup.timetable import Timetable, build_timetable, save

GTFS_URL = "https://gtfs.sofiatraffic.bg/api/v1/static"


def resolve_date(value: str) -> date:
    if value == "today":
        return datetime.now(ZoneInfo("Europe/Sofia")).date()
    return date.fromisoformat(value)


def download(url: str, dest: Path) -> None:
    with httpx.stream("GET", url, follow_redirects=True, timeout=120) as r:
        r.raise_for_status()
        with dest.open("wb") as f:
            for chunk in r.iter_bytes():
                f.write(chunk)


def build_for(service_date: date) -> Timetable:
    """Download the current static feed and build the timetable for ``service_date`` (blocking)."""
    with tempfile.TemporaryDirectory() as tmp:
        zip_path = Path(tmp) / "gtfs.zip"
        download(GTFS_URL, zip_path)
        gtfs_dir = Path(tmp) / "gtfs"
        with zipfile.ZipFile(zip_path) as z:
            z.extractall(gtfs_dir)
        return build_timetable(gtfs_dir, service_date)


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(prog="meetup.build")
    ap.add_argument("--date", required=True, help="YYYY-MM-DD or 'today' (Europe/Sofia)")
    ap.add_argument("--out", type=Path, required=True)
    ap.add_argument("--zip", type=Path, help="use a local GTFS zip instead of downloading")
    args = ap.parse_args(argv)

    service_date = resolve_date(args.date)
    args.out.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory() as tmp:
        zip_path = args.zip
        if zip_path is None:
            zip_path = Path(tmp) / "gtfs.zip"
            download(GTFS_URL, zip_path)
        gtfs_dir = Path(tmp) / "gtfs"
        with zipfile.ZipFile(zip_path) as z:
            z.extractall(gtfs_dir)
        tracemalloc.start()
        t0 = time.perf_counter()
        tt = build_timetable(gtfs_dir, service_date)
        secs = time.perf_counter() - t0
        _, peak = tracemalloc.get_traced_memory()
        tracemalloc.stop()

    path = args.out / f"tt-{service_date:%Y%m%d}.pkl"
    save(tt, path)
    print(
        f"{service_date}: {len(tt.stop_ids)} stops, {len(tt.trip_ids)} trips, "
        f"{len(tt.patterns)} patterns, {sum(map(len, tt.footpaths))} footpaths, "
        f"{len(tt.metro_stations)} metro stations, {sorted(tt.metro_shapes)} shapes"
    )
    print(f"built in {secs:.1f}s, tracemalloc peak {peak / 1e6:.0f} MB, wrote {path} ({path.stat().st_size / 1e6:.1f} MB)")


if __name__ == "__main__":
    main()
