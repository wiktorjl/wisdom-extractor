"""Run summaries in the background and describe them while they are pending."""

from __future__ import annotations

from datetime import datetime, timezone
import logging
import math
import os
import threading
import time
from typing import Any
from uuid import uuid4

import history
import jev
import summarize_article
from values import finite_nonneg
import youtube_transcript

JOB_TTL_SECONDS = 3600
_jobs: dict[str, "SummaryJob"] = {}
_jobs_lock = threading.Lock()
_log = logging.getLogger(__name__)
DEFAULT_MAX_JOBS = 8


class TooManyJobsError(Exception):
    """Starting another summary would pass the limit on simultaneous ones."""


class JobConflictError(Exception):
    """This history entry is already being summarized."""


def max_jobs() -> int:
    """How many summaries may run at once, from WISDOM_MAX_JOBS."""
    try:
        return max(1, int((os.environ.get("WISDOM_MAX_JOBS") or "").strip()))
    except ValueError:
        return DEFAULT_MAX_JOBS


def clean_template(value: Any) -> str | None:
    """The template a request asks for, or None to let the classifier choose."""
    if value is None or value == "auto":
        return None
    if not isinstance(value, str) or value not in summarize_article.STRATEGIES:
        raise ValueError("template must be auto or one of: "
                         + ", ".join(summarize_article.STRATEGIES) + ".")
    return value


def cancel_client(client: Any) -> None:
    """Stop a client's model calls, so an abandoned request does not keep costing money."""
    cancel = getattr(client, "cancel", None)
    if callable(cancel):
        cancel()


def job_timeout() -> float:
    raw = (os.environ.get("SUMMARIZER_JOB_TIMEOUT") or "").strip()
    if not raw:
        return 480.0
    try:
        value = float(raw)
    except ValueError:
        return 480.0
    return max(30.0, value) if math.isfinite(value) else 480.0


def _stage_text(message: str) -> str:
    return {
        "classifier agent": "Identifying the article type…",
        "summarizer agent": "Writing the summary…",
    }.get(message, message[:1].upper() + message[1:] + "…")


def _payload_title(payload: dict[str, Any]) -> str:
    if title := youtube_transcript.source_title(payload):
        return title
    title = payload.get("title")
    if isinstance(title, str) and title.strip():
        return title.strip()[:200]
    text = payload.get("text")
    if isinstance(text, str):
        for line in text.splitlines():
            line = line.strip()
            if line:
                return line[:120]
    return "Processing…"


def _payload_source_chars(payload: dict[str, Any]) -> int:
    text = payload.get("text")
    return len(text) if isinstance(text, str) else 0


def _payload_url(payload: dict[str, Any]) -> str | None:
    url = payload.get("url")
    return url.strip()[:2000] if isinstance(url, str) and url.strip() else None


def payload_source_type(payload: dict[str, Any]) -> str | None:
    source = payload.get("source")
    kind = source.get("type") if isinstance(source, dict) else None
    return kind if isinstance(kind, str) else None


def _source_payload(payload: dict[str, Any]) -> dict[str, Any]:
    source = {key: payload[key] for key in ("text", "source", "source_context") if key in payload}
    title = youtube_transcript.source_title(payload) or payload.get("title", "").strip()[:200]
    if title:
        source["title"] = title
    if url := _payload_url(payload):
        source["url"] = url
    return source


def redo_options(entry: dict[str, Any]) -> dict[str, Any]:
    """The new versions that can be made from the saved source."""
    if (entry.get("status") or "done") != "done" or not history.saved_source(entry):
        return {}
    levels = summarize_article.DETAIL_LEVELS
    detail = entry.get("detail")
    index = levels.index(detail if detail in levels else "standard")
    options: dict[str, Any] = {"template": True}
    if index < len(levels) - 1:
        options["more"] = levels[index + 1]
    if index > 0:
        options["less"] = levels[index - 1]
    return options


def prepare_youtube_payload(payload: dict[str, Any]) -> dict[str, Any]:
    """Replace a `youtube` transcript object with the text the pipeline expects.

    The browser extension reads the captions in the user's own session and
    sends the cues; the server never contacts YouTube, so a datacenter IP is
    not a problem.
    """
    source = youtube_transcript.build_source(payload["youtube"])
    prepared = {key: value for key, value in payload.items()
                if key not in ("youtube", "source", "source_context")}
    prepared["text"] = source["text"]
    if source["title"]:
        prepared["title"] = source["title"]
    prepared["url"] = source["url"]
    prepared["source"] = source["meta"]
    prepared["source_context"] = source["context"]
    return prepared


class SummaryJob:
    """A summarize request running outside the HTTP connection.

    With ``history_id`` the outcome replaces that entry, as retrying a failed
    summary does; otherwise it becomes a new one.
    """

    def __init__(self, payload: dict[str, Any], client: Any, history_id: str | None = None):
        self._lock = threading.Lock()
        self.id = uuid4().hex[:12]
        self.payload: dict[str, Any] | None = payload
        self.client = client
        self.status = "running"
        self.started = time.monotonic()
        self.finished: float | None = None
        self.result: dict[str, Any] | None = None
        self.error: str | None = None
        self.genre: str | None = None
        self.draft = ""
        self._final_cost: float | None = None
        self._ending = False
        self.history_id = history_id or uuid4().hex[:12]
        self.history_created_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
        self.history_title = _payload_title(payload)
        self.history_source_chars = _payload_source_chars(payload)
        self.history_source_url = _payload_url(payload)
        self.history_source_type = payload_source_type(payload)
        self.detail = payload.get("detail", "standard")
        self.template: str | None = payload.get("template")
        self.stage = self._stage_text("classifier agent")
        self.tags = list(payload.get("tags") or [])
        # A YouTube summary keeps the video's own title, in the live draft too.
        self.fixed_title = youtube_transcript.source_title(payload)
        self.pending = True

    def _stage_text(self, message: str) -> str:
        if message == "classifier agent" and self.template:
            return "Reading the article…"  # its type is already decided
        return _stage_text(message)

    def progress(self, message: str) -> None:
        with self._lock:
            self.stage = self._stage_text(message)

    def streamed(self, text: str) -> None:
        with self._lock:
            self.draft = text

    def classified(self, classification: dict[str, Any]) -> None:
        genre = classification.get("genre") if isinstance(classification, dict) else None
        with self._lock:
            self.genre = genre

    def is_pending(self) -> bool:
        with self._lock:
            return self.pending

    def pending_listing(self) -> dict[str, Any]:
        with self._lock:
            return {
                "id": self.history_id,
                "job_id": self.id,
                "created_at": self.history_created_at,
                "title": self.history_title,
                "status": "processing",
                "stage": self.stage,
                "genre": self.genre,
                "template": self.template,
                "elapsed": round(time.monotonic() - self.started, 1),
                "source_url": self.history_source_url,
                "source_type": self.history_source_type,
                "source_chars": self.history_source_chars,
                "starred": False,
                "tags": list(self.tags),
                "detail": self.detail,
            }

    def cost(self) -> float | None:
        with self._lock:
            final_cost = self._final_cost
        if final_cost is not None:
            return final_cost
        snapshot = getattr(self.client, "usage_snapshot", None)
        return finite_nonneg(snapshot().get("cost")) if callable(snapshot) else None

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            status = self.status
            finished = self.finished
            stage = self.stage
            genre = self.genre
            result = self.result
            error = self.error
            draft = self.draft
        elapsed = round((finished or time.monotonic()) - self.started, 1)
        cost = self.cost()
        extra: dict[str, Any] = {"cost_usd": cost} if cost is not None else {}
        if status == "done":
            return {"status": "done", "elapsed": elapsed, "result": result, **extra}
        if status == "error":
            return {"status": "error", "elapsed": elapsed, "error": error, **extra}
        if draft:
            parsed = summarize_article.parse_summary_markdown(draft)
            if self.fixed_title:
                parsed["title"] = self.fixed_title
            extra["draft"] = parsed
        return {"status": "running", "elapsed": elapsed, "stage": stage, "genre": genre,
                "template": self.template, **extra}

    def _claim_ending(self) -> bool:
        """True for the one caller that may record how this job ended."""
        with self._lock:
            if self._ending:
                return False
            self._ending = True
            return True

    def fail(self, message: str) -> None:
        """End the job with an error and keep the source in history for a retry."""
        if not self._claim_ending():
            return
        cancel_client(self.client)
        self._finish_failed(message)

    def _finish_failed(self, message: str) -> None:
        payload = self.payload or {}
        finished = time.monotonic()
        title = self.history_title if self.history_title != "Processing…" else "Summary failed"
        try:
            history.add_error(
                title,
                self.history_source_chars,
                message,
                duration_seconds=finished - self.started,
                entry_id=self.history_id,
                created_at=self.history_created_at,
                source_url=self.history_source_url,
                source_type=self.history_source_type,
                source_payload=_source_payload(payload),
                detail=self.detail,
                tags=self.tags if "tags" in payload else None,
                template=self.template,
                cost_usd=self.cost(),
            )
        except Exception as exc:
            _log.error("Could not record a failed summary (%s).", type(exc).__name__)
        with self._lock:
            self.finished = finished
            self.error = message
            self.pending = False
            self.status = "error"
            self.draft = ""
            self.payload = None

    def run(self) -> None:
        outcome: dict[str, Any] = {}
        payload = self.payload or {}

        def work() -> None:
            try:
                outcome["result"] = run_summarization(
                    payload, self.client, progress=self.progress,
                    on_classification=self.classified, on_text=self.streamed)
            except Exception as exc:  # surfaced to the polling client
                outcome["error"] = exc

        worker = threading.Thread(target=work, daemon=True)
        worker.start()
        limit = job_timeout()
        worker.join(limit)
        if worker.is_alive():
            self.fail(f"Summarization did not finish within {limit:.0f}s. "
                      "Try a shorter article, a faster model, or raise SUMMARIZER_JOB_TIMEOUT.")
            return
        if "error" in outcome:
            self.fail(str(outcome["error"]) or outcome["error"].__class__.__name__)
            return
        try:
            result = outcome["result"]
            default_tag = self._default_tag(result, payload, limit)
            if not self._claim_ending():
                return
            self._finish_done(result, payload, default_tag)
        except Exception as exc:
            # Without this the job would stay "processing" for ever.
            _log.exception("A finished summary could not be processed.")
            self._claim_ending()
            self._finish_failed(f"The summary could not be processed ({type(exc).__name__}).")

    def _default_tag(self, result: dict[str, Any], payload: dict[str, Any],
                     limit: float) -> str | None:
        if self.fixed_title:
            youtube_transcript.apply_summary_title(result, self.fixed_title)
        # Explicit tags (including []) and new versions keep the user's choice.
        if "tags" in payload or not (key := jev.api_key_from_env()):
            return None
        try:
            candidates = history.existing_tags()
        except history.HistoryError:
            return None
        tag = None
        if candidates:
            self.progress("Choosing a tag with Jev")
            tag = jev.choose_tag(key, result["summary"], candidates, deadline=self.started + limit)
        if tag is None:
            result["tag_status"] = "unavailable" if candidates else "no_tags"
        return tag

    def _finish_done(self, result: dict[str, Any], payload: dict[str, Any],
                     default_tag: str | None) -> None:
        finished = time.monotonic()
        duration = finished - self.started
        source_chars = result.pop("source_chars", 0)
        result["duration_seconds"] = round(duration, 1)
        result["detail"] = self.detail
        result.setdefault("template", self.template)
        final_cost = finite_nonneg((result.get("usage") or {}).get("cost"))
        if final_cost is not None:
            result["cost_usd"] = final_cost
        try:
            entry = history.add(
                result,
                source_chars,
                duration_seconds=duration,
                entry_id=self.history_id,
                created_at=self.history_created_at,
                source_url=self.history_source_url,
                source_type=self.history_source_type,
                source_payload=_source_payload(payload),
                tags=self.tags,
                default_tag=default_tag,
            )
        except history.HistoryError:
            # The reader paid for this summary, so still show it.
            result.update(save_failed=True, source_url=self.history_source_url,
                          created_at=self.history_created_at, tags=self.tags, redo_options={})
        else:
            result["history_id"] = entry["id"]
            result["created_at"] = entry["created_at"]
            result["source_url"] = entry["source_url"]
            result["tags"] = entry["tags"]
            result["redo_options"] = redo_options(entry)
        with self._lock:
            self.finished = finished
            self._final_cost = final_cost
            self.result = result
            self.pending = False
            self.status = "done"
            self.draft = ""
            self.payload = None


def _prune_jobs() -> None:
    cutoff = time.monotonic() - JOB_TTL_SECONDS
    for job_id, job in list(_jobs.items()):
        with job._lock:
            finished = job.finished
        if finished is not None and finished < cutoff:
            _jobs.pop(job_id, None)


def submit(payload: dict[str, Any], client: Any, history_id: str | None = None) -> SummaryJob:
    """Start summarizing ``payload`` in the background."""
    job = SummaryJob(payload, client, history_id)
    with _jobs_lock:
        _prune_jobs()
        running = [other for other in _jobs.values() if other.is_pending()]
        if history_id and any(other.history_id == history_id for other in running):
            raise JobConflictError("This summary is already being retried.")
        if len(running) >= max_jobs():
            raise TooManyJobsError(
                f"{len(running)} summaries are already running. Try again when one finishes.")
        _jobs[job.id] = job
    threading.Thread(target=job.run, daemon=True).start()
    return job


def get(job_id: str) -> SummaryJob | None:
    with _jobs_lock:
        return _jobs.get(job_id)


def _pending_jobs() -> list[SummaryJob]:
    with _jobs_lock:
        return [job for job in _jobs.values() if job.is_pending()]


def pending_entry(entry_id: str) -> dict[str, Any] | None:
    return next((job.pending_listing() for job in _pending_jobs() if job.history_id == entry_id), None)


def history_entries() -> list[dict[str, Any]]:
    """Finished history plus jobs that are still processing."""
    # Pending jobs first: one that finishes in between is then in the listing.
    pending = [job.pending_listing() for job in _pending_jobs()]
    replaced = {entry["id"] for entry in pending}
    entries = pending + [entry for entry in history.listing() if entry.get("id") not in replaced]
    entries.sort(key=lambda entry: entry.get("created_at") or "", reverse=True)
    return entries


def stop_all() -> None:
    """Record unfinished summaries as failed, so they can be retried after a restart."""
    for job in _pending_jobs():
        job.fail("The server stopped before this summary finished. Retry to run it again.")


def _pipeline_deadline() -> float:
    """SUMMARIZER_DEADLINE, or time that follows a raised SUMMARIZER_JOB_TIMEOUT."""
    deadline = summarize_article.configured_deadline()
    if (os.environ.get("SUMMARIZER_DEADLINE") or "").strip():
        return deadline
    return max(deadline, job_timeout() - 60)


def run_summarization(payload: Any, client: Any, progress=None, on_classification=None,
                      on_text=None) -> dict[str, Any]:
    """Classify the article, then stream its summary."""
    if not isinstance(payload, dict):
        raise ValueError("Request body must be a JSON object.")
    text = payload.get("text")
    if not isinstance(text, str) or not text.strip():
        raise ValueError("Paste some text first.")
    context = payload.get("source_context")
    result = summarize_article.summarize_text(
        text, client,
        context=context if isinstance(context, str) else None,
        detail=payload.get("detail", "standard"),
        template=payload.get("template"), classification=payload.get("classification"),
        progress=progress, on_classification=on_classification, on_text=on_text,
        deadline=_pipeline_deadline(),
    )
    result["source_chars"] = len(text)
    return result
