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
from http.server import ThreadingHTTPServer

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import chat  # noqa: E402
import history  # noqa: E402
import jobs  # noqa: E402
import summarize_article  # noqa: E402
import web_ui  # noqa: E402


class FakeChatClient:
    """Answers with canned text; ``gate`` holds the answer back until it is set."""

    def __init__(self, answer="Bees dance.", error=None, gate=None):
        self.answer, self.error, self.gate = answer, error, gate
        self.calls = []

    def complete(self, system, user, on_text=None, earlier=()):
        self.calls.append({"system": system, "user": user, "earlier": list(earlier)})
        if on_text:
            on_text(self.answer[:4])
        if self.gate is not None:
            self.gate.wait(10)
        if self.error:
            raise self.error
        return self.answer

    def usage_snapshot(self):
        return {"cost": 0.002}


class ChatTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        env = mock.patch.dict(
            os.environ, {"WISDOM_EXTRACTOR_HISTORY": str(Path(directory.name) / "history.json")})
        env.start()
        self.addCleanup(env.stop)
        self.addCleanup(chat._turns.clear)
        self.client = FakeChatClient()
        self.client_options = []
        handler = type("ChatHandler", (web_ui.Handler,), {
            "client_factory": staticmethod(self.make_client)})
        server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        thread = threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.base = f"http://127.0.0.1:{server.server_port}"
        self.entry_id = self.add_summary()

    def make_client(self, **options):
        self.client_options.append(options)
        return self.client

    def add_summary(self, source={"text": "Full text about the waggle dance."}):
        return history.add(
            {"summary": {"title": "Bees", "sections": [{"heading": "Punch line", "body": "Bees talk."}]}},
            10, source_payload=source)["id"]

    def request(self, method, path, body=None, headers=None):
        request = urllib.request.Request(
            self.base + path, method=method,
            data=None if body is None else json.dumps(body).encode("utf-8"),
            headers={"Content-Type": "application/json", **(headers or {})})
        try:
            with urllib.request.urlopen(request) as response:
                return response.status, json.loads(response.read())
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read())

    def ask(self, message, entry_id=None, headers=None):
        return self.request("POST", f"/api/history/{entry_id or self.entry_id}/chat",
                            {"message": message}, headers)

    def wait(self):
        """Poll until the answer is saved or fails, and return the conversation."""
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            status, state = self.request("GET", f"/api/history/{self.entry_id}/chat")
            self.assertEqual(status, 200)
            if not state["pending"] or state["pending"]["status"] != "running":
                return state
            time.sleep(0.02)
        self.fail("the answer did not finish")

    def test_answer_uses_summary_and_source_and_is_saved(self):
        status, _ = self.ask("  How do bees talk?  ")
        self.assertEqual(status, 202)
        state = self.wait()
        self.assertIsNone(state["pending"])
        self.assertTrue(state["has_source"])
        self.assertEqual([(m["role"], m["content"]) for m in state["messages"]],
                         [("user", "How do bees talk?"), ("assistant", "Bees dance.")])
        self.assertEqual(state["messages"][1]["cost_usd"], 0.002)
        call = self.client.calls[0]
        self.assertIn("Punch line: Bees talk.", call["system"])
        self.assertIn("<<SOURCE>>\nFull text about the waggle dance.", call["system"])
        self.assertEqual((call["user"], call["earlier"]), ("How do bees talk?", []))

        # Opening the summary returns the conversation but never the source text.
        _, entry = self.request("GET", f"/api/history/{self.entry_id}")
        self.assertEqual(entry["chat"]["messages"], state["messages"])
        self.assertNotIn("source_payload", entry)

    def test_follow_up_sends_recent_messages_with_the_same_system_prompt(self):
        self.ask("First?")
        self.wait()
        self.ask("Second?")
        self.wait()
        first, second = self.client.calls
        self.assertEqual(second["earlier"], [{"role": "user", "content": "First?"},
                                             {"role": "assistant", "content": "Bees dance."}])
        self.assertEqual(first["system"], second["system"])
        for index in range(chat.CONTEXT_MESSAGES):
            history.append_chat(self.entry_id, f"q{index}", f"a{index}")
        self.ask("Last?")
        self.wait()
        earlier = self.client.calls[-1]["earlier"]
        self.assertEqual(len(earlier), chat.CONTEXT_MESSAGES)
        self.assertEqual(earlier[0]["role"], "user")

    def test_unfinished_answer_streams_and_blocks_a_second_question(self):
        self.client = FakeChatClient(gate=threading.Event())
        self.addCleanup(self.client.gate.set)
        self.ask("Slow?")
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            _, entry = self.request("GET", f"/api/history/{self.entry_id}")
            if entry["chat"]["pending"]["draft"]:
                break
            time.sleep(0.02)
        self.assertEqual(entry["chat"]["pending"]["draft"], "Bees")
        self.assertEqual(entry["chat"]["pending"]["question"], "Slow?")
        self.assertEqual(entry["chat"]["messages"], [])
        self.assertEqual(self.ask("Another?")[0], 409)
        self.client.gate.set()
        self.assertEqual(len(self.wait()["messages"]), 2)

    def test_failed_answer_is_reported_not_saved_and_can_be_retried(self):
        self.client = FakeChatClient(error=summarize_article.SummarizerError("Provider down"))
        self.ask("Why?")
        state = self.wait()
        self.assertEqual(state["pending"], {"status": "error", "question": "Why?", "level": "fast",
                                            "error": "Provider down"})
        self.assertEqual(state["messages"], [])
        self.client = FakeChatClient(answer="   ")
        self.ask("Why?")
        self.assertIn("empty answer", self.wait()["pending"]["error"])
        self.client = FakeChatClient()
        self.assertEqual(self.ask("Why?")[0], 202)
        state = self.wait()
        self.assertIsNone(state["pending"])
        self.assertEqual(len(state["messages"]), 2)

    def test_answer_past_the_time_limit_is_an_error(self):
        self.client = FakeChatClient(gate=threading.Event())
        self.addCleanup(self.client.gate.set)
        with mock.patch.object(jobs, "job_timeout", return_value=0.05):
            self.ask("Slow?")
        self.assertIn("did not finish", self.wait()["pending"]["error"])

    def test_clearing_or_deleting_discards_a_late_answer(self):
        self.ask("Saved?")
        self.wait()
        self.client = FakeChatClient(gate=threading.Event())
        self.ask("Late?")
        turn = chat._turns[self.entry_id]
        path = f"/api/history/{self.entry_id}/chat"
        self.assertEqual(self.request("DELETE", path)[0], 200)
        self.client.gate.set()
        turn.thread.join(5)
        self.assertFalse(turn.thread.is_alive())
        _, state = self.request("GET", path)
        self.assertEqual((state["messages"], state["pending"]), ([], None))

        self.assertEqual(self.request("DELETE", f"/api/history/{self.entry_id}")[0], 200)
        for method, body in (("GET", None), ("DELETE", None), ("POST", {"message": "Hi?"})):
            with self.subTest(method=method):
                self.assertEqual(self.request(method, path, body)[0], 404)

    def test_summary_without_a_source_is_discussed_from_the_summary_alone(self):
        self.entry_id = self.add_summary(source=None)
        self.ask("What?")
        self.assertFalse(self.wait()["has_source"])
        self.assertNotIn("<<SOURCE>>", self.client.calls[0]["system"])
        self.assertIn("source was not saved", self.client.calls[0]["system"])

    def test_source_note_reaches_the_model(self):
        self.entry_id = self.add_summary(
            source={"text": "hello bees", "source_context": "Source: a YouTube video."})
        self.ask("What?")
        self.wait()
        self.assertIn("<<SOURCE NOTE>>\nSource: a YouTube video.", self.client.calls[0]["system"])

    def test_invalid_questions_are_rejected(self):
        for message in ("", "   ", None, 3, "x" * (chat.MAX_QUESTION_CHARS + 1)):
            with self.subTest(message=str(message)[:10]):
                self.assertEqual(self.ask(message)[0], 400)
        failed = history.add_error("Failed", 10, "boom")["id"]
        self.assertEqual(self.ask("Why?", entry_id=failed)[0], 409)
        self.assertEqual(self.ask("Why?", entry_id="missing")[0], 404)
        self.assertEqual(self.client.calls, [])

    def test_level_sets_the_model_and_effort_and_is_saved_with_the_answer(self):
        path = f"/api/history/{self.entry_id}/chat"
        with mock.patch.dict(os.environ, {"CHAT_MODEL_SMART": " big-model "}):
            status, _ = self.request("POST", path, {"message": "Why?", "level": "smart"})
        self.assertEqual(status, 202)
        self.assertEqual(self.wait()["messages"][1]["level"], "smart")
        self.ask("Quick?")  # no level given
        self.assertEqual(self.wait()["messages"][3]["level"], "fast")
        self.assertEqual(self.client_options, [{"model": "big-model", "reasoning": "high"},
                                               {"model": None, "reasoning": "none"}])
        for level in ("genius", 3, ["smart"]):
            with self.subTest(level=level):
                self.assertEqual(self.request("POST", path, {"message": "Why?", "level": level})[0], 400)

    def test_other_sites_cannot_chat(self):
        for origin in ("https://evil.example", "chrome-extension://abc"):
            with self.subTest(origin=origin):
                self.assertEqual(self.ask("Hi?", headers={"Origin": origin})[0], 403)
                self.assertEqual(self.request("DELETE", f"/api/history/{self.entry_id}/chat",
                                              headers={"Origin": origin})[0], 403)
        self.assertEqual(self.client.calls, [])

    def test_missing_api_key_is_reported(self):
        def unconfigured(**options):
            raise summarize_article.SummarizerConfigError("Needs a key")

        with mock.patch.object(web_ui.Handler, "client_factory", staticmethod(unconfigured)):
            handler = type("Unconfigured", (web_ui.Handler,), {})
            server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
            threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True).start()
            self.addCleanup(server.server_close)
            self.addCleanup(server.shutdown)
            self.base = f"http://127.0.0.1:{server.server_port}"
            self.assertEqual(self.ask("Hi?"), (503, {"error": "Needs a key"}))


class ChatLevelTests(unittest.TestCase):
    def levels(self, **env):
        with mock.patch.dict(os.environ, env, clear=True):
            return [(level["id"], level["model"]) for level in chat.available_levels()]

    def test_openrouter_offers_every_level(self):
        self.assertEqual(self.levels(OPENROUTER_API_KEY="k", SUMMARIZER_MODEL="m"),
                         [("fast", "m"), ("balanced", "m"), ("smart", "m")])

    def test_levels_that_would_be_identical_are_hidden(self):
        self.assertEqual(self.levels(OPENAI_API_KEY="k", SUMMARIZER_MODEL="m"), [("fast", "m")])
        self.assertEqual(self.levels(OPENAI_API_KEY="k", SUMMARIZER_MODEL="m", CHAT_MODEL_SMART="big"),
                         [("fast", "m"), ("smart", "big")])
        self.assertEqual(self.levels(), [])

    def test_effort_overrides_the_summarizer_setting_on_openrouter_only(self):
        with mock.patch.dict(os.environ, {"OPENROUTER_API_KEY": "k", "SUMMARIZER_REASONING": "low"}, clear=True):
            self.assertEqual(summarize_article.client_from_env(reasoning="high").reasoning, "high")
            self.assertEqual(summarize_article.client_from_env().reasoning, "low")
        with mock.patch.dict(os.environ, {"OPENAI_API_KEY": "k"}, clear=True):
            self.assertIsNone(summarize_article.client_from_env(reasoning="high").reasoning)


class ChatHistoryTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "history.json"
        env = mock.patch.dict(os.environ, {"WISDOM_EXTRACTOR_HISTORY": str(self.path)})
        env.start()
        self.addCleanup(env.stop)

    def test_oldest_messages_are_dropped_past_the_limit(self):
        entry_id = history.add({}, 1)["id"]
        with mock.patch.object(history, "MAX_CHAT_MESSAGES", 4):
            for index in range(3):
                self.assertTrue(history.append_chat(entry_id, f"q{index}", f"a{index}"))
        self.assertEqual([m["content"] for m in history.chat(entry_id)], ["q1", "a1", "q2", "a2"])
        self.assertFalse(history.append_chat("missing", "q", "a"))

    def test_older_or_hand_edited_entries_read_safely(self):
        good = {"role": "user", "content": "ok"}
        self.path.write_text(json.dumps([
            {"id": "old"}, {"id": "str", "chat": "hi"},
            {"id": "odd", "chat": [good, 3, {"role": "system", "content": "x"}, {"role": "user"}]},
        ]), encoding="utf-8")
        self.assertEqual([history.chat(i) for i in ("old", "str", "odd")], [[], [], [good]])


class ChatClientTests(unittest.TestCase):
    def test_earlier_messages_go_between_the_system_prompt_and_the_question(self):
        client = summarize_article.ChatClient("k", "https://api.example/v1", "m")
        earlier = [{"role": "user", "content": "q"}, {"role": "assistant", "content": "a"}]
        body = json.loads(client._body("s", "next", True, earlier))
        self.assertEqual(body["messages"], [{"role": "system", "content": "s"}, *earlier,
                                            {"role": "user", "content": "next"}])


if __name__ == "__main__":
    unittest.main()
