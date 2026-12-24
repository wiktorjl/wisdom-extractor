import json
from pathlib import Path
import shutil
import struct
import subprocess
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]
EXTENSION = ROOT / "chrome-extension"
HARNESS = Path(__file__).resolve().parent / "youtube_page_harness.js"
AUTH_HARNESS = Path(__file__).resolve().parent / "extension_auth_harness.js"
NODE = shutil.which("node")

sys.path.insert(0, str(ROOT))

import youtube_transcript  # noqa: E402


class ChromeExtensionTests(unittest.TestCase):
    def test_manifest_is_a_minimal_mv3_extension(self):
        manifest = json.loads((EXTENSION / "manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest["manifest_version"], 3)
        self.assertEqual(manifest["background"]["service_worker"], "background.js")
        self.assertIn("activeTab", manifest["permissions"])
        self.assertIn("scripting", manifest["permissions"])
        self.assertIn("storage", manifest["permissions"])
        self.assertNotIn("tabs", manifest["permissions"])
        self.assertEqual(set(manifest["permissions"]), {"activeTab", "scripting", "storage"})
        self.assertNotIn("default_popup", manifest["action"])
        self.assertTrue(any("127.0.0.1:8000" in host
                            for host in manifest["host_permissions"]))
        self.assertTrue(any("localhost:8000" in host
                            for host in manifest["host_permissions"]))
        self.assertEqual(manifest["options_ui"]["page"], "options.html")
        self.assertIn("http://*/*", manifest["optional_host_permissions"])
        self.assertIn("https://*/*", manifest["optional_host_permissions"])

    def test_options_page_can_change_the_server_address(self):
        html = (EXTENSION / "options.html").read_text(encoding="utf-8")
        script = (EXTENSION / "options.js").read_text(encoding="utf-8")
        background = (EXTENSION / "background.js").read_text(encoding="utf-8")
        self.assertIn('id="origin"', html)
        self.assertIn("chrome.permissions.request", script)
        self.assertIn("chrome.storage.local.set", script)
        self.assertIn("chrome.storage.local.get", background)
        self.assertIn("chrome.permissions.contains", background)

    def test_options_page_signs_in_without_storing_the_password(self):
        html = (EXTENSION / "options.html").read_text(encoding="utf-8")
        script = (EXTENSION / "options.js").read_text(encoding="utf-8")
        self.assertIn('id="username"', html)
        self.assertIn('type="password"', html)
        self.assertIn('id="sign-out"', html)
        self.assertIn("/api/login", script)
        self.assertNotRegex(script, r"storage\.local\.set\(\{[^}]*password", )

    def test_action_and_extension_icons_exist(self):
        manifest = json.loads((EXTENSION / "manifest.json").read_text(encoding="utf-8"))
        icon_paths = set(manifest["icons"].values())
        icon_paths.update(manifest["action"]["default_icon"].values())
        for relative in icon_paths:
            path = EXTENSION / relative
            with self.subTest(icon=relative):
                self.assertTrue(path.is_file())
                data = path.read_bytes()
                self.assertEqual(data[:8], b"\x89PNG\r\n\x1a\n")
                width, height = struct.unpack(">II", data[16:24])
                self.assertEqual(width, height)
                self.assertIn(f"icon{width}.png", relative)

    def test_click_sends_page_and_acknowledges_without_navigating(self):
        source = (EXTENSION / "background.js").read_text(encoding="utf-8")
        self.assertIn("chrome.action.onClicked.addListener", source)
        self.assertIn("/api/summarize", source)
        self.assertIn("setBadgeText", source)
        self.assertIn("sent to Wisdom Extractor", source)
        self.assertIn("function renderToast", source)
        self.assertNotIn("chrome.tabs.create", source)
        self.assertNotIn("chrome.tabs.update", source)
        self.assertNotIn("window.location =", source)
        self.assertNotIn("location.assign", source)

    def test_youtube_videos_send_the_transcript_from_the_browser(self):
        source = (EXTENSION / "background.js").read_text(encoding="utf-8")
        self.assertIn("function isYouTubeVideo", source)
        self.assertIn("async function extractYouTubeTranscript", source)
        self.assertIn('world: "MAIN"', source)
        self.assertIn("youtube: transcript", source)
        # The page's text is not a fallback for a video without captions.
        self.assertIn("This video has no captions", source)
        manifest = json.loads((EXTENSION / "manifest.json").read_text(encoding="utf-8"))
        self.assertLessEqual(len(manifest["description"]), 132)
        self.assertFalse(any("youtube" in host for host in manifest["host_permissions"]))


@unittest.skipUnless(NODE, "node is not installed")
class ExtensionServerAuthTests(unittest.TestCase):
    """Run background.js and options.js with stubbed chrome.*, DOM and fetch."""

    @classmethod
    def setUpClass(cls):
        completed = subprocess.run(
            [NODE, str(AUTH_HARNESS), str(EXTENSION / "background.js"),
             str(EXTENSION / "options.js")],
            capture_output=True, text=True, timeout=30, check=True,
        )
        cls.data = json.loads(completed.stdout)

    def test_harness_ran(self):
        self.assertNotIn("thrown", self.data, self.data.get("thrown"))

    def test_sends_to_the_path_prefix_with_the_servers_token(self):
        result = self.data["prefixedWithToken"]
        self.assertIsNone(result["error"])
        self.assertEqual(result["fetch"][0]["url"], "https://box.tail.ts.net/wisdom/api/summarize")
        self.assertEqual(result["fetch"][0]["headers"]["Authorization"], "Bearer tok")
        # Chrome host permissions are per origin, not per path.
        self.assertEqual(result["permissions"], ["https://box.tail.ts.net/*"])

    def test_never_sends_a_token_to_another_server(self):
        headers = self.data["tokenForOtherServer"]["fetch"][0]["headers"]
        self.assertNotIn("Authorization", headers)

    def test_unauthorized_points_to_the_options_page(self):
        self.assertIn("Options page", self.data["unauthorized"]["error"])
        self.assertIn("sign in", self.data["unauthorized"]["error"])

    def test_normalizes_server_urls(self):
        self.assertEqual(self.data["normalized"], [
            "http://orca:8000", "https://box.ts.net/wisdom", "https://box.ts.net/a/b",
            "", "", "", "",
        ])

    def test_truncates_without_splitting_an_emoji(self):
        self.assertEqual(self.data["truncated"], ["abc", "abcd…", "abc…"])

    def test_a_sent_page_resets_the_tooltip_and_leaves_options_closed(self):
        result = self.data["clickSent"]
        self.assertEqual([tone for _text, tone in result["toasts"]], ["pending", "success"])
        self.assertEqual(result["titles"], [{"tabId": 7, "title": "Default title"}])
        self.assertEqual(result["optionsOpened"], 0)

    def test_problems_fixed_in_options_open_that_page(self):
        for scenario, notice, requests in (
            ("clickUnauthorized", "sign-in", 1),
            # Without the host permission nothing may be sent at all.
            ("clickNoAccess", "access", 0),
        ):
            with self.subTest(scenario=scenario):
                result = self.data[scenario]
                self.assertEqual(result["optionsOpened"], 1)
                self.assertEqual(result["notice"], notice)
                self.assertEqual(result["toasts"][-1][1], "error")
                self.assertEqual(len(result["fetch"]), requests)

    def test_a_page_that_cannot_be_scripted_explains_itself_in_the_tooltip(self):
        result = self.data["clickNotScriptable"]
        self.assertEqual(result["badges"][-1], "!")
        self.assertEqual(result["titles"][-1]["tabId"], 7)
        self.assertIn("does not allow extensions to read this page", result["titles"][-1]["title"])
        self.assertEqual((result["fetch"], result["optionsOpened"]), ([], 0))

    def test_server_errors_reach_the_reader(self):
        for scenario, message in (
            ("clickBusy", "Too many summaries."),
            ("clickProxyError", "not running right now"),
            ("clickProxyTooLarge", "too long"),
            ("clickOtherApp", "did not answer like Wisdom Extractor"),
        ):
            with self.subTest(scenario=scenario):
                text, tone = self.data[scenario]["toasts"][-1]
                self.assertEqual(tone, "error")
                self.assertIn(message, text)
                self.assertEqual(self.data[scenario]["optionsOpened"], 0)

    def test_sign_out_revokes_the_token_and_always_forgets_it(self):
        for scenario in ("signOut", "signOutOldServer", "signOutOffline", "signOutNoAccess"):
            with self.subTest(scenario=scenario):
                result = self.data[scenario]
                self.assertEqual(result["storage"], {"serverOrigin": "https://box.ts.net/wisdom"})
                self.assertTrue(result["accountHidden"])
                self.assertIn("Signed out", result["status"])
        self.assertEqual(self.data["signOut"]["fetch"], [{
            "url": "https://box.ts.net/wisdom/api/logout",
            "method": "POST",
            "headers": {"Content-Type": "application/json", "Authorization": "Bearer tok"},
            "body": "{}",
        }])
        self.assertEqual(self.data["signOutNoAccess"]["fetch"], [])

    def test_options_page_says_why_it_was_opened_once(self):
        sign_in = self.data["signInNotice"]
        self.assertIn("needs you to sign in", sign_in["status"])
        self.assertTrue(sign_in["usernameFocused"])
        self.assertTrue(sign_in["accountHidden"])
        self.assertIn("has not allowed", self.data["accessNotice"]["status"])
        self.assertEqual(sign_in["session"], {})
        self.assertEqual(self.data["noNotice"]["status"], "")
        self.assertFalse(self.data["noNotice"]["accountHidden"])

    def test_options_page_sign_in_and_its_errors(self):
        result = self.data["signIn"]
        self.assertEqual([call["url"] for call in result["fetch"]],
                         ["http://orca:8000/api/login", "http://orca:8000/api/config"])
        self.assertEqual(result["storage"]["authToken"], "new")
        self.assertNotIn("pw", result["storage"].values())
        self.assertIn("Connected", result["status"])
        self.assertIn("Too many failed sign-ins.", self.data["signInRefused"]["status"])
        self.assertIn("not running right now", self.data["signInProxyError"]["status"])
        self.assertIn("did not answer like Wisdom Extractor", self.data["saveOtherApp"]["status"])
        self.assertEqual(self.data["saveNoAccess"]["fetch"], [])


@unittest.skipUnless(NODE, "node is not installed")
class YouTubeTranscriptExtractorTests(unittest.TestCase):
    """Run extractYouTubeTranscript() against a stubbed YouTube page."""

    def run_page(self, scenario):
        completed = subprocess.run(
            [NODE, str(HARNESS), str(EXTENSION / "background.js"), scenario],
            capture_output=True, text=True, timeout=30, check=True,
        )
        data = json.loads(completed.stdout)
        self.assertNotIn("thrown", data, data.get("thrown"))
        return data

    def test_reads_the_human_track_in_the_spoken_language(self):
        data = self.run_page("direct")
        result = data["result"]
        self.assertEqual(result["video_id"], "dQw4w9WgXcQ")
        self.assertEqual(result["language"], "en-GB")
        self.assertEqual(result["caption_kind"], "manual")
        self.assertEqual(result["channel"], "Urban Apiary")
        self.assertEqual(result["duration_seconds"], 125)
        self.assertEqual([cue["text"] for cue in result["cues"]], ["Hello there.", "Welcome back."])
        self.assertEqual(len(data["fetched"]), 1)
        self.assertIn("fmt=json3", data["fetched"][0])
        # What the extension sends is what the server accepts.
        built = youtube_transcript.build_source(result)
        self.assertEqual(built["text"], "Hello there. Welcome back.")

    def test_falls_back_to_the_automatic_track(self):
        result = self.run_page("asrOnly")["result"]
        self.assertEqual((result["language"], result["caption_kind"]), ("es", "asr"))

    def test_reuses_the_players_proof_of_origin_token_and_restores_captions(self):
        data = self.run_page("pot")
        self.assertEqual(data["result"]["cues"][0]["text"], "token words")
        self.assertEqual(data["toggles"], 2)
        tokened = data["fetched"][-1]
        for expected in ("pot=TOKEN", "potc=1", "c=WEB", "lang=en", "fmt=json3"):
            self.assertIn(expected, tokened)
        self.assertNotIn("tlang", tokened)
        self.assertNotIn("xosf", tokened)

    def test_reloads_captions_when_their_token_request_was_evicted(self):
        data = self.run_page("potEvicted")
        self.assertEqual(data["result"]["cues"][0]["text"], "reloaded token")
        self.assertEqual(data["toggles"], 2)

    def test_reuses_a_token_the_player_already_requested(self):
        data = self.run_page("potAlreadyLoaded")
        self.assertEqual(data["result"]["cues"][0]["text"], "early token")
        self.assertEqual(data["toggles"], 0)

    def test_reads_the_modern_transcript_panel_data(self):
        data = self.run_page("panelData")
        result = data["result"]
        self.assertEqual([cue["start_ms"] for cue in result["cues"]], [0, 41_000, 3_723_000])
        self.assertEqual([cue["duration_ms"] for cue in result["cues"]], [41_000, 3_682_000, 0])
        self.assertEqual(result["cues"][0]["text"],
                         "Would you say anyone needs to learn a specific language? Nah.")
        # Only automatic English captions exist, so the panel's track is known.
        self.assertEqual((result["language"], result["caption_kind"]), ("en", "asr"))
        self.assertIn("/youtubei/v1/get_panel", data["fetched"][-1])
        self.assertFalse(any("get_transcript" in url for url in data["fetched"]))
        built = youtube_transcript.build_source(result)
        self.assertIn("I would say", built["text"])
        self.assertNotIn("[music]", built["text"])

    def test_builds_the_panel_parameters_when_the_page_lacks_them(self):
        result = self.run_page("panelDataBuiltParams")["result"]
        self.assertEqual(len(result["cues"]), 3)
        # Human and automatic tracks exist; which one the panel used is unknown.
        self.assertEqual((result["language"], result["caption_kind"]), ("en", None))

    def test_retries_the_panel_without_the_session_when_refused(self):
        self.assertEqual(len(self.run_page("panelDataSignedOut")["result"]["cues"]), 3)

    def test_reads_transcript_rows_as_a_last_resort(self):
        for scenario, texts in (
            ("modernRows", ["modern one", "modern two"]),
            ("legacyRows", ["panel one", "panel two"]),
        ):
            with self.subTest(scenario=scenario):
                result = self.run_page(scenario)["result"]
                self.assertEqual([cue["text"] for cue in result["cues"]], texts)
                self.assertIsNone(result["language"])
        result = self.run_page("legacyRows")["result"]
        self.assertEqual(result["cues"][1]["start_ms"], 3_723_000)
        self.assertEqual(result["cues"][0]["duration_ms"], 3_723_000)

    def test_reads_a_fresh_watch_page_after_in_app_navigation(self):
        result = self.run_page("staleSpaPage")["result"]
        self.assertEqual(result["cues"][0]["text"], "fetched from the watch page")
        self.assertEqual(result["title"], 'Keeping bees {in} "cities"')

    def test_shorts_urls(self):
        self.assertEqual(self.run_page("shorts")["result"]["cues"][0]["text"], "short video")

    def test_reports_errors_instead_of_sending_page_text(self):
        for scenario, message in (
            ("noCaptions", "has no captions"),
            ("unplayable", "Video unavailable"),
            ("nothingWorks", "caption file: empty response; transcript panel: HTTP 404; "
                             "player token: the player made no caption request; "
                             "transcript rows: no Show transcript button"),
            ("notAVideo", "Open a YouTube video first"),
        ):
            with self.subTest(scenario=scenario):
                result = self.run_page(scenario)["result"]
                self.assertEqual(set(result), {"error"})
                self.assertIn(message, result["error"])


if __name__ == "__main__":
    unittest.main()
