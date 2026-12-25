"""Tests the main page's script without a browser; see app_harness.js."""

import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
HARNESS = Path(__file__).resolve().parent / "app_harness.js"
APP = ROOT / "static" / "app.js"
NODE = shutil.which("node")

sys.path.insert(0, str(ROOT))

import pages  # noqa: E402
import summarize_article  # noqa: E402


class AppSourceTests(unittest.TestCase):
    def test_genre_labels_come_from_the_page(self):
        script = APP.read_text(encoding="utf-8")
        for key, strategy in summarize_article.STRATEGIES.items():
            self.assertNotRegex(script, rf"\b{key}\s*:")
            if key != "other":
                self.assertNotIn(strategy.label, script)

    def test_every_picker_offers_auto_and_all_templates(self):
        for picker in ("template", "redo-template", "failed-template"):
            with self.subTest(picker=picker):
                options = pages.INDEX_PAGE.split(f'id="{picker}"', 1)[1].split("</select>", 1)[0]
                self.assertLess(options.index('value="auto"'), options.index("data-technique"))
                for key in summarize_article.STRATEGIES:
                    self.assertIn(f'value="{key}"', options)

    def test_page_has_no_unfilled_template_placeholders_or_inline_handlers(self):
        self.assertNotIn("__TEMPLATE_OPTIONS__", pages.INDEX_PAGE)
        self.assertNotIn("__MAX_SOURCE_CHARS__", pages.INDEX_PAGE)
        self.assertNotIn("__CHAT_LEVEL_LABELS__", pages.INDEX_PAGE)
        self.assertNotRegex(pages.INDEX_PAGE, r"<[^>]*\son[a-z]+=")

    def test_sidebar_links_live_in_settings_instead_of_a_primary_nav(self):
        self.assertNotIn("sidebar-primary", pages.INDEX_PAGE)
        self.assertNotIn("nav-library", pages.INDEX_PAGE)
        self.assertNotIn("topbar-library", pages.INDEX_PAGE)
        self.assertNotIn('class="ext-link"', pages.INDEX_PAGE)
        settings = pages.INDEX_PAGE.split('id="settings-drawer"', 1)[1]
        self.assertIn('href="types"', settings)
        self.assertIn('href="extension"', settings)

    def test_redo_controls_are_compact_icon_buttons(self):
        redo = pages.INDEX_PAGE.split('id="redo-actions"', 1)[1].split('<p class="redo-hint"', 1)[0]
        self.assertNotIn("<label", redo)
        for control in ("more-detail", "less-detail", "regenerate"):
            tag = redo.split(f'id="{control}"', 1)[1].split(">", 1)[0]
            self.assertIn("aria-label=", tag)
            self.assertIn("title=", tag)
        select = redo.split('id="redo-template"', 1)[1].split(">", 1)[0]
        self.assertIn('aria-label="Summary template"', select)


@unittest.skipUnless(NODE, "node is not installed")
class AppBehaviourTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with tempfile.TemporaryDirectory() as folder:
            page = Path(folder) / "index.html"
            page.write_text(pages.INDEX_PAGE, encoding="utf-8")
            done = subprocess.run([NODE, str(HARNESS), str(APP), str(page)],
                                  capture_output=True, text=True, timeout=60)
        if done.returncode or not done.stdout:
            raise AssertionError(done.stderr or "The harness printed nothing.")
        cls.results = json.loads(done.stdout)
        if "thrown" in cls.results:
            raise AssertionError(cls.results["thrown"])

    def test_summarize_sends_the_template_and_retry_reads_the_edited_text(self):
        result = self.results["summarize"]
        self.assertEqual(result["callsAfterChange"], 0)
        self.assertEqual(result["calls"], [
            ["POST", "api/summarize", {"text": "First text", "template": "opinion"}],
            ["POST", "api/summarize", {"text": "Second text", "template": "opinion"}],
        ])
        self.assertEqual(result["failed"], {"view": "compose", "text": "First text", "template": "opinion"})
        self.assertEqual(result["after"], {"text": "", "template": "auto"})
        self.assertEqual(result["hash"], "#s/h1")

    def test_new_summary_forgets_a_sent_text_but_keeps_an_unsent_one(self):
        self.assertEqual(self.results["newSummary"], {"sent": "", "unsent": "Not sent yet"})

    def test_a_request_that_must_change_first_has_no_retry(self):
        self.assertEqual(self.results["tooLarge"], {"error": "Too large.", "retryHidden": True})

    def test_only_regenerate_applies_another_template(self):
        result = self.results["redo"]
        self.assertEqual(result["preset"], ["news_report", True])
        self.assertTrue(result["auto"], "Auto-detect already made this summary")
        self.assertEqual(result["callsAfterChange"], 0)
        self.assertEqual(result["calls"], [["POST", "api/history/a1/redo", {"template": "review"}]])
        self.assertEqual(result["title"], "Applying the Review template")
        self.assertFalse(result["autoAfterChoice"], "a chosen template can be undone")

    def test_retrying_a_failed_entry_sends_its_picker(self):
        result = self.results["retry"]
        self.assertEqual(result["preset"], "opinion")
        self.assertEqual(result["calls"], [["POST", "api/history/a1/retry", {"template": "how_to"}]])
        self.assertEqual(result["error"], "Too many summaries are running.")
        self.assertEqual(result["kept"], "how_to")

    def test_chat_reopens_at_its_level_and_sends_the_picked_one(self):
        result = self.results["chatLevel"]
        self.assertEqual(result["reopened"], ["smart", "Later"])
        self.assertTrue(result["shown"].startswith("Smart · "), result["shown"])
        self.assertEqual(result["calls"], [["POST", "api/history/a1/chat", {"message": "Why?", "level": "fast"}]])
        self.assertEqual(result["saved"], "fast")

    def test_library_explores_filters_and_opens_saved_summaries(self):
        result = self.results["library"]
        self.assertEqual(result["initial"]["cards"], 2)
        self.assertEqual(result["initial"]["meta"], "2 summaries")
        self.assertIn("2summaries1starred3tags", result["initial"]["overview"])
        self.assertEqual(result["searched"], {"cards": 1, "meta": "Showing 1 of 2 summaries"})
        self.assertEqual(result["starred"], 1)
        self.assertEqual(result["tagged"], 1)
        self.assertEqual(result["opened"], {"view": "result", "hash": "#s/a1"})

    def test_chat_empty_state_and_settings_panel(self):
        result = self.results["settingsPanel"]
        self.assertEqual(result["emptyChat"], {
            "emptyVisible": True,
            "logHidden": True,
            "promptsVisible": True,
            "clearHidden": True,
            "hint": "This summary was saved without its source, so answers draw on the summary alone.",
        })
        self.assertEqual(result["opened"], {"drawer": True, "backdrop": True, "focused": "settings-close"})
        self.assertTrue(result["closed"])

    def test_polling_survives_short_interruptions(self):
        self.assertEqual(self.results["pollRecovers"], {"recovered": True, "polls": 3, "waits": [1000, 2000]})
        lost = self.results["pollGivesUp"]
        self.assertEqual(lost["polls"], 6)
        self.assertEqual(lost["view"], "loading")
        self.assertIn("still running", lost["message"])
        self.assertEqual(lost["text"], "Text")
        self.assertFalse(lost["retryHidden"])

    def test_an_ended_session_shows_the_banner_and_keeps_the_text(self):
        self.assertEqual(self.results["sessionEnded"], {"banner": True, "text": "Text"})


if __name__ == "__main__":
    unittest.main()
