import http.client
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from unittest import mock
import urllib.error

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import summarize_article as sa  # noqa: E402

ARTICLE = (
    "Please use the sharing tools found via the share button. Copying articles is a breach of T&Cs.\n\n"
    "I think voters are wrong to fear robots. “There is strong revealed preference against AI,” "
    "says a pollster.\n\n"
    "However, culture matters deeply. Japan may be more accepting of humanoid robots.\n"
)


class FakeClient:
    """Routes each agent's prompt to a canned reply and records the calls."""

    model = "fake-model"
    punch_line = "The author argues that culture shapes how voters respond to AI."

    def __init__(self, quote="There is strong revealed preference against AI", chunks=3):
        self.quote = quote
        self.chunks = chunks
        self.calls = []
        self.lock = threading.Lock()

    def reply(self):
        body = f'(author) Voters fear AI; a pollster cites "{self.quote}". ' + "word " * 40
        return f"# T\n\n## Punch line\n{self.punch_line}\n\n## Thesis\n{body}\n\n## Evidence\n\n"

    def complete(self, system, user, on_text=None):
        with self.lock:
            self.calls.append((system, user, on_text))
        if "CLASSIFIER" in system:
            return "```json\n" + json.dumps({
                "genre": "opinion", "rationale": "First-person argument with a thesis.",
                "noise": ["Please use the sharing tools"],
                "metadata": {"publication": "FT", "author": None},
            }) + "\n```"
        if "SUMMARIZER" in system:
            text = self.reply()
            if on_text is not None:
                step = max(1, len(text) // self.chunks)
                for end in range(step, len(text) + step, step):
                    on_text(text[:end])
            return text
        raise AssertionError(system)


class PipelineTests(unittest.TestCase):
    def test_opinion_pipeline_uses_two_calls_and_streams(self):
        client = FakeClient()
        drafts = []
        classified = []
        result = sa.summarize_text(ARTICLE, client, on_text=drafts.append,
                                   on_classification=classified.append)
        self.assertEqual(result["genre"], "opinion")
        self.assertEqual(classified[0]["genre"], "opinion")
        self.assertIn("Argument map", result["technique"])
        self.assertEqual(result["agents"], {"classifier": 1, "summarizer": 1})
        self.assertEqual(len(client.calls), 2)
        system, user, on_text = client.calls[1]
        self.assertIn("Argument map", system)
        self.assertLess(system.index("## Punch line"), system.index("## Thesis"))
        self.assertIn("exactly one concise sentence", system)
        self.assertIn(ARTICLE, user)  # the whole source, not notes
        self.assertIn("Please use the sharing tools", user)  # noise is passed on
        self.assertIsNotNone(on_text)
        self.assertGreater(len(drafts), 1)
        self.assertEqual(drafts[-1], client.reply())
        self.assertEqual([s["heading"] for s in result["summary"]["sections"]], ["Punch line", "Thesis"])
        self.assertIn(f"**Punch line**: {client.punch_line}\n\n**Thesis**:", result["markdown"])
        self.assertTrue(result["checks"]["quotes"][0]["found"])
        self.assertEqual(result["checks"]["unquoted"], [])
        self.assertTrue(result["markdown"].startswith("# T\nFT; author: not named in the text"))

    def test_invented_quote_loses_its_quotation_marks(self):
        result = sa.summarize_text(ARTICLE, FakeClient(quote="voters despise every robot"))
        body = result["summary"]["sections"][1]["body"]
        self.assertIn("cites voters despise every robot.", body)
        self.assertNotIn('"voters despise every robot"', body)
        self.assertEqual(result["checks"]["unquoted"], ["voters despise every robot"])
        self.assertEqual(result["checks"]["quotes"], [])

    def test_unknown_genre_falls_back(self):
        class Odd(FakeClient):
            def complete(self, system, user, on_text=None):
                if "CLASSIFIER" in system:
                    return '{"genre": "poem", "noise": null, "metadata": null}'
                return super().complete(system, user, on_text)
        result = sa.summarize_text(ARTICLE, Odd())
        self.assertEqual(result["genre"], "other")
        self.assertEqual(result["noise"], [])

    def test_source_context_reaches_both_agents(self):
        client = FakeClient()
        sa.summarize_text(ARTICLE, client, context="YouTube video transcript.")
        self.assertTrue(all("YouTube video transcript." in user for _, user, _ in client.calls))

    def test_empty_and_oversized_input_rejected(self):
        with self.assertRaises(ValueError):
            sa.summarize_text("  \n", FakeClient())
        with self.assertRaises(ValueError):
            sa.summarize_text("a" * (sa.MAX_SOURCE_CHARS + 1), FakeClient())

    def test_bad_json_is_retried_then_reported(self):
        class Garbage:
            def complete(self, system, user, on_text=None):
                return "not json"
        with self.assertRaises(sa.SummarizerError):
            sa.summarize_text(ARTICLE, Garbage())

    def test_empty_summary_is_an_error(self):
        class Blank(FakeClient):
            def reply(self):
                return "# Title only\n\n## Thesis\n\n"
        with self.assertRaises(sa.SummarizerError):
            sa.summarize_text(ARTICLE, Blank())


class MarkdownTests(unittest.TestCase):
    def test_parses_title_sections_and_multi_paragraph_bodies(self):
        parsed = sa.parse_summary_markdown(
            "```markdown\n# A title\n\n## **Lede:**\nFirst.\n\nSecond.\n### Key facts ###\nFacts.\n```")
        self.assertEqual(parsed["title"], "A title")
        self.assertEqual(parsed["sections"], [
            {"heading": "Lede", "body": "First.\n\nSecond."},
            {"heading": "Key facts", "body": "Facts."},
        ])

    def test_partial_and_headingless_text(self):
        self.assertEqual(sa.parse_summary_markdown("# Ti"), {"title": "Ti", "sections": []})
        self.assertEqual(sa.parse_summary_markdown("# T\n## Lede\nHalf a sent"),
                         {"title": "T", "sections": [{"heading": "Lede", "body": "Half a sent"}]})
        self.assertEqual(sa.parse_summary_markdown("Just prose."),
                         {"title": "", "sections": [{"heading": "Summary", "body": "Just prose."}]})


class HelperTests(unittest.TestCase):
    def test_quote_check_normalizes_curly_quotes_and_whitespace(self):
        source = "He said \u201cit\u2019s  not set\nin stone\u201d today."
        checks = sa.check_quotes('He said "it\'s not set in stone" and "made up words".', source)
        self.assertEqual([c["found"] for c in checks], [True, False])

    def test_every_strategy_has_fields_and_sections(self):
        for key, strategy in sa.STRATEGIES.items():
            with self.subTest(key=key):
                self.assertTrue(strategy.fields and strategy.sections and strategy.technique)

    def test_client_from_env(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            with self.assertRaises(sa.SummarizerConfigError):
                sa.client_from_env()
            self.assertFalse(sa.summarizer_status()["available"])
        with mock.patch.dict(os.environ, {"OPENROUTER_API_KEY": "k"}, clear=True):
            client = sa.client_from_env()
            self.assertEqual(client.base_url, "https://openrouter.ai/api/v1")
            self.assertEqual(client.model, sa.DEFAULT_OPENROUTER_MODEL)
        with mock.patch.dict(os.environ, {"OPENAI_API_KEY": "k", "SUMMARIZER_MODEL": "m"}, clear=True):
            client = sa.client_from_env()
            self.assertEqual((client.base_url, client.model), ("https://api.openai.com/v1", "m"))

    def test_env_settings_allow_zero_retries_and_reject_bad_base_url(self):
        with mock.patch.dict(os.environ, {
            "OPENROUTER_API_KEY": "  key-123  ",
            "SUMMARIZER_BASE_URL": "",
            "SUMMARIZER_RETRIES": "0",
            "SUMMARIZER_TIMEOUT": "nan",
        }, clear=True):
            client = sa.client_from_env()
            self.assertEqual(client.api_key, "key-123")
            self.assertEqual(client.base_url, "https://openrouter.ai/api/v1")
            self.assertEqual(client.retries, 0)
            self.assertEqual(client.timeout, sa.DEFAULT_TIMEOUT)
        with mock.patch.dict(os.environ, {
            "SUMMARIZER_API_KEY": "k",
            "SUMMARIZER_BASE_URL": "file:///etc/passwd",
        }, clear=True):
            with self.assertRaises(sa.SummarizerConfigError):
                sa.client_from_env()

    def test_chat_client_retries_http_exception_and_redacts_key(self):
        client = sa.ChatClient("secret-key-xyz", "https://api.example/v1", "test/model", retries=1)
        payload = json.dumps({
            "choices": [{"message": {"content": '{"ok": true}'}}],
            "usage": {"prompt_tokens": 5, "completion_tokens": 2, "total_tokens": 7, "cost": 0.01},
        }).encode("utf-8")
        with mock.patch("summarize_article.urllib.request.build_opener") as build_opener, \
                mock.patch("summarize_article.time.sleep"):
            build_opener.return_value.open.side_effect = [
                http.client.RemoteDisconnected("closed"),
                io.BytesIO(payload),
            ]
            self.assertEqual(client.complete("sys", "usr"), '{"ok": true}')
            self.assertEqual(client.usage_snapshot()["total_tokens"], 7)

            err = urllib.error.HTTPError(
                "https://api.example/v1/chat/completions", 401, "Unauthorized", {},
                io.BytesIO(b"bad key secret-key-xyz"),
            )
            build_opener.return_value.open.side_effect = err
            with self.assertRaises(sa.SummarizerError) as caught:
                client.complete("sys", "usr")
            self.assertNotIn("secret-key-xyz", str(caught.exception))
            self.assertIn("[redacted]", str(caught.exception))

            build_opener.return_value.open.side_effect = None
            build_opener.return_value.open.return_value = io.BytesIO(b"<html>bad gateway</html>")
            with self.assertRaises(sa.SummarizerError):
                client.complete("sys", "usr")

    def test_parse_json_and_null_llm_fields_are_handled_safely(self):
        self.assertEqual(sa._parse_json('{"a": 1}\nNote: {extra}'), {"a": 1})
        with self.assertRaises(sa.SummarizerError):
            sa._summary_from({"title": None, "sections": None})
        with self.assertRaises(sa.SummarizerError):
            sa._summary_from({"title": None, "sections": [{"heading": None, "body": None}]})

    def test_reasoning_is_off_by_default_on_openrouter_only(self):
        with mock.patch.dict(os.environ, {"OPENROUTER_API_KEY": "k"}, clear=True):
            client = sa.client_from_env()
            self.assertEqual(client.reasoning, "none")
            self.assertEqual(json.loads(client._body("s", "u", False))["reasoning"], {"effort": "none"})
        with mock.patch.dict(os.environ, {"OPENROUTER_API_KEY": "k", "SUMMARIZER_REASONING": "low"}, clear=True):
            self.assertEqual(sa.client_from_env().reasoning, "low")
        with mock.patch.dict(os.environ, {"OPENROUTER_API_KEY": "k", "SUMMARIZER_REASONING": "default"},
                             clear=True):
            client = sa.client_from_env()
            self.assertIsNone(client.reasoning)
            self.assertNotIn("reasoning", json.loads(client._body("s", "u", False)))
        with mock.patch.dict(os.environ, {"OPENAI_API_KEY": "k"}, clear=True):
            self.assertIsNone(sa.client_from_env().reasoning)
        with mock.patch.dict(os.environ, {"OPENROUTER_API_KEY": "k", "SUMMARIZER_REASONING": "lots"},
                             clear=True):
            with self.assertRaises(sa.SummarizerConfigError):
                sa.client_from_env()

    def test_rejected_reasoning_steps_up_then_drops_and_is_remembered(self):
        def rejected():
            return urllib.error.HTTPError(
                "https://openrouter.ai/api/v1/chat/completions", 400, "Bad Request", {},
                io.BytesIO(b'{"error": {"message": "Reasoning is mandatory for this endpoint"}}'))

        def ok():
            return io.BytesIO(json.dumps({"choices": [{"message": {"content": "hi"}}]}).encode("utf-8"))

        def sent(build_opener):
            return [json.loads(call.args[0].data).get("reasoning")
                    for call in build_opener.return_value.open.call_args_list]

        sa.ChatClient._accepted_reasoning.clear()
        self.addCleanup(sa.ChatClient._accepted_reasoning.clear)
        with mock.patch("summarize_article.urllib.request.build_opener") as build_opener:
            build_opener.return_value.open.side_effect = [rejected(), ok()]
            client = sa.ChatClient("k", "https://openrouter.ai/api/v1", "m1", retries=0, reasoning="none")
            self.assertEqual(client.complete("s", "u"), "hi")
            self.assertEqual(sent(build_opener), [{"effort": "none"}, {"effort": "minimal"}])

            build_opener.reset_mock()
            build_opener.return_value.open.side_effect = [ok()]
            again = sa.ChatClient("k", "https://openrouter.ai/api/v1", "m1", retries=0, reasoning="none")
            self.assertEqual(again.complete("s", "u"), "hi")
            self.assertEqual(sent(build_opener), [{"effort": "minimal"}])  # remembered

            build_opener.reset_mock()
            build_opener.return_value.open.side_effect = [rejected(), rejected(), rejected(), ok()]
            other = sa.ChatClient("k", "https://openrouter.ai/api/v1", "m2", retries=0, reasoning="none")
            self.assertEqual(other.complete("s", "u"), "hi")
            self.assertEqual(sent(build_opener),
                             [{"effort": "none"}, {"effort": "minimal"}, {"effort": "low"}, None])
            self.assertIsNone(other.reasoning)

    def test_streaming_collects_text_usage_and_skips_comments(self):
        client = sa.ChatClient("k", "https://openrouter.ai/api/v1", "m", retries=0)
        events = [
            b": OPENROUTER PROCESSING\n", b"\n",
            b'data: {"choices": [{"delta": {"role": "assistant", "content": ""}}]}\n', b"\n",
            b'data: {"choices": [{"delta": {"content": "# Ti"}}]}\n', b"\n",
            'data: {"choices": [{"delta": {"content": "tle é"}}]}\n'.encode("utf-8"), b"\n",
            b'data: {"choices": [{"delta": {}, "finish_reason": "stop"}], '
            b'"usage": {"prompt_tokens": 3, "completion_tokens": 2, "total_tokens": 5, "cost": 0.5}}\n',
            b"data: [DONE]\n",
        ]
        seen = []
        with mock.patch("summarize_article.urllib.request.build_opener") as build_opener:
            build_opener.return_value.open.return_value = io.BytesIO(b"".join(events))
            self.assertEqual(client.complete("s", "u", on_text=seen.append), "# Title é")
            sent = json.loads(build_opener.return_value.open.call_args.args[0].data)
        self.assertTrue(sent["stream"])
        self.assertEqual(seen, ["# Ti", "# Title é"])
        self.assertEqual(client.usage_snapshot()["total_tokens"], 5)
        self.assertEqual(client.usage_snapshot()["cost"], 0.5)

    def test_mid_stream_error_is_reported(self):
        client = sa.ChatClient("k", "https://openrouter.ai/api/v1", "m", retries=0)
        stream = (b'data: {"choices": [{"delta": {"content": "# T"}}]}\n\n'
                  b'data: {"error": {"code": 502, "message": "Provider disconnected"}, '
                  b'"choices": [{"delta": {}, "finish_reason": "error"}]}\n\n')
        with mock.patch("summarize_article.urllib.request.build_opener") as build_opener:
            build_opener.return_value.open.return_value = io.BytesIO(stream)
            with self.assertRaises(sa.SummarizerError) as caught:
                client.complete("s", "u", on_text=lambda text: None)
        self.assertIn("Provider disconnected", str(caught.exception))

    def test_load_dotenv_strips_utf8_bom(self):
        from env_file import load_dotenv

        with tempfile.TemporaryDirectory() as directory:
            env_path = Path(directory) / ".env"
            env_path.write_bytes(b"\xef\xbb\xbfWISDOM_BOM_TEST=hello\n")
            with mock.patch.dict(os.environ, {}, clear=False):
                os.environ.pop("WISDOM_BOM_TEST", None)
                load_dotenv(env_path)
                self.assertEqual(os.environ.pop("WISDOM_BOM_TEST", None), "hello")


if __name__ == "__main__":
    unittest.main()
