import json
from pathlib import Path
import sys
import threading
import time
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import jev  # noqa: E402


class JevTests(unittest.TestCase):
    @mock.patch("jev.http.client.HTTPSConnection")
    def test_large_tag_lists_include_every_candidate(self, connect):
        tags = [f"topic-{index}" for index in range(257)]
        response = connect.return_value.getresponse.return_value.__enter__.return_value
        response.status = 200
        rounds = []

        def select_last():
            questions = json.loads(connect.return_value.request.call_args.kwargs["body"])["questions"]
            groups = {name: list(question["criteria"]) for name, question in questions.items()}
            rounds.append(list(groups.values()))
            return json.dumps({"answers": {
                name: {"type": "choice", "choice": group[-1]} for name, group in groups.items()
            }})

        response.read.side_effect = select_last
        tag = jev.choose_tag("key", {"title": "Article"}, tags, deadline=time.monotonic() + 5)
        self.assertEqual(tag, tags[-1])
        self.assertEqual(rounds, [[tags[:255], tags[255:]], [[tags[254], tags[-1]]]])

    def test_stalled_request_cannot_hold_up_the_summary(self):
        release = threading.Event()
        self.addCleanup(release.set)

        def stalled(*args):
            release.wait(5)
            return "late"

        with mock.patch.object(jev, "_choose", side_effect=stalled), \
                self.assertLogs("jev", level="WARNING"):
            tag = jev.choose_tag("key", {"title": "Article"}, ["early", "late"],
                                 deadline=time.monotonic() + 0.05)
        self.assertIsNone(tag)
