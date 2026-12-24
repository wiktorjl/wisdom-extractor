"""Persist summaries and their status for the web UI's history sidebar."""

from __future__ import annotations

from datetime import datetime, timezone
import json
import math
import os
from pathlib import Path
import re
import tempfile
import threading
from typing import Any
from uuid import uuid4

import youtube_transcript

MAX_ENTRIES = 100
MAX_TAGS = 20
MAX_TAG_LENGTH = 40
MAX_CHAT_MESSAGES = 200
_CONTROL_CHARS = re.compile(r"[\x00-\x1f\x7f-\x9f]")
_lock = threading.Lock()


def normalize_tags(values: Any) -> list[str]:
    """Validate a list of tags and return them in their stored form.

    Tags are case-insensitive: each is lowercased, a leading ``#`` is dropped,
    and runs of whitespace become a hyphen, so "Machine Learning" and
    "#machine-learning" are the same tag. A comma separates tags. Order is
    kept and duplicates are dropped.
    """
    if not isinstance(values, list) or not all(isinstance(value, str) for value in values):
        raise ValueError("tags must be a list of strings.")
    tags: list[str] = []
    for value in values:
        for part in value.split(","):
            words = _CONTROL_CHARS.sub(" ", part).strip().lstrip("#").split()
            tag = "-".join(words).lower()
            if not tag:
                continue
            if len(tag) > MAX_TAG_LENGTH:
                raise ValueError(f"A tag can be at most {MAX_TAG_LENGTH} characters.")
            if tag not in tags:
                tags.append(tag)
    if len(tags) > MAX_TAGS:
        raise ValueError(f"A summary can have at most {MAX_TAGS} tags.")
    return tags


def _entry_tags(entry: dict[str, Any]) -> list[str]:
    """The tags stored on an entry, ignoring anything malformed in the file."""
    tags = entry.get("tags")
    return [tag for tag in tags if isinstance(tag, str) and tag] if isinstance(tags, list) else []


def _entry_chat(entry: dict[str, Any]) -> list[dict[str, Any]]:
    """The chat messages stored on an entry, ignoring anything malformed in the file."""
    messages = entry.get("chat")
    return [
        message for message in messages
        if isinstance(message, dict) and message.get("role") in ("user", "assistant")
        and isinstance(message.get("content"), str) and message["content"]
    ] if isinstance(messages, list) else []


def existing_tags() -> list[str]:
    """Return the distinct, valid tag names currently saved in history."""
    with _lock:
        entries = _read()
    tags = set()
    for entry in entries:
        for tag in _entry_tags(entry):
            try:
                if normalize_tags([tag]) == [tag]:
                    tags.add(tag)
            except ValueError:
                continue  # Ignore malformed tags in hand-edited history.
    return sorted(tags)


def _finite_nonneg(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    result = float(value)
    return result if math.isfinite(result) and result >= 0 else None


def history_file() -> Path:
    override = os.environ.get("WISDOM_EXTRACTOR_HISTORY")
    if override:
        return Path(override)
    base = os.environ.get("XDG_DATA_HOME") or (Path.home() / ".local" / "share")
    return Path(base) / "wisdom-extractor" / "history.json"


def _read() -> list[dict[str, Any]]:
    path = history_file()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return []
    except (OSError, ValueError):
        return []
    return [entry for entry in data if isinstance(entry, dict)] if isinstance(data, list) else []


def _write(entries: list[dict[str, Any]]) -> None:
    path = history_file()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        if os.name == "posix" and not os.environ.get("WISDOM_EXTRACTOR_HISTORY"):
            try:
                path.parent.chmod(0o700)
            except OSError:
                pass
        tmp = tempfile.NamedTemporaryFile(
            dir=path.parent, mode="w", encoding="utf-8", delete=False)
        try:
            with tmp:
                json.dump(entries, tmp, ensure_ascii=False)
                tmp.flush()
                os.fsync(tmp.fileno())
            os.replace(tmp.name, path)
        finally:
            Path(tmp.name).unlink(missing_ok=True)
    except OSError:
        # A read-only home should not take down summarization.
        pass


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _trim(entries: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Cap history length while preserving starred summaries."""
    if len(entries) <= MAX_ENTRIES:
        return entries
    starred_indices = {i for i, item in enumerate(entries) if item.get("starred")}
    unstarred_budget = max(0, MAX_ENTRIES - len(starred_indices))
    kept = []
    for index, item in enumerate(entries):
        if index in starred_indices:
            kept.append(item)
        elif unstarred_budget > 0:
            kept.append(item)
            unstarred_budget -= 1
    return kept


def _upsert(entry: dict[str, Any], entry_id: str | None = None, *,
            default_tag: str | None = None) -> dict[str, Any]:
    """Insert an entry, or replace the entry with the same id in place."""
    with _lock:
        entries = _read()
        index = None
        if entry_id:
            index = next(
                (i for i, item in enumerate(entries) if item.get("id") == entry_id),
                None,
            )
        if index is not None:
            previous = entries[index]
            entry["id"] = entry_id
            entry["created_at"] = previous.get("created_at") or entry.get("created_at") or _now()
            for key in ("source_url", "source_type"):
                if not entry.get(key):
                    entry[key] = previous.get(key)
            if not entry.get("starred"):
                entry["starred"] = bool(previous.get("starred"))
            if not entry.get("tags"):
                entry["tags"] = _entry_tags(previous)
            entries[index] = entry
        else:
            # A user may have removed the last occurrence while Jev was deciding.
            if default_tag and not entry.get("tags") and any(
                    default_tag in _entry_tags(item) for item in entries):
                entry["tags"] = [default_tag]
            entry["starred"] = bool(entry.get("starred"))
            entries.insert(0, entry)
        _write(_trim(entries))
    return entry


def add(result: dict[str, Any], source_chars: int,
        duration_seconds: float | None = None,
        *, entry_id: str | None = None, created_at: str | None = None,
        source_url: str | None = None,
        source_type: str | None = None,
        source_payload: dict[str, Any] | None = None,
        tags: list[str] | None = None, default_tag: str | None = None) -> dict[str, Any]:
    """Store a finished pipeline result and return its history entry."""
    checks = result.get("checks") or {}
    usage = result.get("usage") or {}
    entry = {
        "id": entry_id or uuid4().hex[:12],
        "created_at": created_at or _now(),
        "title": (result.get("summary") or {}).get("title") or "Summary",
        "status": "done",
        "error": None,
        "genre": result.get("genre"),
        "genre_label": result.get("genre_label"),
        "technique": result.get("technique"),
        "model": result.get("model"),
        "word_count": checks.get("word_count", 0),
        "source_chars": source_chars,
        "source_url": source_url,
        "source_type": source_type,
        "duration_seconds": _finite_nonneg(duration_seconds),
        "detail": result.get("detail"),
        "cost_usd": _finite_nonneg(usage.get("cost")) if isinstance(usage, dict) else None,
        "usage": usage if isinstance(usage, dict) else None,
        "summary": result.get("summary"),
        "markdown": result.get("markdown"),
        "checks": checks or None,
        "rationale": result.get("rationale"),
        "agents": result.get("agents"),
        "tags": list(tags or []),
    }
    if source_payload is not None:
        entry["source_payload"] = source_payload
    if result.get("tag_status"):
        entry["tag_status"] = result["tag_status"]
    return _upsert(entry, entry_id, default_tag=default_tag)


def add_error(title: str, source_chars: int, error: str,
              duration_seconds: float | None = None,
              *, entry_id: str | None = None, created_at: str | None = None,
              source_url: str | None = None,
              source_type: str | None = None,
              source_payload: dict[str, Any] | None = None,
              detail: str | None = None,
              tags: list[str] | None = None) -> dict[str, Any]:
    """Store a failed summarization so the history shows what happened."""
    entry = {
        "id": entry_id or uuid4().hex[:12],
        "created_at": created_at or _now(),
        "title": title or "Summary failed",
        "status": "error",
        "error": error,
        "genre": None,
        "genre_label": None,
        "technique": None,
        "model": None,
        "word_count": 0,
        "source_chars": source_chars,
        "source_url": source_url,
        "source_type": source_type,
        "duration_seconds": _finite_nonneg(duration_seconds),
        "detail": detail,
        "cost_usd": None,
        "usage": None,
        "summary": None,
        "markdown": None,
        "checks": None,
        "rationale": None,
        "agents": None,
        "tags": list(tags or []),
    }
    if tags is None:
        # A retry will be the first successful extraction. An explicit empty
        # list, including one inherited from a redo, must stay empty.
        entry["tag_on_retry"] = True
    if source_payload is not None:
        entry["source_payload"] = source_payload
    return _upsert(entry, entry_id)


def listing() -> list[dict[str, Any]]:
    """Metadata for the sidebar, newest first."""
    with _lock:
        entries = _read()
    keys = ("id", "created_at", "title", "genre_label", "word_count",
            "duration_seconds", "cost_usd", "error", "source_url", "source_type", "detail")
    items = []
    for entry in entries:
        item = {key: entry.get(key) for key in keys}
        if title := youtube_transcript.source_title(entry.get("source_payload")):
            item["title"] = title
        item["status"] = entry.get("status") or "done"
        item["starred"] = bool(entry.get("starred"))
        item["tags"] = _entry_tags(entry)
        items.append(item)
    return items


def average_duration(genre: str | None = None) -> tuple[float | None, int]:
    """Mean wall-clock seconds for finished summaries, optionally per genre."""
    with _lock:
        entries = _read()
    values = []
    for entry in entries:
        if (entry.get("status") or "done") != "done":
            continue
        if genre is not None and entry.get("genre") != genre:
            continue
        duration = _finite_nonneg(entry.get("duration_seconds"))
        if duration is not None:
            values.append(duration)
    return (sum(values) / len(values), len(values)) if values else (None, 0)


def timing() -> dict[str, Any]:
    """Overall and per-genre averages for the progress estimate.

    Runs from the earlier segment/map/verify pipeline are left out: they took
    several times longer and would skew the estimate.
    """
    with _lock:
        entries = _read()
    genres: dict[str, list[float]] = {}
    for entry in entries:
        if (entry.get("status") or "done") != "done":
            continue
        agents = entry.get("agents")
        if isinstance(agents, dict) and ("map" in agents or "verifier" in agents):
            continue
        duration = _finite_nonneg(entry.get("duration_seconds"))
        if duration is not None:
            genres.setdefault(str(entry.get("genre") or "other"), []).append(duration)
    overall = [value for values in genres.values() for value in values]
    return {
        "average_seconds": (sum(overall) / len(overall)) if overall else None,
        "samples": len(overall),
        "by_genre": {key: sum(values) / len(values) for key, values in genres.items()},
    }


def get(entry_id: str) -> dict[str, Any] | None:
    with _lock:
        entries = _read()
    entry = next((item for item in entries if item.get("id") == entry_id), None)
    if entry is None:
        return None
    result = dict(entry)
    if title := youtube_transcript.source_title(entry.get("source_payload")):
        result["title"] = title
        youtube_transcript.apply_summary_title(result, title)
    result["starred"] = bool(result.get("starred"))
    result["tags"] = _entry_tags(result)
    result["chat"] = _entry_chat(result)
    return result


def set_starred(entry_id: str, starred: bool) -> dict[str, Any] | None:
    """Update whether a stored history entry is starred."""
    value = bool(starred)
    with _lock:
        entries = _read()
        for entry in entries:
            if entry.get("id") == entry_id:
                entry["starred"] = value
                _write(entries)
                return {"id": entry_id, "starred": value}
    return None


def set_tags(entry_id: str, tags: Any) -> dict[str, Any] | None:
    """Replace a stored entry's tags; raises ValueError for invalid tags."""
    value = normalize_tags(tags)
    with _lock:
        entries = _read()
        for entry in entries:
            if entry.get("id") == entry_id:
                entry["tags"] = value
                entry.pop("tag_on_retry", None)
                entry.pop("tag_status", None)
                _write(entries)
                return {"id": entry_id, "tags": value}
    return None


def chat(entry_id: str) -> list[dict[str, Any]] | None:
    """Return the saved conversation about a summary, oldest message first."""
    with _lock:
        entries = _read()
    entry = next((item for item in entries if item.get("id") == entry_id), None)
    return None if entry is None else _entry_chat(entry)


def append_chat(entry_id: str, question: str, answer: str,
                cost_usd: float | None = None, level: str | None = None) -> bool:
    """Save a question with its answer, dropping the oldest past the limit."""
    created_at = _now()
    reply: dict[str, Any] = {"role": "assistant", "content": answer, "created_at": created_at}
    if (cost := _finite_nonneg(cost_usd)) is not None:
        reply["cost_usd"] = cost
    if level:
        reply["level"] = level
    with _lock:
        entries = _read()
        for entry in entries:
            if entry.get("id") == entry_id:
                messages = _entry_chat(entry) + [
                    {"role": "user", "content": question, "created_at": created_at}, reply]
                entry["chat"] = messages[-MAX_CHAT_MESSAGES:]
                _write(entries)
                return True
    return False


def clear_chat(entry_id: str) -> bool:
    with _lock:
        entries = _read()
        for entry in entries:
            if entry.get("id") == entry_id:
                if entry.pop("chat", None) is not None:
                    _write(entries)
                return True
    return False


def delete(entry_id: str) -> bool:
    with _lock:
        entries = _read()
        kept = [entry for entry in entries if entry.get("id") != entry_id]
        if len(kept) == len(entries):
            return False
        _write(kept)
    return True
