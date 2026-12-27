"""Offline regression checks for the daily guide builder."""
from contextlib import redirect_stdout
from datetime import datetime, timezone
import gzip
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import xml.etree.ElementTree as ET

import update_custom_epg as guide


def feed(*ids, year=2099):
    root = ET.Element("tv")
    for key in ids:
        node = ET.SubElement(root, "programme", channel=key,
                             start=f"{year}0101120000 +0000", stop=f"{year}0101130000 +0000")
        ET.SubElement(node, "title", lang="en").text = key
    return gzip.compress(ET.tostring(root))


class GuideTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.folder = Path(tmp.name)
        self.output = self.folder / "guide.xml.gz"
        config = json.loads(Path("custom-channels.json").read_text(encoding="utf-8"))
        self.channels = {row["id"]: row for row in config["channels"]}

    def put(self, region, *ids):
        (self.folder / f"epg-{region}.xml.gz").write_bytes(feed(*ids))

    def build(self, regions, *ids):
        config = self.folder / "test.json"
        config.write_text(json.dumps({"countries": regions, "channels": [self.channels[k] for k in ids]}))
        argv = ["guide", "--source-dir", str(self.folder), "--work-dir", str(self.folder),
                "--translation-cache", str(self.folder / "cache.json"), "--config", str(config),
                "--output", str(self.output)]
        with patch("sys.argv", argv), redirect_stdout(io.StringIO()):
            guide.main()
        root = ET.fromstring(gzip.decompress(self.output.read_bytes()))
        return {node.get("channel"): node for node in root.findall("programme")}

    def test_regional_aliases(self):
        self.put("ar", "a&e.ar")
        self.put("us", "HBOHits.us")
        rows = self.build(["us", "ar"], "HBO2.us", "AandE.ar")
        self.assertEqual(rows["AandE.ar"].findtext("title"), "a&e.ar")
        self.assertEqual(rows["HBO2.us"].findtext("title"), "HBOHits.us")

    def test_uk_and_legacy_names(self):
        key = next(k for k in self.channels if k.endswith(".uk"))
        self.put("gb", key)
        self.assertIn(key, self.build(["uk"], key))
        self.put("uk", key)
        (self.folder / "epg-gb.xml.gz").unlink()
        self.output.unlink()
        self.assertIn(key, self.build(["uk"], key))

    def test_time_shift(self):
        self.put("us", "Starz.us")
        rows = self.build(["us"], "Starz.us", "StarzWest.us")
        self.assertEqual(rows["StarzWest.us"].get("start"), "20990101150000 +0000")

    def test_retry_truncated_gzip(self):
        data = feed("CNN.us")
        with patch.object(guide.urllib.request, "urlopen",
                          side_effect=[io.BytesIO(data[:-6]), io.BytesIO(data)]) as fetch, \
                patch.object(guide.time, "sleep"), redirect_stdout(io.StringIO()):
            result = guide.download("https://example.org/guide", self.folder / "feed.gz", {"CNN.us"})
        self.assertEqual(fetch.call_count, 2)
        self.assertEqual(len(result["CNN.us"]), 1)

    def test_partial_outage_does_not_shift_cached_rows_again(self):
        self.put("us", "CNN.us")
        self.put("mx", "WarnerChannel.mx")
        args = (["us", "mx"], "CNN.us", "WarnerChannel.mx")
        self.build(*args)
        (self.folder / "epg-mx.xml.gz").write_bytes(feed("WarnerChannel.mx")[:-6])
        rows = self.build(*args)
        self.assertEqual(rows["WarnerChannel.mx"].get("start"), "20990101110900 +0000")

    def test_expired_cache_and_large_gap_block_replacement(self):
        self.put("us", "CNN.us")
        previous = feed("AandE.ar", year=2000)
        self.output.write_bytes(previous)
        with self.assertRaisesRegex(ValueError, "99%"):
            self.build(["us", "ar"], "CNN.us", "AandE.ar")
        self.assertEqual(self.output.read_bytes(), previous)

    def test_total_outage_keeps_previous_guide(self):
        previous = feed("CNN.us")
        self.output.write_bytes(previous)
        with self.assertRaisesRegex(ValueError, "No fresh schedules"):
            self.build(["us"], "CNN.us")
        self.assertEqual(self.output.read_bytes(), previous)

    def test_one_gap_does_not_block_the_other_schedules(self):
        ids = [key for key in self.channels if key.endswith(".us")][:100]
        self.put("us", *ids)
        rows = self.build(["us", "ar"], *ids, "AandE.ar")
        self.assertEqual(set(rows), set(ids))
        root = ET.fromstring(gzip.decompress(self.output.read_bytes()))
        self.assertEqual(len(root.findall("channel")), len(ids) + 1)

    def test_detail_line_replaces_onscreen_label_and_survives_refresh(self):
        p = ET.fromstring('<programme><title>Friends</title><sub-title>Test episode</sub-title>'
                          '<desc>Synopsis.</desc><episode-num system="onscreen">S01 E02</episode-num>'
                          '<episode-num system="dd_progid">EP123</episode-num></programme>')
        guide.restore_episode_details(p)
        guide.restore_episode_details(p)
        self.assertEqual(p.findtext("title"), "Friends")
        self.assertEqual(p.findtext("desc"), "S01 E02 — Test episode\nSynopsis.")
        self.assertIsNone(p.find("sub-title"))
        self.assertEqual([n.get("system") for n in p.findall("episode-num")], ["dd_progid"])
        self.assertEqual(p.findtext("episode-num[@system='dd_progid']"), "EP123")

    def test_remove_bare_number_without_repeating_or_losing_cached_details(self):
        for synopsis, expected in [("S08 E11 — The One\nSynopsis.", "S08 E11 — The One\nSynopsis."),
                                   ("Synopsis.", "S08 E11\nSynopsis.")]:
            p = ET.fromstring('<programme><title>Friends</title><desc/>'
                              '<episode-num>S08 E11</episode-num></programme>')
            p.find("desc").text = synopsis
            for _ in range(2):
                guide.restore_episode_details(p)
            self.assertIsNone(p.find("episode-num"))
            self.assertEqual(p.findtext("title"), "Friends")
            self.assertEqual(p.findtext("desc"), expected)

    def test_subtitle_without_number_and_number_without_description(self):
        p = ET.fromstring("<programme><title>Show</title><sub-title>Part 1</sub-title>"
                          "<desc>Story.</desc></programme>")
        guide.restore_episode_details(p)
        self.assertEqual(p.findtext("desc"), "Part 1\nStory.")
        q = ET.fromstring('<programme><title>Show</title><episode-num system="onscreen">E3</episode-num></programme>')
        guide.restore_episode_details(q)
        self.assertEqual(q.findtext("desc"), "E3")

    def test_history_never_overlaps_or_shifts_current_guide(self):
        def listing(day, start, end):
            row = ET.Element("programme", channel="CNN.us",
                             start=f"202604{day:02d}{start:02d}0000 +0000",
                             stop=f"202604{day:02d}{end:02d}0000 +0000")
            ET.SubElement(row, "title").text = "Show"
            return row
        old = ET.Element("tv")
        old.extend([listing(2, 3, 4), listing(3, 2, 3), listing(5, 8, 9),
                    listing(5, 8, 10), listing(5, 9, 11), listing(5, 11, 12)])
        self.output.write_bytes(gzip.compress(ET.tostring(old)))
        fresh = listing(5, 10, 11)
        programmes = {"CNN.us": [fresh]}
        now = datetime(2026, 4, 5, 12, tzinfo=timezone.utc)
        self.assertEqual(guide.prepend_history(programmes, self.output, now), 2)
        self.assertEqual(guide.prepend_history(programmes, self.output, now), 0)
        self.assertIs(programmes["CNN.us"][-1], fresh)
        self.assertEqual(programmes["CNN.us"][0].get("start"), "20260403020000 +0000")
