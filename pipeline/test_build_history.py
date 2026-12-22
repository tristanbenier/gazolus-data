from __future__ import annotations

import datetime as dt
import io
import json
import tempfile
import unittest
import zipfile
from pathlib import Path

import build_history as bh

# Missing days of the local source would otherwise wait between attempts.
bh.RETRY_DELAY = 0

TODAY = dt.date(2026, 12, 22)
YESTERDAY = TODAY - dt.timedelta(days=1)


def pdv(station_id: str, prices: str, shortages: str = "") -> str:
    return f'<pdv id="{station_id}" latitude="0" longitude="0" cp="01000" pop="R">{prices}{shortages}</pdv>'


def prix(name: str, value: str, updated: str) -> str:
    return f'<prix nom="{name}" id="1" maj="{updated}" valeur="{value}"/>'


def document(*stations: str) -> bytes:
    body = "".join(stations)
    # Same encoding as the official files.
    return f'<?xml version="1.0" encoding="ISO-8859-1"?><pdv_liste>{body}</pdv_liste>'.encode("latin-1")


class ParseDay(unittest.TestCase):
    def test_keeps_recent_prices_in_thousandths(self):
        xml = document(
            pdv("1000001", prix("Gazole", "1.86", "2026-12-21T00:43:00") + prix("E10", "1890", "2026-12-20 10:00:00")),
            pdv("75013025", prix("SP98", "1.989", "2026-12-21T08:00:00")),
        )
        self.assertEqual(
            bh.parse_day(xml, YESTERDAY),
            {"01000001": {"gazole": 1860, "e10": 1890}, "75013025": {"sp98": 1989}},
        )

    def test_drops_old_future_and_out_of_stock_prices(self):
        shortage = '<rupture id="3" nom="E85" debut="2026-12-01T10:00:00" fin="" type="temporaire"/>'
        ended = '<rupture id="2" nom="SP95" debut="2026-11-01T10:00:00" fin="2026-11-02T10:00:00" type="temporaire"/>'
        xml = document(
            pdv(
                "1000001",
                prix("Gazole", "1.86", "2026-11-20T00:00:00")  # 31 days old
                + prix("SP98", "1.99", "2026-11-21T00:00:00")  # 30 days old: kept
                + prix("E10", "1.89", "2026-12-22T00:00:00")  # after the day
                + prix("E85", "0.9", "2026-12-21T00:00:00")
                + prix("SP95", "1.9", "2026-12-21T00:00:00")
                + prix("GPLc", "abc", "2026-12-21T00:00:00"),
                shortage + ended,
            )
        )
        self.assertEqual(bh.parse_day(xml, YESTERDAY), {"01000001": {"sp98": 1990, "sp95": 1900}})


class Pipeline(unittest.TestCase):
    def setUp(self):
        self.folder = Path(tempfile.mkdtemp())
        (self.folder / "source").mkdir()
        self.source = (self.folder / "source").as_uri() + "/{date}"

    def publish_day(self, day: dt.date, price: str, station_id: str = "1000001"):
        archive = io.BytesIO()
        with zipfile.ZipFile(archive, "w") as zipped:
            updated = f"{day.isoformat()}T08:00:00"
            zipped.writestr("day.xml", document(pdv(station_id, prix("Gazole", price, updated))))
        (self.folder / "source" / day.strftime("%Y%m%d")).write_bytes(archive.getvalue())

    def run_pipeline(self, out: str, previous: str | None = None) -> int:
        args = ["--out", str(self.folder / out), "--today", TODAY.isoformat()]
        args += ["--source", self.source, "--min-stations", "1"]
        if previous:
            args += ["--previous", str(self.folder / previous)]
        return bh.main(args)

    def read(self, out: str, name: str) -> dict:
        return json.loads((self.folder / out / f"{name}.json").read_text())

    def test_builds_shards_with_gaps(self):
        self.publish_day(YESTERDAY, "1.86")
        self.publish_day(YESTERDAY - dt.timedelta(days=2), "1.85")
        # A missing day is answered with a web page, not a ZIP.
        (self.folder / "source" / (YESTERDAY - dt.timedelta(days=1)).strftime("%Y%m%d")).write_text("<html/>")
        self.assertEqual(self.run_pipeline("out"), 0)

        meta = self.read("out", "meta")
        self.assertEqual(meta["start"], "2026-11-21")
        self.assertEqual(meta["days"], ["2026-12-19", "2026-12-21"])
        series = self.read("out", "01")["stations"]["01000001"]["gazole"]
        self.assertEqual(len(series), 31)
        self.assertEqual(series[-3:], [1850, None, 1860])
        self.assertTrue(all(value is None for value in series[:-3]))

    def test_reuses_the_published_days_and_slides_the_window(self):
        self.publish_day(YESTERDAY, "1.86")
        self.assertEqual(self.run_pipeline("first"), 0)
        # The source changes its mind about yesterday: the published day is kept, not downloaded.
        self.publish_day(YESTERDAY, "9.99")
        self.publish_day(TODAY, "1.87")
        args = ["--out", str(self.folder / "second"), "--today", (TODAY + dt.timedelta(days=1)).isoformat()]
        args += ["--source", self.source, "--min-stations", "1", "--previous", str(self.folder / "first")]
        self.assertEqual(bh.main(args), 0)
        meta = self.read("second", "meta")
        self.assertEqual(meta["start"], "2026-11-22")
        self.assertEqual(meta["days"], ["2026-12-21", "2026-12-22"])
        self.assertEqual(self.read("second", "01")["stations"]["01000001"]["gazole"][-2:], [1860, 1870])

    def test_publishes_nothing_when_the_output_is_invalid(self):
        self.publish_day(YESTERDAY, "1.86")
        args = ["--out", str(self.folder / "out"), "--today", TODAY.isoformat(), "--source", self.source]
        # Default minimum: 1000 stations per day.
        self.assertEqual(bh.main(args), 1)
        self.assertFalse((self.folder / "out").exists())

    def test_publishes_nothing_without_any_day(self):
        self.assertEqual(self.run_pipeline("out"), 1)


if __name__ == "__main__":
    unittest.main()
