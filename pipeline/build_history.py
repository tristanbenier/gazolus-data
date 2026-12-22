"""Builds the price history published with the app, from the official daily files.

Each daily file is a ZIP holding one XML document: for every station, the last known price of
each fuel at the end of the day. The script keeps the last 31 days, reuses the days already
published, downloads only the missing ones, and writes one JSON file per shard:

    data/meta.json   {"version": 1, "start": "2026-11-21", "days": [...], "updated": "..."}
    data/01.json     {"version": 1, "start": "2026-11-21", "stations": {"01000001": {"gazole": [1860, null, ...]}}}

A shard holds the stations whose id, left-padded to 8 digits, starts with the same two digits.
Each array holds one price per day from `start`, in thousandths of a euro, or null when unknown.
Only the standard library is used.
"""

from __future__ import annotations

import argparse
import datetime as dt
import io
import json
import shutil
import sys
import time
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path

VERSION = 1
WINDOW_DAYS = 31
# Same rule as the live prices in the app: a price not updated for 30 days is ignored.
MAX_AGE_DAYS = 30
SOURCE = "https://donnees.roulez-eco.fr/opendata/jour/{date}"
FUELS = {"Gazole": "gazole", "SP95": "sp95", "SP98": "sp98", "E10": "e10", "E85": "e85", "GPLc": "gplc"}
# Prices outside this range (in thousandths of a euro) are errors in the source.
PRICE_RANGE = (100, 9999)
# A day with fewer stations is probably a broken file.
MIN_STATIONS = 1000
# Seconds before a new attempt, multiplied by the attempt number.
RETRY_DELAY = 5

Day = dict[str, dict[str, int]]  # station id -> fuel -> price


def window(today: dt.date) -> list[dt.date]:
    """The 31 days before today; today's file is not complete yet."""
    return [today - dt.timedelta(days=offset) for offset in range(WINDOW_DAYS, 0, -1)]


def station_id(raw: str) -> str | None:
    return raw.zfill(8) if raw.isdigit() and len(raw) <= 8 else None


def shard_of(station: str) -> str:
    return station[:2]


def parse_price(raw: str | None) -> int | None:
    try:
        value = float(raw or "")
    except ValueError:
        return None
    # Old files give thousandths ("1860"), recent ones euros ("1.86").
    price = round(value if value > 100 else value * 1000)
    return price if PRICE_RANGE[0] <= price <= PRICE_RANGE[1] else None


def parse_date(raw: str | None) -> dt.date | None:
    try:
        return dt.date.fromisoformat((raw or "")[:10])
    except ValueError:
        return None


def parse_day(xml: bytes, day: dt.date) -> Day:
    """Prices in force at the end of `day`: recent enough and not out of stock."""
    prices: Day = {}
    for _, element in ET.iterparse(io.BytesIO(xml), events=("end",)):
        if element.tag != "pdv":
            continue
        station = station_id(element.get("id", ""))
        if station:
            short = set()
            for shortage in element.iter("rupture"):
                start = parse_date(shortage.get("debut"))
                end = parse_date(shortage.get("fin"))
                if start and start <= day and (end is None or end >= day):
                    short.add(shortage.get("nom"))
            for item in element.iter("prix"):
                fuel = FUELS.get(item.get("nom", ""))
                updated = parse_date(item.get("maj"))
                price = parse_price(item.get("valeur"))
                if not fuel or item.get("nom") in short or price is None or updated is None:
                    continue
                if dt.timedelta(0) <= day - updated <= dt.timedelta(days=MAX_AGE_DAYS):
                    prices.setdefault(station, {})[fuel] = price
        element.clear()
    return prices


def download(day: dt.date, source: str = SOURCE, attempts: int = 3) -> bytes | None:
    """The XML of one day, or None when the file is not available (yet, or any more)."""
    url = source.format(date=day.strftime("%Y%m%d"))
    for attempt in range(attempts):
        try:
            request = urllib.request.Request(url, headers={"User-Agent": "gazolus-history"})
            with urllib.request.urlopen(request, timeout=60) as response:
                body = response.read()
            break
        except (urllib.error.URLError, TimeoutError) as error:
            if attempt == attempts - 1:
                print(f"{day}: download failed ({error})", file=sys.stderr)
                return None
            time.sleep(RETRY_DELAY * (attempt + 1))
    # A missing day is answered with HTTP 200 and an HTML page: check the content itself.
    if not zipfile.is_zipfile(io.BytesIO(body)):
        print(f"{day}: no daily file", file=sys.stderr)
        return None
    with zipfile.ZipFile(io.BytesIO(body)) as archive:
        names = [name for name in archive.namelist() if name.lower().endswith(".xml")]
        return archive.read(names[0]) if names else None


def read_previous(folder: Path | None, days: list[dt.date]) -> dict[dt.date, Day]:
    """Days already published that are still in the window."""
    if not folder or not (folder / "meta.json").is_file():
        return {}
    try:
        meta = json.loads((folder / "meta.json").read_text())
        if meta.get("version") != VERSION:
            return {}
        start = dt.date.fromisoformat(meta["start"])
        kept = {dt.date.fromisoformat(day) for day in meta["days"]} & set(days)
        result: dict[dt.date, Day] = {day: {} for day in kept}
        for path in folder.glob("[0-9][0-9].json"):
            for station, fuels in json.loads(path.read_text())["stations"].items():
                for fuel, values in fuels.items():
                    for index, price in enumerate(values):
                        day = start + dt.timedelta(days=index)
                        if price is not None and day in result:
                            result[day].setdefault(station, {})[fuel] = price
        return result
    except (OSError, ValueError, KeyError, TypeError) as error:
        print(f"Previous history unreadable, rebuilt from scratch ({error})", file=sys.stderr)
        return {}


def build(by_day: dict[dt.date, Day], days: list[dt.date]) -> dict[str, dict]:
    """One document per shard, plus "meta"."""
    shards: dict[str, dict] = {}
    for index, day in enumerate(days):
        for station, fuels in by_day.get(day, {}).items():
            stations = shards.setdefault(shard_of(station), {})
            for fuel, price in fuels.items():
                stations.setdefault(station, {}).setdefault(fuel, [None] * len(days))[index] = price
    start = days[0].isoformat()
    documents = {
        shard: {"version": VERSION, "start": start, "stations": dict(sorted(stations.items()))}
        for shard, stations in sorted(shards.items())
    }
    documents["meta"] = {
        "version": VERSION,
        "start": start,
        "days": [day.isoformat() for day in days if day in by_day],
        "updated": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
    }
    return documents


def validate(
    documents: dict[str, dict],
    days: list[dt.date],
    by_day: dict[dt.date, Day],
    min_stations: int = MIN_STATIONS,
) -> None:
    """Raises ValueError when the output must not be published."""
    meta = documents.get("meta")
    if not meta or not meta["days"]:
        raise ValueError("no day of data")
    for day, prices in by_day.items():
        if day in days and len(prices) < min_stations:
            raise ValueError(f"{day}: only {len(prices)} stations")
    for shard, document in documents.items():
        if shard == "meta":
            continue
        for station, fuels in document["stations"].items():
            if len(station) != 8 or shard_of(station) != shard:
                raise ValueError(f"{station} in shard {shard}")
            for fuel, values in fuels.items():
                if fuel not in FUELS.values() or len(values) != len(days):
                    raise ValueError(f"{station} {fuel}: bad series")
                if any(v is not None and not PRICE_RANGE[0] <= v <= PRICE_RANGE[1] for v in values):
                    raise ValueError(f"{station} {fuel}: price out of range")


def write(documents: dict[str, dict], folder: Path) -> None:
    if folder.exists():
        shutil.rmtree(folder)
    folder.mkdir(parents=True)
    for name, document in documents.items():
        (folder / f"{name}.json").write_text(json.dumps(document, separators=(",", ":")))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--out", type=Path, required=True, help="folder to write, replaced")
    parser.add_argument("--previous", type=Path, help="folder of the history published last time")
    parser.add_argument("--today", type=dt.date.fromisoformat, default=dt.date.today())
    parser.add_argument("--source", default=SOURCE, help="URL of a daily file, with {date}")
    parser.add_argument("--min-stations", type=int, default=MIN_STATIONS, help="per day")
    args = parser.parse_args(argv)

    days = window(args.today)
    by_day = read_previous(args.previous, days)
    print(f"Reused {len(by_day)} days")
    for day in days:
        if day in by_day:
            continue
        xml = download(day, args.source)
        if xml is not None:
            by_day[day] = parse_day(xml, day)
            print(f"{day}: {len(by_day[day])} stations")

    documents = build(by_day, days)
    try:
        validate(documents, days, by_day, args.min_stations)
    except ValueError as error:
        print(f"Invalid history, nothing written: {error}", file=sys.stderr)
        return 1
    write(documents, args.out)
    print(f"Wrote {len(documents) - 1} shards, {len(documents['meta']['days'])} days")
    return 0


if __name__ == "__main__":
    sys.exit(main())
