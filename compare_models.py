#!/usr/bin/env python3
"""Compare summarizer models on the sources saved in your history.

Each source saved in history (articles and transcripts with stored source text)
is summarized once per model with the current pipeline. The script records how
long the reader waits for the first words and for the finished summary, the
cost, whether the length hit the target, and quotes that were not found in the
source. It writes:

  report.md     per-model table and per-source times
  summaries.md  every model's summary side by side, plus the summary the old
                pipeline saved for that source, for reading
  results.json  raw measurements

With --judge MODEL, a separate model also lists factual errors in each summary
(unsupported or wrongly attributed claims; omissions do not count). A judge
that is also one of the compared models may favor its own summaries.

Uses the same API key and settings as the summarizer (.env). This makes real,
billed API calls: sources x models summaries, plus as many judge calls.

  python3 compare_models.py                        # default model list
  python3 compare_models.py --add examples/*.txt   # plus your own text files
  python3 compare_models.py --models deepseek/deepseek-v4.1-flash-1017 \\
      anthropic/claude-haiku-5.5 --limit 5 --judge openai/gpt-6.1-terra

History keeps source text only for summaries made since the More/Less detail
feature; older entries are skipped.
"""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
import hashlib
import json
import os
from pathlib import Path
import statistics
import sys
import threading
import time
from typing import Any, Sequence

import history
import summarize_article as sa
from env_file import load_dotenv

DEFAULT_MODELS = (
    "deepseek/deepseek-v4.1-flash-1017",
    "anthropic/claude-haiku-5.5",
    "openai/gpt-6-luna",
    "minimax/minimax-m3.1-flash",
)
JUDGE_SYSTEM = (
    "You are the JUDGE. Check a summary against its source for factual errors only: claims the "
    "source does not support, claims attributed to the wrong person or outlet, distorted numbers "
    "or meaning, hedged claims stated as certain, and names, titles or affiliations the source "
    "does not give. Do not count omissions, emphasis, or style. Reply with JSON only: "
    "{\"errors\": [{\"claim\": \"the summary's wording\", \"problem\": \"what the source says\"}]}"
)


def load_sources(path: Path, limit: int | None = None) -> list[dict[str, Any]]:
    """Distinct saved sources, newest first, with the old pipeline's result for each."""
    entries = json.loads(path.read_text(encoding="utf-8"))
    sources: dict[str, dict[str, Any]] = {}
    for entry in entries if isinstance(entries, list) else []:
        payload = entry.get("source_payload") if isinstance(entry, dict) else None
        if not isinstance(payload, dict):
            continue
        text = payload.get("text")
        if not isinstance(text, str) and isinstance(payload.get("segments"), list):
            text = "".join(item for item in payload["segments"] if isinstance(item, str))
        if not isinstance(text, str) or not text.strip() or len(text) > sa.MAX_SOURCE_CHARS:
            continue
        key = hashlib.sha256(text.encode("utf-8")).hexdigest()[:12]
        source = sources.setdefault(key, {
            "id": key,
            "title": (entry.get("title") or "Untitled")[:120],
            "chars": len(text),
            "type": entry.get("source_type") or "article",
            "text": text,
            "context": payload.get("source_context") if isinstance(payload.get("source_context"), str) else None,
            "baseline": None,
        })
        done = (entry.get("status") or "done") == "done" and entry.get("markdown")
        standard = (entry.get("detail") or "standard") == "standard"
        if done and (source["baseline"] is None or (standard and not source["baseline"]["standard"])):
            source["baseline"] = {
                "model": entry.get("model"),
                "seconds": entry.get("duration_seconds"),
                "cost": entry.get("cost_usd"),
                "markdown": entry.get("markdown"),
                "standard": standard,
            }
    ordered = list(sources.values())
    return ordered[:limit] if limit else ordered


def file_sources(paths: Sequence[Path]) -> list[dict[str, Any]]:
    """Text files as extra sources; the first non-empty line is the title."""
    sources = []
    for path in paths:
        text = path.read_bytes().decode("utf-8")
        if not text.strip():
            raise ValueError(f"{path} is empty")
        if len(text) > sa.MAX_SOURCE_CHARS:
            raise ValueError(f"{path} is longer than {sa.MAX_SOURCE_CHARS:,} characters")
        title = next((line.strip() for line in text.splitlines() if line.strip()), path.name)
        sources.append({
            "id": hashlib.sha256(text.encode("utf-8")).hexdigest()[:12],
            "title": f"{title[:100]} ({path.name})",
            "chars": len(text), "type": "file", "text": text, "context": None, "baseline": None,
        })
    return sources


def run_one(source: dict[str, Any], model: str, detail: str) -> dict[str, Any]:
    """Summarize one source with one model and time each stage."""
    client = sa.client_from_env(model)
    started = time.monotonic()
    marks: dict[str, float] = {}

    def progress(stage: str) -> None:
        if stage == "summarizer agent":
            marks.setdefault("classified", time.monotonic() - started)

    def on_text(text: str) -> None:
        if text.strip():
            marks.setdefault("first_text", time.monotonic() - started)

    row: dict[str, Any] = {"source": source["id"], "model": model}
    try:
        result = sa.summarize_text(source["text"], client, context=source["context"], detail=detail,
                                   progress=progress, on_text=on_text)
    except Exception as exc:  # recorded per run so one failure does not stop the comparison
        row.update(error=f"{type(exc).__name__}: {exc}", seconds=round(time.monotonic() - started, 2))
        return row
    usage = result.get("usage") or {}
    checks = result["checks"]
    low, high = checks["target_words"]
    row.update(
        seconds=round(time.monotonic() - started, 2),
        classify_seconds=_rounded(marks.get("classified")),
        first_text_seconds=_rounded(marks.get("first_text")),
        cost=usage.get("cost") or None,
        prompt_tokens=usage.get("prompt_tokens"),
        completion_tokens=usage.get("completion_tokens"),
        reasoning=client.reasoning,
        genre=result["genre"],
        words=checks["word_count"],
        target=[low, high],
        on_target=low * 0.85 <= checks["word_count"] <= high * 1.15,
        quotes=len(checks["quotes"]),
        unquoted=checks["unquoted"],
        markdown=result["markdown"],
    )
    return row


def judge_one(row: dict[str, Any], source: dict[str, Any], judge_model: str,
              reasoning: str | None) -> None:
    base = sa.client_from_env(judge_model)
    client = sa.ChatClient(base.api_key, base.base_url, base.model, timeout=base.timeout,
                           retries=base.retries,
                           reasoning=reasoning if sa._is_openrouter(base.base_url) else None)
    try:
        verdict = sa._ask_json(client, JUDGE_SYSTEM,
                               f"SOURCE:\n{source['text']}\n\nSUMMARY:\n{row['markdown']}")
        errors = verdict.get("errors")
        row["judge_errors"] = [e for e in errors if isinstance(e, dict)] if isinstance(errors, list) else []
    except Exception as exc:
        row["judge_failed"] = f"{type(exc).__name__}: {exc}"
    row["judge_cost"] = client.usage_snapshot().get("cost") or None


def _rounded(value: float | None) -> float | None:
    return None if value is None else round(value, 2)


def _percentile(values: list[float], fraction: float) -> float:
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, max(0, round(fraction * (len(ordered) - 1))))]


def _fmt_seconds(value: float | None) -> str:
    return "–" if value is None else f"{value:.1f}s"


def _fmt_money(value: float | None) -> str:
    return "–" if value is None else f"${value:.4f}"


def model_stats(rows: list[dict[str, Any]], model: str) -> dict[str, Any]:
    ok = [r for r in rows if r["model"] == model and "error" not in r]
    failed = [r for r in rows if r["model"] == model and "error" in r]
    seconds = [r["seconds"] for r in ok]
    first = [r["first_text_seconds"] for r in ok if r.get("first_text_seconds") is not None]
    costs = [r["cost"] for r in ok if r.get("cost") is not None]
    judged = [r for r in ok if "judge_errors" in r]
    return {
        "model": model,
        "runs": len(ok),
        "failed": len(failed),
        "median_seconds": statistics.median(seconds) if seconds else None,
        "p90_seconds": _percentile(seconds, 0.9) if seconds else None,
        "median_first_text": statistics.median(first) if first else None,
        "total_cost": sum(costs) if costs else None,
        "cost_per_run": (sum(costs) / len(costs)) if costs else None,
        "median_output_tokens": statistics.median(
            [r["completion_tokens"] for r in ok if r.get("completion_tokens")] or [0]) or None,
        "on_target": sum(r["on_target"] for r in ok),
        "unquoted": sum(len(r["unquoted"]) for r in ok),
        "judged": len(judged),
        "judge_errors": sum(len(r["judge_errors"]) for r in judged),
        "reasoning": sorted({str(r.get("reasoning")) for r in ok}),
    }


def write_report(out: Path, sources: list[dict[str, Any]], models: Sequence[str],
                 rows: list[dict[str, Any]], settings: dict[str, Any]) -> None:
    by_key = {(r["source"], r["model"]): r for r in rows}
    stats = [model_stats(rows, model) for model in models]
    judged = any(s["judged"] for s in stats)
    lines = [
        "# Summarizer model comparison", "",
        f"{len(sources)} sources × {len(models)} models · detail: {settings['detail']} · "
        f"{settings['started']}" + (f" · judge: {settings['judge']}" if settings.get("judge") else ""), "",
        "| Model | Median time | p90 time | First text (median) | Cost / run | Total cost "
        "| Output tokens (median) | On length target | Quotes unquoted |"
        + (" Judge errors |" if judged else "") + " Failed | Thinking |",
        "|---|---|---|---|---|---|---|---|---|" + ("---|" if judged else "") + "---|---|",
    ]
    for s in stats:
        lines.append(
            f"| `{s['model']}` | {_fmt_seconds(s['median_seconds'])} | {_fmt_seconds(s['p90_seconds'])} "
            f"| {_fmt_seconds(s['median_first_text'])} | {_fmt_money(s['cost_per_run'])} "
            f"| {_fmt_money(s['total_cost'])} | {s['median_output_tokens'] or '–'} "
            f"| {s['on_target']}/{s['runs']} | {s['unquoted']} "
            + (f"| {s['judge_errors']} in {s['judged']} |" if judged else "|")
            + f" {s['failed']} | {', '.join(s['reasoning']) or '–'} |")
    baseline = [s["baseline"] for s in sources if s["baseline"] and s["baseline"].get("seconds")]
    if baseline:
        secs = [b["seconds"] for b in baseline]
        costs = [b["cost"] for b in baseline if b.get("cost") is not None]
        lines += ["", f"Old pipeline, from history ({len(baseline)} of these sources): median "
                  f"{_fmt_seconds(statistics.median(secs))}, cost / run "
                  f"{_fmt_money(sum(costs) / len(costs) if costs else None)}."]
    lines += ["", "First text is when the first words of the summary reach the page.",
              "On length target allows 15% either side of the target range.", "",
              "## Time per source", "",
              "| Source | Chars | Old pipeline | " + " | ".join(f"`{m}`" for m in models) + " |",
              "|---|---|---|" + "---|" * len(models)]
    for source in sources:
        old = source["baseline"]
        cells = []
        for model in models:
            row = by_key.get((source["id"], model))
            if row is None:
                cells.append("–")
            elif "error" in row:
                cells.append("failed")
            else:
                extra = f", {len(row['judge_errors'])} err" if "judge_errors" in row else ""
                cells.append(f"{row['seconds']:.1f}s, {_fmt_money(row.get('cost'))}{extra}")
        lines.append(f"| {source['title'][:60]} | {source['chars']:,} "
                     f"| {_fmt_seconds(old.get('seconds')) if old else '–'} | " + " | ".join(cells) + " |")
    failures = [r for r in rows if "error" in r]
    if failures:
        lines += ["", "## Failures", ""]
        lines += [f"- `{r['model']}` on {r['source']}: {r['error'][:300]}" for r in failures]
    (out / "report.md").write_text("\n".join(lines) + "\n", encoding="utf-8")

    side = ["# Summaries side by side", ""]
    for source in sources:
        side += ["---", "", f"## {source['title']}", "",
                 f"{source['type']}, {source['chars']:,} characters", ""]
        old = source["baseline"]
        if old:
            side += [f"### Old pipeline (`{old.get('model')}`, {_fmt_seconds(old.get('seconds'))})", "",
                     _demote(old["markdown"]), ""]
        for model in models:
            row = by_key.get((source["id"], model))
            if row is None:
                continue
            side += [f"### `{model}`" + (f" ({row['seconds']:.1f}s)" if "error" not in row else ""), ""]
            if "error" in row:
                side += [f"Failed: {row['error']}", ""]
                continue
            side += [_demote(row["markdown"]), ""]
            if row["unquoted"]:
                side += ["Quotes not found in the source (quotation marks removed): "
                         + "; ".join(row["unquoted"]), ""]
            if row.get("judge_errors"):
                side += ["Judge found:", ""] + [f"- {e.get('claim', '')} — {e.get('problem', '')}"
                                               for e in row["judge_errors"]] + [""]
    (out / "summaries.md").write_text("\n".join(side), encoding="utf-8")
    (out / "results.json").write_text(json.dumps(
        {"settings": settings, "stats": stats, "runs": rows,
         "sources": [{k: v for k, v in s.items() if k != "text"} for s in sources]},
        ensure_ascii=False, indent=2), encoding="utf-8")


def _demote(markdown: str | None) -> str:
    """Nest a summary's own headings under the per-model heading."""
    return "\n".join("####" + line[1:] if line.startswith("# ") else line
                     for line in (markdown or "").strip().splitlines())


def main(argv: Sequence[str] | None = None) -> int:
    load_dotenv()
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--models", nargs="+", default=list(DEFAULT_MODELS), help="model IDs to compare")
    parser.add_argument("--history", type=Path, default=None, help="history.json (default: the app's)")
    parser.add_argument("--limit", type=int, default=None, help="use only the newest N history sources")
    parser.add_argument("--add", nargs="+", type=Path, default=[], metavar="FILE",
                        help="also summarize these text files (e.g. examples/*.txt)")
    parser.add_argument("--no-history", action="store_true", help="use only the --add files")
    parser.add_argument("--detail", choices=sa.DETAIL_LEVELS, default="standard")
    parser.add_argument("--parallel", type=int, default=4, help="runs in flight at once (default 4)")
    parser.add_argument("--judge", metavar="MODEL", help="also count factual errors with this model")
    parser.add_argument("--judge-reasoning", default="low",
                        help="thinking effort for the judge on OpenRouter (default low; 'default' sends none)")
    parser.add_argument("--out", type=Path, default=None,
                        help="output folder (default: comparison/<timestamp>)")
    parser.add_argument("--yes", action="store_true", help="do not ask before making API calls")
    args = parser.parse_args(argv)

    path = args.history or history.history_file()
    try:
        sources = [] if args.no_history else load_sources(path, args.limit)
    except (OSError, ValueError) as exc:
        parser.exit(1, f"Cannot read history at {path}: {exc}\n")
    try:
        known = {source["id"] for source in sources}
        sources += [source for source in file_sources(args.add) if source["id"] not in known]
        sa.client_from_env()  # fail early without a key
    except (OSError, ValueError) as exc:
        parser.exit(1, f"Cannot read --add file: {exc}\n")
    except sa.SummarizerConfigError as exc:
        parser.exit(1, f"{exc}\n")
    if not sources:
        parser.exit(1, f"No sources: {path} has no saved source text, and no --add files were given.\n")
    models = list(dict.fromkeys(args.models))
    calls = len(sources) * len(models) * (2 if args.judge else 1)
    print(f"{len(sources)} sources × {len(models)} models = {len(sources) * len(models)} summaries"
          + (f", plus {len(sources) * len(models)} judge calls" if args.judge else "")
          + f" ({calls} billed runs).", file=sys.stderr)
    if not args.yes and sys.stdin.isatty():
        if input("Continue? [y/N] ").strip().lower() not in ("y", "yes"):
            return 1

    started = datetime.now()
    out = args.out or Path("comparison") / started.strftime("%Y%m%d-%H%M%S")
    out.mkdir(parents=True, exist_ok=True)
    judge_reasoning = None if args.judge_reasoning == "default" else args.judge_reasoning
    settings = {"models": models, "detail": args.detail, "judge": args.judge,
                "started": started.isoformat(timespec="seconds"), "history": str(path),
                "reasoning_env": os.environ.get("SUMMARIZER_REASONING") or sa.DEFAULT_REASONING}
    by_id = {source["id"]: source for source in sources}
    # Interleave models so each one sees the same provider conditions over time.
    tasks = [(source, model) for source in sources for model in models]
    rows: list[dict[str, Any]] = []
    lock = threading.Lock()

    def task(source: dict[str, Any], model: str) -> dict[str, Any]:
        row = run_one(source, model, args.detail)
        if args.judge and "error" not in row:
            judge_one(row, source, args.judge, judge_reasoning)
        return row

    with ThreadPoolExecutor(max_workers=max(1, args.parallel)) as pool:
        futures = [pool.submit(task, source, model) for source, model in tasks]
        for future in as_completed(futures):
            row = future.result()
            with lock:
                rows.append(row)
                done = len(rows)
            title = by_id[row["source"]]["title"][:40]
            status = (f"failed: {row['error'][:80]}" if "error" in row else
                      f"{row['seconds']:.1f}s {_fmt_money(row.get('cost'))}"
                      + (f" · {len(row['judge_errors'])} errors" if "judge_errors" in row else ""))
            print(f"[{done}/{len(tasks)}] {row['model']} · {title} · {status}", file=sys.stderr)
            write_report(out, sources, models, rows, settings)  # keep partial results

    for stats in (model_stats(rows, model) for model in models):
        print(f"{stats['model']:<40} median {_fmt_seconds(stats['median_seconds']):>7}  "
              f"first text {_fmt_seconds(stats['median_first_text']):>6}  "
              f"{_fmt_money(stats['cost_per_run'])}/run  failed {stats['failed']}", file=sys.stderr)
    print(f"Report: {out / 'report.md'}\nSummaries: {out / 'summaries.md'}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
