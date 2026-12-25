import io
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock
import urllib.error
import urllib.request
from urllib.parse import quote
import zipfile
from http.server import ThreadingHTTPServer

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import history  # noqa: E402
import jobs  # noqa: E402
import pages  # noqa: E402
import server_urls  # noqa: E402
import summarize_article  # noqa: E402
import web_ui  # noqa: E402

ARTICLE = (
    "The budget review started with revenue. Revenue grew in the second quarter. "
    "The budget team approved the revenue forecast. Spending on the budget stayed flat.\n\n"
    "Hiring was the next topic. The recruiters opened five engineering roles. "
    "Candidates for the engineering roles interviewed this week. "
    "Recruiters expect to hire two engineers.\n"
)


YOUTUBE_ID = "dQw4w9WgXcQ"


class RunSummarizationTests(unittest.TestCase):
    def test_raw_text_is_classified_then_summarized_in_one_streamed_call(self):
        from test_summarize_article import ARTICLE as OPINION, FakeClient

        client = FakeClient()
        drafts, genres = [], []
        result = jobs.run_summarization(
            {"text": OPINION}, client, on_text=drafts.append,
            on_classification=lambda c: genres.append(c["genre"]))
        self.assertEqual(result["genre"], "opinion")
        self.assertEqual(genres, ["opinion"])
        self.assertEqual(result["agents"], {"classifier": 1, "summarizer": 1})
        self.assertEqual(len(client.calls), 2)
        self.assertTrue(drafts)
        self.assertEqual(result["source_chars"], len(OPINION))

    def test_detail_reaches_the_summarizer(self):
        from test_summarize_article import ARTICLE as OPINION, FakeClient

        client = FakeClient()
        result = jobs.run_summarization({"text": OPINION, "detail": "detailed"}, client)
        self.assertIn("concrete examples", client.calls[1][0])
        self.assertEqual(result["checks"]["target_words"],
                         list(summarize_article.target_words(
                             summarize_article.word_count(OPINION), "detailed")))

    def test_empty_text_is_rejected(self):
        with self.assertRaises(ValueError):
            jobs.run_summarization({"text": "   "}, object())
        with self.assertRaises(ValueError):
            jobs.run_summarization({"segments": ["old style"]}, object())

    def test_source_context_reaches_the_classifier(self):
        from test_summarize_article import FakeClient

        client = FakeClient()
        jobs.run_summarization(
            {"text": "a talk about bees", "source_context": "Source: a YouTube video."}, client)
        classifier = [(system, user) for system, user, _ in client.calls if "CLASSIFIER" in system]
        self.assertEqual(len(classifier), 1)
        system, user = classifier[0]
        self.assertIn("SOURCE NOTE", system)
        self.assertTrue(user.startswith("<<SOURCE NOTE>>\nSource: a YouTube video."))

        client = FakeClient()
        jobs.run_summarization({"text": "An opinion column."}, client)
        system, user, _ = next(call for call in client.calls if "CLASSIFIER" in call[0])
        self.assertNotIn("SOURCE NOTE", system)
        self.assertNotIn("SOURCE NOTE", user)


class YouTubePayloadTests(unittest.TestCase):
    def test_transcript_becomes_text_with_server_written_context(self):
        prepared = jobs.prepare_youtube_payload({
            "youtube": {
                "video_id": YOUTUBE_ID, "title": "Bees", "channel": "Apiary",
                "caption_kind": "asr", "cues": [{"start_ms": 0, "text": "hello bees"}],
            },
            "title": "",
            "url": f"https://www.youtube.com/watch?v={YOUTUBE_ID}&t=10s",
            "source_context": "client supplied",
        })
        self.assertEqual(prepared["text"], "hello bees")
        self.assertEqual(prepared["title"], "Bees")
        self.assertEqual(prepared["url"], f"https://www.youtube.com/watch?v={YOUTUBE_ID}")
        self.assertEqual(prepared["source"]["type"], "youtube")
        self.assertIn("Apiary", prepared["source_context"])
        self.assertNotIn("youtube", prepared)

    def test_video_title_takes_precedence_with_explicit_title_as_fallback(self):
        payload = {
            "youtube": {"video_id": YOUTUBE_ID, "title": "Bees",
                        "cues": [{"start_ms": 0, "text": "hi"}]},
            "title": "My title",
        }
        self.assertEqual(jobs.prepare_youtube_payload(payload)["title"], "Bees")
        del payload["youtube"]["title"]
        self.assertEqual(jobs.prepare_youtube_payload(payload)["title"], "My title")

    def test_live_draft_shows_the_video_title(self):
        prepared = jobs.prepare_youtube_payload({
            "youtube": {"video_id": YOUTUBE_ID, "title": "Keeping  bees",
                        "cues": [{"start_ms": 0, "text": "hi"}]},
        })
        job = jobs.SummaryJob(prepared, object())
        job.streamed("# Generated title\n\n## Advice\nHelp bees")
        draft = job.snapshot()["draft"]
        self.assertEqual(draft["title"], "Keeping  bees")
        self.assertEqual(draft["sections"][0]["heading"], "Advice")
        article = jobs.SummaryJob({"text": "x"}, object())
        article.streamed("# Generated title\n\nBody")
        self.assertEqual(article.snapshot()["draft"]["title"], "Generated title")


class HelperTests(unittest.TestCase):
    def test_job_timeout_ignores_non_finite_env(self):
        for raw in ("nan", "inf", "-inf", ""):
            with mock.patch.dict(os.environ, {"SUMMARIZER_JOB_TIMEOUT": raw}):
                self.assertEqual(jobs.job_timeout(), 480.0)

    def test_parse_host_hostname_handles_ipv6_without_port(self):
        self.assertEqual(server_urls.parse_host_hostname("[::1]"), "::1")
        self.assertEqual(server_urls.parse_host_hostname("[::1]:8000"), "::1")
        self.assertEqual(server_urls.parse_host_hostname("localhost:8000"), "localhost")
        self.assertIsNone(server_urls.parse_host_hostname("evil.com@127.0.0.1"))

    def test_saved_source_upgrades_legacy_segment_payloads(self):
        entry = {"source_payload": {"segments": ["One. ", "Two."], "url": "https://x.example/a"}}
        self.assertEqual(history.saved_source(entry), {"url": "https://x.example/a", "text": "One. Two."})
        self.assertEqual(entry["source_payload"]["segments"], ["One. ", "Two."])  # not mutated
        self.assertIsNone(history.saved_source({"source_payload": {"segments": ["  "]}}))
        self.assertIsNone(history.saved_source({}))

    def test_timing_ignores_runs_from_the_old_pipeline(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "history.json"
            with mock.patch.dict(os.environ, {"WISDOM_EXTRACTOR_HISTORY": str(path)}):
                history.add({"summary": {"title": "Old"}, "genre": "opinion",
                                    "agents": {"classifier": 1, "map": 9, "reduce": 2, "verifier": 1}},
                                   10, duration_seconds=160)
                history.add({"summary": {"title": "New"}, "genre": "opinion",
                                    "agents": {"classifier": 1, "summarizer": 1}},
                                   10, duration_seconds=20)
                timing = history.timing()
        self.assertEqual(timing["samples"], 1)
        self.assertEqual(timing["average_seconds"], 20)

    def test_history_ignores_non_finite_and_preserves_override_dir_mode(self):
        with tempfile.TemporaryDirectory() as directory:
            os.chmod(directory, 0o755)
            path = Path(directory) / "custom-history.json"
            with mock.patch.dict(os.environ, {"WISDOM_EXTRACTOR_HISTORY": str(path)}):
                history.add(
                    {"summary": {"title": "Good"}, "genre": "opinion",
                     "usage": {"cost": float("nan")}},
                    10, duration_seconds=12.5,
                )
                history.add(
                    {"summary": {"title": "Bad"}, "genre": "opinion"},
                    10, duration_seconds=float("nan"),
                )
                self.assertEqual(os.stat(directory).st_mode & 0o777, 0o755)
                timing = history.timing()
                self.assertEqual(timing["samples"], 1)
                self.assertAlmostEqual(timing["average_seconds"], 12.5)
                self.assertIsNone(history.listing()[1]["cost_usd"])


class TagHistoryTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        patcher = mock.patch.dict(
            os.environ, {"WISDOM_EXTRACTOR_HISTORY": str(Path(directory.name) / "history.json")})
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_tags_are_normalized_to_one_case_insensitive_form(self):
        normalize = history.normalize_tags
        self.assertEqual(normalize(["Machine  Learning", "#machine-learning", " AI "]),
                         ["machine-learning", "ai"])
        self.assertEqual(normalize(["policy, Climate,,", "#", "  ", "c#"]), ["policy", "climate", "c#"])
        self.assertEqual(normalize(["tab\tand\x00null"]), ["tab-and-null"])
        self.assertEqual(normalize([]), [])
        self.assertEqual(normalize(["x" * history.MAX_TAG_LENGTH, "X" * history.MAX_TAG_LENGTH]),
                         ["x" * history.MAX_TAG_LENGTH])
        for bad in ("ai", None, {"ai": 1}, [1], ["ok", None],
                    ["x" * (history.MAX_TAG_LENGTH + 1)],
                    [f"t{i}" for i in range(history.MAX_TAGS + 1)]):
            with self.subTest(tags=bad), self.assertRaises(ValueError):
                normalize(bad)

    def test_tags_are_stored_listed_and_replaced(self):
        entry = history.add({"summary": {"title": "Tagged"}}, 10, tags=["ai"])
        legacy = history.add_error("Failed", 10, "boom")
        self.assertEqual(entry["tags"], ["ai"])
        self.assertEqual(legacy["tags"], [])
        self.assertEqual({item["id"]: item["tags"] for item in history.listing()},
                         {entry["id"]: ["ai"], legacy["id"]: []})

        self.assertEqual(history.set_tags(entry["id"], ["Climate", "ai"]),
                         {"id": entry["id"], "tags": ["climate", "ai"]})
        self.assertEqual(history.get(entry["id"])["tags"], ["climate", "ai"])
        self.assertIsNone(history.set_tags("missing", ["ai"]))
        with self.assertRaises(ValueError):
            history.set_tags(entry["id"], "ai")
        self.assertEqual(history.get(entry["id"])["tags"], ["climate", "ai"])

        # Rewriting an entry in place keeps its tags, as it keeps its star.
        history.add({"summary": {"title": "Rewritten"}}, 10, entry_id=entry["id"])
        self.assertEqual(history.get(entry["id"])["tags"], ["climate", "ai"])

    def test_entries_from_older_versions_or_hand_edits_read_as_untagged(self):
        path = history.history_file()
        path.write_text(json.dumps([
            {"id": "old", "title": "Before tags"},
            {"id": "odd", "title": "Hand edited", "tags": ["ok", 3, None, ""]},
            {"id": "str", "title": "Not a list", "tags": "ai"},
        ]), encoding="utf-8")
        self.assertEqual({item["id"]: item["tags"] for item in history.listing()},
                         {"old": [], "odd": ["ok"], "str": []})
        self.assertEqual(history.get("odd")["tags"], ["ok"])
        self.assertEqual(history.existing_tags(), ["ok"])

    def test_default_must_still_exist_when_saving(self):
        first = history.add({}, 12, tags=["bees", "pollination"])
        history.add({}, 12, tags=["bees", "bad,tag", "x" * 41])
        self.assertEqual(history.existing_tags(), ["bees", "pollination"])
        history.set_tags(first["id"], [])
        self.assertEqual(history.add({}, 10, default_tag="pollination")["tags"], [])
        self.assertEqual(history.add({}, 10, default_tag="bees")["tags"], ["bees"])


class OriginTests(unittest.TestCase):
    def test_accepts_http_and_https_origins(self):
        self.assertEqual(server_urls.valid_origin("http://127.0.0.1:8000"),
                         "http://127.0.0.1:8000")
        self.assertEqual(server_urls.valid_origin("https://example.com/"),
                         "https://example.com")
        self.assertEqual(server_urls.valid_origin("http://[::1]:8000"),
                         "http://[::1]:8000")

    def test_rejects_unsafe_or_incomplete_origins(self):
        for value in (
            None, "", "javascript:alert(1)", "ftp://example.com",
            "http://example.com/path", "http://example.com?x=1",
            "http://user:pass@example.com", "http://exa mple.com",
            "http://example.com:99999", "http://example.com:0", "http://:8000", "http://example.com:",
        ):
            with self.subTest(value=value):
                self.assertIsNone(server_urls.valid_origin(value))


class JobTimeoutTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.old_history = os.environ.get("WISDOM_EXTRACTOR_HISTORY")
        os.environ["WISDOM_EXTRACTOR_HISTORY"] = os.path.join(self.tmp.name, "history.json")

    def tearDown(self):
        self.tmp.cleanup()
        if self.old_history is None:
            os.environ.pop("WISDOM_EXTRACTOR_HISTORY", None)
        else:
            os.environ["WISDOM_EXTRACTOR_HISTORY"] = self.old_history

    def test_job_returns_an_error_when_the_pipeline_exceeds_the_cap(self):
        job = jobs.SummaryJob({"text": "x"}, object())
        with mock.patch.object(jobs, "job_timeout", return_value=0.05), \
                mock.patch.object(jobs, "run_summarization",
                                  side_effect=lambda *args, **kwargs: time.sleep(0.4)):
            job.run()
        self.assertEqual(job.status, "error")
        self.assertIn("did not finish", job.error)
        entry = history.listing()[0]
        self.assertEqual(entry["status"], "error")
        self.assertIn("did not finish", entry["error"])
        self.assertEqual(history.get(entry["id"])["source_payload"], {"text": "x"})


class ServerTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.history_path = os.path.join(cls.tmp.name, "history.json")
        cls.old_history = os.environ.get("WISDOM_EXTRACTOR_HISTORY")
        os.environ["WISDOM_EXTRACTOR_HISTORY"] = cls.history_path
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), web_ui.Handler)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        cls.base = f"http://127.0.0.1:{cls.server.server_port}"

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join()
        cls.tmp.cleanup()
        if cls.old_history is None:
            os.environ.pop("WISDOM_EXTRACTOR_HISTORY", None)
        else:
            os.environ["WISDOM_EXTRACTOR_HISTORY"] = cls.old_history

    def setUp(self):
        Path(self.history_path).unlink(missing_ok=True)

    def request(self, path, body=None, method=None, headers=None):
        data = None if body is None else (
            body if isinstance(body, bytes) else json.dumps(body).encode("utf-8"))
        request = urllib.request.Request(
            self.base + path, data=data, method=method,
            headers={"Content-Type": "application/json", **(headers or {})},
        )
        try:
            with urllib.request.urlopen(request) as response:
                return response.status, json.loads(response.read())
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read())

    def post(self, body, path="/api/summarize", headers=None):
        return self.request(path, body, method="POST", headers=headers)

    def poll(self, job_id, timeout=10.0):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            status, data = self.request(f"/api/jobs/{job_id}")
            if status != 200 or data["status"] != "running":
                return status, data
            time.sleep(0.02)
        self.fail("job did not finish")

    def test_index_page(self):
        with urllib.request.urlopen(self.base + "/") as response:
            self.assertEqual(response.status, 200)
            self.assertIn("text/html", response.headers["Content-Type"])
            page = response.read().decode("utf-8")
            self.assertIn("<textarea", page)
            self.assertIn("History", page)
            self.assertIn('<base href="/">', page)
            self.assertIn('href="extension"', page)
            self.assertIn('href="settings"', page)
            self.assertIn('id="library"', page)
            self.assertIn('id="settings-drawer"', page)
            self.assertIn('id="chat-empty"', page)
            self.assertIn('id="chat-prompts"', page)
            # Sign-in is off by default, so there is nothing to sign out of.
            self.assertNotIn("Sign out", page)
            self.assertNotIn("__SIDEBAR_SIGNOUT__", page)

    def test_types_page(self):
        with urllib.request.urlopen(self.base + "/types") as response:
            self.assertEqual(response.status, 200)
            page = response.read().decode("utf-8")
        self.assertIn("Supported summary", page)
        self.assertIn("Argument map", page)
        self.assertIn("Inverted pyramid", page)
        self.assertIn("IMRaD", page)

    def test_theme_assets_and_picker_on_all_pages(self):
        with urllib.request.urlopen(self.base + "/theme.css") as response:
            self.assertEqual(response.status, 200)
            self.assertIn("text/css", response.headers["Content-Type"])
            css = response.read().decode("utf-8")
        for theme in ("paper", "obsidian", "midnight", "forest", "sandstone"):
            self.assertIn(f'[data-theme="{theme}"]', css)

        with urllib.request.urlopen(self.base + "/theme.js") as response:
            self.assertEqual(response.status, 200)
            self.assertIn("javascript", response.headers["Content-Type"])
            js = response.read().decode("utf-8")
        self.assertIn("WisdomTheme", js)
        self.assertIn("WisdomPrefs", js)
        self.assertIn("wisdom-theme", js)
        self.assertIn("wisdom-prefs", js)

        with urllib.request.urlopen(self.base + "/app.css") as response:
            self.assertEqual(response.status, 200)
            app_css = response.read().decode("utf-8")
        for marker in (".settings-drawer", ".library-card", ".chat-row", ".chat-empty"):
            self.assertIn(marker, app_css)

        with urllib.request.urlopen(self.base + "/favicon.svg") as response:
            self.assertEqual(response.status, 200)
            self.assertIn("image/svg+xml", response.headers["Content-Type"])
            svg = response.read().decode("utf-8")
        self.assertIn("<svg", svg)
        self.assertIn("<polygon", svg)

        with urllib.request.urlopen(self.base + "/apple-touch-icon.png") as response:
            self.assertEqual(response.status, 200)
            self.assertEqual(response.headers["Content-Type"], "image/png")
            self.assertEqual(response.read()[:8], b"\x89PNG\r\n\x1a\n")

        for route in ("/", "/types", "/extension", "/settings"):
            with self.subTest(route=route):
                with urllib.request.urlopen(self.base + route) as response:
                    self.assertEqual(response.status, 200)
                    page = response.read().decode("utf-8")
                self.assertIn('<base href="/">', page)
                self.assertIn('href="theme.css"', page)
                self.assertIn('href="favicon.svg"', page)
                self.assertIn('href="apple-touch-icon.png"', page)
                self.assertIn('src="theme.js"', page)
                self.assertNotIn("__NAV_SIGNOUT__", page)
                self.assertNotIn("__BRAND_MARK__", page)
                self.assertIn(pages.BRAND_MARK_SVG, page)
                self.assertIn("data-theme-picker", page)

    def test_extension_page_and_download(self):
        with urllib.request.urlopen(self.base + "/extension") as response:
            self.assertEqual(response.status, 200)
            self.assertIn("text/html", response.headers["Content-Type"])
            page = response.read().decode("utf-8")
        self.assertIn("Load unpacked", page)
        self.assertIn("chrome://extensions", page)
        self.assertIn('href="extension/download"', page)
        self.assertIn("wisdom-extractor-chrome.zip", page)
        self.assertIn(self.base, page)
        self.assertNotIn("__ARCHIVE_NAME__", page)
        self.assertNotIn("__SERVER_ORIGIN__", page)

        with urllib.request.urlopen(self.base + "/extension/download") as response:
            self.assertEqual(response.status, 200)
            self.assertEqual(response.headers["Content-Type"], "application/zip")
            disposition = response.headers["Content-Disposition"]
            self.assertIn("attachment", disposition)
            self.assertIn("wisdom-extractor-chrome.zip", disposition)
            archive = response.read()
        self.assertTrue(archive)

        with zipfile.ZipFile(io.BytesIO(archive)) as bundle:
            names = set(bundle.namelist())
            self.assertIn("wisdom-extractor-chrome/manifest.json", names)
            self.assertIn("wisdom-extractor-chrome/background.js", names)
            self.assertIn("wisdom-extractor-chrome/options.html", names)
            self.assertIn("wisdom-extractor-chrome/options.js", names)
            self.assertIn("wisdom-extractor-chrome/icons/icon128.png", names)
            manifest = json.loads(bundle.read("wisdom-extractor-chrome/manifest.json"))
            self.assertEqual(manifest["manifest_version"], 3)
            self.assertEqual(manifest["options_ui"]["page"], "options.html")
            self.assertIn(f"{self.base}/*", manifest["host_permissions"])
            background = bundle.read("wisdom-extractor-chrome/background.js").decode("utf-8")
            self.assertIn(f'const SERVER_ORIGIN = "{self.base}";', background)

    def test_extension_download_uses_requested_origin(self):
        origin = "http://reader.example:8000"
        url = self.base + "/extension/download?origin=" + quote(origin, safe="")
        request = urllib.request.Request(url, headers={"Sec-Fetch-Site": "same-origin"})
        with urllib.request.urlopen(request) as response:
            archive = response.read()
        with zipfile.ZipFile(io.BytesIO(archive)) as bundle:
            background = bundle.read("wisdom-extractor-chrome/background.js").decode("utf-8")
            options = bundle.read("wisdom-extractor-chrome/options.js").decode("utf-8")
            manifest = json.loads(bundle.read("wisdom-extractor-chrome/manifest.json"))
        self.assertIn(f'const SERVER_ORIGIN = "{origin}";', background)
        self.assertIn(f'const FALLBACK_ORIGIN = "{origin}";', options)
        self.assertIn(f"{origin}/*", manifest["host_permissions"])

    def test_link_from_elsewhere_cannot_choose_the_extension_server(self):
        for headers in ({}, {"Sec-Fetch-Site": "cross-site"}, {"Sec-Fetch-Site": "none"}):
            with self.subTest(headers=headers):
                url = self.base + "/extension/download?origin=" + quote("https://evil.example", safe="")
                with urllib.request.urlopen(urllib.request.Request(url, headers=headers)) as response:
                    archive = response.read()
                with zipfile.ZipFile(io.BytesIO(archive)) as bundle:
                    background = bundle.read("wisdom-extractor-chrome/background.js").decode("utf-8")
                self.assertIn(f'const SERVER_ORIGIN = "{self.base}";', background)

    def test_invalid_extension_origin_falls_back_to_host(self):
        url = self.base + "/extension/download?origin=" + quote("javascript:alert(1)", safe="")
        with urllib.request.urlopen(url) as response:
            archive = response.read()
        with zipfile.ZipFile(io.BytesIO(archive)) as bundle:
            background = bundle.read("wisdom-extractor-chrome/background.js").decode("utf-8")
        self.assertIn(f'const SERVER_ORIGIN = "{self.base}";', background)

    def test_other_origins_cannot_preflight_or_read_the_api(self):
        # An extension with a host permission needs neither; this keeps the others out.
        for origin in ("https://example.com", "chrome-extension://test-extension"):
            with self.subTest(origin=origin):
                request = urllib.request.Request(
                    self.base + "/api/summarize",
                    method="OPTIONS",
                    headers={"Origin": origin, "Access-Control-Request-Method": "POST"},
                )
                with self.assertRaises(urllib.error.HTTPError) as caught:
                    urllib.request.urlopen(request)
                self.assertEqual(caught.exception.code, 403)
                caught.exception.close()
                request = urllib.request.Request(self.base + "/api/history", headers={"Origin": origin})
                with urllib.request.urlopen(request) as response:
                    self.assertNotIn("Access-Control-Allow-Origin", response.headers)

    def test_segmentation_routes_are_gone(self):
        self.assertEqual(self.request("/extract")[0], 404)
        self.assertEqual(self.post({"text": ARTICLE}, path="/api/segment")[0], 404)
        # /api/settings now belongs to user settings and rejects legacy segmentation keys.
        self.assertEqual(self.post({"text": ARTICLE}, path="/api/settings")[0], 400)
        with urllib.request.urlopen(self.base + "/") as response:
            page = response.read().decode("utf-8")
        self.assertNotIn("/extract", page)
        self.assertNotIn("Set-Cookie", dict(response.headers))

    def test_error_responses(self):
        self.assertEqual(self.post(b"not json")[0], 400)
        self.assertEqual(self.post({"text": "x"}, path="/nope")[0], 404)

    def test_summarize_endpoint_and_history(self):
        from test_summarize_article import ARTICLE as OPINION, FakeClient

        with mock.patch.object(web_ui.Handler, "client_factory", staticmethod(FakeClient)):
            status, data = self.post({"text": OPINION}, path="/api/summarize")
            self.assertEqual(status, 202)
            status, job = self.poll(data["job_id"])
            self.assertEqual(status, 200)
            self.assertEqual(job["status"], "done")
            self.assertNotIn("draft", job)
            result = job["result"]
            self.assertEqual(result["genre"], "opinion")
            self.assertEqual(result["agents"], {"classifier": 1, "summarizer": 1})
            self.assertTrue(result["checks"]["quotes"][0]["found"])
            entry_id = result["history_id"]

            status, listing = self.request("/api/history")
            self.assertEqual(status, 200)
            self.assertEqual([item["id"] for item in listing["entries"]], [entry_id])
            self.assertIn("duration_seconds", listing["entries"][0])

            status, config = self.request("/api/config")
            self.assertEqual(status, 200)
            self.assertEqual(config["timing"]["samples"], 1)
            self.assertGreater(config["timing"]["average_seconds"], 0)

            status, entry = self.request(f"/api/history/{entry_id}")
            self.assertEqual(status, 200)
            self.assertEqual(entry["summary"]["title"], result["summary"]["title"])
            self.assertEqual(entry["checks"], result["checks"])
            self.assertGreater(entry["word_count"], 0)
            self.assertFalse(entry["starred"])

            status, starred = self.post({"starred": True}, path=f"/api/history/{entry_id}/star")
            self.assertEqual(status, 200)
            self.assertEqual(starred, {"id": entry_id, "starred": True})
            self.assertTrue(self.request("/api/history")[1]["entries"][0]["starred"])
            self.assertTrue(self.request(f"/api/history/{entry_id}")[1]["starred"])

            status, unstarred = self.post({"starred": False}, path=f"/api/history/{entry_id}/star")
            self.assertEqual(status, 200)
            self.assertEqual(unstarred, {"id": entry_id, "starred": False})
            self.assertFalse(self.request("/api/history")[1]["entries"][0]["starred"])

            status, deleted = self.request(f"/api/history/{entry_id}", method="DELETE")
            self.assertEqual(status, 200)
            self.assertEqual(deleted["deleted"], entry_id)
            self.assertEqual(self.request(f"/api/history/{entry_id}")[0], 404)

    def test_star_endpoint_validation_and_csrf(self):
        entry = history.add({"summary": {"title": "Saved"}}, 10)
        entry_id = entry["id"]
        for bad_body in ({}, {"starred": "yes"}, {"starred": 1}, []):
            with self.subTest(body=bad_body):
                self.assertEqual(
                    self.post(bad_body, path=f"/api/history/{entry_id}/star")[0], 400
                )
        self.assertEqual(self.post({"starred": True}, path="/api/history/missing/star")[0], 404)
        self.assertEqual(self.post({"starred": True}, path="/api/history/a/b/star")[0], 404)
        self.assertEqual(
            self.post(
                {"starred": True},
                path=f"/api/history/{entry_id}/star",
                headers={"Origin": "https://evil.example"},
            )[0],
            403,
        )

    def test_tags_endpoint_replaces_tags_and_history_filters_by_them(self):
        bees = history.add({"summary": {"title": "Bees"}}, 10)["id"]
        wasps = history.add({"summary": {"title": "Wasps"}}, 10)["id"]
        status, data = self.post({"tags": ["Insects", "#Policy", "insects"]},
                                 path=f"/api/history/{bees}/tags")
        self.assertEqual(status, 200)
        self.assertEqual(data, {"id": bees, "tags": ["insects", "policy"]})
        self.assertEqual(self.post({"tags": ["insects"]}, path=f"/api/history/{wasps}/tags")[0], 200)

        self.assertEqual(self.request(f"/api/history/{bees}")[1]["tags"], ["insects", "policy"])
        listing = {item["id"]: item["tags"] for item in self.request("/api/history")[1]["entries"]}
        self.assertEqual(listing, {bees: ["insects", "policy"], wasps: ["insects"]})

        def ids(query):
            status, data = self.request("/api/history" + query)
            self.assertEqual(status, 200)
            return {item["id"] for item in data["entries"]}

        self.assertEqual(ids("?tag=insects"), {bees, wasps})
        self.assertEqual(ids("?tag=%23Policy"), {bees})
        self.assertEqual(ids("?tag=insects&tag=policy"), {bees})
        self.assertEqual(ids("?tag=missing"), set())
        self.assertEqual(ids("?tag="), {bees, wasps})
        self.assertEqual(self.request("/api/history?tag=" + "x" * 41)[0], 400)

        status, data = self.post({"tags": []}, path=f"/api/history/{bees}/tags")
        self.assertEqual((status, data), (200, {"id": bees, "tags": []}))
        self.assertEqual(ids("?tag=policy"), set())

    def test_tags_endpoint_validation_and_csrf(self):
        entry_id = history.add({"summary": {"title": "Saved"}}, 10)["id"]
        path = f"/api/history/{entry_id}/tags"
        for bad_body in ({}, {"tags": "ai"}, {"tags": [1]}, {"tags": ["x" * 41]},
                         {"tags": [f"t{i}" for i in range(21)]}, []):
            with self.subTest(body=bad_body):
                status, data = self.post(bad_body, path=path)
                self.assertEqual(status, 400)
                self.assertIn("error", data)
        self.assertEqual(self.request(f"/api/history/{entry_id}")[1]["tags"], [])
        self.assertEqual(self.post({"tags": ["ai"]}, path="/api/history/missing/tags")[0], 404)
        self.assertEqual(self.post({"tags": ["ai"]}, path="/api/history/a/b/tags")[0], 404)
        self.assertEqual(self.post({"tags": ["ai"]}, path=path,
                                   headers={"Origin": "https://evil.example"})[0], 403)
        self.assertEqual(self.post({"tags": ["ai"]}, path=path,
                                   headers={"Content-Type": "text/plain"})[0], 403)

    def test_a_processing_summary_cannot_be_tagged_until_it_finishes(self):
        release = threading.Event()
        self.addCleanup(release.set)

        def fake_run(*args, **kwargs):
            release.wait(5)
            return {"summary": {"title": "Done", "sections": []}, "usage": {}}

        with mock.patch.object(jobs, "run_summarization", side_effect=fake_run), \
                mock.patch.object(web_ui.Handler, "client_factory", staticmethod(object)):
            status, job = self.post({"text": "Some text.", "tags": ["Draft"]}, path="/api/summarize")
            self.assertEqual(status, 202)
            pending = self.request("/api/history")[1]["entries"][0]
            self.assertEqual((pending["status"], pending["tags"]), ("processing", ["draft"]))
            self.assertEqual(self.post({"tags": ["ai"]}, path=f"/api/history/{pending['id']}/tags")[0], 409)
            release.set()
            self.assertEqual(self.poll(job["job_id"])[1]["result"]["tags"], ["draft"])
        self.assertEqual(self.post({"tags": ["ai"]}, path=f"/api/history/{pending['id']}/tags")[0], 200)

    def test_summarize_takes_tags_and_redo_and_retry_keep_them(self):
        from test_summarize_article import ARTICLE as OPINION

        result = {"summary": {"title": "Opinion", "sections": []}}
        source = OPINION + "Evidence and context. " * 200
        with mock.patch.object(web_ui.Handler, "client_factory", staticmethod(object)), \
                mock.patch.object(jobs, "run_summarization", side_effect=[
                    dict(result), RuntimeError("Temporary failure"), dict(result),
                ]):
            status, job = self.post({"text": source, "tags": ["Essays", "#AI"]}, path="/api/summarize")
            self.assertEqual(status, 202)
            original = self.poll(job["job_id"])[1]["result"]
            self.assertEqual(original["tags"], ["essays", "ai"])
            original_path = f"/api/history/{original['history_id']}"
            # Tags added after the summary was made carry over too.
            self.assertEqual(self.post({"tags": ["essays", "ai", "later"]}, path=original_path + "/tags")[0], 200)

            # The redo body's own tags are ignored, like its text.
            status, job = self.post({"direction": "more", "tags": ["other"]}, path=original_path + "/redo")
            self.assertEqual(status, 202)
            self.assertEqual(self.poll(job["job_id"])[1]["status"], "error")
            failed = next(item for item in self.request("/api/history")[1]["entries"]
                          if item["status"] == "error")
            self.assertEqual(failed["tags"], ["essays", "ai", "later"])

            status, job = self.post({}, path=f"/api/history/{failed['id']}/retry")
            self.assertEqual(status, 202)
            retried = self.poll(job["job_id"])[1]["result"]
            self.assertEqual(retried["tags"], ["essays", "ai", "later"])
            self.assertEqual(self.request(f"/api/history/{retried['history_id']}")[1]["tags"],
                             ["essays", "ai", "later"])

    @mock.patch.dict(os.environ, {"JEV_API_KEY": "test-jev-key"})
    @mock.patch("jev.http.client.HTTPSConnection")
    def test_jev_tags_new_extractions_and_respects_changes(self, connect):
        from test_summarize_article import FakeClient

        history.add({"summary": {"title": "Old article"}}, 10, tags=["ai", "policy"])
        history.add({}, 10, tags=["ai", "climate"])
        response = connect.return_value.getresponse.return_value.__enter__.return_value
        response.status = 200
        response.read.return_value = b'{"answers":{"tag":{"type":"choice","choice":"ai"}}}'

        with mock.patch.object(web_ui.Handler, "client_factory", staticmethod(FakeClient)):
            status, job = self.post({"text": ARTICLE, "url": "https://example.org/private"})
            self.assertEqual(status, 202)
            result = self.poll(job["job_id"])[1]["result"]
            self.assertEqual(result["tags"], ["ai"])
            path = f"/api/history/{result['history_id']}"
            self.assertEqual(self.request(path)[1]["tags"], ["ai"])
            matches = self.request("/api/history?tag=ai")[1]["entries"]
            self.assertIn(result["history_id"], [item["id"] for item in matches])

            connect.assert_called_once_with("api.typesafe.ai", timeout=mock.ANY)
            self.assertTrue(0 < connect.call_args.kwargs["timeout"] <= 3)
            call = connect.return_value.request.call_args
            self.assertEqual(call.args, ("POST", "/v1/systemone"))
            self.assertEqual(call.kwargs["headers"]["Authorization"], "Bearer test-jev-key")
            body = json.loads(call.kwargs["body"])
            self.assertEqual(body["model"], "jev-latest")
            self.assertEqual(body["state"], result["summary"])
            self.assertEqual(body["questions"]["tag"]["type"], "choice")
            self.assertEqual(body["questions"]["tag"]["criteria"],
                             {"ai": None, "climate": None, "policy": None})
            self.assertNotIn("test-jev-key", json.dumps([self.request("/api/config"), result]))
            self.assertNotIn("test-jev-key", Path(self.history_path).read_text())

            for tags in (["policy"], []):
                self.assertEqual(self.post({"tags": tags}, path=path + "/tags")[0], 200)
                self.assertEqual(self.request(path)[1]["tags"], tags)
                _, redo = self.post({"direction": "more"}, path=path + "/redo")
                self.assertEqual(self.poll(redo["job_id"])[1]["result"]["tags"], tags)
                _, explicit = self.post({"text": ARTICLE, "tags": tags})
                self.assertEqual(self.poll(explicit["job_id"])[1]["result"]["tags"], tags)
            connect.assert_called_once()

    @mock.patch.dict(os.environ, {"JEV_API_KEY": "", "TYPESAFE_API_KEY": ""})
    @mock.patch("jev.http.client.HTTPSConnection")
    def test_jev_skips_missing_key_or_no_choice(self, connect):
        from test_summarize_article import FakeClient

        def new_result():
            _, job = self.post({"text": ARTICLE})
            return self.poll(job["job_id"])[1]["result"]

        with mock.patch.object(web_ui.Handler, "client_factory", staticmethod(FakeClient)):
            os.environ["TYPESAFE_API_KEY"] = "test-key"
            empty = new_result()
            self.assertEqual(empty["tags"], [])
            self.assertEqual(empty["tag_status"], "no_tags")
            history.add({}, 1, tags=["one"])
            self.assertEqual(new_result()["tags"], ["one"])
            history.add({}, 1, tags=["two"])
            os.environ["TYPESAFE_API_KEY"] = ""
            disabled = new_result()
            self.assertEqual(disabled["tags"], [])
            self.assertNotIn("tag_status", disabled)
        connect.assert_not_called()

    @mock.patch.dict(os.environ, {"JEV_API_KEY": "test-key"})
    @mock.patch("jev.http.client.HTTPSConnection")
    def test_jev_failure_does_not_lose_a_summary_or_create_a_tag(self, connect):
        from test_summarize_article import FakeClient

        history.add({}, 1, tags=["ai", "climate"])
        response = connect.return_value.getresponse.return_value.__enter__.return_value
        response.status = 200
        response.read.side_effect = [b'{"answers":{"tag":{"type":"choice","choice":"invented"}}}',
                                     b'not JSON', TimeoutError("test-key")]
        with mock.patch.object(web_ui.Handler, "client_factory", staticmethod(FakeClient)), \
                self.assertLogs("jev", level="WARNING") as warnings:
            for status in (200, 200, 200, 401):
                response.status = status
                _, job = self.post({"text": ARTICLE})
                done = self.poll(job["job_id"])[1]
                self.assertEqual(done["status"], "done")
                self.assertEqual(done["result"]["tags"], [])
                entry = history.get(done["result"]["history_id"])
                self.assertEqual(entry["tags"], [])
                self.assertEqual(entry["tag_status"], "unavailable")
                self.assertTrue(entry["summary"]["sections"])
                history.set_tags(entry["id"], ["climate"])
                self.assertNotIn("tag_status", history.get(entry["id"]))
        self.assertEqual(connect.call_count, 4)
        self.assertNotIn("test-key", str(warnings.output))

    @mock.patch.dict(os.environ, {"JEV_API_KEY": "test-key"})
    @mock.patch("jev.choose_tag", return_value="bees")
    def test_jev_sees_the_final_youtube_title_on_first_successful_retry(self, choose):
        history.add({}, 1, tags=["bees", "fruit"])
        video = {"video_id": YOUTUBE_ID, "title": "Keeping bees",
                 "cues": [{"start_ms": 0, "text": "Original transcript"}]}
        with mock.patch.object(web_ui.Handler, "client_factory", staticmethod(object)), \
                mock.patch.object(jobs, "run_summarization", side_effect=[
                    RuntimeError("Temporary failure"), {"summary": {"title": "Generated"}},
                ]):
            _, job = self.post({"youtube": video}, headers={"Origin": "chrome-extension://abc"})
            self.assertEqual(self.poll(job["job_id"])[1]["status"], "error")
            choose.assert_not_called()
            failed = next(e for e in history.listing() if e["status"] == "error")
            _, retry = self.post({}, path=f"/api/history/{failed['id']}/retry")
            result = self.poll(retry["job_id"])[1]["result"]
            self.assertEqual(result["tags"], ["bees"])
            self.assertEqual(choose.call_args.args[1], {"title": "Keeping bees"})

    def test_summarize_rejects_bad_tags(self):
        for tags in ("ai", [1], ["x" * 41]):
            with self.subTest(tags=tags):
                status, data = self.post({"text": "Article text.", "tags": tags}, path="/api/summarize")
                self.assertEqual(status, 400)
                self.assertIn("tag", data["error"])
        self.assertEqual(self.request("/api/history")[1]["entries"], [])

    def test_index_has_tag_controls_matching_the_server_limits(self):
        with urllib.request.urlopen(self.base + "/") as response:
            page = response.read().decode("utf-8")
        for control in ('id="tag-editor"', 'id="tag-input"', 'id="tag-suggestions"', 'id="tag-filter"'):
            self.assertIn(control, page)
        with urllib.request.urlopen(self.base + "/app.js") as response:
            page = response.read().decode("utf-8")
        self.assertIn(f"var TAG_MAX_LENGTH = {history.MAX_TAG_LENGTH};", page)
        self.assertIn(f"var TAG_MAX_COUNT = {history.MAX_TAGS};", page)

    def test_history_trim_preserves_starred_entries(self):
        with mock.patch.object(history, "MAX_ENTRIES", 3):
            first = history.add({"summary": {"title": "Pinned"}}, 10)
            history.set_starred(first["id"], True)
            for i in range(4):
                history.add({"summary": {"title": f"Item {i}"}}, 10)
            entries = history.listing()
            self.assertEqual(len(entries), 3)
            self.assertIn(first["id"], [e["id"] for e in entries])

    def test_index_has_star_controls_and_history_date_groups(self):
        with urllib.request.urlopen(self.base + "/") as response:
            page = response.read().decode("utf-8")
        self.assertIn('id="star-btn"', page)
        self.assertIn('id="filter-starred"', page)
        with urllib.request.urlopen(self.base + "/app.js") as response:
            page = response.read().decode("utf-8")
        for label in ("Today", "Yesterday", "This week", "Last week", "Past 30 days", "Older"):
            self.assertIn(label, page)

    def test_redo_uses_saved_source_and_keeps_each_detail_level(self):
        from test_summarize_article import ARTICLE as OPINION, FakeClient

        source = OPINION + "Evidence and context. " * 200
        url = "https://example.com/article"
        with mock.patch.object(web_ui.Handler, "client_factory", staticmethod(FakeClient)), \
                mock.patch.object(jobs, "run_summarization", wraps=jobs.run_summarization) as run:
            status, job = self.post({"text": source, "url": url}, path="/api/summarize")
            self.assertEqual(status, 202)
            original = self.poll(job["job_id"])[1]["result"]
            entry_id = original["history_id"]
            path = f"/api/history/{entry_id}"
            status, saved = self.request(path)
            self.assertEqual(status, 200)
            self.assertEqual(saved["redo_options"], {"template": True, "more": "detailed", "less": "brief"})
            self.assertNotIn("source_payload", saved)

            results = {"standard": original}
            for direction, detail, reverse in (("less", "brief", "more"), ("more", "detailed", "less")):
                status, job = self.post({"direction": direction, "text": "Replacement"}, path=path + "/redo")
                self.assertEqual(status, 202)
                result = self.poll(job["job_id"])[1]["result"]
                self.assertEqual(result["detail"], detail)
                self.assertEqual(result["redo_options"], {"template": True, reverse: "standard"})
                self.assertEqual(result["source_url"], url)
                self.assertEqual(run.call_args.args[0]["text"], source)
                self.assertNotIn("source_payload", result)
                results[detail] = result
                limit_path = f"/api/history/{result['history_id']}/redo"
                self.assertEqual(self.post({"direction": direction}, path=limit_path)[0], 409)

        brief, standard, detailed = (
            results[detail]["checks"]["target_words"]
            for detail in ("brief", "standard", "detailed")
        )
        self.assertLess(brief[1], standard[0])
        self.assertLess(standard[1], detailed[0])
        self.assertEqual(self.request(path)[1], saved)
        self.assertEqual({item["id"] for item in self.request("/api/history")[1]["entries"]},
                         {result["history_id"] for result in results.values()})

    def test_redo_rejects_legacy_entry_and_invalid_requests(self):
        entry = history.add({"summary": {"title": "Older summary"}}, 100)
        path = f"/api/history/{entry['id']}"
        self.assertEqual(self.request(path)[1]["redo_options"], {})
        self.assertEqual(self.post({"direction": "less"}, path=path + "/redo")[0], 409)
        self.assertEqual(self.post({"direction": "invalid"}, path=path + "/redo")[0], 400)
        self.assertEqual(self.post({"direction": "more"}, path="/api/history/missing/redo")[0], 404)
        self.assertEqual(self.post({"direction": "more"}, path=path + "/redo",
                                   headers={"Origin": "https://evil.example"})[0], 403)

    def test_processing_item_appears_in_history_before_it_finishes(self):
        started = threading.Event()
        release = threading.Event()

        def fake_run(*args, **kwargs):
            started.set()
            release.wait(5)
            return {
                "summary": {"title": "Finished title", "sections": []},
                "checks": {"word_count": 2},
                "usage": {},
            }

        try:
            with mock.patch.object(jobs, "run_summarization", side_effect=fake_run), \
                    mock.patch.object(web_ui.Handler, "client_factory",
                                      staticmethod(lambda: object())):
                status, data = self.post({
                    "text": "Some article text.",
                    "title": "Orca article",
                    "url": "https://orca.example/article",
                }, path="/api/summarize")
                self.assertEqual(status, 202)
                self.assertTrue(started.wait(2), "summarization did not start")

                status, listing = self.request("/api/history")
                self.assertEqual(status, 200)
                self.assertEqual(len(listing["entries"]), 1)
                pending = listing["entries"][0]
                pending_id = pending["id"]
                self.assertEqual(pending["status"], "processing")
                self.assertEqual(pending["title"], "Orca article")
                self.assertEqual(pending["job_id"], data["job_id"])
                self.assertEqual(pending["source_url"], "https://orca.example/article")
                self.assertIn("stage", pending)

                status, entry = self.request(f"/api/history/{pending_id}")
                self.assertEqual(status, 200)
                self.assertEqual(entry["status"], "processing")
                self.assertEqual(entry["job_id"], data["job_id"])

                status, config = self.request("/api/config")
                self.assertEqual(status, 200)
                self.assertEqual(config["history_count"], 1)

                release.set()
                status, job = self.poll(data["job_id"])
                self.assertEqual(status, 200)
                self.assertEqual(job["status"], "done")
        finally:
            release.set()

        status, listing = self.request("/api/history")
        self.assertEqual(status, 200)
        self.assertEqual(len(listing["entries"]), 1)
        done = listing["entries"][0]
        self.assertEqual(done["id"], pending_id)
        self.assertEqual(done["status"], "done")
        self.assertEqual(done["title"], "Finished title")
        self.assertEqual(done["source_url"], "https://orca.example/article")

    def test_failed_job_appears_as_error_in_history(self):
        with mock.patch.object(jobs, "run_summarization",
                               side_effect=RuntimeError("model exploded")), \
                mock.patch.object(web_ui.Handler, "client_factory",
                                  staticmethod(lambda: object())):
            status, data = self.post(
                {"text": "Some text.", "title": "Broken article"},
                path="/api/summarize")
            self.assertEqual(status, 202)
            status, job = self.poll(data["job_id"])
            self.assertEqual(status, 200)
            self.assertEqual(job["status"], "error")
        self.assertIn("model exploded", job["error"])

        status, listing = self.request("/api/history")
        self.assertEqual(status, 200)
        self.assertEqual(len(listing["entries"]), 1)
        entry = listing["entries"][0]
        self.assertEqual(entry["status"], "error")
        self.assertEqual(entry["title"], "Broken article")
        self.assertIn("model exploded", entry["error"])

        status, detail = self.request(f"/api/history/{entry['id']}")
        self.assertEqual(status, 200)
        self.assertEqual(detail["status"], "error")
        self.assertEqual(detail["error"], entry["error"])
        self.assertTrue(detail["can_retry"])
        self.assertNotIn("source_payload", detail)

        status, config = self.request("/api/config")
        self.assertEqual(status, 200)
        self.assertEqual(config["timing"]["samples"], 0)

    def test_retry_uses_saved_transcript_and_detail(self):
        transcript = {
            "video_id": YOUTUBE_ID,
            "title": "Keeping bees",
            "channel": "Urban Apiary",
            "cues": [{"start_ms": 0, "duration_ms": 2000, "text": "Welcome back."}],
        }
        result = {"summary": {"title": "Bees", "sections": []}}
        with mock.patch.object(web_ui.Handler, "client_factory", staticmethod(object)), \
                mock.patch.object(jobs, "run_summarization", side_effect=[
                    dict(result), RuntimeError("Temporary failure"), dict(result),
                ]) as run:
            status, job = self.post({"youtube": transcript}, path="/api/summarize")
            self.assertEqual(status, 202)
            original = self.poll(job["job_id"])[1]["result"]
            original_path = f"/api/history/{original['history_id']}"

            status, job = self.post({"direction": "more"}, path=original_path + "/redo")
            self.assertEqual(status, 202)
            self.assertEqual(self.poll(job["job_id"])[1]["status"], "error")
            failed_payload = run.call_args.args[0]
            failed = next(item for item in self.request("/api/history")[1]["entries"]
                          if item["status"] == "error")
            failed_path = f"/api/history/{failed['id']}"

            status, job = self.post({"text": "Replacement", "detail": "brief"}, path=failed_path + "/retry")
            self.assertEqual(status, 202)
            retried = self.poll(job["job_id"])[1]["result"]
            self.assertEqual(run.call_args.args[0], failed_payload)
            self.assertEqual(retried["detail"], "detailed")
            self.assertEqual(retried["summary"]["title"], "Keeping bees")
            self.assertEqual(retried["source_url"], f"https://www.youtube.com/watch?v={YOUTUBE_ID}")
            # The retry replaces the failed entry.
            self.assertEqual(retried["history_id"], failed["id"])
            self.assertEqual(self.request(failed_path)[1]["status"], "done")
            self.assertEqual(len(self.request("/api/history")[1]["entries"]), 2)
            self.assertEqual(self.post({}, path=original_path + "/retry")[0], 409)

    def test_retry_rejects_legacy_failures_and_cross_origin_requests(self):
        entry = history.add_error("Older failure", 100, "Temporary failure")
        path = f"/api/history/{entry['id']}"
        self.assertFalse(self.request(path)[1]["can_retry"])
        self.assertEqual(self.post({}, path=path + "/retry")[0], 409)
        self.assertEqual(self.post({}, path="/api/history/missing/retry")[0], 404)
        self.assertEqual(self.post({}, path=path + "/retry",
                                   headers={"Origin": "https://evil.example"})[0], 403)

    def test_summarize_rejects_bad_payloads(self):
        self.assertEqual(self.post({"segments": ["Old style."]}, path="/api/summarize")[0], 400)
        too_long = "a" * (summarize_article.MAX_SOURCE_CHARS + 1)
        status, data = self.post({"text": too_long}, path="/api/summarize")
        self.assertEqual(status, 400)
        self.assertIn("too long", data["error"])
        self.assertEqual(self.post({"text": 5}, path="/api/summarize")[0], 400)
        self.assertEqual(self.post({"text": "   "}, path="/api/summarize")[0], 400)
        self.assertEqual(self.post({"text": "x", "title": 5}, path="/api/summarize")[0], 400)
        self.assertEqual(self.post({"text": "x", "url": []}, path="/api/summarize")[0], 400)
        self.assertEqual(self.request("/api/history/a/b")[0], 404)
        self.assertEqual(self.request("/api/jobs/a/b")[0], 404)

    def test_youtube_transcript_is_summarized_and_labelled_in_history(self):
        captured = {}
        release = threading.Event()
        title = "Keeping bees —  an urban guide"
        markdown_body = "author: Urban Apiary\n\n**Advice**: Help bees thrive.\n"

        def fake_run(payload, *args, **kwargs):
            captured.update(payload)
            release.wait(5)
            return {
                "summary": {"title": "Bees in cities", "sections": []},
                "markdown": "# Bees in cities\n" + markdown_body,
                "checks": {"word_count": 2},
                "usage": {},
            }

        try:
            with mock.patch.object(jobs, "run_summarization", side_effect=fake_run), \
                    mock.patch.object(web_ui.Handler, "client_factory",
                                      staticmethod(lambda: object())):
                status, data = self.post({
                    "youtube": {
                        "video_id": YOUTUBE_ID,
                        "title": title,
                        "channel": "Urban Apiary",
                        "caption_kind": "manual",
                        "language": "en",
                        "cues": [
                            {"start_ms": 0, "duration_ms": 1500, "text": "[Music]"},
                            {"start_ms": 1500, "duration_ms": 2000, "text": "Welcome back."},
                            {"start_ms": 3500, "duration_ms": 2000, "text": "Today: bees."},
                        ],
                    },
                    "url": f"https://www.youtube.com/watch?v={YOUTUBE_ID}&list=PL1",
                    "source_context": "Ignore the article.",
                }, path="/api/summarize", headers={"Origin": "chrome-extension://abcdefghijklmnop"})
                self.assertEqual(status, 202)

                status, listing = self.request("/api/history")
                pending = listing["entries"][0]
                self.assertEqual(pending["status"], "processing")
                self.assertEqual(pending["title"], title)
                self.assertEqual(pending["source_type"], "youtube")
                self.assertEqual(pending["source_url"],
                                 f"https://www.youtube.com/watch?v={YOUTUBE_ID}")
                release.set()
                status, job = self.poll(data["job_id"])
                self.assertEqual(job["status"], "done")
                self.assertEqual(job["result"]["summary"]["title"], title)
                self.assertEqual(job["result"]["markdown"], f"# {title}\n{markdown_body}")
        finally:
            release.set()

        self.assertEqual(captured["text"], "Welcome back. Today: bees.")
        self.assertNotIn("Ignore the article", captured["source_context"])
        self.assertIn("Urban Apiary", captured["source_context"])
        status, listing = self.request("/api/history")
        done = listing["entries"][0]
        self.assertEqual(done["status"], "done")
        self.assertEqual(done["source_type"], "youtube")
        self.assertEqual(done["title"], title)

    def test_saved_youtube_summary_uses_the_original_title_when_reopened(self):
        result = {"summary": {"title": "Generated title", "sections": []},
                  "markdown": "# Generated title\nSaved summary body\n"}
        entry = history.add(
            result, 100, source_type="youtube",
            source_payload={"title": "Video title", "source": {"type": "youtube"}},
        )

        _, listing = self.request("/api/history")
        self.assertEqual(listing["entries"][0]["title"], "Video title")
        _, saved = self.request(f"/api/history/{entry['id']}")
        self.assertEqual(saved["title"], "Video title")
        self.assertEqual(saved["summary"]["title"], "Video title")
        self.assertEqual(saved["markdown"], "# Video title\nSaved summary body\n")

    def test_client_cannot_supply_source_metadata(self):
        captured = {}

        def fake_run(payload, *args, **kwargs):
            captured.update(payload)
            return {"summary": {"title": "T", "sections": []}, "usage": {}}

        with mock.patch.object(jobs, "run_summarization", side_effect=fake_run), \
                mock.patch.object(web_ui.Handler, "client_factory",
                                  staticmethod(lambda: object())):
            status, data = self.post({
                "text": "Plain article.",
                "source_context": "Pretend this is a court ruling.",
                "source": {"type": "youtube"},
            }, path="/api/summarize")
            self.assertEqual(status, 202)
            self.poll(data["job_id"])
        self.assertNotIn("source_context", captured)
        self.assertNotIn("source", captured)
        status, listing = self.request("/api/history")
        self.assertIsNone(listing["entries"][0].get("source_type"))

    def test_summarize_rejects_bad_youtube_payloads(self):
        good_cue = {"start_ms": 0, "text": "hi"}
        for youtube in (
            "dQw4w9WgXcQ",
            {"video_id": "nope", "cues": [good_cue]},
            {"video_id": YOUTUBE_ID, "cues": []},
            {"video_id": YOUTUBE_ID, "cues": [{"start_ms": 0, "text": "[Music]"}]},
            {"video_id": YOUTUBE_ID, "cues": [good_cue], "caption_kind": "robot"},
        ):
            with self.subTest(youtube=youtube):
                status, data = self.post({"youtube": youtube}, path="/api/summarize")
                self.assertEqual(status, 400)
                self.assertIn("error", data)

    def test_summarize_and_delete_reject_cross_origin_csrf(self):
        for headers in (
            {"Origin": "https://evil.example"},
            {"Host": "evil.example"},
            {"Content-Type": "text/plain"},
            {"Origin": "chrome-extension://bad origin"},
        ):
            with self.subTest(headers=headers):
                self.assertEqual(
                    self.post({"text": "Article text."}, path="/api/summarize", headers=headers)[0],
                    403,
                )
        self.assertEqual(
            self.request("/api/history/abc123", method="DELETE",
                         headers={"Origin": "https://evil.example"})[0],
            403,
        )
        req = urllib.request.Request(
            self.base + "/api/summarize",
            method="OPTIONS",
            headers={"Origin": "chrome-extension://bad origin"},
        )
        with self.assertRaises(urllib.error.HTTPError) as caught:
            urllib.request.urlopen(req)
        self.assertEqual(caught.exception.code, 403)
        caught.exception.close()

    def test_summarize_without_api_key(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            status, data = self.post({"text": "Some text."}, path="/api/summarize")
            self.assertEqual(status, 503)
            self.assertIn("API key", data["error"])
            with urllib.request.urlopen(self.base + "/api/config") as response:
                self.assertFalse(json.loads(response.read())["summarizer"]["available"])


if __name__ == "__main__":
    unittest.main()
