import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import compare_models as cm  # noqa: E402
import summarize_article as sa  # noqa: E402
from test_summarize_article import ARTICLE, FakeClient  # noqa: E402


class MeteredClient(FakeClient):
    """A fake client with the attributes the comparison reads from a real one."""

    def __init__(self, model="fake-model", **kwargs):
        super().__init__(**kwargs)
        self.model = model
        self.reasoning = "none"
        self.base_url = "https://openrouter.ai/api/v1"
        self.api_key, self.timeout, self.retries = "k", 60.0, 0
        self.cost = 0.0

    def complete(self, system, user, on_text=None):
        self.cost += 0.001
        if "JUDGE" in system:
            return json.dumps({"errors": [{"claim": "Voters fear AI", "problem": "Overstated."}]})
        return super().complete(system, user, on_text)

    def usage_snapshot(self):
        return {"prompt_tokens": 100, "completion_tokens": 40, "total_tokens": 140, "cost": self.cost}


def history_entries():
    old = {"status": "done", "title": "Robots column", "detail": "standard", "model": "old/model",
           "duration_seconds": 150.0, "cost_usd": 0.02, "markdown": "# Old\n\n**Thesis**: old summary",
           "source_payload": {"segments": [ARTICLE[:40], ARTICLE[40:]]}}
    redo = dict(old, detail="detailed", markdown="# Old detailed", source_payload={"text": ARTICLE})
    failed = {"status": "error", "title": "Bees", "source_payload": {"text": "Bees are busy. " * 20,
                                                                     "source_context": "A transcript."}}
    legacy = {"status": "done", "title": "No source saved", "markdown": "# x"}
    return [redo, failed, old, legacy]


class CompareModelsTests(unittest.TestCase):
    def test_sources_are_deduplicated_and_keep_the_standard_baseline(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "history.json"
            path.write_text(json.dumps(history_entries()), encoding="utf-8")
            sources = cm.load_sources(path)
        self.assertEqual([s["title"] for s in sources], ["Robots column", "Bees"])
        self.assertEqual(sources[0]["text"], ARTICLE)  # segments joined, same source as the redo
        self.assertEqual(sources[0]["baseline"]["markdown"], "# Old\n\n**Thesis**: old summary")
        self.assertIsNone(sources[1]["baseline"])
        self.assertEqual(sources[1]["context"], "A transcript.")

    def test_damaged_history_values_do_not_stop_the_comparison(self):
        entry = {"status": "done", "title": "Odd", "markdown": "# x", "duration_seconds": "fast",
                 "cost_usd": float("nan"), "source_payload": {"text": "Half a character \ud83d."}}
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "history.json"
            path.write_text(json.dumps([entry, "x", {"source_payload": {"segments": 5}}]), encoding="utf-8")
            sources = cm.load_sources(path)
        self.assertEqual([s["text"] for s in sources], ["Half a character \ufffd."])
        self.assertIsNone(sources[0]["baseline"]["seconds"])
        self.assertIsNone(sources[0]["baseline"]["cost"])

    def test_run_writes_report_summaries_and_results(self):
        clients = []

        def factory(model=None):
            client = MeteredClient(model or "default/model")
            clients.append(client)
            return client

        with tempfile.TemporaryDirectory() as directory:
            history_path = Path(directory) / "history.json"
            history_path.write_text(json.dumps(history_entries()), encoding="utf-8")
            out = Path(directory) / "out"
            with mock.patch.object(sa, "client_from_env", side_effect=factory), \
                    mock.patch.object(sa, "ChatClient", side_effect=lambda *a, **k: MeteredClient(a[2])), \
                    mock.patch("sys.stderr"):
                code = cm.main(["--models", "a/one", "b/two", "--history", str(history_path),
                                "--out", str(out), "--judge", "c/judge", "--yes", "--parallel", "2"])
            self.assertEqual(code, 0)
            report = (out / "report.md").read_text(encoding="utf-8")
            summaries = (out / "summaries.md").read_text(encoding="utf-8")
            results = json.loads((out / "results.json").read_text(encoding="utf-8"))

        self.assertIn("2 sources × 2 models", report)
        self.assertIn("| `a/one` |", report)
        self.assertIn("Judge errors", report)
        self.assertIn("Old pipeline, from history (1 of these sources): median 150.0s", report)
        self.assertIn("### Old pipeline (`old/model`, 150.0s)", summaries)
        self.assertIn("#### Old", summaries)  # the old summary's title is nested under its heading
        self.assertIn("Judge found:", summaries)
        self.assertEqual(len(results["runs"]), 4)
        run = results["runs"][0]
        self.assertTrue(run["on_target"] in (True, False))
        self.assertIsNotNone(run["first_text_seconds"])
        self.assertLessEqual(run["classify_seconds"], run["first_text_seconds"])
        self.assertEqual(len(run["judge_errors"]), 1)
        self.assertNotIn("text", results["sources"][0])  # source text stays out of results.json
        stats = {s["model"]: s for s in results["stats"]}
        self.assertEqual(stats["a/one"]["runs"], 2)
        self.assertEqual(stats["b/two"]["judge_errors"], 2)

    def test_added_files_are_sources_and_duplicates_are_skipped(self):
        with tempfile.TemporaryDirectory() as directory:
            history_path = Path(directory) / "history.json"
            history_path.write_text(json.dumps(history_entries()), encoding="utf-8")
            same = Path(directory) / "same.txt"
            same.write_text(ARTICLE, encoding="utf-8")
            extra = Path(directory) / "extra.txt"
            extra.write_text("\nA headline\n\nBody text here.", encoding="utf-8")
            out = Path(directory) / "out"
            with mock.patch.object(sa, "client_from_env", side_effect=lambda model=None: MeteredClient()), \
                    mock.patch("sys.stderr"):
                cm.main(["--models", "a/one", "--history", str(history_path), "--out", str(out),
                         "--add", str(same), str(extra), "--yes"])
                results = json.loads((out / "results.json").read_text(encoding="utf-8"))
                titles = [s["title"] for s in results["sources"]]
                self.assertEqual(titles, ["Robots column", "Bees", "A headline (extra.txt)"])
                cm.main(["--models", "a/one", "--no-history", "--add", str(extra),
                         "--out", str(out), "--yes"])
                results = json.loads((out / "results.json").read_text(encoding="utf-8"))
                self.assertEqual(len(results["sources"]), 1)

    def test_failed_runs_are_reported_not_fatal(self):
        class Broken(MeteredClient):
            def complete(self, system, user, on_text=None):
                raise sa.SummarizerError("LLM API returned HTTP 404: no such model")

        with tempfile.TemporaryDirectory() as directory:
            history_path = Path(directory) / "history.json"
            history_path.write_text(json.dumps(history_entries()[:1]), encoding="utf-8")
            out = Path(directory) / "out"
            with mock.patch.object(sa, "client_from_env", side_effect=lambda model=None: Broken()), \
                    mock.patch("sys.stderr"):
                self.assertEqual(cm.main(["--models", "x/missing", "--history", str(history_path),
                                          "--out", str(out), "--yes"]), 0)
            report = (out / "report.md").read_text(encoding="utf-8")
        self.assertIn("## Failures", report)
        self.assertIn("HTTP 404", report)


if __name__ == "__main__":
    unittest.main()
