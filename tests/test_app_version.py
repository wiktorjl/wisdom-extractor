import os
from pathlib import Path
import subprocess
import tempfile
import unittest

import app_version


class AppVersionTests(unittest.TestCase):
    def test_each_commit_advances_version(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.assertEqual(app_version.source_version(root), "development")
            subprocess.run(["git", "init", "-q", tmp], check=True)
            for count in (1, 2):
                subprocess.run(["git", "-c", "user.name=Test", "-c", "user.email=test@example.org",
                                "-c", "commit.gpgsign=false", "commit", "--allow-empty", "-qm", "test"],
                               cwd=root, check=True)
                revision = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=root, text=True)
                self.assertEqual(app_version.source_version(root), f"{count}-{revision[:7]}")

    def test_restart_preserves_time_and_version_change_resets_it(self):
        with tempfile.TemporaryDirectory() as tmp:
            marker = Path(tmp) / "data" / "deployment"
            first = app_version.deployed_at("1-aaaaaaa", marker)
            self.assertRegex(first, r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2} UTC$")
            for current, following in [("1-aaaaaaa", "2-bbbbbbb"), ("2-bbbbbbb", "1-aaaaaaa")]:
                os.utime(marker, (1, 1))
                self.assertEqual(app_version.deployed_at(current, marker), "1970-01-01 00:00:01 UTC")
                self.assertNotEqual(app_version.deployed_at(following, marker), "1970-01-01 00:00:01 UTC")
                self.assertEqual(marker.read_text(), following)
