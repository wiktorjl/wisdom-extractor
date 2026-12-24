"""Storage: caching, damaged files, failed saves, and the size limit."""

import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import history  # noqa: E402


class HistoryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name, "history.json")
        env = mock.patch.dict(os.environ, {"WISDOM_EXTRACTOR_HISTORY": str(self.path)})
        env.start()
        self.addCleanup(env.stop)

    def add(self, title="Saved", **kwargs):
        return history.add({"summary": {"title": title}}, 10, **kwargs)

    def test_reads_parse_the_file_once_until_it_changes(self):
        entry = self.add()
        with mock.patch.object(history, "_parse", wraps=history._parse) as parse:
            for _ in range(3):
                history.listing()
                history.get(entry["id"])
                history.timing()
            self.assertEqual(parse.call_count, 1)
            self.path.write_text(json.dumps([{"id": "edited", "title": "By hand"}]), encoding="utf-8")
            self.assertEqual([item["id"] for item in history.listing()], ["edited"])
            self.path.unlink()
            self.assertEqual(history.listing(), [])

    def test_changing_a_returned_entry_does_not_change_history(self):
        entry_id = self.add(tags=["ai"])["id"]
        entry = history.get(entry_id)
        entry["title"] = "Changed"
        entry["tags"].append("extra")
        entry.pop("summary")
        self.assertEqual(history.get(entry_id)["title"], "Saved")
        self.assertEqual(history.get(entry_id)["tags"], ["ai"])
        self.assertIn("summary", history.get(entry_id))

    def test_damaged_file_is_kept_aside_instead_of_overwritten(self):
        for reader in (history.listing, self.add):
            with self.subTest(reader=reader), self.assertLogs("history", "ERROR"):
                self.path.write_text('[{"id": "a", "title": "Precious"', encoding="utf-8")
                reader()
                kept = sorted(self.path.parent.glob("history.json.corrupt-*"))
                self.assertIn("Precious", kept[-1].read_text(encoding="utf-8"))
        self.assertEqual(len(history.listing()), 1)

    def test_unreadable_file_is_an_error_and_is_not_replaced(self):
        self.add()
        before = self.path.read_bytes()
        with mock.patch.object(Path, "read_bytes", side_effect=PermissionError(13, "Permission denied")):
            with self.assertRaises(history.HistoryError):
                self.add("Second")
        self.assertEqual(self.path.read_bytes(), before)

    def test_failed_save_is_reported(self):
        entry_id = self.add()["id"]
        with mock.patch.object(history.os, "replace", side_effect=OSError(28, "No space left on device")), \
                self.assertLogs("history", "ERROR"):
            for change in (lambda: history.set_starred(entry_id, True),
                           lambda: history.set_tags(entry_id, ["ai"]),
                           lambda: history.delete(entry_id), self.add):
                with self.assertRaisesRegex(history.HistoryError, "No space left"):
                    change()
        self.assertFalse(history.get(entry_id)["starred"])
        self.assertEqual(os.listdir(self.tmp.name), ["history.json"])

    def test_limit_never_drops_the_summary_just_saved(self):
        with mock.patch.object(history, "MAX_ENTRIES", 2):
            for title in ("One", "Two"):
                history.set_starred(self.add(title)["id"], True)
            latest = self.add("Three")
            self.assertIsNotNone(history.get(latest["id"]))
            newest = self.add("Four")
            self.assertIsNotNone(history.get(newest["id"]))
            self.assertIsNone(history.get(latest["id"]))


if __name__ == "__main__":
    unittest.main()
