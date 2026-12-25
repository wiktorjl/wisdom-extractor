"""Tests for persisted user settings, Settings page, and /api/settings endpoints."""

import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import chat  # noqa: E402
import history  # noqa: E402
import jobs  # noqa: E402
import pages  # noqa: E402
import settings  # noqa: E402
import summarize_article  # noqa: E402
import web_ui  # noqa: E402

NODE = shutil.which("node")
ROOT = Path(__file__).resolve().parents[1]


class SettingsStoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.history_path = Path(self.tmp.name) / "history.json"
        env = mock.patch.dict(
            os.environ,
            {"WISDOM_EXTRACTOR_HISTORY": str(self.history_path)},
            clear=True,
        )
        env.start()
        self.addCleanup(env.stop)
        settings._invalidate_cache()

    def test_defaults_without_file_reflect_env_and_builtins(self):
        with mock.patch.dict(os.environ, {
            "OPENROUTER_API_KEY": "sk-or-env",
            "SUMMARIZER_MODEL": "anthropic/claude-haiku",
            "SUMMARIZER_REASONING": "low",
            "WISDOM_MAX_JOBS": "4",
        }):
            snap = settings.snapshot()
        self.assertFalse(snap["has_overrides"])
        self.assertIsNone(snap["values"]["summarizer_model"])
        self.assertEqual(snap["effective"]["summarizer_model"], "anthropic/claude-haiku")
        self.assertEqual(snap["effective"]["summarizer_base_url"], "https://openrouter.ai/api/v1")
        self.assertEqual(snap["effective"]["summarizer_reasoning"], "low")
        self.assertEqual(snap["effective"]["max_jobs"], 4)
        self.assertEqual(snap["effective"]["default_template"], "auto")
        self.assertEqual(snap["effective"]["default_detail"], "standard")
        self.assertEqual(snap["effective"]["default_chat_level"], "fast")
        self.assertTrue(snap["effective"]["auto_tag_enabled"])
        self.assertEqual(snap["secrets"]["summarizer_api_key"]["source"], "env")
        self.assertEqual(snap["secrets"]["summarizer_api_key"]["env_provider"], "OpenRouter")
        self.assertEqual(snap["secrets"]["summarizer_api_key"]["masked"], "********")
        self.assertEqual(snap["secrets"]["jev_api_key"]["masked"], "")
        self.assertNotIn("sk-or-env", json.dumps(snap))

    def test_update_persists_with_private_permissions_and_hides_secrets(self):
        settings.update({
            "summarizer_api_key": "sk-secret-1234567890",
            "summarizer_base_url": "https://api.example.com/v1/",
            "summarizer_model": "custom/model-1",
            "summarizer_reasoning": "medium",
            "default_template": "opinion",
            "default_detail": "detailed",
            "default_chat_level": "smart",
            "chat_model_fast": "fast/model",
            "chat_model_balanced": "bal/model",
            "chat_model_smart": "smart/model",
            "chat_context_messages": 32,
            "auto_tag_enabled": False,
            "jev_api_key": "jev-secret-9876543210",
            "history_limit": 250,
            "max_jobs": 12,
            "summarizer_timeout": 90,
            "summarizer_retries": 3,
            "summarizer_deadline": 600,
            "summarizer_job_timeout": 720,
        })
        path = settings.settings_file()
        self.assertTrue(path.is_file())
        if os.name == "posix":
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)

        snap = settings.snapshot()
        raw_snap = json.dumps(snap)
        self.assertNotIn("sk-secret-1234567890", raw_snap)
        self.assertNotIn("jev-secret-9876543210", raw_snap)
        self.assertTrue(snap["has_overrides"])
        self.assertEqual(snap["effective"]["summarizer_base_url"], "https://api.example.com/v1")
        self.assertEqual(snap["effective"]["summarizer_model"], "custom/model-1")
        self.assertEqual(snap["effective"]["summarizer_reasoning"], "medium")
        self.assertEqual(snap["effective"]["default_template"], "opinion")
        self.assertEqual(snap["effective"]["default_detail"], "detailed")
        self.assertEqual(snap["effective"]["default_chat_level"], "smart")
        self.assertEqual(snap["effective"]["chat_model_fast"], "fast/model")
        self.assertEqual(snap["effective"]["chat_model_balanced"], "bal/model")
        self.assertEqual(snap["effective"]["chat_model_smart"], "smart/model")
        self.assertEqual(snap["effective"]["chat_context_messages"], 32)
        self.assertFalse(snap["effective"]["auto_tag_enabled"])
        self.assertEqual(snap["effective"]["history_limit"], 250)
        self.assertEqual(snap["effective"]["max_jobs"], 12)
        self.assertEqual(snap["effective"]["summarizer_timeout"], 90)
        self.assertEqual(snap["effective"]["summarizer_retries"], 3)
        self.assertEqual(snap["effective"]["summarizer_deadline"], 600)
        self.assertEqual(snap["effective"]["summarizer_job_timeout"], 720)
        self.assertEqual(snap["secrets"]["summarizer_api_key"]["source"], "settings")
        self.assertEqual(snap["secrets"]["summarizer_api_key"]["masked"], "********")
        self.assertEqual(snap["secrets"]["jev_api_key"]["source"], "settings")
        self.assertEqual(snap["secrets"]["jev_api_key"]["masked"], "********")

        # Omitting secrets in a later update preserves them.
        settings.update({"summarizer_model": "custom/model-2"})
        self.assertEqual(settings.load()["summarizer_api_key"], "sk-secret-1234567890")
        self.assertEqual(settings.load()["jev_api_key"], "jev-secret-9876543210")

        # Explicitly sending empty string clears only that secret.
        settings.update({"summarizer_api_key": ""})
        self.assertNotIn("summarizer_api_key", settings.load())
        self.assertEqual(settings.load()["jev_api_key"], "jev-secret-9876543210")

        # Reset removes every override.
        settings.reset()
        self.assertEqual(settings.load(), {})
        self.assertFalse(path.exists())

    def test_validation_rejects_invalid_values_without_mutating_file(self):
        settings.update({"summarizer_model": "good/model"})
        bad_payloads = [
            "not a dict",
            {"unknown_field": 1},
            {"summarizer_base_url": "ftp://example.com/v1"},
            {"summarizer_base_url": "not-a-url"},
            {"summarizer_api_key": "bad key with spaces"},
            {"jev_api_key": "bad\nkey"},
            {"summarizer_model": "model with spaces"},
            {"summarizer_reasoning": "turbo"},
            {"default_template": "nonexistent"},
            {"default_detail": "ultra"},
            {"default_chat_level": "genius"},
            {"chat_context_messages": 1},
            {"chat_context_messages": 101},
            {"chat_context_messages": True},
            {"chat_context_messages": 10.5},
            {"auto_tag_enabled": "yes"},
            {"history_limit": 5},
            {"history_limit": 5000},
            {"max_jobs": 0},
            {"max_jobs": 100},
            {"summarizer_timeout": 1},
            {"summarizer_timeout": float("nan")},
            {"summarizer_retries": -1},
            {"summarizer_retries": 99},
            {"summarizer_deadline": 5},
            {"summarizer_job_timeout": 99999},
        ]
        for payload in bad_payloads:
            with self.subTest(payload=payload), self.assertRaises(ValueError):
                settings.update(payload)
        self.assertEqual(settings.load(), {"summarizer_model": "good/model"})

    def test_damaged_settings_file_falls_back_cleanly(self):
        settings.settings_file().write_text("{corrupt json", encoding="utf-8")
        self.assertEqual(settings.load(), {})
        self.assertFalse(settings.snapshot()["has_overrides"])


class SettingsEffectTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.history_path = Path(self.tmp.name) / "history.json"
        env = mock.patch.dict(
            os.environ,
            {"WISDOM_EXTRACTOR_HISTORY": str(self.history_path)},
            clear=True,
        )
        env.start()
        self.addCleanup(env.stop)
        settings._invalidate_cache()

    def test_llm_client_chat_levels_limits_and_jev_follow_saved_settings(self):
        self.assertFalse(settings.summarizer_status()["available"])
        settings.update({
            "summarizer_api_key": "sk-or-test-key",
            "summarizer_base_url": "https://openrouter.ai/api/v1",
            "summarizer_model": "openai/gpt-4.1-mini",
            "summarizer_reasoning": "low",
            "summarizer_timeout": 45,
            "summarizer_retries": 2,
            "summarizer_deadline": 300,
            "summarizer_job_timeout": 360,
            "max_jobs": 3,
            "chat_model_smart": "anthropic/claude-sonnet",
            "chat_context_messages": 6,
            "default_chat_level": "balanced",
        })
        status = settings.summarizer_status()
        self.assertTrue(status["available"])
        self.assertEqual(status["model"], "openai/gpt-4.1-mini")
        self.assertEqual(status["reasoning"], "low")

        client = settings.client_from_env()
        self.assertEqual(client.timeout, 45.0)
        self.assertEqual(client.retries, 2)
        self.assertEqual(client.reasoning, "low")

        self.assertEqual(jobs.max_jobs(), 3)
        self.assertEqual(jobs.job_timeout(), 360.0)
        self.assertEqual(jobs._pipeline_deadline(), 300.0)

        self.assertEqual(chat.clean_level(None), "balanced")
        self.assertEqual(chat.context_messages(), 6)
        self.assertEqual(
            [(lvl["id"], lvl["model"]) for lvl in chat.available_levels()],
            [("fast", "openai/gpt-4.1-mini"), ("balanced", "openai/gpt-4.1-mini"),
             ("smart", "anthropic/claude-sonnet")],
        )

        # Jev auto-tagging toggle and saved key.
        with mock.patch.dict(os.environ, {"JEV_API_KEY": "env-jev"}):
            self.assertEqual(settings.active_jev_api_key(), "env-jev")
            settings.update({"auto_tag_enabled": False})
            self.assertEqual(settings.active_jev_api_key(), "")
            settings.update({"auto_tag_enabled": True, "jev_api_key": "saved-jev"})
            self.assertEqual(settings.active_jev_api_key(), "saved-jev")

    def test_history_limit_setting_controls_trimming_and_preserves_starred(self):
        settings.update({"history_limit": 10})
        starred = history.add({"summary": {"title": "Keep me"}}, 10)
        history.set_starred(starred["id"], True)
        for idx in range(12):
            history.add({"summary": {"title": f"Item {idx}"}}, 10)
        items = history.listing()
        self.assertEqual(len(items), 10)
        self.assertIn(starred["id"], {item["id"] for item in items})


class SettingsServerTests(unittest.TestCase):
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
        settings.reset()

    def request(self, path, body=None, method=None, headers=None):
        data = None if body is None else json.dumps(body).encode("utf-8")
        req = urllib.request.Request(
            self.base + path,
            data=data,
            method=method,
            headers={"Content-Type": "application/json", **(headers or {})},
        )
        try:
            with urllib.request.urlopen(req) as response:
                return response.status, dict(response.headers), response.read()
        except urllib.error.HTTPError as exc:
            return exc.code, dict(exc.headers), exc.read()

    def test_settings_page_and_asset_render_cleanly_with_csp(self):
        status, headers, raw = self.request("/settings")
        self.assertEqual(status, 200)
        page = raw.decode("utf-8")
        self.assertIn('<base href="/">', page)
        self.assertIn('src="settings.js"', page)
        self.assertIn('data-theme-picker', page)
        self.assertIn("Content-Security-Policy", headers)
        self.assertNotIn("__TEMPLATE_OPTIONS__", page)
        self.assertNotIn("__BRAND_MARK__", page)
        self.assertNotIn("__NAV_SIGNOUT__", page)
        self.assertNotRegex(page, r"<[^>]*\son[a-z]+=")
        for key in summarize_article.STRATEGIES:
            self.assertIn(f'value="{key}"', page)

        status, js_headers, js_raw = self.request("/settings.js")
        self.assertEqual(status, 200)
        self.assertIn("javascript", js_headers["Content-Type"])
        self.assertIn("api/settings", js_raw.decode("utf-8"))

    def test_api_settings_roundtrip_and_effect_on_config_and_summarize(self):
        from test_summarize_article import ARTICLE as OPINION, FakeClient

        status, _, raw = self.request("/api/settings")
        self.assertEqual(status, 200)
        initial = json.loads(raw)
        self.assertFalse(initial["has_overrides"])
        self.assertIn("status", initial)

        status, _, raw = self.request("/api/settings", {
            "summarizer_api_key": "sk-or-secret-xyz",
            "summarizer_model": "openai/gpt-4.1",
            "default_template": "review",
            "default_detail": "brief",
            "default_chat_level": "smart",
            "history_limit": 50,
            "max_jobs": 4,
        }, method="POST")
        self.assertEqual(status, 200)
        self.assertNotIn("sk-or-secret-xyz", raw.decode("utf-8"))
        updated = json.loads(raw)
        self.assertEqual(updated["effective"]["default_template"], "review")
        self.assertEqual(updated["effective"]["default_detail"], "brief")
        self.assertEqual(updated["effective"]["default_chat_level"], "smart")
        self.assertEqual(updated["secrets"]["summarizer_api_key"]["source"], "settings")

        # /api/config reflects the new defaults immediately.
        status, _, raw = self.request("/api/config")
        self.assertEqual(status, 200)
        cfg = json.loads(raw)
        self.assertEqual(cfg["defaults"], {
            "template": "review",
            "detail": "brief",
            "chat_level": "smart",
        })
        self.assertEqual(cfg["history_limit"], 50)
        self.assertEqual(cfg["max_jobs"], 4)
        self.assertEqual(cfg["summarizer"]["model"], "openai/gpt-4.1")

        # POST /api/summarize without template uses saved default_template and default_detail.
        with mock.patch.object(web_ui.Handler, "client_factory", staticmethod(FakeClient)):
            status, _, raw = self.request("/api/summarize", {"text": OPINION}, method="POST")
            self.assertEqual(status, 202)
            job_id = json.loads(raw)["job_id"]
            deadline = time.monotonic() + 10.0
            while time.monotonic() < deadline:
                _, _, job_raw = self.request(f"/api/jobs/{job_id}")
                job = json.loads(job_raw)
                if job["status"] != "running":
                    break
                time.sleep(0.02)
            self.assertEqual(job["status"], "done")
            self.assertEqual(job["result"]["template"], "review")
            self.assertEqual(job["result"]["genre"], "review")
            self.assertEqual(job["result"]["detail"], "brief")

        # Reset restores defaults.
        status, _, raw = self.request("/api/settings/reset", {}, method="POST")
        self.assertEqual(status, 200)
        reset_data = json.loads(raw)
        self.assertFalse(reset_data["has_overrides"])
        self.assertEqual(reset_data["effective"]["default_template"], "auto")
        self.assertEqual(reset_data["effective"]["default_detail"], "standard")

    def test_settings_mutations_reject_cross_origin_and_chrome_extension(self):
        for path, body in (
            ("/api/settings", {"history_limit": 50}),
            ("/api/settings/reset", {}),
            ("/api/settings/clear-history", {"scope": "unstarred"}),
        ):
            for origin in ("https://evil.example", "chrome-extension://abcdefghijklmnop"):
                with self.subTest(path=path, origin=origin):
                    status, _, _ = self.request(path, body, method="POST", headers={"Origin": origin})
                    self.assertEqual(status, 403)

    def test_export_and_clear_history_endpoints(self):
        first = history.add({"summary": {"title": "Starred One"}}, 10)
        second = history.add({"summary": {"title": "Regular One"}}, 10)
        history.set_starred(first["id"], True)

        status, headers, raw = self.request("/api/settings/export-history")
        self.assertEqual(status, 200)
        self.assertIn("attachment", headers.get("Content-Disposition", ""))
        exported = json.loads(raw)
        self.assertEqual(len(exported), 2)

        # Invalid scope returns 400.
        status, _, _ = self.request("/api/settings/clear-history", {"scope": "weird"}, method="POST")
        self.assertEqual(status, 400)

        # Clear unstarred keeps the starred entry.
        status, _, raw = self.request("/api/settings/clear-history", {"scope": "unstarred"}, method="POST")
        self.assertEqual(status, 200)
        reply = json.loads(raw)
        self.assertEqual(reply["deleted"], 1)
        self.assertEqual([item["id"] for item in history.listing()], [first["id"]])
        self.assertEqual(reply["settings"]["status"]["history_count"], 1)

        # Clear all removes the remaining entry too.
        status, _, raw = self.request("/api/settings/clear-history", {"scope": "all"}, method="POST")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(raw)["deleted"], 1)
        self.assertEqual(history.listing(), [])

    @unittest.skipUnless(NODE, "node is not installed")
    def test_settings_js_parses_cleanly(self):
        script = ROOT / "static" / "settings.js"
        result = subprocess.run([NODE, "--check", str(script)], capture_output=True, text=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stderr)


if __name__ == "__main__":
    unittest.main()
