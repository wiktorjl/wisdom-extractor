#!/usr/bin/env python3
"""Local web UI for turning articles into summaries.

Paste an article and press Summarize: a classifier picks the summary technique,
then the summarizer streams the summary into the page as it is written.
Finished summaries are kept in a history sidebar. Uses only the standard
library and binds to localhost by default.
"""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
import hmac
from http.cookies import CookieError, SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import html
from ipaddress import ip_address
import io
import json
import math
import os
from pathlib import Path
import re
import secrets
import sys
import threading
import time
from typing import Any, Sequence
from urllib.parse import parse_qs, quote, urlsplit
from uuid import uuid4
import zipfile

import app_version
import chat
import history
import jev
import youtube_transcript
import summarize_article

MAX_BODY_BYTES = 5 * 1024 * 1024
JOB_TTL_SECONDS = 3600
EXTENSION_DIR = Path(__file__).resolve().parent / "chrome-extension"
EXTENSION_ARCHIVE_NAME = "wisdom-extractor-chrome.zip"
EXTENSION_ARCHIVE_ROOT = "wisdom-extractor-chrome"
DEFAULT_SERVER_ORIGIN = "http://127.0.0.1:8000"
EXTENSION_HOST_PATTERN = re.compile(r"^[A-Za-z0-9.\-:\[\]]+$")
CHROME_EXTENSION_ORIGIN_RE = re.compile(r"^chrome-extension://[A-Za-z0-9_-]{1,128}$")
_jobs: dict[str, "SummaryJob"] = {}
_jobs_lock = threading.Lock()


def _valid_origin(value: str | None) -> str | None:
    """Normalize an http(s) origin, rejecting paths, credentials, and junk."""
    if not value:
        return None
    value = value.strip()
    if not value or len(value) > 200:
        return None
    try:
        parsed = urlsplit(value)
    except ValueError:
        return None
    if parsed.scheme not in ("http", "https"):
        return None
    if not parsed.hostname or not parsed.netloc:
        return None
    if parsed.path not in ("", "/") or parsed.query or parsed.fragment:
        return None
    if not EXTENSION_HOST_PATTERN.fullmatch(parsed.netloc):
        return None
    if parsed.netloc.endswith(":"):
        return None
    try:
        port = parsed.port
    except ValueError:
        return None
    if port is not None and not (1 <= port <= 65535):
        return None
    return f"{parsed.scheme}://{parsed.netloc}"


SERVER_URL_PATH_RE = re.compile(r"^(?:/[A-Za-z0-9_-]+)*/?$")


def _valid_server_url(value: str | None) -> str | None:
    """Normalize a server URL: an http(s) origin plus an optional path prefix.

    ``https://host/wisdom/`` becomes ``https://host/wisdom``; a bare origin is
    returned as the origin. Queries, fragments, credentials and unusual path
    characters are rejected.
    """
    if not value:
        return None
    value = value.strip()
    if not value or len(value) > 200:
        return None
    try:
        parsed = urlsplit(value)
    except ValueError:
        return None
    if not SERVER_URL_PATH_RE.fullmatch(parsed.path) or parsed.query or parsed.fragment:
        return None
    origin = _valid_origin(f"{parsed.scheme}://{parsed.netloc}")
    if origin is None:
        return None
    return origin + parsed.path.rstrip("/")


def _url_origin(server_url: str) -> str:
    parsed = urlsplit(server_url)
    return f"{parsed.scheme}://{parsed.netloc}"


# The first path segment of a prefix must not be one of the app's own routes,
# so a request is unambiguous whether or not the proxy strips the prefix.
RESERVED_BASE_SEGMENTS = {"api", "healthz", "login", "logout", "types", "extension"}
BASE_PATH_RE = re.compile(r"^/(?:[A-Za-z0-9_-]+/)*$")


def normalize_base_path(value: str | None) -> str:
    """Return the URL prefix the app is served under, such as ``/`` or ``/wisdom/``."""
    text = (value or "").strip() or "/"
    if not text.startswith("/"):
        text = "/" + text
    if not text.endswith("/"):
        text += "/"
    if not BASE_PATH_RE.fullmatch(text):
        raise ValueError(
            "The base path must look like / or /wisdom/ (letters, digits, - and _ only).")
    first = text.strip("/").split("/", 1)[0].lower()
    if first in RESERVED_BASE_SEGMENTS:
        raise ValueError(f"The base path cannot start with the app's own /{first} route.")
    return text


def _strip_base_path(request_path: str, base_path: str) -> str:
    """Remove the prefix from a request a proxy forwarded without stripping it."""
    prefix = base_path.rstrip("/")
    if not prefix:
        return request_path
    path, sep, query = request_path.partition("?")
    if path == prefix or path.startswith(prefix + "/"):
        path = path[len(prefix):] or "/"
    return path + sep + query


def _env_flag(name: str) -> bool:
    return (os.environ.get(name) or "").strip().lower() in ("1", "true", "yes", "on")


SESSION_COOKIE = "wisdom_session"
SESSION_TTL_SECONDS = 30 * 24 * 3600
LOGIN_WINDOW_SECONDS = 15 * 60
LOGIN_MAX_FAILURES = 10
MAX_LOGIN_BODY_BYTES = 16 * 1024
LOGIN_NEXT_RE = re.compile(r"^[A-Za-z0-9_./?=&%-]{0,300}$")


class Auth:
    """A single username and password, with signed, expiring session tokens.

    Tokens are ``<expiry>.<nonce>.<signature>``. The signing key is derived
    from a persistent secret and the credentials, so changing the username or
    password signs every browser and extension out. Nothing is stored per
    session, so sessions survive restarts and image updates.
    """

    def __init__(self, username: str, password: str, secret: bytes,
                 ttl: int = SESSION_TTL_SECONDS) -> None:
        self.username = username
        self._username_digest = hashlib.sha256(username.encode("utf-8")).digest()
        self._password_digest = hashlib.sha256(password.encode("utf-8")).digest()
        self._key = hmac.new(
            secret,
            b"wisdom-session\0" + username.encode("utf-8") + b"\0" + password.encode("utf-8"),
            hashlib.sha256,
        ).digest()
        self.ttl = ttl
        self._failures: dict[str, list[float]] = {}
        self._lock = threading.Lock()

    def check(self, username: str, password: str) -> bool:
        # Compare fixed-length digests so timing reveals neither value's length.
        user_ok = hmac.compare_digest(
            hashlib.sha256(username.encode("utf-8")).digest(), self._username_digest)
        password_ok = hmac.compare_digest(
            hashlib.sha256(password.encode("utf-8")).digest(), self._password_digest)
        return user_ok and password_ok

    def _sign(self, body: str) -> str:
        return hmac.new(self._key, body.encode("ascii"), hashlib.sha256).hexdigest()

    def issue(self, now: float | None = None) -> tuple[str, int]:
        expires = int((time.time() if now is None else now) + self.ttl)
        body = f"{expires}.{secrets.token_urlsafe(12)}"
        return f"{body}.{self._sign(body)}", expires

    def verify(self, token: str | None, now: float | None = None) -> bool:
        if not token or len(token) > 256 or not token.isascii():
            return False
        body, sep, signature = token.rpartition(".")
        if not sep or not hmac.compare_digest(self._sign(body).encode(), signature.encode()):
            return False
        try:
            expires = int(body.split(".", 1)[0])
        except ValueError:
            return False
        return expires > (time.time() if now is None else now)

    def retry_after(self, client: str, now: float | None = None) -> int:
        """Seconds until ``client`` may try again, or 0 when it may sign in now."""
        now = time.time() if now is None else now
        with self._lock:
            recent = [t for t in self._failures.get(client, []) if now - t < LOGIN_WINDOW_SECONDS]
            if recent:
                self._failures[client] = recent
            else:
                self._failures.pop(client, None)
            if len(recent) < LOGIN_MAX_FAILURES:
                return 0
            return max(1, math.ceil(LOGIN_WINDOW_SECONDS - (now - recent[0])))

    def record_failure(self, client: str, now: float | None = None) -> None:
        with self._lock:
            self._failures.setdefault(client, []).append(time.time() if now is None else now)
            if len(self._failures) > 10_000:  # bound memory under a spray of addresses
                self._failures.pop(next(iter(self._failures)))

    def clear_failures(self, client: str) -> None:
        with self._lock:
            self._failures.pop(client, None)


def load_session_secret() -> bytes:
    """The key sessions are signed with: WISDOM_SESSION_SECRET, or a key file
    kept next to the history so sign-ins survive restarts."""
    configured = (os.environ.get("WISDOM_SESSION_SECRET") or "").strip()
    if configured:
        return configured.encode("utf-8")
    path = history.history_file().parent / "session.key"
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        try:
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:
            secret = bytes.fromhex(path.read_text(encoding="ascii").strip())
            if len(secret) < 32:
                raise ValueError("the key file is too short")
            return secret
        secret = secrets.token_bytes(32)
        with os.fdopen(fd, "w", encoding="ascii") as handle:
            handle.write(secret.hex() + "\n")
        return secret
    except (OSError, ValueError) as exc:
        print(f"Warning: cannot use the session key file {path} ({exc}); "
              "sign-ins will not survive a restart.", file=sys.stderr)
        return secrets.token_bytes(32)


def auth_from_env() -> Auth | None:
    """Sign-in settings from WISDOM_USERNAME and WISDOM_PASSWORD (both or neither)."""
    username = (os.environ.get("WISDOM_USERNAME") or "").strip()
    password = os.environ.get("WISDOM_PASSWORD") or ""
    if not username and not password:
        return None
    if not username or not password:
        raise ValueError("Set both WISDOM_USERNAME and WISDOM_PASSWORD to require sign-in.")
    return Auth(username, password, load_session_secret())


def extension_archive(origin: str | None = None) -> bytes:
    """Return the unpacked Chrome extension as a downloadable zip.

    The served copy is configured for ``origin`` (usually the address the
    reader used to reach the web UI, including any path prefix such as
    ``https://host/wisdom``), so a browser on another machine sends the page
    back to the same server.
    """
    if not EXTENSION_DIR.is_dir():
        raise FileNotFoundError("The chrome-extension directory is missing.")
    configured = _valid_server_url(origin) or DEFAULT_SERVER_ORIGIN
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        for path in sorted(EXTENSION_DIR.rglob("*")):
            if not path.is_file():
                continue
            relative = path.relative_to(EXTENSION_DIR)
            if "__pycache__" in relative.parts or path.suffix == ".pyc":
                continue
            name = f"{EXTENSION_ARCHIVE_ROOT}/{relative.as_posix()}"
            if relative.as_posix() == "background.js":
                source = path.read_text(encoding="utf-8")
                source, replacements = re.subn(
                    r'const SERVER_ORIGIN = "[^"]*";',
                    lambda _match: f'const SERVER_ORIGIN = "{configured}";',
                    source,
                    count=1,
                )
                if replacements != 1:
                    raise RuntimeError("The extension's server origin constant is missing.")
                archive.writestr(name, source.encode("utf-8"))
            elif relative.as_posix() == "manifest.json":
                manifest = json.loads(path.read_text(encoding="utf-8"))
                hosts = [f"{_url_origin(configured)}/*"]
                for local in (
                    "http://127.0.0.1:8000/*",
                    "http://localhost:8000/*",
                ):
                    if local not in hosts:
                        hosts.append(local)
                manifest["host_permissions"] = hosts
                archive.writestr(name, json.dumps(manifest, indent=2) + "\n")
            elif relative.as_posix() == "options.js":
                source = path.read_text(encoding="utf-8")
                source = re.sub(
                    r'const FALLBACK_ORIGIN = "[^"]*";',
                    lambda _match: f'const FALLBACK_ORIGIN = "{configured}";',
                    source,
                    count=1,
                )
                archive.writestr(name, source.encode("utf-8"))
            elif relative.as_posix() == "README.md":
                text = path.read_text(encoding="utf-8")
                if configured != DEFAULT_SERVER_ORIGIN:
                    text = text.replace(DEFAULT_SERVER_ORIGIN, configured)
                archive.writestr(name, text.encode("utf-8"))
            else:
                archive.write(path, name)
    return buffer.getvalue()


def _job_timeout() -> float:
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


def _payload_source_type(payload: dict[str, Any]) -> str | None:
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


def _saved_source(entry: dict[str, Any]) -> dict[str, Any] | None:
    """The saved source payload, upgrading entries saved as segment texts."""
    source = entry.get("source_payload")
    if not isinstance(source, dict):
        return None
    if "text" not in source and isinstance(source.get("segments"), list):
        source = {key: value for key, value in source.items() if key != "segments"}
        source["text"] = "".join(item for item in entry["source_payload"]["segments"]
                                 if isinstance(item, str))
    return source if isinstance(source.get("text"), str) and source["text"].strip() else None


def _redo_options(entry: dict[str, Any]) -> dict[str, str]:
    if (entry.get("status") or "done") != "done" or not _saved_source(entry):
        return {}
    levels = summarize_article.DETAIL_LEVELS
    detail = entry.get("detail")
    index = levels.index(detail if detail in levels else "standard")
    options = {}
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
    """A summarize request running outside the HTTP connection."""

    def __init__(self, payload: dict[str, Any], client: Any):
        self._lock = threading.Lock()
        self.id = uuid4().hex[:12]
        self.payload: dict[str, Any] | None = payload
        self.client = client
        self.status = "running"
        self.stage = "Identifying the article type…"
        self.started = time.monotonic()
        self.finished: float | None = None
        self.result: dict[str, Any] | None = None
        self.error: str | None = None
        self.genre: str | None = None
        self.draft = ""
        self._final_cost: float | None = None
        self.history_id = uuid4().hex[:12]
        self.history_created_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
        self.history_title = _payload_title(payload)
        self.history_source_chars = _payload_source_chars(payload)
        self.history_source_url = _payload_url(payload)
        self.history_source_type = _payload_source_type(payload)
        self.detail = payload.get("detail", "standard")
        self.tags = list(payload.get("tags") or [])
        # A YouTube summary keeps the video's own title, in the live draft too.
        self.fixed_title = youtube_transcript.source_title(payload)
        self.pending = True

    def progress(self, message: str) -> None:
        with self._lock:
            self.stage = _stage_text(message)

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
                "elapsed": round(time.monotonic() - self.started, 1),
                "source_url": self.history_source_url,
                "source_type": self.history_source_type,
                "source_chars": self.history_source_chars,
                "starred": False,
                "tags": list(self.tags),
                "detail": self.detail,
            }

    def _record_error(self, payload: dict[str, Any], error_message: str, duration: float) -> None:
        title = self.history_title if self.history_title != "Processing…" else "Summary failed"
        history.add_error(
            title,
            self.history_source_chars,
            error_message,
            duration_seconds=duration,
            entry_id=self.history_id,
            created_at=self.history_created_at,
            source_url=self.history_source_url,
            source_type=self.history_source_type,
            source_payload=_source_payload(payload),
            detail=self.detail,
            tags=self.tags if "tags" in payload else None,
        )

    def cost(self) -> float | None:
        with self._lock:
            final_cost = self._final_cost
        if final_cost is not None:
            return final_cost
        snapshot = getattr(self.client, "usage_snapshot", None)
        if not callable(snapshot):
            return None
        cost = snapshot().get("cost")
        if isinstance(cost, (int, float)) and not isinstance(cost, bool) and math.isfinite(cost):
            return float(cost)
        return None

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
        extra = {"cost_usd": cost} if cost is not None else {}
        if status == "done":
            return {"status": "done", "elapsed": elapsed, "result": result, **extra}
        if status == "error":
            return {"status": "error", "elapsed": elapsed, "error": error, **extra}
        if draft:
            parsed = summarize_article.parse_summary_markdown(draft)
            if self.fixed_title:
                parsed["title"] = self.fixed_title
            extra["draft"] = parsed
        return {"status": "running", "elapsed": elapsed, "stage": stage, "genre": genre, **extra}

    def run(self) -> None:
        outcome: dict[str, Any] = {}
        payload = self.payload

        def work() -> None:
            try:
                outcome["result"] = run_summarization(
                    payload, self.client, progress=self.progress,
                    on_classification=self.classified, on_text=self.streamed)
            except Exception as exc:  # surfaced to the polling client
                outcome["error"] = exc

        worker = threading.Thread(target=work, daemon=True)
        worker.start()
        limit = _job_timeout()
        worker.join(limit)
        error_msg = None
        if worker.is_alive():
            error_msg = (f"Summarization did not finish within {limit:.0f}s. "
                         "Try a shorter article, a faster model, or raise SUMMARIZER_JOB_TIMEOUT.")
        elif "error" in outcome:
            error_msg = str(outcome["error"]) or outcome["error"].__class__.__name__
        if error_msg is not None:
            finished = time.monotonic()
            self._record_error(payload, error_msg, finished - self.started)
            with self._lock:
                self.finished = finished
                self.error = error_msg
                self.pending = False
                self.status = "error"
                self.payload = None
            return
        result = outcome["result"]
        if self.fixed_title:
            youtube_transcript.apply_summary_title(result, self.fixed_title)
        default_tag = None
        # Explicit tags (including []) and detail changes keep the user's choice.
        if "tags" not in payload and (key := jev.api_key_from_env()):
            candidates = history.existing_tags()
            if candidates:
                self.progress("Choosing a tag with Jev")
                default_tag = jev.choose_tag(key, result["summary"], candidates,
                                             deadline=self.started + limit)
            if default_tag is None:
                result["tag_status"] = "unavailable" if candidates else "no_tags"
        finished = time.monotonic()
        duration = finished - self.started
        source_chars = result.pop("source_chars", 0)
        result["duration_seconds"] = round(duration, 1)
        result["detail"] = self.detail
        cost = (result.get("usage") or {}).get("cost")
        final_cost: float | None = None
        if isinstance(cost, (int, float)) and not isinstance(cost, bool) and math.isfinite(cost):
            final_cost = float(cost)
            result["cost_usd"] = final_cost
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
        result["history_id"] = entry["id"]
        result["created_at"] = entry["created_at"]
        result["source_url"] = entry["source_url"]
        result["tags"] = entry["tags"]
        result["redo_options"] = _redo_options(entry)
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


def _pending_entry(entry_id: str) -> dict[str, Any] | None:
    with _jobs_lock:
        jobs = list(_jobs.values())
    for job in jobs:
        if job.history_id == entry_id and job.is_pending():
            return job.pending_listing()
    return None


def _history_entries() -> list[dict[str, Any]]:
    """Finished history plus jobs that are still processing."""
    entries = history.listing()
    finished = {entry.get("id") for entry in entries}
    with _jobs_lock:
        jobs = list(_jobs.values())
    pending = [
        job.pending_listing()
        for job in jobs
        if job.is_pending() and job.history_id not in finished
    ]
    entries = pending + entries
    entries.sort(key=lambda entry: entry.get("created_at") or "", reverse=True)
    return entries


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
        progress=progress, on_classification=on_classification, on_text=on_text,
    )
    result["source_chars"] = len(text)
    return result


BRAND_MARK_SVG = (
    '<svg viewBox="6 6 52 52" fill="none">'
    '<polygon points="21.6,53 25.8,45 32,34.6 32,44" fill="currentColor" fill-opacity="0.58"/>'
    '<polygon points="32,34.6 38.2,45 42.4,53 32,44" fill="currentColor" fill-opacity="0.76"/>'
    '<polygon points="10,20 18.2,24.2 25.8,45 21.6,53" fill="currentColor"/>'
    '<polygon points="54,20 45.8,24.2 38.2,45 42.4,53" fill="currentColor"/>'
    '<path d="M32 10.6Q33.4 19.2 40.8 20.8Q33.4 22.4 32 31Q30.6 22.4 23.2 20.8Q30.6 19.2 32 10.6Z" fill="currentColor"/>'
    '</svg>'
)

FAVICON_SVG = r"""<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64" width="64" height="64">
  <defs>
    <linearGradient id="bg" x1="8%" y1="6%" x2="92%" y2="94%">
      <stop offset="0%" stop-color="#2e1f7a"/>
      <stop offset="48%" stop-color="#4f46e5"/>
      <stop offset="100%" stop-color="#06b6d4"/>
    </linearGradient>
    <radialGradient id="aura" cx="50%" cy="32.5%" r="36%">
      <stop offset="0%" stop-color="#67e8f9" stop-opacity="0.42"/>
      <stop offset="100%" stop-color="#67e8f9" stop-opacity="0"/>
    </radialGradient>
    <radialGradient id="depth" cx="12%" cy="90%" r="44%">
      <stop offset="0%" stop-color="#1e1b4b" stop-opacity="0.34"/>
      <stop offset="100%" stop-color="#1e1b4b" stop-opacity="0"/>
    </radialGradient>
    <linearGradient id="rim" x1="50%" y1="0%" x2="50%" y2="100%">
      <stop offset="0%" stop-color="#ffffff" stop-opacity="0.38"/>
      <stop offset="55%" stop-color="#ffffff" stop-opacity="0.12"/>
      <stop offset="100%" stop-color="#ffffff" stop-opacity="0.06"/>
    </linearGradient>
    <linearGradient id="wing-l" x1="0%" y1="0%" x2="0%" y2="100%">
      <stop offset="0%" stop-color="#ffffff"/>
      <stop offset="100%" stop-color="#e0e7ff"/>
    </linearGradient>
    <linearGradient id="wing-r" x1="0%" y1="0%" x2="0%" y2="100%">
      <stop offset="0%" stop-color="#ffffff"/>
      <stop offset="100%" stop-color="#e0f2fe"/>
    </linearGradient>
    <linearGradient id="spark" x1="20%" y1="10%" x2="80%" y2="90%">
      <stop offset="0%" stop-color="#ffffff"/>
      <stop offset="100%" stop-color="#cffafe"/>
    </linearGradient>
    <filter id="lift" x="-15%" y="-15%" width="130%" height="135%">
      <feDropShadow dx="0" dy="1.35" stdDeviation="1.3" flood-color="#080a2e" flood-opacity="0.28"/>
    </filter>
  </defs>
  <rect x="1.2" y="1.2" width="61.6" height="61.6" rx="14.8" fill="url(#bg)"/>
  <rect x="1.2" y="1.2" width="61.6" height="61.6" rx="14.8" fill="url(#aura)"/>
  <rect x="1.2" y="1.2" width="61.6" height="61.6" rx="14.8" fill="url(#depth)"/>
  <rect x="1.8" y="1.8" width="60.4" height="60.4" rx="14.2" fill="none" stroke="url(#rim)" stroke-width="1.2"/>
  <g filter="url(#lift)">
    <polygon points="21.6,53 25.8,45 32,34.6 32,44" fill="#c7d2fe" fill-opacity="0.72"/>
    <polygon points="32,34.6 38.2,45 42.4,53 32,44" fill="#a5f3fc" fill-opacity="0.86"/>
    <polygon points="10,20 18.2,24.2 25.8,45 21.6,53" fill="url(#wing-l)"/>
    <polygon points="54,20 45.8,24.2 38.2,45 42.4,53" fill="url(#wing-r)"/>
    <path d="M32 10.6Q33.4 19.2 40.8 20.8Q33.4 22.4 32 31Q30.6 22.4 23.2 20.8Q30.6 19.2 32 10.6Z" fill="url(#spark)"/>
  </g>
</svg>
"""


THEME_CSS = r"""/* Shared design tokens, themes, and chrome for Wisdom Extractor */
:root,
:root[data-theme="paper"] {
  color-scheme: light;
  --bg: #f7f8fb;
  --bg-glow:
    radial-gradient(920px 460px at 84% -12%, rgba(79, 70, 229, .085) 0%, transparent 64%),
    radial-gradient(680px 380px at 12% -12%, rgba(6, 182, 212, .065) 0%, transparent 60%);
  --surface: #ffffff;
  --surface-2: #f3f5f9;
  --surface-hover: #eceff6;
  --surface-highlight: rgba(255, 255, 255, .92);
  --glass: rgba(247, 248, 251, .78);
  --sidebar-bg: #f1f3f8;
  --sidebar-border: rgba(15, 23, 42, .08);
  --sidebar-text: #0f172a;
  --sidebar-muted: #64748b;
  --sidebar-hover: rgba(15, 23, 42, .048);
  --sidebar-active: #ffffff;
  --sidebar-active-border: rgba(15, 23, 42, .09);
  --border: rgba(15, 23, 42, .09);
  --border-strong: rgba(15, 23, 42, .18);
  --ink: #0f172a;
  --ink-soft: #475569;
  --muted: #64748b;
  --placeholder: #94a3b8;
  --accent: #4f46e5;
  --accent-hover: #4338ca;
  --accent-text: #4338ca;
  --accent-soft: rgba(79, 70, 229, .09);
  --accent-border: rgba(79, 70, 229, .22);
  --accent-fg: #ffffff;
  --accent-shadow: 0 8px 20px -4px rgba(79, 70, 229, .36);
  --accent-2: #06b6d4;
  --ring: rgba(79, 70, 229, .22);
  --ok-bg: rgba(16, 185, 129, .11);
  --ok-border: rgba(16, 185, 129, .28);
  --ok-text: #047857;
  --ok-dot: #10b981;
  --warn-bg: rgba(245, 158, 11, .12);
  --warn-border: rgba(245, 158, 11, .30);
  --warn-text: #b45309;
  --star: #d97706;
  --star-bg: rgba(245, 158, 11, .12);
  --star-border: rgba(217, 119, 6, .30);
  --err-bg: rgba(239, 68, 68, .085);
  --err-border: rgba(239, 68, 68, .26);
  --err-text: #b91c1c;
  --shadow-sm: 0 1px 2px rgba(15, 23, 42, .045);
  --shadow: 0 1px 2px rgba(15, 23, 42, .04), 0 14px 34px -10px rgba(15, 23, 42, .09);
  --shadow-lg: 0 20px 44px -12px rgba(15, 23, 42, .16), 0 2px 6px rgba(15, 23, 42, .05);
  --overlay: rgba(15, 23, 42, .38);
  --seg-1: #4f46e5;
  --seg-2: #0ea5e9;
  --seg-3: #10b981;
  --seg-4: #8b5cf6;
  --font-sans: Inter, ui-sans-serif, system-ui, -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
  --font-mono: ui-monospace, "SF Mono", SFMono-Regular, Menlo, Consolas, monospace;
}

@media (prefers-color-scheme: dark) {
  :root:not([data-theme]) {
    color-scheme: dark;
    --bg: #090a0f;
    --bg-glow:
      radial-gradient(960px 520px at 82% -16%, rgba(99, 102, 241, .15) 0%, transparent 65%),
      radial-gradient(700px 420px at 14% -16%, rgba(34, 211, 238, .08) 0%, transparent 60%);
    --surface: #11131b;
    --surface-2: #171a25;
    --surface-hover: #1e2230;
    --surface-highlight: rgba(255, 255, 255, .055);
    --glass: rgba(9, 10, 15, .76);
    --sidebar-bg: #0d0f16;
    --sidebar-border: rgba(255, 255, 255, .075);
    --sidebar-text: #f1f5f9;
    --sidebar-muted: #8490a6;
    --sidebar-hover: rgba(255, 255, 255, .048);
    --sidebar-active: rgba(99, 102, 241, .15);
    --sidebar-active-border: rgba(129, 140, 248, .26);
    --border: rgba(255, 255, 255, .085);
    --border-strong: rgba(255, 255, 255, .17);
    --ink: #f3f5f9;
    --ink-soft: #a7b1c4;
    --muted: #768198;
    --placeholder: #546078;
    --accent: #6366f1;
    --accent-hover: #7579f8;
    --accent-text: #9398ff;
    --accent-soft: rgba(99, 102, 241, .16);
    --accent-border: rgba(129, 140, 248, .30);
    --accent-fg: #ffffff;
    --accent-shadow: 0 8px 24px -4px rgba(99, 102, 241, .45);
    --accent-2: #22d3ee;
    --ring: rgba(129, 140, 248, .32);
    --ok-bg: rgba(16, 185, 129, .14);
    --ok-border: rgba(52, 211, 153, .28);
    --ok-text: #34d399;
    --ok-dot: #34d399;
    --warn-bg: rgba(245, 158, 11, .14);
    --warn-border: rgba(251, 191, 36, .30);
    --warn-text: #fbbf24;
    --star: #fbbf24;
    --star-bg: rgba(251, 191, 36, .14);
    --star-border: rgba(251, 191, 36, .32);
    --err-bg: rgba(239, 68, 68, .14);
    --err-border: rgba(248, 113, 113, .30);
    --err-text: #fca5a5;
    --shadow-sm: 0 1px 2px rgba(0, 0, 0, .32);
    --shadow: 0 1px 2px rgba(0, 0, 0, .35), 0 18px 40px -12px rgba(0, 0, 0, .58);
    --shadow-lg: 0 24px 50px -12px rgba(0, 0, 0, .74), 0 0 0 1px rgba(255, 255, 255, .06);
    --overlay: rgba(0, 0, 0, .62);
    --seg-1: #818cf8;
    --seg-2: #38bdf8;
    --seg-3: #34d399;
    --seg-4: #c084fc;
  }
}

:root[data-theme="obsidian"] {
  color-scheme: dark;
  --bg: #090a0f;
  --bg-glow:
    radial-gradient(960px 520px at 82% -16%, rgba(99, 102, 241, .15) 0%, transparent 65%),
    radial-gradient(700px 420px at 14% -16%, rgba(34, 211, 238, .08) 0%, transparent 60%);
  --surface: #11131b;
  --surface-2: #171a25;
  --surface-hover: #1e2230;
  --surface-highlight: rgba(255, 255, 255, .055);
  --glass: rgba(9, 10, 15, .76);
  --sidebar-bg: #0d0f16;
  --sidebar-border: rgba(255, 255, 255, .075);
  --sidebar-text: #f1f5f9;
  --sidebar-muted: #8490a6;
  --sidebar-hover: rgba(255, 255, 255, .048);
  --sidebar-active: rgba(99, 102, 241, .15);
  --sidebar-active-border: rgba(129, 140, 248, .26);
  --border: rgba(255, 255, 255, .085);
  --border-strong: rgba(255, 255, 255, .17);
  --ink: #f3f5f9;
  --ink-soft: #a7b1c4;
  --muted: #768198;
  --placeholder: #546078;
  --accent: #6366f1;
  --accent-hover: #7579f8;
  --accent-text: #9398ff;
  --accent-soft: rgba(99, 102, 241, .16);
  --accent-border: rgba(129, 140, 248, .30);
  --accent-fg: #ffffff;
  --accent-shadow: 0 8px 24px -4px rgba(99, 102, 241, .45);
  --accent-2: #22d3ee;
  --ring: rgba(129, 140, 248, .32);
  --ok-bg: rgba(16, 185, 129, .14);
  --ok-border: rgba(52, 211, 153, .28);
  --ok-text: #34d399;
  --ok-dot: #34d399;
  --warn-bg: rgba(245, 158, 11, .14);
  --warn-border: rgba(251, 191, 36, .30);
  --warn-text: #fbbf24;
  --star: #fbbf24;
  --star-bg: rgba(251, 191, 36, .14);
  --star-border: rgba(251, 191, 36, .32);
  --err-bg: rgba(239, 68, 68, .14);
  --err-border: rgba(248, 113, 113, .30);
  --err-text: #fca5a5;
  --shadow-sm: 0 1px 2px rgba(0, 0, 0, .32);
  --shadow: 0 1px 2px rgba(0, 0, 0, .35), 0 18px 40px -12px rgba(0, 0, 0, .58);
  --shadow-lg: 0 24px 50px -12px rgba(0, 0, 0, .74), 0 0 0 1px rgba(255, 255, 255, .06);
  --overlay: rgba(0, 0, 0, .62);
  --seg-1: #818cf8;
  --seg-2: #38bdf8;
  --seg-3: #34d399;
  --seg-4: #c084fc;
}

:root[data-theme="midnight"] {
  color-scheme: dark;
  --bg: #0b111a;
  --bg-glow:
    radial-gradient(960px 520px at 84% -16%, rgba(56, 189, 248, .14) 0%, transparent 65%),
    radial-gradient(700px 420px at 10% -14%, rgba(45, 212, 191, .085) 0%, transparent 60%);
  --surface: #111a27;
  --surface-2: #172334;
  --surface-hover: #1e2d42;
  --surface-highlight: rgba(186, 230, 253, .06);
  --glass: rgba(11, 17, 26, .78);
  --sidebar-bg: #0e1520;
  --sidebar-border: rgba(148, 184, 218, .11);
  --sidebar-text: #edf4fc;
  --sidebar-muted: #829ab5;
  --sidebar-hover: rgba(148, 184, 218, .07);
  --sidebar-active: rgba(56, 189, 248, .15);
  --sidebar-active-border: rgba(56, 189, 248, .28);
  --border: rgba(148, 184, 218, .12);
  --border-strong: rgba(148, 184, 218, .22);
  --ink: #eef5fc;
  --ink-soft: #a6bad1;
  --muted: #748da8;
  --placeholder: #566f8a;
  --accent: #0284c7;
  --accent-hover: #0ea5e9;
  --accent-text: #38bdf8;
  --accent-soft: rgba(56, 189, 248, .14);
  --accent-border: rgba(56, 189, 248, .28);
  --accent-fg: #ffffff;
  --accent-shadow: 0 8px 24px -4px rgba(14, 165, 233, .40);
  --accent-2: #2dd4bf;
  --ring: rgba(56, 189, 248, .32);
  --ok-bg: rgba(45, 212, 191, .13);
  --ok-border: rgba(45, 212, 191, .28);
  --ok-text: #2dd4bf;
  --ok-dot: #2dd4bf;
  --warn-bg: rgba(245, 158, 11, .14);
  --warn-border: rgba(251, 191, 36, .30);
  --warn-text: #fbbf24;
  --star: #fbbf24;
  --star-bg: rgba(251, 191, 36, .14);
  --star-border: rgba(251, 191, 36, .32);
  --err-bg: rgba(244, 63, 94, .14);
  --err-border: rgba(251, 113, 133, .30);
  --err-text: #fda4af;
  --shadow-sm: 0 1px 2px rgba(2, 8, 18, .38);
  --shadow: 0 1px 2px rgba(2, 8, 18, .4), 0 18px 40px -12px rgba(2, 8, 18, .62);
  --shadow-lg: 0 24px 50px -12px rgba(2, 8, 18, .76), 0 0 0 1px rgba(148, 184, 218, .08);
  --overlay: rgba(2, 8, 18, .65);
  --seg-1: #38bdf8;
  --seg-2: #2dd4bf;
  --seg-3: #818cf8;
  --seg-4: #fbbf24;
}

:root[data-theme="forest"] {
  color-scheme: dark;
  --bg: #08110e;
  --bg-glow:
    radial-gradient(960px 520px at 84% -16%, rgba(16, 185, 129, .14) 0%, transparent 65%),
    radial-gradient(700px 420px at 12% -14%, rgba(245, 158, 11, .065) 0%, transparent 60%);
  --surface: #0f1c18;
  --surface-2: #152520;
  --surface-hover: #1b2f29;
  --surface-highlight: rgba(167, 243, 208, .055);
  --glass: rgba(8, 17, 14, .78);
  --sidebar-bg: #0b1612;
  --sidebar-border: rgba(167, 243, 208, .10);
  --sidebar-text: #edf7f2;
  --sidebar-muted: #80a293;
  --sidebar-hover: rgba(167, 243, 208, .06);
  --sidebar-active: rgba(16, 185, 129, .16);
  --sidebar-active-border: rgba(52, 211, 153, .28);
  --border: rgba(167, 243, 208, .11);
  --border-strong: rgba(167, 243, 208, .21);
  --ink: #eef7f3;
  --ink-soft: #a6c2b5;
  --muted: #729183;
  --placeholder: #506d60;
  --accent: #059669;
  --accent-hover: #10b981;
  --accent-text: #34d399;
  --accent-soft: rgba(16, 185, 129, .15);
  --accent-border: rgba(52, 211, 153, .28);
  --accent-fg: #ffffff;
  --accent-shadow: 0 8px 24px -4px rgba(16, 185, 129, .38);
  --accent-2: #eab308;
  --ring: rgba(52, 211, 153, .30);
  --ok-bg: rgba(16, 185, 129, .15);
  --ok-border: rgba(52, 211, 153, .30);
  --ok-text: #34d399;
  --ok-dot: #34d399;
  --warn-bg: rgba(245, 158, 11, .14);
  --warn-border: rgba(251, 191, 36, .30);
  --warn-text: #fbbf24;
  --star: #fbbf24;
  --star-bg: rgba(251, 191, 36, .14);
  --star-border: rgba(251, 191, 36, .32);
  --err-bg: rgba(239, 68, 68, .14);
  --err-border: rgba(248, 113, 113, .30);
  --err-text: #fca5a5;
  --shadow-sm: 0 1px 2px rgba(2, 10, 7, .38);
  --shadow: 0 1px 2px rgba(2, 10, 7, .42), 0 18px 40px -12px rgba(2, 10, 7, .64);
  --shadow-lg: 0 24px 50px -12px rgba(2, 10, 7, .78), 0 0 0 1px rgba(167, 243, 208, .08);
  --overlay: rgba(2, 10, 7, .66);
  --seg-1: #34d399;
  --seg-2: #fbbf24;
  --seg-3: #38bdf8;
  --seg-4: #a7f3d0;
}

:root[data-theme="sandstone"] {
  color-scheme: light;
  --bg: #faf5ee;
  --bg-glow:
    radial-gradient(960px 500px at 85% -12%, rgba(184, 82, 46, .085) 0%, transparent 62%),
    radial-gradient(700px 400px at 10% -10%, rgba(31, 138, 125, .065) 0%, transparent 60%);
  --surface: #fffdf9;
  --surface-2: #f4ece0;
  --surface-hover: #ebe0ce;
  --surface-highlight: rgba(255, 255, 255, .94);
  --glass: rgba(250, 245, 238, .80);
  --sidebar-bg: #f3e9db;
  --sidebar-border: rgba(59, 42, 34, .10);
  --sidebar-text: #2c1f19;
  --sidebar-muted: #7d6556;
  --sidebar-hover: rgba(59, 42, 34, .055);
  --sidebar-active: #fffdf9;
  --sidebar-active-border: rgba(59, 42, 34, .11);
  --border: rgba(59, 42, 34, .11);
  --border-strong: rgba(59, 42, 34, .21);
  --ink: #2c1f19;
  --ink-soft: #5f4a3e;
  --muted: #826a5b;
  --placeholder: #a89181;
  --accent: #b8522e;
  --accent-hover: #9e4424;
  --accent-text: #a84725;
  --accent-soft: rgba(184, 82, 46, .10);
  --accent-border: rgba(184, 82, 46, .24);
  --accent-fg: #fffaf5;
  --accent-shadow: 0 8px 20px -4px rgba(184, 82, 46, .34);
  --accent-2: #1f8a7d;
  --ring: rgba(184, 82, 46, .22);
  --ok-bg: rgba(31, 138, 125, .11);
  --ok-border: rgba(31, 138, 125, .28);
  --ok-text: #176b61;
  --ok-dot: #1f8a7d;
  --warn-bg: rgba(217, 119, 6, .12);
  --warn-border: rgba(217, 119, 6, .30);
  --warn-text: #9a4e0b;
  --star: #c27803;
  --star-bg: rgba(217, 119, 6, .12);
  --star-border: rgba(194, 120, 3, .30);
  --err-bg: rgba(185, 28, 28, .09);
  --err-border: rgba(185, 28, 28, .26);
  --err-text: #9f2320;
  --shadow-sm: 0 1px 2px rgba(59, 42, 34, .05);
  --shadow: 0 1px 2px rgba(59, 42, 34, .05), 0 14px 32px -10px rgba(59, 42, 34, .10);
  --shadow-lg: 0 20px 44px -12px rgba(59, 42, 34, .18), 0 2px 6px rgba(59, 42, 34, .06);
  --overlay: rgba(44, 31, 25, .40);
  --seg-1: #b8522e;
  --seg-2: #1f8a7d;
  --seg-3: #c2842b;
  --seg-4: #6d597a;
}

*, *::before, *::after { box-sizing: border-box; }
[hidden] { display: none !important; }
html { height: 100%; }
body {
  margin: 0;
  min-height: 100%;
  background-color: var(--bg);
  background-image: var(--bg-glow);
  background-attachment: fixed;
  color: var(--ink);
  font: 15px/1.6 var(--font-sans);
  -webkit-font-smoothing: antialiased;
  -moz-osx-font-smoothing: grayscale;
  text-rendering: optimizeLegibility;
}

:root.theme-ready body,
:root.theme-ready .sidebar,
:root.theme-ready .topbar,
:root.theme-ready .subpage-header,
:root.theme-ready .compose,
:root.theme-ready .summary-card,
:root.theme-ready .loading,
:root.theme-ready .card,
:root.theme-ready .type-card,
:root.theme-ready .panel-card {
  transition: background-color .2s ease, border-color .2s ease, color .2s ease, box-shadow .2s ease;
}

button, input, select, textarea { font: inherit; color: inherit; }
button { cursor: pointer; }
:focus-visible { outline: 2px solid var(--accent-text); outline-offset: 2px; }
::selection { background: var(--accent-soft); color: var(--ink); }

/* Brand */
.brand { display: flex; align-items: center; gap: 11px; text-decoration: none; color: inherit; }
.brand-mark {
  width: 36px; height: 36px; border-radius: 10px; flex: none;
  display: grid; place-items: center;
  background: linear-gradient(135deg, var(--accent) 0%, var(--accent-2) 100%);
  color: #ffffff;
  box-shadow: var(--accent-shadow), inset 0 1px 0 rgba(255, 255, 255, .28);
}
.brand-mark svg { width: 26px; height: 26px; display: block; }
.brand-name {
  margin: 0; font-size: 15px; font-weight: 650; line-height: 1.2;
  letter-spacing: -.02em; color: var(--ink);
}
.brand-sub {
  margin: 2px 0 0; font-size: 11px; font-weight: 500;
  color: var(--muted); letter-spacing: .01em;
}

/* Buttons */
.primary {
  display: inline-flex; align-items: center; justify-content: center; gap: 8px;
  border: 0; border-radius: 11px; padding: 10px 20px;
  background: var(--accent);
  background-image: linear-gradient(180deg, rgba(255, 255, 255, .12), rgba(255, 255, 255, 0));
  color: var(--accent-fg); font-size: 14px; font-weight: 600; letter-spacing: -.01em;
  box-shadow: var(--accent-shadow), inset 0 1px 0 rgba(255, 255, 255, .20);
  transition: transform .15s ease, background-color .15s ease, box-shadow .15s ease, opacity .15s ease;
  text-decoration: none;
}
.primary:hover:not(:disabled) {
  background-color: var(--accent-hover);
  transform: translateY(-1px);
}
.primary:active:not(:disabled) { transform: translateY(0); }
.primary:disabled { opacity: .48; cursor: not-allowed; box-shadow: none; transform: none; }
.primary svg, .ghost svg { width: 15px; height: 15px; flex: none; }

.ghost {
  display: inline-flex; align-items: center; justify-content: center; gap: 7px;
  border: 1px solid var(--border); border-radius: 11px; padding: 9px 15px;
  background: var(--surface); color: var(--ink-soft);
  font-size: 13.5px; font-weight: 550; text-decoration: none;
  box-shadow: var(--shadow-sm);
  transition: background-color .15s ease, border-color .15s ease, color .15s ease;
}
.ghost:hover:not(:disabled) {
  background: var(--surface-hover); border-color: var(--border-strong); color: var(--ink);
}
.ghost:disabled { opacity: .45; cursor: not-allowed; }

/* Code & Keycaps */
code {
  background: var(--surface-2); border: 1px solid var(--border);
  border-radius: 6px; padding: 1px 6px; color: var(--ink);
  font: 12.5px/1.45 var(--font-mono); overflow-wrap: anywhere;
}
kbd {
  display: inline-flex; align-items: center; justify-content: center;
  min-width: 20px; height: 20px; padding: 0 5px;
  border-radius: 5px; border: 1px solid var(--border-strong);
  background: var(--surface); color: var(--ink-soft);
  font: 500 11px/1 var(--font-mono);
  box-shadow: 0 1px 0 var(--border);
}

/* Shared Eyebrow Pill */
.eyebrow {
  display: inline-flex; align-items: center; gap: 7px;
  margin: 0 0 12px; padding: 4px 11px; border-radius: 999px;
  background: var(--accent-soft); border: 1px solid var(--accent-border);
  font-size: 11.5px; font-weight: 600; letter-spacing: .04em;
  text-transform: uppercase; color: var(--accent-text);
}
.eyebrow::before {
  content: ""; width: 6px; height: 6px; border-radius: 50%;
  background: var(--accent-text);
}

/* Shared Subpage Sticky Header */
.subpage-header {
  position: sticky; top: 0; z-index: 30;
  background: var(--glass);
  backdrop-filter: blur(16px) saturate(145%);
  -webkit-backdrop-filter: blur(16px) saturate(145%);
  border-bottom: 1px solid var(--border);
}
.subpage-header-inner {
  max-width: 1220px; margin: 0 auto; padding: 12px 24px;
  display: flex; align-items: center; justify-content: space-between; gap: 16px;
}
.subpage-nav {
  display: flex; align-items: center; gap: 4px;
  padding: 3px; border-radius: 999px;
  background: var(--surface-2); border: 1px solid var(--border);
}
.subpage-nav a {
  padding: 6px 13px; border-radius: 999px;
  text-decoration: none; font-size: 13px; font-weight: 550;
  color: var(--ink-soft); white-space: nowrap;
  transition: background-color .15s ease, color .15s ease, box-shadow .15s ease;
}
.subpage-nav a:hover { color: var(--ink); }
.subpage-nav a.active {
  background: var(--surface); color: var(--ink);
  box-shadow: var(--shadow-sm);
}
.subpage-right { display: flex; align-items: center; gap: 10px; }
.signout-form { display: contents; }
.signout-form button {
  font: inherit; background: none; border: 0; cursor: pointer;
}
.subpage-nav .signout-form button {
  padding: 6px 13px; border-radius: 999px;
  font-size: 13px; font-weight: 550; color: var(--ink-soft); white-space: nowrap;
}
.subpage-nav .signout-form button:hover { color: var(--ink); }
.sidebar-nav .signout-form button.nav-link { width: 100%; text-align: left; }

/* Theme Switcher */
.theme-picker { position: relative; flex: none; }
.theme-trigger {
  display: inline-flex; align-items: center; gap: 8px;
  height: 34px; padding: 0 11px 0 9px; border-radius: 999px;
  border: 1px solid var(--border); background: var(--surface);
  color: var(--ink-soft); font-size: 12.5px; font-weight: 550;
  box-shadow: var(--shadow-sm);
  transition: border-color .15s ease, background-color .15s ease, color .15s ease;
}
.theme-trigger:hover { border-color: var(--border-strong); color: var(--ink); background: var(--surface-hover); }
.theme-trigger[aria-expanded="true"] { border-color: var(--accent-border); color: var(--ink); }
.theme-trigger-dot {
  width: 14px; height: 14px; border-radius: 50%; flex: none;
  border: 1px solid var(--border-strong);
  box-shadow: inset 0 0 0 2px var(--surface);
}
.theme-trigger-chevron {
  width: 13px; height: 13px; opacity: .65; transition: transform .18s ease;
}
.theme-trigger[aria-expanded="true"] .theme-trigger-chevron { transform: rotate(180deg); }

.theme-menu {
  position: absolute; top: calc(100% + 8px); right: 0; width: 236px;
  padding: 6px; border-radius: 15px;
  background: var(--surface); border: 1px solid var(--border-strong);
  box-shadow: var(--shadow-lg), inset 0 1px 0 var(--surface-highlight);
  z-index: 60;
  animation: themeMenuIn .15s cubic-bezier(.16, 1, .3, 1) both;
}
@keyframes themeMenuIn {
  from { opacity: 0; transform: translateY(-4px) scale(.98); }
  to { opacity: 1; transform: none; }
}
.theme-menu-head {
  padding: 6px 10px 5px; font-size: 10.5px; font-weight: 650;
  letter-spacing: .1em; text-transform: uppercase; color: var(--muted);
}
.theme-option {
  width: 100%; display: flex; align-items: center; gap: 10px;
  padding: 7px 9px; border: 0; border-radius: 10px;
  background: transparent; color: var(--ink); text-align: left;
  transition: background-color .12s ease;
}
.theme-option:hover, .theme-option:focus-visible { background: var(--surface-hover); outline: none; }
.theme-option[aria-checked="true"] { background: var(--accent-soft); }
.theme-swatch {
  position: relative; width: 30px; height: 22px; border-radius: 6px; flex: none;
  border: 1px solid var(--border-strong); overflow: hidden;
  display: flex; align-items: flex-end; justify-content: flex-end; padding: 3px;
}
.theme-swatch-card {
  position: absolute; inset: 3px 3px 3px 9px; border-radius: 3px; opacity: .9;
}
.theme-swatch-accent {
  position: relative; z-index: 1; width: 7px; height: 7px; border-radius: 50%;
  box-shadow: 0 0 0 1.5px rgba(255, 255, 255, .35);
}
.theme-option-text { flex: 1; min-width: 0; }
.theme-option-name { display: block; font-size: 13px; font-weight: 600; line-height: 1.2; color: var(--ink); }
.theme-option-desc { display: block; font-size: 11px; color: var(--muted); margin-top: 1px; }
.theme-option-check {
  width: 15px; height: 15px; flex: none; color: var(--accent-text); opacity: 0;
}
.theme-option[aria-checked="true"] .theme-option-check { opacity: 1; }

/* Scrollbars */
* { scrollbar-width: thin; scrollbar-color: var(--border-strong) transparent; }
::-webkit-scrollbar { width: 7px; height: 7px; }
::-webkit-scrollbar-track { background: transparent; }
::-webkit-scrollbar-thumb { background: var(--border-strong); border-radius: 999px; }

@media (max-width: 780px) {
  .subpage-header-inner { padding: 10px 14px; flex-wrap: wrap; }
  .subpage-nav { order: 3; width: 100%; overflow-x: auto; justify-content: flex-start; }
  .brand-sub { display: none; }
}

@media (prefers-reduced-motion: reduce) {
  *, *::before, *::after {
    animation-duration: .01ms !important;
    animation-iteration-count: 1 !important;
    transition-duration: .01ms !important;
  }
}
"""


THEME_JS = r"""(function () {
  "use strict";
  var STORAGE_KEY = "wisdom-theme";
  var THEMES = [
    { id: "system", label: "Auto", desc: "Match system", bg: "linear-gradient(135deg,#f7f8fb 50%,#090a0f 50%)", card: "", accent: "#6366f1" },
    { id: "paper", label: "Paper", desc: "Crisp light", bg: "#f7f8fb", card: "#ffffff", accent: "#4f46e5" },
    { id: "obsidian", label: "Obsidian", desc: "Sleek dark", bg: "#090a0f", card: "#171a25", accent: "#6366f1" },
    { id: "midnight", label: "Midnight", desc: "Nordic slate", bg: "#0b111a", card: "#172334", accent: "#38bdf8" },
    { id: "forest", label: "Forest", desc: "Deep emerald", bg: "#08110e", card: "#152520", accent: "#34d399" },
    { id: "sandstone", label: "Sandstone", desc: "Warm editorial", bg: "#faf5ee", card: "#fffdf9", accent: "#b8522e" }
  ];
  var VALID = {};
  THEMES.forEach(function (t) { VALID[t.id] = t; });

  var media = window.matchMedia ? window.matchMedia("(prefers-color-scheme: dark)") : null;
  var pickers = [];

  function readPref() {
    try {
      var saved = localStorage.getItem(STORAGE_KEY);
      if (saved && Object.prototype.hasOwnProperty.call(VALID, saved)) return saved;
    } catch (e) {}
    return "system";
  }

  function resolveTheme(pref) {
    if (pref === "system") return media && media.matches ? "obsidian" : "paper";
    return Object.prototype.hasOwnProperty.call(VALID, pref) ? pref : "paper";
  }

  function applyTheme(pref, persist) {
    var chosen = Object.prototype.hasOwnProperty.call(VALID, pref) ? pref : "system";
    var applied = resolveTheme(chosen);
    document.documentElement.dataset.themePref = chosen;
    document.documentElement.dataset.theme = applied;
    if (persist) {
      try { localStorage.setItem(STORAGE_KEY, chosen); } catch (e) {}
    }
    syncPickers(chosen, applied);
  }

  function svgEl(pathData, className) {
    var ns = "http://www.w3.org/2000/svg";
    var svg = document.createElementNS(ns, "svg");
    svg.setAttribute("viewBox", "0 0 24 24");
    svg.setAttribute("fill", "none");
    svg.setAttribute("stroke", "currentColor");
    svg.setAttribute("stroke-width", "2");
    svg.setAttribute("stroke-linecap", "round");
    svg.setAttribute("stroke-linejoin", "round");
    svg.setAttribute("aria-hidden", "true");
    if (className) svg.setAttribute("class", className);
    var path = document.createElementNS(ns, "path");
    path.setAttribute("d", pathData);
    svg.appendChild(path);
    return svg;
  }

  function syncPickers(pref, applied) {
    var info = VALID[pref] || VALID.system;
    var appliedInfo = VALID[applied] || VALID.paper;
    pickers.forEach(function (p) {
      p.label.textContent = info.label;
      p.dot.style.background = pref === "system"
        ? "linear-gradient(135deg, " + appliedInfo.accent + " 0%, " + appliedInfo.bg + " 100%)"
        : info.accent;
      p.options.forEach(function (btn) {
        btn.setAttribute("aria-checked", btn.dataset.themeOption === pref ? "true" : "false");
      });
    });
  }

  function closeAll(except) {
    pickers.forEach(function (p) {
      if (p === except) return;
      p.menu.hidden = true;
      p.trigger.setAttribute("aria-expanded", "false");
    });
  }

  function mountPicker(host) {
    host.classList.add("theme-picker");
    host.textContent = "";

    var trigger = document.createElement("button");
    trigger.type = "button";
    trigger.className = "theme-trigger";
    trigger.setAttribute("aria-haspopup", "menu");
    trigger.setAttribute("aria-expanded", "false");
    trigger.setAttribute("aria-label", "Change theme");

    var dot = document.createElement("span");
    dot.className = "theme-trigger-dot";
    var label = document.createElement("span");
    label.className = "theme-trigger-label";
    var chevron = svgEl("M6 9l6 6 6-6", "theme-trigger-chevron");
    trigger.appendChild(dot);
    trigger.appendChild(label);
    trigger.appendChild(chevron);

    var menu = document.createElement("div");
    menu.className = "theme-menu";
    menu.setAttribute("role", "menu");
    menu.setAttribute("aria-label", "Color themes");
    menu.hidden = true;

    var head = document.createElement("div");
    head.className = "theme-menu-head";
    head.textContent = "Appearance";
    menu.appendChild(head);

    var options = [];
    THEMES.forEach(function (t) {
      var btn = document.createElement("button");
      btn.type = "button";
      btn.className = "theme-option";
      btn.setAttribute("role", "menuitemradio");
      btn.setAttribute("aria-checked", "false");
      btn.dataset.themeOption = t.id;

      var swatch = document.createElement("span");
      swatch.className = "theme-swatch";
      swatch.style.background = t.bg;
      if (t.card) {
        var card = document.createElement("span");
        card.className = "theme-swatch-card";
        card.style.background = t.card;
        swatch.appendChild(card);
      }
      var accent = document.createElement("span");
      accent.className = "theme-swatch-accent";
      accent.style.background = t.accent;
      swatch.appendChild(accent);

      var text = document.createElement("span");
      text.className = "theme-option-text";
      var name = document.createElement("span");
      name.className = "theme-option-name";
      name.textContent = t.label;
      var desc = document.createElement("span");
      desc.className = "theme-option-desc";
      desc.textContent = t.desc;
      text.appendChild(name);
      text.appendChild(desc);

      var check = svgEl("M20 6L9 17l-5-5", "theme-option-check");
      btn.appendChild(swatch);
      btn.appendChild(text);
      btn.appendChild(check);

      btn.addEventListener("click", function () {
        applyTheme(t.id, true);
        menu.hidden = true;
        trigger.setAttribute("aria-expanded", "false");
        trigger.focus();
      });

      options.push(btn);
      menu.appendChild(btn);
    });

    var picker = { host: host, trigger: trigger, dot: dot, label: label, menu: menu, options: options };
    pickers.push(picker);

    trigger.addEventListener("click", function (event) {
      event.stopPropagation();
      var opening = menu.hidden;
      closeAll(picker);
      menu.hidden = !opening;
      trigger.setAttribute("aria-expanded", opening ? "true" : "false");
      if (opening) {
        var active = options.find(function (o) { return o.getAttribute("aria-checked") === "true"; }) || options[0];
        if (active) active.focus();
      }
    });

    menu.addEventListener("keydown", function (event) {
      var idx = options.indexOf(document.activeElement);
      if (event.key === "Escape") {
        menu.hidden = true;
        trigger.setAttribute("aria-expanded", "false");
        trigger.focus();
      } else if (event.key === "ArrowDown") {
        event.preventDefault();
        options[(idx + 1) % options.length].focus();
      } else if (event.key === "ArrowUp") {
        event.preventDefault();
        options[(idx - 1 + options.length) % options.length].focus();
      } else if (event.key === "Home") {
        event.preventDefault();
        options[0].focus();
      } else if (event.key === "End") {
        event.preventDefault();
        options[options.length - 1].focus();
      }
    });

    host.appendChild(trigger);
    host.appendChild(menu);
  }

  function init() {
    document.querySelectorAll("[data-theme-picker]").forEach(mountPicker);
    applyTheme(readPref(), false);
    document.addEventListener("click", function (event) {
      pickers.forEach(function (p) {
        if (!p.menu.hidden && !p.host.contains(event.target)) {
          p.menu.hidden = true;
          p.trigger.setAttribute("aria-expanded", "false");
        }
      });
    });
    if (media && typeof media.addEventListener === "function") {
      media.addEventListener("change", function () {
        if (readPref() === "system") applyTheme("system", false);
      });
    }
    window.addEventListener("storage", function (event) {
      if (event.key === STORAGE_KEY) applyTheme(readPref(), false);
    });
    if (typeof requestAnimationFrame === "function") {
      requestAnimationFrame(function () {
        document.documentElement.classList.add("theme-ready");
      });
    }
  }

  window.WisdomTheme = {
    themes: THEMES.map(function (t) { return { id: t.id, label: t.label, desc: t.desc }; }),
    getPreference: readPref,
    getApplied: function () { return document.documentElement.dataset.theme || resolveTheme(readPref()); },
    setTheme: function (id) { applyTheme(id, true); }
  };

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", init);
  } else {
    init();
  }
})();
"""


PAGE = r"""<!doctype html>
<html lang="en">
<head>
<base href="__BASE_HREF__">
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Wisdom Extractor</title>
<link rel="icon" type="image/svg+xml" href="favicon.svg">
<link rel="apple-touch-icon" href="apple-touch-icon.png">
<script>
(function(){try{var p=localStorage.getItem("wisdom-theme")||"system",v={system:1,paper:1,obsidian:1,midnight:1,forest:1,sandstone:1};if(!v[p])p="system";var t=p==="system"?(matchMedia("(prefers-color-scheme: dark)").matches?"obsidian":"paper"):p;document.documentElement.dataset.themePref=p;document.documentElement.dataset.theme=t;}catch(e){}})();
</script>
<link rel="stylesheet" href="theme.css">
<style>
  .app { display: grid; grid-template-columns: 292px minmax(0, 1fr); min-height: 100vh; }

  /* Sidebar */
  .sidebar {
    display: flex; flex-direction: column; min-height: 100vh;
    background: var(--sidebar-bg);
    border-right: 1px solid var(--sidebar-border);
    color: var(--sidebar-text);
    padding: 18px 14px 16px;
    position: sticky; top: 0; height: 100vh;
  }
  .sidebar-brand { padding: 2px 6px 16px; }
  .sidebar .brand-name { color: var(--sidebar-text); }
  .sidebar .brand-sub { color: var(--sidebar-muted); }

  .new-btn {
    width: 100%; padding: 10px 14px; border-radius: 11px;
    justify-content: center;
  }

  .history-head {
    display: flex; justify-content: space-between; align-items: center; gap: 8px;
    margin: 20px 4px 8px; font-size: 11px; font-weight: 650;
    letter-spacing: .1em; text-transform: uppercase; color: var(--sidebar-muted);
  }
  .history-head-left { display: flex; align-items: center; gap: 6px; }
  .history-count {
    font: 600 11px/1 var(--font-mono); letter-spacing: 0;
    padding: 2px 7px; border-radius: 999px;
    background: var(--sidebar-hover); color: var(--sidebar-muted);
  }
  .history-count:empty { display: none; }
  .star-filter {
    display: inline-flex; align-items: center; gap: 4px;
    padding: 3px 8px; border-radius: 999px;
    border: 1px solid var(--sidebar-border); background: transparent;
    color: var(--sidebar-muted); font-size: 11px; font-weight: 600;
    letter-spacing: 0; text-transform: none;
    transition: background-color .14s ease, border-color .14s ease, color .14s ease;
  }
  .star-filter svg { width: 12px; height: 12px; flex: none; }
  .star-filter:hover { background: var(--sidebar-hover); color: var(--sidebar-text); }
  .star-filter[aria-pressed="true"] {
    background: var(--star-bg); border-color: var(--star-border); color: var(--star);
  }
  .star-filter[aria-pressed="true"] svg { fill: currentColor; }

  .history-search-wrap {
    position: relative; margin: 0 2px 10px;
  }
  .history-search-wrap svg {
    position: absolute; left: 10px; top: 50%; transform: translateY(-50%);
    width: 14px; height: 14px; color: var(--sidebar-muted); pointer-events: none;
  }
  .history-search {
    width: 100%; height: 32px; padding: 0 10px 0 31px;
    border-radius: 9px; border: 1px solid var(--sidebar-border);
    background: var(--surface); color: var(--ink);
    font-size: 12.5px; outline: 0;
    transition: border-color .15s ease, box-shadow .15s ease;
  }
  .history-search::placeholder { color: var(--placeholder); }
  .history-search:focus { border-color: var(--accent-border); box-shadow: 0 0 0 3px var(--ring); }

  .tag-filter { display: flex; flex-wrap: wrap; gap: 5px; margin: 0 2px 10px; }
  .tag-filter-chip {
    display: inline-flex; align-items: center; gap: 5px; max-width: 100%;
    padding: 3px 8px; border-radius: 999px;
    border: 1px solid var(--sidebar-border); background: transparent;
    color: var(--sidebar-muted); font-size: 11.5px; font-weight: 600;
    transition: background-color .14s ease, border-color .14s ease, color .14s ease;
  }
  .tag-filter-chip:hover { background: var(--sidebar-hover); color: var(--sidebar-text); }
  .tag-filter-chip[aria-pressed="true"] {
    background: var(--accent-soft); border-color: var(--accent-border); color: var(--accent-text);
  }
  .tag-filter-name { min-width: 0; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
  .tag-filter-count { font: 600 10.5px/1 var(--font-mono); opacity: .72; }
  .tag-filter-more { border-style: dashed; }

  .history-list { flex: 1; overflow-y: auto; margin: 0 -4px; padding: 0 4px; }
  .history-group { margin-bottom: 10px; }
  .history-group:last-child { margin-bottom: 2px; }
  .history-group-label {
    margin: 10px 8px 5px; font-size: 10.5px; font-weight: 650;
    letter-spacing: .08em; text-transform: uppercase; color: var(--sidebar-muted);
    opacity: .88;
  }
  .history-group:first-child .history-group-label { margin-top: 2px; }
  .history-empty {
    color: var(--sidebar-muted); font-size: 12.5px; padding: 14px 8px;
    line-height: 1.55; text-align: left;
  }
  .history-item {
    position: relative; display: flex; align-items: stretch; gap: 2px;
    border-radius: 10px; margin-bottom: 3px;
    border: 1px solid transparent;
    transition: background-color .14s ease, border-color .14s ease, box-shadow .14s ease;
  }
  .history-item:hover { background: var(--sidebar-hover); }
  .history-item.active {
    background: var(--sidebar-active);
    border-color: var(--sidebar-active-border);
    box-shadow: var(--shadow-sm);
  }
  .history-item.active::before,
  .history-item.processing::before {
    content: ""; position: absolute; left: 0; top: 9px; bottom: 9px;
    width: 3px; border-radius: 0 3px 3px 0; background: var(--accent-text);
  }
  .history-item.processing .hi-meta { color: var(--accent-text); }
  .history-item.failed .hi-meta { color: var(--err-text); }
  .hi-dot {
    display: inline-block; width: 6px; height: 6px; margin-right: 5px;
    border-radius: 50%; background: var(--accent-text);
    vertical-align: 1px; animation: pulse 1.4s ease-in-out infinite;
  }
  @keyframes pulse { 0%, 100% { opacity: .35; } 50% { opacity: 1; } }
  .hi-open {
    flex: 1; min-width: 0; text-align: left; border: 0; background: transparent;
    color: var(--sidebar-text); padding: 9px 4px 9px 11px; border-radius: 10px;
  }
  .hi-title {
    display: block; font-size: 13px; font-weight: 550; line-height: 1.35;
    white-space: nowrap; overflow: hidden; text-overflow: ellipsis;
  }
  .hi-meta {
    display: block; margin-top: 2px; font-size: 11px; color: var(--sidebar-muted);
    white-space: nowrap; overflow: hidden; text-overflow: ellipsis;
    font-variant-numeric: tabular-nums;
  }
  .hi-tags {
    display: block; margin-top: 3px; font-size: 11px; font-weight: 550; color: var(--accent-text);
    white-space: nowrap; overflow: hidden; text-overflow: ellipsis;
  }
  .hi-actions { display: flex; align-items: center; gap: 1px; padding-right: 4px; flex: none; }
  .hi-star, .hi-del {
    display: grid; place-items: center;
    border: 0; background: transparent; color: var(--sidebar-muted);
    width: 26px; height: 26px; border-radius: 7px;
    opacity: 0; transition: opacity .14s ease, color .14s ease, background-color .14s ease;
  }
  .hi-star svg, .hi-del svg { width: 14px; height: 14px; }
  .history-item:hover .hi-star, .history-item:focus-within .hi-star,
  .history-item:hover .hi-del, .history-item:focus-within .hi-del { opacity: 1; }
  .hi-star.starred { opacity: 1; color: var(--star); }
  .hi-star:hover { color: var(--star); background: var(--star-bg); }
  .hi-del:hover { color: var(--err-text); background: var(--err-bg); }

  .sidebar-nav {
    display: grid; gap: 2px;
    margin-top: 10px; padding-top: 10px;
    border-top: 1px solid var(--sidebar-border);
  }
  .nav-link {
    display: flex; align-items: center; gap: 9px;
    padding: 8px 10px; border-radius: 9px;
    color: var(--sidebar-muted); text-decoration: none;
    font-size: 12.5px; font-weight: 550;
    transition: background-color .14s ease, color .14s ease;
  }
  .nav-link svg { width: 15px; height: 15px; flex: none; opacity: .82; }
  .nav-link:hover { background: var(--sidebar-hover); color: var(--sidebar-text); }
  .nav-link .nav-arrow { margin-left: auto; width: 13px; height: 13px; opacity: .45; }

  .sidebar-foot {
    display: flex; align-items: center; gap: 9px;
    margin-top: 10px; padding: 9px 10px; border-radius: 10px;
    background: var(--surface); border: 1px solid var(--border);
    font-size: 11.5px; color: var(--muted); line-height: 1.35;
  }
  .deployment-info {
    margin: 8px 10px 0; font-size: 11px; line-height: 1.5; color: var(--sidebar-muted);
  }
  .status-dot {
    width: 8px; height: 8px; border-radius: 50%; flex: none;
    background: var(--muted);
  }
  .status-dot.ready {
    background: var(--ok-dot);
    box-shadow: 0 0 0 3px var(--ok-bg);
  }
  .status-dot.warn {
    background: var(--err-text);
    box-shadow: 0 0 0 3px var(--err-bg);
  }
  .status-copy { min-width: 0; flex: 1; }
  .status-copy strong { display: block; color: var(--ink); font-size: 11.5px; font-weight: 600; }
  .status-model {
    display: block; font: 500 11px/1.3 var(--font-mono); color: var(--muted);
    white-space: nowrap; overflow: hidden; text-overflow: ellipsis;
  }

  /* Main */
  .main { min-width: 0; display: flex; flex-direction: column; }
  .topbar {
    position: sticky; top: 0; z-index: 20;
    display: flex; align-items: center; justify-content: space-between; gap: 12px;
    padding: 12px 28px;
    background: var(--glass);
    backdrop-filter: blur(16px) saturate(145%);
    -webkit-backdrop-filter: blur(16px) saturate(145%);
    border-bottom: 1px solid var(--border);
  }
  .topbar-left { display: flex; align-items: center; gap: 10px; min-width: 0; }
  .topbar-title {
    font-size: 14px; font-weight: 600; letter-spacing: -.01em; color: var(--ink-soft);
    white-space: nowrap; overflow: hidden; text-overflow: ellipsis;
  }
  .menu-btn {
    display: none; place-items: center; width: 34px; height: 34px; border-radius: 9px;
    border: 1px solid var(--border); background: var(--surface); color: var(--ink);
  }
  .menu-btn svg { width: 17px; height: 17px; }

  .content { width: 100%; max-width: 880px; margin: 0 auto; padding: 38px 28px 72px; }

  .display {
    margin: 0 0 10px;
    font-size: clamp(28px, 3.6vw, 40px); font-weight: 700; line-height: 1.12;
    letter-spacing: -.035em; color: var(--ink);
  }
  .lede {
    margin: 0 0 26px; max-width: 600px;
    color: var(--ink-soft); font-size: 15.5px; line-height: 1.62;
  }

  .compose {
    background: var(--surface); border: 1px solid var(--border);
    border-radius: 20px; padding: 22px;
    box-shadow: var(--shadow), inset 0 1px 0 var(--surface-highlight);
  }
  .editor-wrap {
    border: 1px solid var(--border); border-radius: 14px;
    background: var(--surface-2);
    transition: border-color .16s ease, box-shadow .16s ease, background-color .16s ease;
  }
  .editor-wrap:focus-within {
    background: var(--surface);
    border-color: var(--accent-border);
    box-shadow: 0 0 0 3.5px var(--ring);
  }
  textarea {
    display: block; width: 100%; min-height: 310px; resize: vertical;
    border: 0; outline: 0; background: transparent; color: var(--ink);
    padding: 18px 20px 10px; font: 15.5px/1.72 var(--font-sans);
  }
  textarea::placeholder { color: var(--placeholder); }
  .editor-foot {
    display: flex; justify-content: space-between; align-items: center; gap: 12px;
    padding: 8px 16px 11px; border-top: 1px solid var(--border);
    font-size: 12px; color: var(--muted); font-variant-numeric: tabular-nums;
  }
  .hint { display: inline-flex; align-items: center; gap: 4px; }
  .actions { display: flex; align-items: center; gap: 10px; margin-top: 16px; flex-wrap: wrap; }
  .ext-link {
    margin-left: auto; display: inline-flex; align-items: center; gap: 6px;
    padding: 6px 4px; font-size: 12.5px; font-weight: 550;
    color: var(--accent-text); text-decoration: none; white-space: nowrap;
  }
  .ext-link svg { width: 14px; height: 14px; }
  .ext-link:hover { text-decoration: underline; }
  .error {
    display: none; margin-top: 16px; padding: 12px 14px; border-radius: 11px;
    background: var(--err-bg); border: 1px solid var(--err-border); color: var(--err-text);
    font-size: 13.5px; line-height: 1.5; white-space: pre-wrap;
  }
  .retry { margin-top: 10px; }

  /* Loading */
  .loading {
    background: var(--surface); border: 1px solid var(--border);
    border-radius: 20px; padding: 52px 28px;
    box-shadow: var(--shadow), inset 0 1px 0 var(--surface-highlight);
    text-align: center;
  }
  .spinner-wrap {
    position: relative; width: 54px; height: 54px; margin: 0 auto 20px;
    display: grid; place-items: center;
  }
  .spinner-glow {
    position: absolute; inset: -6px; border-radius: 50%;
    background: radial-gradient(circle, var(--accent-soft) 0%, transparent 70%);
  }
  .spinner {
    position: relative; width: 46px; height: 46px; border-radius: 50%;
    background: conic-gradient(from 0deg, transparent 0 22%, var(--accent-2) 60%, var(--accent) 100%);
    -webkit-mask: radial-gradient(farthest-side, transparent calc(100% - 4.5px), #000 calc(100% - 3.5px));
    mask: radial-gradient(farthest-side, transparent calc(100% - 4.5px), #000 calc(100% - 3.5px));
    animation: spin .95s linear infinite;
  }
  @keyframes spin { to { transform: rotate(360deg); } }
  .loading h2 {
    margin: 0 0 6px; font-size: 21px; font-weight: 650;
    letter-spacing: -.02em; color: var(--ink);
  }
  .loading p { margin: 0; color: var(--ink-soft); font-size: 14.5px; }
  .progress {
    height: 6px; width: min(380px, 84%); margin: 22px auto 0;
    border-radius: 999px; background: var(--surface-2); border: 1px solid var(--border);
    overflow: hidden;
  }
  .progress span {
    display: block; height: 100%; width: 0%; border-radius: inherit;
    background: linear-gradient(90deg, var(--accent), var(--accent-2));
    transition: width .6s cubic-bezier(.22, 1, .36, 1);
  }
  .loading-stats {
    display: inline-flex; align-items: center; justify-content: center; flex-wrap: wrap;
    gap: 8px; margin-top: 16px;
  }
  .loading .elapsed, .loading .cost {
    font: 500 12px/1.2 var(--font-mono); font-variant-numeric: tabular-nums;
    padding: 4px 10px; border-radius: 999px;
    background: var(--surface-2); border: 1px solid var(--border); color: var(--muted);
  }
  .loading .cost { color: var(--accent-text); background: var(--accent-soft); border-color: var(--accent-border); }
  .loading .cost:empty { display: none; }
  .draft {
    margin: 28px auto 0; max-width: 72ch; text-align: left;
    animation: rise .24s cubic-bezier(.16, 1, .3, 1) both;
  }
  .draft-title {
    margin: 0; font-size: clamp(20px, 2.3vw, 25px); font-weight: 700; line-height: 1.2;
    letter-spacing: -.02em; color: var(--ink);
  }
  .draft-title:empty { display: none; }
  .draft .sections { margin-top: 18px; padding-top: 18px; }
  .draft .section:last-child p::after {
    content: ""; display: inline-block; width: .5em; height: 1em; margin-left: 2px;
    vertical-align: -.12em; background: var(--accent); opacity: .55;
    animation: caret 1s steps(2, start) infinite;
  }
  @keyframes caret { to { visibility: hidden; } }

  /* Result */
  .result { animation: rise .24s cubic-bezier(.16, 1, .3, 1) both; }
  @keyframes rise { from { opacity: 0; transform: translateY(8px); } to { opacity: 1; transform: none; } }
  .summary-card {
    background: var(--surface); border: 1px solid var(--border);
    border-radius: 20px; padding: clamp(22px, 3vw, 34px);
    box-shadow: var(--shadow), inset 0 1px 0 var(--surface-highlight);
  }
  .summary-top {
    display: flex; align-items: center; justify-content: space-between;
    gap: 12px; flex-wrap: wrap; margin-bottom: 14px;
  }
  .summary-top .eyebrow { margin: 0; }
  .summary-top-actions { display: inline-flex; align-items: center; gap: 8px; flex-wrap: wrap; }
  .star-btn {
    display: inline-flex; align-items: center; gap: 6px;
    padding: 4px 11px; border-radius: 999px;
    border: 1px solid var(--border); background: var(--surface-2);
    color: var(--ink-soft); font-size: 12px; font-weight: 600;
    transition: background-color .15s ease, border-color .15s ease, color .15s ease;
  }
  .star-btn svg { width: 13.5px; height: 13.5px; flex: none; }
  .star-btn:hover { border-color: var(--star-border); color: var(--star); background: var(--star-bg); }
  .star-btn[aria-pressed="true"] {
    background: var(--star-bg); border-color: var(--star-border); color: var(--star);
  }
  .star-btn[aria-pressed="true"] svg { fill: currentColor; }
  .summary-head h2 {
    margin: 0 0 10px;
    font-size: clamp(23px, 2.7vw, 31px); font-weight: 700; line-height: 1.18;
    letter-spacing: -.03em; color: var(--ink);
  }
  .meta {
    margin: 0; display: flex; flex-wrap: wrap; align-items: center; gap: 6px 10px;
    color: var(--muted); font-size: 12.5px; font-variant-numeric: tabular-nums;
  }
  .meta-source {
    display: inline-flex; align-items: center; gap: 4px;
    color: var(--accent-text); text-decoration: none; font-weight: 550;
  }
  .meta-source:hover { text-decoration: underline; }
  .tag-editor { display: flex; flex-wrap: wrap; align-items: center; gap: 6px; margin-top: 14px; }
  .tag-pill {
    display: inline-flex; align-items: center; max-width: 100%; height: 28px;
    border-radius: 999px; border: 1px solid var(--accent-border);
    background: var(--accent-soft); color: var(--accent-text);
    font-size: 12.5px; font-weight: 600;
  }
  .tag-pill-name {
    min-width: 0; height: 100%; padding: 0 3px 0 11px; border: 0; border-radius: 999px 0 0 999px;
    background: transparent; color: inherit;
    white-space: nowrap; overflow: hidden; text-overflow: ellipsis;
  }
  .tag-pill-name:hover { text-decoration: underline; }
  .tag-pill-remove {
    display: grid; place-items: center; flex: none; width: 20px; height: 20px; margin-right: 4px;
    border: 0; border-radius: 50%; background: transparent; color: inherit; opacity: .7;
    transition: opacity .14s ease, background-color .14s ease;
  }
  .tag-pill-remove svg { width: 11px; height: 11px; }
  .tag-pill-remove:hover { opacity: 1; background: var(--accent-soft); }
  .tag-input {
    flex: 0 1 170px; min-width: 110px; height: 28px; padding: 0 12px;
    border-radius: 999px; border: 1px dashed var(--border-strong);
    background: transparent; color: var(--ink); font-size: 12.5px; outline: 0;
    transition: border-color .15s ease, box-shadow .15s ease, background-color .15s ease;
  }
  .tag-input::placeholder { color: var(--placeholder); }
  .tag-hint { color: var(--muted); font-size: 12.5px; }
  .tag-input:focus {
    border-style: solid; border-color: var(--accent-border);
    background: var(--surface); box-shadow: 0 0 0 3px var(--ring);
  }
  .redo-actions { display: flex; gap: 10px; flex-wrap: wrap; margin-top: 14px; }
  .redo-hint { margin: 14px 0 0; color: var(--muted); font-size: 12.5px; }
  .badge {
    display: inline-flex; align-items: center; gap: 6px; padding: 4px 11px;
    border-radius: 999px; font-size: 12px; font-weight: 600; white-space: nowrap;
    border: 1px solid transparent;
  }
  .badge::before { content: ""; width: 6px; height: 6px; border-radius: 50%; background: currentColor; }
  .badge.ok { background: var(--ok-bg); border-color: var(--ok-border); color: var(--ok-text); }
  .badge.warn { background: var(--warn-bg); border-color: var(--warn-border); color: var(--warn-text); }

  .sections {
    margin-top: 24px; padding-top: 22px; border-top: 1px solid var(--border);
    display: grid; gap: 22px;
  }
  .section {
    position: relative; padding-left: 16px;
    border-left: 2px solid var(--border);
  }
  .section:first-child { border-left-color: var(--accent-border); }
  .section h3 {
    margin: 0 0 6px; font-size: 11px; font-weight: 700; letter-spacing: .12em;
    text-transform: uppercase; color: var(--accent-text);
  }
  .section p {
    margin: 0; font-size: 15.5px; line-height: 1.76; white-space: pre-line;
    color: var(--ink); max-width: 68ch;
  }

  .why {
    margin-top: 26px; padding: 14px 16px; border-radius: 13px;
    background: var(--surface-2); border: 1px solid var(--border);
    font-size: 13.5px; color: var(--ink-soft);
  }
  .why summary {
    cursor: pointer; list-style: none; display: flex; align-items: center;
    justify-content: space-between; gap: 10px;
    color: var(--ink); font-weight: 600; font-size: 13px;
  }
  .why summary::-webkit-details-marker { display: none; }
  .why summary::after {
    content: ""; width: 8px; height: 8px; flex: none;
    border-right: 1.75px solid var(--muted); border-bottom: 1.75px solid var(--muted);
    transform: rotate(45deg); transition: transform .18s ease;
    margin-right: 4px;
  }
  .why[open] summary::after { transform: rotate(-135deg); }
  .why p { margin: 10px 0 0; line-height: 1.6; }
  .why ul { margin: 8px 0 0; padding-left: 18px; }
  .why li { margin: 4px 0; }

  .result-actions {
    display: flex; gap: 10px; margin-top: 24px; padding-top: 20px;
    border-top: 1px solid var(--border); flex-wrap: wrap;
  }

  /* Chat */
  .chat {
    margin-top: 20px; background: var(--surface); border: 1px solid var(--border);
    border-radius: 20px; padding: clamp(18px, 2.6vw, 26px) clamp(22px, 3vw, 34px);
    box-shadow: var(--shadow), inset 0 1px 0 var(--surface-highlight);
  }
  .chat-head { display: flex; align-items: center; justify-content: space-between; gap: 12px; min-height: 32px; }
  .chat-head h3 { margin: 0; font-size: 17px; font-weight: 650; letter-spacing: -.015em; color: var(--ink); }
  .chat-clear { flex: none; white-space: nowrap; padding: 5px 11px; font-size: 12.5px; border-radius: 9px; }
  .chat-hint { margin: 4px 0 0; color: var(--muted); font-size: 13px; line-height: 1.55; }
  .chat-log { margin-top: 16px; max-height: 60vh; overflow-y: auto; overscroll-behavior: contain; }
  .chat-log:focus-visible { outline: 2px solid var(--accent-border); outline-offset: 4px; border-radius: 8px; }
  .chat-msg {
    width: fit-content; max-width: min(68ch, 100%); margin: 0 0 14px;
    font-size: 15px; line-height: 1.68; color: var(--ink);
    white-space: pre-wrap; overflow-wrap: anywhere;
  }
  .chat-msg.user {
    max-width: 85%; margin-left: auto; padding: 8px 14px; border-radius: 14px 14px 4px 14px;
    background: var(--accent-soft); border: 1px solid var(--accent-border);
  }
  .chat-msg.waiting { color: var(--muted); animation: pulse 1.4s ease-in-out infinite; }
  .chat-level { display: flex; align-items: center; flex-wrap: wrap; gap: 6px 8px; margin-top: 10px; font-size: 12.5px; color: var(--muted); }
  .chat-level label { font-weight: 600; color: var(--ink-soft); }
  .chat-level select {
    height: 30px; padding: 0 8px; border-radius: 9px; border: 1px solid var(--border);
    background: var(--surface-2); color: var(--ink); font: 600 12.5px/1 var(--font-sans);
  }
  .chat-meta { display: block; margin-top: 3px; color: var(--muted); font: 500 11px/1.4 var(--font-mono); }
  .chat .error { margin: 0 0 12px; }
  .chat .retry { margin: 0 0 14px; }
  .chat-form { display: flex; align-items: flex-end; gap: 10px; margin-top: 14px; }
  .chat-form .editor-wrap { flex: 1; min-width: 0; }
  .chat-form .chat-input {
    min-height: 44px; max-height: 180px; padding: 10px 14px; resize: none;
    font-size: 15px; line-height: 1.5;
  }
  .chat-form .chat-input:focus-visible { outline: 0; }  /* .editor-wrap shows the focus ring */
  .chat-form .primary { height: 46px; flex: none; }

  .overlay { position: fixed; inset: 0; z-index: 35; background: var(--overlay); backdrop-filter: blur(3px); }

  @media (max-width: 860px) {
    .app { grid-template-columns: 1fr; }
    .sidebar {
      position: fixed; inset: 0 auto 0 0; width: min(300px, 86vw); z-index: 40;
      transform: translateX(-104%); transition: transform .22s cubic-bezier(.16, 1, .3, 1);
      box-shadow: var(--shadow-lg);
    }
    .sidebar.open { transform: translateX(0); }
    .menu-btn { display: inline-grid; }
    .topbar { padding: 10px 16px; }
    .content { padding: 24px 16px 56px; }
    .compose, .summary-card, .loading, .chat { padding: 18px; border-radius: 16px; }
    textarea { min-height: 240px; }
  }
  @media (hover: none) { .hi-star, .hi-del { opacity: .72; } }
</style>
</head>
<body>
<div class="app">
  <aside class="sidebar" id="sidebar">
    <div class="sidebar-brand">
      <div class="brand">
        <div class="brand-mark" aria-hidden="true">__BRAND_MARK__</div>
        <div>
          <h1 class="brand-name">Wisdom Extractor</h1>
          <p class="brand-sub">Article summaries</p>
        </div>
      </div>
    </div>

    <button class="primary new-btn" id="new" type="button">
      <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" aria-hidden="true"><path d="M12 5v14M5 12h14"/></svg>
      <span>New summary</span>
    </button>

    <div class="history-head">
      <div class="history-head-left">
        <span>History</span>
        <span class="history-count" id="history-count"></span>
      </div>
      <button class="star-filter" id="filter-starred" type="button" aria-pressed="false" title="Show starred summaries only">
        <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><polygon points="12 2 15.09 8.26 22 9.27 17 14.14 18.18 21.02 12 17.77 5.82 21.02 7 14.14 2 9.27 8.91 8.26 12 2"/></svg>
        <span id="starred-count">Starred</span>
      </button>
    </div>
    <div class="history-search-wrap" id="history-search-wrap" hidden>
      <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><circle cx="11" cy="11" r="7"/><path d="M21 21l-4.3-4.3"/></svg>
      <input class="history-search" id="history-search" type="search" placeholder="Filter history or #tag…" aria-label="Filter history; start a word with # to match a tag" autocomplete="off">
    </div>
    <div class="tag-filter" id="tag-filter" role="group" aria-label="Filter history by tag" hidden></div>
    <div class="history-list" id="history-list"></div>

    <nav class="sidebar-nav" aria-label="Workspace links">
      <a class="nav-link" href="types">
        <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><rect x="3" y="3" width="7" height="7" rx="1.5"/><rect x="14" y="3" width="7" height="7" rx="1.5"/><rect x="3" y="14" width="7" height="7" rx="1.5"/><rect x="14" y="14" width="7" height="7" rx="1.5"/></svg>
        <span>Summary types</span>
        <svg class="nav-arrow" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M9 18l6-6-6-6"/></svg>
      </a>
      <a class="nav-link" href="extension">
        <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><circle cx="12" cy="12" r="9"/><circle cx="12" cy="12" r="3.5"/><path d="M12 8.5h7.8M9 13.7L5.1 7M15 13.7L11.2 20.5"/></svg>
        <span>Chrome extension</span>
        <svg class="nav-arrow" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M9 18l6-6-6-6"/></svg>
      </a>
      __SIDEBAR_SIGNOUT__
    </nav>

    <div class="sidebar-foot" id="model-status">
      <span class="status-dot" aria-hidden="true"></span>
      <span class="status-copy"><strong>Checking model…</strong><span class="status-model">Connecting</span></span>
    </div>
    <footer class="deployment-info">Version __APP_VERSION__<br>Deployed __DEPLOYED_AT__</footer>
  </aside>
  <div class="overlay" id="overlay" hidden></div>

  <main class="main">
    <header class="topbar">
      <div class="topbar-left">
        <button class="menu-btn" id="menu" type="button" aria-label="Open history">
          <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" aria-hidden="true"><path d="M4 7h16M4 12h16M4 17h16"/></svg>
        </button>
        <div class="topbar-title" id="topbar-title">New summary</div>
      </div>
      <div data-theme-picker></div>
    </header>

    <div class="content">
      <section id="compose">
        <p class="eyebrow">AI reading room</p>
        <h2 class="display">Turn an article into wisdom.</h2>
        <p class="lede">Paste an article. The model identifies what kind of piece it is, then writes a structured summary using the technique that fits.</p>
        <div class="compose">
          <div class="editor-wrap">
            <textarea id="text" placeholder="Paste an article or copied webpage here…" spellcheck="false"></textarea>
            <div class="editor-foot">
              <span id="count">0 words</span>
              <span class="hint"><kbd>⌘</kbd> / <kbd>Ctrl</kbd> + <kbd>Enter</kbd></span>
            </div>
          </div>
          <div class="actions">
            <button class="primary" id="summarize" type="button">
              <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M12 3l2 4.5L18.5 9.5 14 11.5 12 16l-2-4.5-4.5-2L10 7.5 12 3z"/></svg>
              <span>Summarize</span>
            </button>
            <button class="ghost" id="clear" type="button">Clear</button>
            <a class="ext-link" href="extension">
              <span>Summarize pages in Chrome</span>
              <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M5 12h14M13 5l7 7-7 7"/></svg>
            </a>
          </div>
          <div class="error" id="error" role="alert"></div>
          <button class="ghost retry" id="retry" type="button" hidden>Retry</button>
        </div>
      </section>

      <section id="loading" class="loading" hidden aria-live="polite">
        <div class="spinner-wrap" aria-hidden="true">
          <div class="spinner-glow"></div>
          <div class="spinner"></div>
        </div>
        <h2 id="loading-title">Working on it</h2>
        <p id="stage">Identifying the article type…</p>
        <div class="progress"><span id="progress-bar"></span></div>
        <div class="loading-stats">
          <div class="elapsed" id="elapsed">0s</div>
          <div class="cost" id="cost"></div>
        </div>
        <div class="draft" id="draft" hidden>
          <h3 class="draft-title" id="draft-title"></h3>
          <div class="sections" id="draft-sections"></div>
        </div>
      </section>

      <section id="result" class="result" hidden aria-live="polite">
        <article class="summary-card">
          <div class="summary-head">
            <div class="summary-top">
              <p class="eyebrow" id="result-genre"></p>
              <div class="summary-top-actions">
                <button class="star-btn" id="star-btn" type="button" aria-pressed="false">
                  <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><polygon points="12 2 15.09 8.26 22 9.27 17 14.14 18.18 21.02 12 17.77 5.82 21.02 7 14.14 2 9.27 8.91 8.26 12 2"/></svg>
                  <span id="star-btn-label">Star</span>
                </button>
                <span class="badge" id="result-badge"></span>
              </div>
            </div>
            <h2 id="result-title"></h2>
            <p class="meta" id="result-meta"></p>
            <div class="tag-editor" id="tag-editor" role="group" aria-label="Tags" hidden>
              <input class="tag-input" id="tag-input" type="text" list="tag-suggestions" placeholder="Add tags" aria-label="Add tags, separated by commas" autocomplete="off" spellcheck="false" enterkeyhint="done">
              <datalist id="tag-suggestions"></datalist>
              <span class="tag-hint" id="tag-hint" hidden></span>
            </div>
            <div class="redo-actions" id="redo-actions" role="group" aria-label="Redo summary" hidden>
              <button class="ghost" id="more-detail" type="button" hidden>More detail</button>
              <button class="ghost" id="less-detail" type="button" hidden>Less detail</button>
            </div>
            <p class="redo-hint" id="redo-hint" hidden>Summarize the original source again to change the detail.</p>
            <div class="error" id="result-error" role="alert"></div>
            <button class="ghost retry" id="result-retry" type="button" hidden>Retry</button>
          </div>
          <div class="sections" id="result-sections"></div>
          <details class="why" id="result-why">
            <summary>Why this technique, and the quote check</summary>
            <div id="result-details"></div>
          </details>
          <div class="result-actions">
            <button class="primary" id="copy" type="button">Copy summary</button>
            <button class="ghost" id="download" type="button">Download .md</button>
            <button class="ghost" id="again" type="button">New summary</button>
          </div>
        </article>
        <section class="chat" id="chat" aria-labelledby="chat-heading">
          <div class="chat-head">
            <h3 id="chat-heading">Chat about this summary</h3>
            <button class="ghost chat-clear" id="chat-clear" type="button" hidden>Clear chat</button>
          </div>
          <p class="chat-hint" id="chat-hint"></p>
          <div class="chat-log" id="chat-log" role="log" aria-label="Conversation" tabindex="0" hidden>
            <div id="chat-messages"></div>
            <div id="chat-pending"></div>
          </div>
          <div class="error" id="chat-error" role="alert"></div>
          <button class="ghost retry" id="chat-retry" type="button" hidden>Try again</button>
          <form class="chat-form" id="chat-form">
            <div class="editor-wrap">
              <textarea class="chat-input" id="chat-input" rows="1" maxlength="__CHAT_MAX_CHARS__" placeholder="Ask a question…" aria-label="Ask a question about this summary" enterkeyhint="send"></textarea>
            </div>
            <button class="primary" id="chat-send" type="submit">Ask</button>
          </form>
          <div class="chat-level" id="chat-level-row" hidden>
            <label for="chat-level">Intelligence</label>
            <select id="chat-level" aria-describedby="chat-level-hint"></select>
            <span id="chat-level-hint"></span>
          </div>
        </section>
      </section>
    </div>
  </main>
</div>

<script src="theme.js"></script>
<script>
(function () {
  "use strict";
  var $ = function (id) { return document.getElementById(id); };
  var current = null;
  var allHistoryItems = [];
  var starredOnly = false;
  var tagFilterExpanded = false;
  var tagSavesInFlight = 0;
  var tagSavesDone = 0;
  var tagQueue = Promise.resolve();
  var historySignature = "";
  var pollTimer = null;
  var elapsedTimer = null;
  var viewToken = 0;
  var activeController = null;
  var startedAt = 0;
  var modelReady = true;
  var DEFAULT_ESTIMATE_SECONDS = 30;
  var timing = { average_seconds: DEFAULT_ESTIMATE_SECONDS, samples: 0, by_genre: {} };
  var currentGenre = null;
  var chatToken = 0;
  var chatTimer = null;
  var chatSignature = "";
  var CHAT_LEVEL_LABELS = __CHAT_LEVEL_LABELS__;
  var CHAT_LEVEL_KEY = "wisdom-chat-level";
  var chatLevels = [];  // the levels this server offers, from api/config
  var chatLevel = null;  // the open chat's level
  var HISTORY_GROUPS = ["Today", "Yesterday", "This week", "Last week", "Past 30 days", "Older"];
  var DETAIL_LABELS = { brief: "Brief", detailed: "Detailed" };
  // Keep in step with history.MAX_TAG_LENGTH and history.MAX_TAGS.
  var TAG_MAX_LENGTH = 40;
  var TAG_MAX_COUNT = 20;
  var TAG_FILTER_ROWS = 2;
  var GENRE_LABELS = {
    news_report: "News report", opinion: "Opinion / analysis", research: "Research paper",
    interview: "Interview", how_to: "How-to", review: "Review",
    press_release: "Press release", other: "Other"
  };

  function showError(message, inResult, retry) {
    var box = $(inResult ? "result-error" : "error");
    box.textContent = message || "";
    box.style.display = message ? "block" : "none";
    var button = $(inResult ? "result-retry" : "retry");
    button.onclick = retry || null;
    button.hidden = !retry;
  }

  function setView(view) {
    $("compose").hidden = view !== "compose";
    $("loading").hidden = view !== "loading";
    $("result").hidden = view !== "result";
  }

  function el(tag, className, text) {
    var node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined) node.textContent = text;
    return node;
  }

  function starIcon(filled) {
    var ns = "http://www.w3.org/2000/svg";
    var svg = document.createElementNS(ns, "svg");
    svg.setAttribute("viewBox", "0 0 24 24");
    svg.setAttribute("fill", filled ? "currentColor" : "none");
    svg.setAttribute("stroke", "currentColor");
    svg.setAttribute("stroke-width", "2");
    svg.setAttribute("stroke-linecap", "round");
    svg.setAttribute("stroke-linejoin", "round");
    svg.setAttribute("aria-hidden", "true");
    var poly = document.createElementNS(ns, "polygon");
    poly.setAttribute("points", "12 2 15.09 8.26 22 9.27 17 14.14 18.18 21.02 12 17.77 5.82 21.02 7 14.14 2 9.27 8.91 8.26 12 2");
    svg.appendChild(poly);
    return svg;
  }

  function startOfLocalDay(date) {
    return new Date(date.getFullYear(), date.getMonth(), date.getDate()).getTime();
  }

  function historyGroupLabel(iso, now) {
    if (!iso) return "Older";
    var parsed = new Date(iso);
    if (isNaN(parsed.getTime())) return "Older";
    var ref = now || new Date();
    var todayStart = startOfLocalDay(ref);
    var yesterdayStart = new Date(ref.getFullYear(), ref.getMonth(), ref.getDate() - 1).getTime();
    var mondayOffset = (ref.getDay() + 6) % 7;
    var thisWeekStart = new Date(ref.getFullYear(), ref.getMonth(), ref.getDate() - mondayOffset).getTime();
    var lastWeekStart = new Date(ref.getFullYear(), ref.getMonth(), ref.getDate() - mondayOffset - 7).getTime();
    var past30Start = new Date(ref.getFullYear(), ref.getMonth(), ref.getDate() - 30).getTime();
    var itemDay = startOfLocalDay(parsed);
    if (itemDay >= todayStart) return "Today";
    if (itemDay >= yesterdayStart) return "Yesterday";
    if (itemDay >= thisWeekStart) return "This week";
    if (itemDay >= lastWeekStart) return "Last week";
    if (itemDay >= past30Start) return "Past 30 days";
    return "Older";
  }

  function delIcon() {
    var ns = "http://www.w3.org/2000/svg";
    var svg = document.createElementNS(ns, "svg");
    svg.setAttribute("viewBox", "0 0 24 24");
    svg.setAttribute("fill", "none");
    svg.setAttribute("stroke", "currentColor");
    svg.setAttribute("stroke-width", "2");
    svg.setAttribute("stroke-linecap", "round");
    svg.setAttribute("aria-hidden", "true");
    var path = document.createElementNS(ns, "path");
    path.setAttribute("d", "M18 6L6 18M6 6l12 12");
    svg.appendChild(path);
    return svg;
  }

  function words(text) {
    return text.trim() ? text.trim().split(/\s+/).length : 0;
  }

  function fmtDate(iso) {
    if (!iso) return "";
    try {
      return new Date(iso).toLocaleString(undefined, {
        month: "short", day: "numeric", hour: "numeric", minute: "2-digit"
      });
    } catch (e) { return ""; }
  }

  function fmtSeconds(value) {
    var seconds = Math.max(0, Math.round(value || 0));
    if (seconds < 60) return seconds + "s";
    var minutes = Math.floor(seconds / 60);
    var rest = seconds % 60;
    return minutes + "m" + (rest ? " " + rest + "s" : "");
  }

  function money(value) {
    if (typeof value !== "number" || !isFinite(value)) return "";
    if (value === 0) return "$0";
    if (value < 0.01) return "~$" + value.toFixed(6).replace(/0+$/, "").replace(/\.$/, "");
    return "~$" + value.toFixed(4);
  }

  function safeHttpUrl(value) {
    if (typeof value !== "string") return "";
    try {
      var parsed = new URL(value);
      if (parsed.protocol === "http:" || parsed.protocol === "https:") return parsed.href;
    } catch (e) {}
    return "";
  }

  function closeSidebar() {
    $("sidebar").classList.remove("open");
    $("overlay").hidden = true;
  }

  function openSidebar() {
    $("sidebar").classList.add("open");
    $("overlay").hidden = false;
  }

  function setModelStatus(ready, label, detail) {
    var host = $("model-status");
    host.textContent = "";
    var dot = el("span", "status-dot " + (ready ? "ready" : "warn"));
    dot.setAttribute("aria-hidden", "true");
    var copy = el("span", "status-copy");
    copy.appendChild(el("strong", "", label));
    var modelNode = el("span", "status-model", detail || "");
    if (detail) modelNode.title = detail;
    copy.appendChild(modelNode);
    host.appendChild(dot);
    host.appendChild(copy);
  }

  function loadConfig() {
    fetch("api/config").then(function (r) {
      if (!r.ok) throw new Error(r.statusText);
      return r.json();
    }).then(function (cfg) {
      var s = cfg.summarizer || {};
      var model = s.model;
      timing = cfg.timing || timing;
      if (!timing.average_seconds) timing.average_seconds = DEFAULT_ESTIMATE_SECONDS;
      modelReady = !!s.available;
      chatLevels = cfg.chat_levels || [];
      renderChatLevel();
      updateChatForm();
      setModelStatus(
        modelReady,
        modelReady ? "Model ready" : "Model not configured",
        model || s.model || (modelReady ? "Ready" : "Add API key in .env")
      );
      if (!modelReady) {
        $("summarize").disabled = true;
        if ($("retry").hidden) {
          showError(s.message || "Add an API key to .env and restart the server.");
        }
      } else if ($("loading").hidden) {
        $("summarize").disabled = false;
      }
    }).catch(function () {
      setModelStatus(false, "Server unavailable", "Check local server");
    });
  }

  function updateStarButton() {
    var btn = $("star-btn");
    var hasId = !!(current && current.id && current.status !== "processing");
    btn.hidden = !hasId;
    var starred = !!(current && current.starred);
    btn.setAttribute("aria-pressed", starred ? "true" : "false");
    btn.title = starred ? "Remove star" : "Star summary";
    $("star-btn-label").textContent = starred ? "Starred" : "Star";
  }

  function toggleStar(id, nextStarred) {
    var prevItems = allHistoryItems.map(function (item) { return Object.assign({}, item); });
    var prevCurrentStarred = current && current.id === id ? !!current.starred : null;
    allHistoryItems.forEach(function (item) {
      if (item.id === id) item.starred = !!nextStarred;
    });
    if (current && current.id === id) {
      current.starred = !!nextStarred;
      updateStarButton();
    }
    historySignature = "";
    renderHistoryList();
    fetch("api/history/" + encodeURIComponent(id) + "/star", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ starred: !!nextStarred })
    }).then(function (r) {
      return r.json().then(function (data) {
        if (!r.ok) throw new Error(data.error || r.statusText);
        allHistoryItems.forEach(function (item) {
          if (item.id === id) item.starred = !!data.starred;
        });
        if (current && current.id === id) {
          current.starred = !!data.starred;
          updateStarButton();
        }
        renderHistoryList();
      });
    }).catch(function (err) {
      allHistoryItems = prevItems;
      if (prevCurrentStarred !== null && current && current.id === id) {
        current.starred = prevCurrentStarred;
        updateStarButton();
      }
      renderHistoryList();
      showError(err.message);
    });
  }

  function renderTagSuggestions() {
    var list = $("tag-suggestions");
    var own = (current && current.tags) || [];
    list.textContent = "";
    tagCounts(allHistoryItems).forEach(function (entry) {
      if (own.indexOf(entry.tag) !== -1) return;
      var option = document.createElement("option");
      option.value = entry.tag;
      list.appendChild(option);
    });
    var hint = $("tag-hint");
    var status = current && current.tag_status;
    hint.textContent = "";
    if (!own.length && status === "unavailable") {
      hint.textContent = "Jev couldn’t pick a tag. You can add one here.";
    } else if (!own.length && status === "no_tags" && !list.options.length) {
      hint.textContent = "Add your first tag here so Jev can use it for future summaries.";
    }
    hint.hidden = !hint.textContent;
  }

  function renderTagEditor() {
    var editor = $("tag-editor");
    var input = $("tag-input");
    var tags = (current && current.tags) || [];
    editor.hidden = !(current && current.id && current.status !== "processing" && current.status !== "error");
    var refocus = false;
    Array.prototype.slice.call(editor.querySelectorAll(".tag-pill")).forEach(function (pill) {
      if (pill.contains(document.activeElement)) refocus = true;
      pill.remove();
    });
    tags.forEach(function (tag) {
      var pill = el("span", "tag-pill");
      var name = el("button", "tag-pill-name", "#" + tag);
      name.type = "button";
      name.title = "Show summaries tagged #" + tag;
      name.addEventListener("click", function () { showTag(tag); });
      var remove = el("button", "tag-pill-remove");
      remove.type = "button";
      remove.title = "Remove tag";
      remove.setAttribute("aria-label", "Remove tag " + tag);
      remove.appendChild(delIcon());
      remove.addEventListener("click", function () { removeTag(tag); });
      [name, remove].forEach(function (button) {
        // Keep focus in the tag box: its blur would save and redraw the pills mid-click.
        button.addEventListener("mousedown", function (event) { event.preventDefault(); });
      });
      pill.appendChild(name);
      pill.appendChild(remove);
      editor.insertBefore(pill, input);
    });
    input.placeholder = tags.length ? "Add tag" : "Add tags";
    // A removed pill took the keyboard focus with it.
    if (refocus) input.focus();
    renderTagSuggestions();
  }

  function setLocalTags(id, tags) {
    allHistoryItems.forEach(function (item) {
      if (item.id === id) item.tags = tags.slice();
    });
    if (current && current.id === id) {
      current.tags = tags.slice();
      delete current.tag_status;
      renderTagEditor();
    }
    historySignature = "";
    renderHistoryList();
  }

  // Saves run one at a time so the last change the reader made wins.
  function saveTags(id, tags) {
    setLocalTags(id, tags);
    tagSavesInFlight += 1;
    tagQueue = tagQueue.then(function () {
      return fetch("api/history/" + encodeURIComponent(id) + "/tags", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ tags: tags })
      }).then(function (r) {
        return r.json().then(function (data) {
          if (!r.ok) throw new Error(data.error || r.statusText);
          return data;
        });
      });
    }).then(function (data) {
      tagSavesInFlight -= 1;
      tagSavesDone += 1;
      if (!tagSavesInFlight) setLocalTags(id, data.tags || []);
    }, function (err) {
      tagSavesInFlight -= 1;
      tagSavesDone += 1;
      if (current && current.id === id) showError("Could not save tags: " + err.message, true);
      if (!tagSavesInFlight) loadHistory(true);
    });
  }

  // Adds comma-separated tags to the open summary; false if they are invalid.
  function addTags(text) {
    if (!current || !current.id) return false;
    var tags = (current.tags || []).slice();
    var added = String(text).split(",").map(normalizeTag).filter(Boolean);
    if (added.some(function (tag) { return Array.from(tag).length > TAG_MAX_LENGTH; })) {
      showError("A tag can be at most " + TAG_MAX_LENGTH + " characters.", true);
      return false;
    }
    added.forEach(function (tag) {
      if (tags.indexOf(tag) === -1) tags.push(tag);
    });
    if (tags.length > TAG_MAX_COUNT) {
      showError("A summary can have at most " + TAG_MAX_COUNT + " tags.", true);
      return false;
    }
    showError("", true);
    if (!sameTags(tags, current.tags)) saveTags(current.id, tags);
    return true;
  }

  function commitTagInput() {
    var input = $("tag-input");
    if (input.value.trim() && addTags(input.value)) input.value = "";
  }

  function removeTag(tag) {
    if (!current || !current.id) return;
    showError("", true);
    saveTags(current.id, (current.tags || []).filter(function (item) { return item !== tag; }));
    $("tag-input").focus();
  }

  // The stored form of a tag, as history.normalize_tags makes it.
  function normalizeTag(value) {
    return String(value || "").trim().replace(/^#+/, "").trim()
      .split(/\s+/).filter(Boolean).join("-").toLowerCase();
  }

  function sameTags(a, b) {
    return JSON.stringify(a || []) === JSON.stringify(b || []);
  }

  // "#ai policy" matches entries tagged ai whose text contains "policy".
  function parseHistoryQuery(raw) {
    var tags = [];
    var words = [];
    String(raw || "").trim().split(/\s+/).forEach(function (token) {
      if (!token) return;
      if (token.charAt(0) !== "#") {
        words.push(token);
        return;
      }
      var tag = normalizeTag(token);
      if (tag && tags.indexOf(tag) === -1) tags.push(tag);
    });
    return { tags: tags, text: words.join(" ").toLowerCase() };
  }

  // Every tag in use with its number of entries, most used first.
  function tagCounts(items) {
    var counts = new Map();
    items.forEach(function (item) {
      (item.tags || []).forEach(function (tag) { counts.set(tag, (counts.get(tag) || 0) + 1); });
    });
    return Array.from(counts, function (pair) { return { tag: pair[0], count: pair[1] }; })
      .sort(function (a, b) { return b.count - a.count || (a.tag < b.tag ? -1 : a.tag > b.tag ? 1 : 0); });
  }

  function renderTagFilter(items, query) {
    var host = $("tag-filter");
    var focused = host.contains(document.activeElement) ? document.activeElement.dataset.key : null;
    host.textContent = "";
    var counts = tagCounts(items);
    host.hidden = !counts.length || (items.length < 2 && !query.tags.length);
    if (host.hidden) return;
    var isActive = function (tag) { return query.tags.indexOf(tag) !== -1; };
    if (!tagFilterExpanded) {
      // Tags in the search come first, so they stay in view when the chips fold.
      counts.sort(function (a, b) { return isActive(b.tag) - isActive(a.tag); });
    }
    var chips = counts.map(function (entry) {
      var chip = el("button", "tag-filter-chip");
      chip.type = "button";
      chip.dataset.key = "tag:" + entry.tag;
      chip.setAttribute("aria-pressed", isActive(entry.tag) ? "true" : "false");
      chip.title = (isActive(entry.tag) ? "Stop filtering by #" : "Show summaries tagged #") + entry.tag;
      chip.appendChild(el("span", "tag-filter-name", "#" + entry.tag));
      chip.appendChild(el("span", "tag-filter-count", String(entry.count)));
      chip.addEventListener("click", function () { toggleTagFilter(entry.tag); });
      host.appendChild(chip);
      return chip;
    });
    // Fold the chips to a few rows so the history list keeps its room.
    var rows = [];
    chips.forEach(function (chip) {
      if (rows.indexOf(chip.offsetTop) === -1) rows.push(chip.offsetTop);
    });
    if (rows.length > TAG_FILTER_ROWS) {
      var toggle = el("button", "tag-filter-chip tag-filter-more");
      toggle.type = "button";
      toggle.dataset.key = "more";
      toggle.setAttribute("aria-expanded", tagFilterExpanded ? "true" : "false");
      toggle.addEventListener("click", function () {
        tagFilterExpanded = !tagFilterExpanded;
        renderHistoryList();
      });
      host.appendChild(toggle);
      if (tagFilterExpanded) {
        toggle.textContent = "Show fewer";
      } else {
        var lastRow = rows[TAG_FILTER_ROWS - 1];
        var shown = chips.filter(function (chip) {
          chip.hidden = chip.offsetTop > lastRow;
          return !chip.hidden;
        });
        var label = function () { toggle.textContent = "+" + (chips.length - shown.length) + " more"; };
        label();
        while (toggle.offsetTop > lastRow && shown.length > 1) {
          shown.pop().hidden = true;
          label();
        }
      }
    }
    // Re-rendering replaces the chips; keep keyboard focus on the same one.
    if (focused) {
      Array.prototype.forEach.call(host.children, function (chip) {
        if (chip.dataset.key === focused && !chip.hidden) chip.focus();
      });
    }
  }

  // Add or remove a #tag token in the history search, which drives the filter.
  function toggleTagFilter(tag) {
    var input = $("history-search");
    var tokens = input.value.trim().split(/\s+/).filter(Boolean);
    var kept = tokens.filter(function (token) {
      return !(token.charAt(0) === "#" && normalizeTag(token) === tag);
    });
    if (kept.length === tokens.length) kept.push("#" + tag);
    input.value = kept.join(" ");
    renderHistoryList();
  }

  // List every summary with this tag, from a tag on the summary card.
  function showTag(tag) {
    $("history-search").value = "#" + tag;
    starredOnly = false;
    renderHistoryList();
    $("history-list").scrollTop = 0;
    if (window.matchMedia("(max-width: 860px)").matches) openSidebar();
  }

  function renderHistoryList() {
    var rawQuery = $("history-search").value || "";
    var query = parseHistoryQuery(rawQuery);
    var items = allHistoryItems;
    var starredTotal = items.filter(function (item) { return !!item.starred; }).length;
    var filterBtn = $("filter-starred");
    filterBtn.setAttribute("aria-pressed", starredOnly ? "true" : "false");
    $("starred-count").textContent = starredTotal ? String(starredTotal) : "Starred";

    $("history-search-wrap").hidden = items.length < 2 && !rawQuery.trim();
    renderTagFilter(items, query);
    var filtered = items.filter(function (item) {
      if (starredOnly && !item.starred) return false;
      var itemTags = item.tags || [];
      if (query.tags.some(function (tag) { return itemTags.indexOf(tag) === -1; })) return false;
      if (!query.text) return true;
      var hay = ((item.title || "") + " " + (item.genre_label || "") + " " + (item.source_type || "") + " " + (item.source_url || "") + " " + itemTags.join(" ")).toLowerCase();
      return hay.indexOf(query.text) !== -1;
    });
    var list = $("history-list");
    list.textContent = "";
    $("history-count").textContent = items.length ? String(items.length) : "";
    if (!items.length) {
      list.appendChild(el("div", "history-empty", "Your summaries will appear here."));
      return;
    }
    if (!filtered.length) {
      list.appendChild(el("div", "history-empty", starredOnly && !rawQuery.trim() ? "No starred summaries yet." : "No matching summaries."));
      return;
    }
    var now = new Date();
    var buckets = {};
    HISTORY_GROUPS.forEach(function (label) { buckets[label] = []; });
    filtered.forEach(function (item) {
      var label = historyGroupLabel(item.created_at, now);
      buckets[label].push(item);
    });
    HISTORY_GROUPS.forEach(function (groupLabel) {
      var groupItems = buckets[groupLabel];
      if (!groupItems.length) return;
      var group = el("div", "history-group");
      group.appendChild(el("div", "history-group-label", groupLabel));
      groupItems.forEach(function (item) {
        var row = el("div", "history-item");
        row.dataset.id = item.id;
        if (current && current.id === item.id) row.classList.add("active");
        if (item.status === "processing") row.classList.add("processing");
        if (item.status === "error") row.classList.add("failed");
        var open = el("button", "hi-open");
        open.type = "button";
        if (item.source_url) open.title = item.source_url;
        open.appendChild(el("span", "hi-title", item.title || "Summary"));
        var meta = "";
        if (item.status === "processing") {
          meta = "Processing · " + (item.stage || "working…");
        } else if (item.status === "error") {
          meta = "Failed · " + fmtDate(item.created_at);
        } else {
          meta = fmtDate(item.created_at) + (item.genre_label ? " · " + item.genre_label : "");
          if (item.source_type === "youtube") meta = "YouTube · " + meta;
          if (typeof item.cost_usd === "number") meta += " · " + money(item.cost_usd);
        }
        if (DETAIL_LABELS[item.detail]) meta = DETAIL_LABELS[item.detail] + " · " + meta;
        var metaNode = el("span", "hi-meta", meta);
        if (item.status === "processing") {
          metaNode.insertBefore(el("span", "hi-dot"), metaNode.firstChild);
        }
        open.appendChild(metaNode);
        if (item.tags && item.tags.length) {
          open.appendChild(el("span", "hi-tags", item.tags.map(function (tag) { return "#" + tag; }).join(" ")));
        }
        open.addEventListener("click", function () { openEntry(item.id); });
        row.appendChild(open);
        if (item.status !== "processing") {
          var actions = el("div", "hi-actions");
          var star = el("button", "hi-star" + (item.starred ? " starred" : ""));
          star.type = "button";
          star.title = item.starred ? "Unstar summary" : "Star summary";
          star.setAttribute("aria-label", item.starred ? "Unstar summary" : "Star summary");
          star.setAttribute("aria-pressed", item.starred ? "true" : "false");
          star.appendChild(starIcon(!!item.starred));
          star.addEventListener("click", function (event) {
            event.stopPropagation();
            toggleStar(item.id, !item.starred);
          });
          actions.appendChild(star);

          var del = el("button", "hi-del");
          del.type = "button";
          del.title = "Delete summary";
          del.setAttribute("aria-label", "Delete summary");
          del.appendChild(delIcon());
          del.addEventListener("click", function (event) {
            event.stopPropagation();
            deleteEntry(item.id);
          });
          actions.appendChild(del);
          row.appendChild(actions);
        }
        group.appendChild(row);
      });
      list.appendChild(group);
    });
  }

  function loadHistory(force) {
    var savesBefore = tagSavesDone;
    fetch("api/history").then(function (r) {
      if (!r.ok) throw new Error(r.statusText);
      return r.json();
    }).then(function (data) {
      // A listing that overlapped a tag save may predate it; the next poll will be current.
      if (tagSavesInFlight || savesBefore !== tagSavesDone) {
        historySignature = "";
        return;
      }
      var items = data.entries || [];
      var signature = JSON.stringify([items, current && current.id, new Date().toDateString()]);
      if (!force && signature === historySignature) return;
      historySignature = signature;
      allHistoryItems = items;
      if (current && current.id) {
        var match = items.find(function (item) { return item.id === current.id; });
        if (match && typeof match.starred === "boolean") {
          current.starred = match.starred;
          updateStarButton();
        }
        if (match && match.status !== "processing" && Array.isArray(match.tags) &&
            !sameTags(match.tags, current.tags)) {
          current.tags = match.tags.slice();
          delete current.tag_status;
          renderTagEditor();
        }
      }
      renderHistoryList();
      renderTagSuggestions();
    }).catch(function () {});
  }

  function renderResult(data) {
    var previousId = current && current.id;
    current = data;
    if (!current.id && current.history_id) current.id = current.history_id;
    current.starred = !!current.starred;
    current.tags = Array.isArray(current.tags) ? current.tags : [];
    updateStarButton();
    if (current.id !== previousId) $("tag-input").value = "";
    renderTagEditor();
    openChat(current.id !== previousId);
    var summary = data.summary || {};
    var verification = data.verification || null;
    var checks = data.checks || (verification && verification.checks) || {};
    $("topbar-title").textContent = summary.title || "Summary";
    $("result-genre").textContent = data.genre_label || "Summary";
    $("result-title").textContent = summary.title || "Summary";
    var options = data.redo_options || {};
    var canRedo = !!(options.more || options.less);
    $("redo-actions").hidden = !canRedo;
    $("more-detail").hidden = !options.more;
    $("less-detail").hidden = !options.less;
    $("redo-hint").hidden = canRedo;
    showError("", true);

    var bits = [];
    if (DETAIL_LABELS[data.detail]) bits.push(DETAIL_LABELS[data.detail]);
    if (data.technique) bits.push(data.technique);
    if (checks.word_count) bits.push(checks.word_count + " words");
    if (data.duration_seconds) bits.push(fmtSeconds(data.duration_seconds));
    if (typeof data.cost_usd === "number") bits.push(money(data.cost_usd));
    if (data.model) bits.push(data.model);
    if (data.created_at) bits.push(fmtDate(data.created_at));

    var metaEl = $("result-meta");
    metaEl.textContent = "";
    metaEl.appendChild(document.createTextNode(bits.join(" · ")));
    var sourceHref = safeHttpUrl(data.source_url);
    if (sourceHref) {
      if (bits.length) metaEl.appendChild(document.createTextNode(" · "));
      var link = el("a", "meta-source", "Original source ↗");
      link.href = sourceHref;
      link.target = "_blank";
      link.rel = "noopener noreferrer";
      metaEl.appendChild(link);
    }

    var badge = $("result-badge");
    var quotes = checks.quotes || [];
    var unquoted = checks.unquoted || [];
    if (verification) {
      var verdict = verification.verdict || "PASS";
      var ok = verdict === "PASS" || verdict === "FIXED";
      badge.className = "badge " + (ok ? "ok" : "warn");
      badge.textContent = verdict === "PASS" ? "Verified" :
        verdict === "FIXED" ? "Verified after fixes" : "Needs review";
    } else if (unquoted.length) {
      badge.className = "badge warn";
      badge.textContent = "Quote reworded";
    } else if (quotes.length) {
      badge.className = "badge ok";
      badge.textContent = "Quotes match source";
    } else {
      badge.className = "badge";
      badge.textContent = "";
    }
    badge.hidden = !badge.textContent;

    renderSections($("result-sections"), summary.sections);

    var details = $("result-details");
    details.textContent = "";
    if (data.rationale) details.appendChild(el("p", "", "Classifier: " + data.rationale));
    if (!verification) {
      details.appendChild(el("p", "", quotes.length
        ? quotes.length + (quotes.length === 1 ? " quote matches" : " quotes match") + " the source word for word."
        : "The summary has no direct quotes."));
      if (unquoted.length) {
        details.appendChild(el("p", "", "Not found in the source, so the quotation marks were removed:"));
        var missing = el("ul");
        unquoted.forEach(function (quote) { missing.appendChild(el("li", "", quote)); });
        details.appendChild(missing);
      }
      $("result-why").open = false;
      setView("result");
      window.scrollTo({ top: 0, behavior: "smooth" });
      loadHistory();
      return;
    }
    var issues = verification.issues_found || [];
    details.appendChild(el("p", "", issues.length
      ? "Issues found" + (verification.revised ? " (summary revised once)" : "") + ":"
      : "The verifier found no issues."));
    if (issues.length) {
      var list = el("ul");
      issues.forEach(function (issue) {
        list.appendChild(el("li", "", (issue.claim || "") + " — " + (issue.problem || "")));
      });
      details.appendChild(list);
    }
    if ((verification.remaining_issues || []).length) {
      details.appendChild(el("p", "", "Still unresolved:"));
      var left = el("ul");
      verification.remaining_issues.forEach(function (issue) {
        left.appendChild(el("li", "", (issue.claim || "") + " — " + (issue.problem || "")));
      });
      details.appendChild(left);
    }
    $("result-why").open = false;
    setView("result");
    window.scrollTo({ top: 0, behavior: "smooth" });
    loadHistory();
  }

  function renderSections(host, list) {
    host.textContent = "";
    (list || []).forEach(function (section) {
      var block = el("div", "section");
      if (section.heading) block.appendChild(el("h3", "", section.heading));
      block.appendChild(el("p", "", section.body || ""));
      host.appendChild(block);
    });
  }

  // -- chat --

  // Starts showing the open summary's conversation, resuming an unfinished answer.
  function openChat(changed) {
    chatToken += 1;
    if (changed) {
      $("chat-input").value = "";
      sizeChatInput();
      resetChatLevel(current.chat);
    }
    $("chat").hidden = !current.id;
    chatSignature = "";
    applyChat(current.id, chatToken, current.chat || { messages: [], pending: null, has_source: true });
  }

  // A chat continues at the level it last used. A new one starts at the latest level picked.
  function resetChatLevel(state) {
    var used = state && ((state.pending && [state.pending]) || state.messages || []).filter(function (item) {
      return CHAT_LEVEL_LABELS[item.level];
    }).pop();
    var latest = null;
    try { latest = localStorage.getItem(CHAT_LEVEL_KEY); } catch (e) {}
    chatLevel = used ? used.level : CHAT_LEVEL_LABELS[latest] ? latest : null;
    renderChatLevel();
  }

  // The level to send: the open chat's, or the first one offered if it is not available.
  function activeChatLevel() {
    return chatLevels.find(function (level) { return level.id === chatLevel; }) || chatLevels[0] || null;
  }

  function renderChatLevel() {
    var select = $("chat-level");
    var active = activeChatLevel();
    // With a single level there is nothing to choose.
    $("chat-level-row").hidden = chatLevels.length < 2;
    select.textContent = "";
    chatLevels.forEach(function (level) {
      var option = el("option", "", CHAT_LEVEL_LABELS[level.id] || level.id);
      option.value = level.id;
      select.appendChild(option);
    });
    if (active) select.value = active.id;
    $("chat-level-hint").textContent = active ? active.hint : "";
    select.title = active ? active.model : "";
  }

  function pickChatLevel(id) {
    chatLevel = id;
    try { localStorage.setItem(CHAT_LEVEL_KEY, id); } catch (e) {}
    renderChatLevel();
  }

  function chatIsCurrent(id, token) {
    return token === chatToken && !!current && current.id === id;
  }

  function chatBusy() {
    var pending = current && current.chat && current.chat.pending;
    return !!pending && pending.status === "running";
  }

  function updateChatForm() {
    $("chat-send").disabled = !modelReady || chatBusy() || !$("chat-input").value.trim();
  }

  function sizeChatInput() {
    var input = $("chat-input");
    input.style.height = "auto";
    if (input.scrollHeight) input.style.height = Math.min(input.scrollHeight, 180) + "px";
  }

  function chatBubble(role, text, message) {
    var bubble = el("div", "chat-msg " + role, text);
    var bits = [];
    if (message && CHAT_LEVEL_LABELS[message.level]) bits.push(CHAT_LEVEL_LABELS[message.level]);
    if (message && typeof message.cost_usd === "number") bits.push(money(message.cost_usd));
    if (bits.length) bubble.appendChild(el("span", "chat-meta", bits.join(" · ")));
    return bubble;
  }

  function showChatError(message, retry) {
    $("chat-error").textContent = message || "";
    $("chat-error").style.display = message ? "block" : "none";
    $("chat-retry").hidden = !retry;
    $("chat-retry").onclick = retry || null;
  }

  function applyChat(id, token, state) {
    if (!chatIsCurrent(id, token)) return;
    clearTimeout(chatTimer);
    current.chat = state;
    var messages = state.messages || [];
    var pending = state.pending;
    var running = !!pending && pending.status === "running";
    var log = $("chat-log");
    var wasHidden = log.hidden;
    // Follow the answer unless the reader scrolled up to an earlier one.
    var follow = wasHidden || log.scrollHeight - log.scrollTop - log.clientHeight < 60;
    log.hidden = !messages.length && !pending;
    log.setAttribute("aria-busy", running ? "true" : "false");
    $("chat-clear").hidden = log.hidden;
    $("chat-hint").textContent = state.has_source === false
      ? "This summary was saved without its source, so answers draw on the summary alone."
      : "Answers draw on the summary and the full original source.";

    var signature = JSON.stringify(messages);
    if (signature !== chatSignature) {
      chatSignature = signature;
      $("chat-messages").textContent = "";
      messages.forEach(function (message) {
        $("chat-messages").appendChild(chatBubble(message.role, message.content, message));
      });
      follow = true;
    }
    var host = $("chat-pending");
    host.textContent = "";
    if (pending) {
      host.appendChild(chatBubble("user", pending.question));
      if (running) host.appendChild(chatBubble(pending.draft ? "assistant" : "assistant waiting", pending.draft || "Thinking…"));
    }
    showChatError(pending && pending.status === "error" ? pending.error : "",
      pending && pending.status === "error" ? function () { sendChat(pending.question); } : null);
    if (follow) log.scrollTop = log.scrollHeight;
    updateChatForm();
    if (running) chatTimer = setTimeout(function () { pollChat(id, token); }, pending.draft ? 400 : 700);
  }

  function chatRequest(id, options) {
    return fetch("api/history/" + encodeURIComponent(id) + "/chat", options).then(function (r) {
      return r.json().then(function (data) {
        if (!r.ok) throw new Error((data && data.error) || r.statusText);
        return data;
      });
    });
  }

  function pollChat(id, token) {
    // Reopening the summary resumes the conversation.
    if (!chatIsCurrent(id, token) || $("result").hidden) return;
    chatRequest(id).then(function (state) {
      applyChat(id, token, state);
    }).catch(function (err) {
      if (!chatIsCurrent(id, token)) return;
      showChatError("Could not load the answer: " + err.message, function () {
        showChatError("");
        pollChat(id, token);
      });
    });
  }

  function sendChat(question) {
    if (!current || !current.id || !modelReady || chatBusy()) return false;
    var id = current.id;
    var token = ++chatToken;
    var before = current.chat || { messages: [], has_source: true };
    var active = activeChatLevel();
    var level = active ? active.id : chatLevel;
    var show = function (pending) {
      applyChat(id, token, { messages: before.messages, has_source: before.has_source, pending: pending });
    };
    show({ status: "running", question: question, level: level, draft: "" });
    clearTimeout(chatTimer);  // Nothing to poll for until the server accepts the question.
    $("chat-log").scrollTop = $("chat-log").scrollHeight;
    chatRequest(id, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ message: question, level: level })
    }).then(function (state) {
      applyChat(id, token, state);
    }).catch(function (err) {
      show({ status: "error", question: question, level: level, error: err.message });
    });
    return true;
  }

  function submitChat() {
    var question = $("chat-input").value.trim();
    if (!question || !sendChat(question)) return;
    $("chat-input").value = "";
    sizeChatInput();
    updateChatForm();
    $("chat-input").focus();
  }

  function clearChat() {
    if (!current || !current.id || !window.confirm("Clear this chat?")) return;
    var id = current.id;
    var hasSource = !current.chat || current.chat.has_source;
    var token = ++chatToken;
    clearTimeout(chatTimer);
    chatRequest(id, { method: "DELETE" }).then(function () {
      applyChat(id, token, { messages: [], pending: null, has_source: hasSource });
      if (!chatIsCurrent(id, token)) return;
      resetChatLevel(null);
      $("chat-input").focus();
    }).catch(function (err) {
      if (!chatIsCurrent(id, token)) return;
      applyChat(id, token, current.chat || { messages: [], pending: null, has_source: hasSource });
      showChatError("Could not clear the chat: " + err.message);
    });
  }

  function renderDraft(draft) {
    var sections = (draft && draft.sections) || [];
    if (!draft || (!draft.title && !sections.length)) {
      $("draft").hidden = true;
      return;
    }
    $("draft").hidden = false;
    $("draft-title").textContent = draft.title || "";
    renderSections($("draft-sections"), sections);
  }

  function beginRequest() {
    viewToken += 1;
    stopLoading();
    showError("");
    showError("", true);
    if (typeof AbortController === "function") {
      activeController = new AbortController();
    }
    return { token: viewToken, signal: activeController ? activeController.signal : undefined };
  }

  function openEntry(id) {
    var req = beginRequest();
    fetch("api/history/" + encodeURIComponent(id), { signal: req.signal }).then(function (r) {
      return r.json().then(function (data) {
        if (req.token !== viewToken) return;
        if (!r.ok) throw new Error(data.error || r.statusText);
        if (data.status === "processing") {
          openPending(data, req.token);
        } else if (data.status === "error") {
          openFailure(data);
        } else {
          renderResult(data);
        }
        closeSidebar();
      });
    }).catch(function (err) {
      if (req.token !== viewToken || (err && err.name === "AbortError")) return;
      stopLoading();
      showError(err.message, false, function () { openEntry(id); });
      setView("compose");
      closeSidebar();
    });
  }

  function openPending(data, token) {
    current = { id: data.id, title: data.title || "Processing…", status: "processing" };
    $("topbar-title").textContent = data.title || "Processing…";
    var elapsed = typeof data.elapsed === "number" && isFinite(data.elapsed) ? data.elapsed : 0;
    if (!elapsed && data.created_at) {
      var parsed = Date.parse(data.created_at);
      if (isFinite(parsed)) elapsed = Math.max(0, (Date.now() - parsed) / 1000);
    }
    startLoading(elapsed);
    if (data.genre && GENRE_LABELS[data.genre]) currentGenre = data.genre;
    if (data.stage) $("stage").textContent = data.stage;
    var reopen = function () { openEntry(data.id); };
    if (data.job_id) {
      pollJob({
        id: data.job_id,
        restart: function () { retryEntry(data.id); },
        reopen: reopen
      }, token);
    } else {
      showSummaryFailure("This summary is still processing, but its job id is missing.", null, reopen);
    }
    loadHistory(true);
  }

  function openFailure(data) {
    current = data;
    $("topbar-title").textContent = data.title || "Summary failed";
    var retry = data.can_retry ? function () { retryEntry(data.id); } : null;
    showError(data.error || "Summarization failed.", false, retry);
    setView("compose");
    loadHistory(true);
  }

  function deleteEntry(id) {
    if (!window.confirm("Delete this summary?")) return;
    fetch("api/history/" + encodeURIComponent(id), { method: "DELETE" }).then(function (r) {
      return r.json().then(function (data) {
        if (!r.ok) throw new Error(data.error || r.statusText);
        if (current && current.id === id) newSummary();
        loadHistory();
      });
    }).catch(function (err) { showError(err.message); });
  }

  function tickElapsed() {
    var seconds = Math.max(0, Math.round((Date.now() - startedAt) / 1000));
    var average = (currentGenre && timing.by_genre && timing.by_genre[currentGenre]) ||
      timing.average_seconds || DEFAULT_ESTIMATE_SECONDS;
    average = Math.max(15, average);
    var percent = Math.min(97, Math.round((seconds / average) * 100));
    $("progress-bar").style.width = percent + "%";
    var estimate = timing.samples ? "avg " + fmtSeconds(average) : "est. " + fmtSeconds(average);
    $("elapsed").textContent = fmtSeconds(seconds) + " · " + estimate +
      (seconds > average ? " · taking longer than usual" : "");
  }

  function startLoading(initialElapsedSeconds, title) {
    $("summarize").disabled = true;
    var offsetMs = typeof initialElapsedSeconds === "number" && isFinite(initialElapsedSeconds) && initialElapsedSeconds > 0
      ? initialElapsedSeconds * 1000 : 0;
    startedAt = Date.now() - offsetMs;
    currentGenre = null;
    $("loading-title").textContent = title || "Working on it";
    $("stage").textContent = "Identifying the article type…";
    $("cost").textContent = "";
    renderDraft(null);
    $("progress-bar").style.width = "0%";
    tickElapsed();
    setView("loading");
    clearInterval(elapsedTimer);
    elapsedTimer = setInterval(tickElapsed, 1000);
  }

  function stopLoading() {
    clearInterval(elapsedTimer);
    clearTimeout(pollTimer);
    elapsedTimer = pollTimer = null;
    if (activeController) {
      activeController.abort();
      activeController = null;
    }
    $("summarize").disabled = !modelReady;
  }

  function showSummaryFailure(message, previous, retry) {
    stopLoading();
    message = message || "Summarization failed.";
    if (previous) {
      renderResult(previous);
      showError(message, true, retry);
    } else {
      showError(message, false, retry);
      setView("compose");
      loadHistory();
    }
  }

  function pollJob(job, token) {
    if (token !== viewToken) return;
    var retry = function () {
      var elapsed = (Date.now() - startedAt) / 1000;
      var title = $("loading-title").textContent;
      var req = beginRequest();
      startLoading(elapsed, title);
      pollJob(job, req.token);
    };
    var signal = activeController ? activeController.signal : undefined;
    fetch("api/jobs/" + encodeURIComponent(job.id), { signal: signal }).then(function (r) {
      if (r.status === 404) retry = job.reopen || job.restart;
      return r.json().then(function (data) {
        if (token !== viewToken) return;
        if (!r.ok) throw new Error((data && data.error) || r.statusText);
        if (!data) throw new Error("The server did not return a summary status.");
        if (typeof data.elapsed === "number" && isFinite(data.elapsed) && data.elapsed >= 0) {
          startedAt = Date.now() - data.elapsed * 1000;
        }
        if (data.status === "running") {
          if (data.genre) currentGenre = data.genre;
          if (data.stage) {
            var label = data.genre && GENRE_LABELS[data.genre];
            $("stage").textContent = (label ? "Detected " + label + " · " : "") + data.stage;
          }
          if (typeof data.cost_usd === "number") $("cost").textContent = money(data.cost_usd) + " so far";
          renderDraft(data.draft);
          pollTimer = setTimeout(function () { pollJob(job, token); }, data.draft ? 400 : 800);
          return;
        }
        if (data.status === "error") {
          showSummaryFailure(data.error, job.previous, job.restart);
          return;
        }
        if (data.status !== "done" || !data.result) throw new Error("The server did not return a summary result.");
        stopLoading();
        if ($("text").value === job.submittedText) {
          $("text").value = "";
          updateCount();
        }
        renderResult(data.result);
        loadConfig();
      });
    }).catch(function (err) {
      if (token !== viewToken || (err && err.name === "AbortError")) return;
      showSummaryFailure(err.message, job.previous, retry);
    });
  }

  function summarize() {
    if ($("summarize").disabled) return;
    var text = $("text").value;
    showError("");
    if (!text.trim()) { showError("Paste an article first."); return; }
    startSummaryJob("api/summarize", { text: text });
  }

  function redoSummary(direction) {
    if ($("result").hidden || !current || !current.redo_options || !current.redo_options[direction]) return;
    var title = direction === "more" ? "Adding detail" : "Condensing the summary";
    startSummaryJob("api/history/" + encodeURIComponent(current.id) + "/redo",
      { direction: direction }, current, title);
  }

  function retryEntry(id) {
    startSummaryJob("api/history/" + encodeURIComponent(id) + "/retry", {});
  }

  async function startSummaryJob(path, payload, previous, title) {
    var restart = function () { startSummaryJob(path, payload, previous, title); };
    var req = beginRequest();
    startLoading(0, title);
    // A detail change inherits the saved tags, including a just-cleared default.
    if (previous && tagSavesInFlight) {
      await tagQueue;
      if (req.token !== viewToken) return;
    }
    fetch(path, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
      signal: req.signal
    }).then(function (r) {
      return r.json().then(function (data) {
        if (req.token !== viewToken) return;
        if (!r.ok) throw new Error((data && data.error) || r.statusText);
        if (!data || !data.job_id) throw new Error("The server did not return a summary job.");
        pollJob({ id: data.job_id, previous: previous, restart: restart, submittedText: payload.text }, req.token);
        loadHistory();
      });
    }).catch(function (err) {
      if (req.token !== viewToken || (err && err.name === "AbortError")) return;
      showSummaryFailure(err.message, previous, restart);
    });
  }

  function updateCount() {
    var n = words($("text").value);
    var text = n.toLocaleString() + (n === 1 ? " word" : " words");
    if (n >= 100) text += " · ~" + Math.max(1, Math.round(n / 230)) + " min read";
    $("count").textContent = text;
  }

  function newSummary() {
    viewToken += 1;
    stopLoading();
    current = null;
    $("text").value = "";
    updateCount();
    $("topbar-title").textContent = "New summary";
    showError("");
    setView("compose");
    loadHistory();
    closeSidebar();
    $("text").focus();
  }

  function copyText(text) {
    if (navigator.clipboard && typeof navigator.clipboard.writeText === "function") {
      return navigator.clipboard.writeText(text);
    }
    return new Promise(function (resolve, reject) {
      var area = document.createElement("textarea");
      area.value = text;
      area.setAttribute("readonly", "");
      area.style.position = "fixed";
      area.style.opacity = "0";
      document.body.appendChild(area);
      area.select();
      try {
        if (document.execCommand("copy")) resolve();
        else reject(new Error("Copy failed"));
      } catch (err) {
        reject(err);
      } finally {
        area.remove();
      }
    });
  }

  function slug(text) {
    return (text || "summary").toLowerCase().replace(/[^a-z0-9]+/g, "-").replace(/^-|-$/g, "").slice(0, 60) || "summary";
  }

  $("summarize").addEventListener("click", summarize);
  $("clear").addEventListener("click", function () {
    $("text").value = "";
    updateCount();
    showError("");
    $("text").focus();
  });
  $("new").addEventListener("click", newSummary);
  $("again").addEventListener("click", newSummary);
  $("more-detail").addEventListener("click", function () { redoSummary("more"); });
  $("less-detail").addEventListener("click", function () { redoSummary("less"); });
  $("menu").addEventListener("click", openSidebar);
  $("overlay").addEventListener("click", closeSidebar);
  $("history-search").addEventListener("input", renderHistoryList);
  $("filter-starred").addEventListener("click", function () {
    starredOnly = !starredOnly;
    renderHistoryList();
  });
  $("tag-input").addEventListener("keydown", function (event) {
    if (event.key === "Enter" && !event.isComposing) {
      event.preventDefault();
      commitTagInput();
    } else if (event.key === "Escape") {
      this.value = "";
      this.blur();
    }
  });
  $("tag-input").addEventListener("input", function (event) {
    var value = this.value;
    var cut = value.lastIndexOf(",");
    if (cut !== -1) {
      // A comma finishes the tags before it.
      if (addTags(value.slice(0, cut))) this.value = value.slice(cut + 1).replace(/^\s+/, "");
    } else if (event.inputType === "insertReplacementText" &&
               Array.prototype.some.call($("tag-suggestions").options, function (option) {
                 return option.value === value;
               })) {
      // Picking a suggestion adds it straight away.
      commitTagInput();
    }
  });
  $("tag-input").addEventListener("blur", function () {
    // Switching windows keeps the half-typed tag in the box for later.
    if (document.hasFocus()) commitTagInput();
  });
  $("star-btn").addEventListener("click", function () {
    if (!current || !current.id) return;
    toggleStar(current.id, !current.starred);
  });
  $("text").addEventListener("input", updateCount);
  $("text").addEventListener("keydown", function (event) {
    if ((event.ctrlKey || event.metaKey) && event.key === "Enter") summarize();
  });
  $("chat-form").addEventListener("submit", function (event) {
    event.preventDefault();
    submitChat();
  });
  $("chat-input").addEventListener("input", function () {
    sizeChatInput();
    updateChatForm();
  });
  $("chat-input").addEventListener("keydown", function (event) {
    if (event.key === "Enter" && !event.shiftKey && !event.isComposing) {
      event.preventDefault();
      submitChat();
    }
  });
  $("chat-clear").addEventListener("click", clearChat);
  $("chat-level").addEventListener("change", function () { pickChatLevel(this.value); });
  $("copy").addEventListener("click", function () {
    if (!current) return;
    copyText(current.markdown || "").then(function () {
      $("copy").textContent = "Copied";
      setTimeout(function () { $("copy").textContent = "Copy summary"; }, 1400);
    }).catch(function () {
      $("copy").textContent = "Copy failed";
      setTimeout(function () { $("copy").textContent = "Copy summary"; }, 1800);
    });
  });
  $("download").addEventListener("click", function () {
    if (!current) return;
    var blob = new Blob([current.markdown || ""], { type: "text/markdown;charset=utf-8" });
    var link = document.createElement("a");
    link.href = URL.createObjectURL(blob);
    link.download = slug(current.summary && current.summary.title) + ".md";
    document.body.appendChild(link);
    link.click();
    link.remove();
    setTimeout(function () { URL.revokeObjectURL(link.href); }, 1000);
  });

  loadConfig();
  loadHistory();
  setInterval(function () { loadHistory(); }, 5000);
  updateCount();
  setView("compose");
})();
</script>
</body>
</html>
"""


TYPES_TEMPLATE = r"""<!doctype html>
<html lang="en">
<head>
<base href="__BASE_HREF__">
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Supported summary types · Wisdom Extractor</title>
<link rel="icon" type="image/svg+xml" href="favicon.svg">
<link rel="apple-touch-icon" href="apple-touch-icon.png">
<script>
(function(){try{var p=localStorage.getItem("wisdom-theme")||"system",v={system:1,paper:1,obsidian:1,midnight:1,forest:1,sandstone:1};if(!v[p])p="system";var t=p==="system"?(matchMedia("(prefers-color-scheme: dark)").matches?"obsidian":"paper"):p;document.documentElement.dataset.themePref=p;document.documentElement.dataset.theme=t;}catch(e){}})();
</script>
<link rel="stylesheet" href="theme.css">
<style>
  a { color: inherit; }
  .page { max-width: 1180px; margin: 0 auto; padding: 38px 24px 76px; }
  .hero { max-width: 720px; margin-bottom: 34px; }
  .hero h2 {
    margin: 0 0 12px;
    font-size: clamp(30px, 4vw, 44px); font-weight: 700; line-height: 1.1;
    letter-spacing: -.035em; color: var(--ink);
  }
  .hero p { margin: 0; color: var(--ink-soft); font-size: 16px; line-height: 1.65; }

  .grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(310px, 1fr)); gap: 18px; }
  .type-card {
    background: var(--surface); border: 1px solid var(--border); border-radius: 18px;
    padding: 22px; box-shadow: var(--shadow), inset 0 1px 0 var(--surface-highlight);
    display: flex; flex-direction: column;
    transition: transform .18s ease, border-color .18s ease, box-shadow .18s ease;
  }
  .type-card:hover { transform: translateY(-2px); border-color: var(--border-strong); }
  .type-top { display: flex; justify-content: space-between; align-items: center; margin-bottom: 12px; }
  .type-index {
    font: 650 11.5px/1 var(--font-mono); letter-spacing: .04em;
    padding: 4px 8px; border-radius: 7px;
    background: var(--accent-soft); color: var(--accent-text);
  }
  .type-key {
    font: 500 11px/1 var(--font-mono); letter-spacing: .04em;
    color: var(--muted);
  }
  .type-card h2 {
    margin: 0 0 8px; font-size: 21px; font-weight: 680; line-height: 1.2;
    letter-spacing: -.025em; color: var(--ink);
  }
  .blurb { margin: 0 0 10px; color: var(--ink-soft); font-size: 13.5px; line-height: 1.58; }
  .technique {
    margin: 0 0 14px; padding: 7px 10px; border-radius: 9px;
    background: var(--surface-2); border: 1px solid var(--border);
    color: var(--accent-text); font-size: 12.5px; font-weight: 600; line-height: 1.45;
  }
  .type-card h3 {
    margin: 12px 0 7px; font-size: 10.5px; font-weight: 700; letter-spacing: .12em;
    text-transform: uppercase; color: var(--muted);
  }
  .fields { margin: 0; padding-left: 17px; font-size: 13px; color: var(--ink-soft); line-height: 1.55; }
  .fields li { margin: 4px 0; }
  .fields strong { color: var(--ink); font-weight: 600; }
  .pills { display: flex; flex-wrap: wrap; gap: 6px; margin-top: 2px; }
  .pill {
    display: inline-block; padding: 4px 9px; border-radius: 999px;
    background: var(--surface-2); border: 1px solid var(--border);
    color: var(--ink-soft); font-size: 11.5px; font-weight: 550;
  }
  .note {
    margin-top: 32px; padding: 18px 20px; border-radius: 14px;
    border: 1px solid var(--accent-border); border-left: 3.5px solid var(--accent-text);
    background: var(--accent-soft);
    color: var(--ink-soft); font-size: 14px; line-height: 1.62;
  }
  @media (max-width: 640px) { .page { padding: 24px 16px 56px; } }
</style>
</head>
<body>
<header class="subpage-header">
  <div class="subpage-header-inner">
    <a class="brand" href="./">
      <div class="brand-mark" aria-hidden="true">__BRAND_MARK__</div>
      <div><h1 class="brand-name">Wisdom Extractor</h1><p class="brand-sub">Article summaries</p></div>
    </a>
    <nav class="subpage-nav" aria-label="Primary navigation">
      <a href="./">Summaries</a>
      <a href="types" class="active" aria-current="page">Types</a>
      <a href="extension">Extension</a>
      __NAV_SIGNOUT__
    </nav>
    <div class="subpage-right">
      <div data-theme-picker></div>
    </div>
  </div>
</header>

<div class="page">
  <section class="hero">
    <p class="eyebrow">Content-aware summarization</p>
    <h2>Every article gets the approach it deserves.</h2>
    <p>Before writing, the classifier reads the article and identifies its genre. The summarizer then uses the
    technique below that fits that genre — an argument map for opinion, an inverted pyramid for news, IMRaD for
    research, and so on. Quotes in the summary are checked against the source afterwards.</p>
  </section>

  <div class="grid">__CARDS__</div>

  <div class="note">
    The classifier also records the publication, author, date clues, and any publisher boilerplate it finds.
    Those details are passed to the summarizer so it can separate the author's voice from reported claims and skip the noise.
  </div>
</div>
<script src="theme.js"></script>
</body>
</html>
"""


def _types_page() -> str:
    blurbs = {
        "news_report": "Reporting with a clear lede and supporting facts. Keeps attribution and the order of importance.",
        "opinion": "Columns and analysis with a thesis. Maps claims, evidence, and counterpoints without treating opinion as fact.",
        "research": "Papers and studies. Follows the question, methods, results, and discussion.",
        "interview": "Q&A and transcripts. Summarizes each speaker's positions and where they agree or disagree.",
        "how_to": "Tutorials and guides. Captures the goal, prerequisites, and ordered steps.",
        "review": "Product, book, or media reviews. Separates the subject, verdict, strengths, and weaknesses.",
        "press_release": "Announcements. Records the news, key details, and claims attributed to the issuer.",
        "other": "Anything that does not fit the categories above. Produces a clear key-points summary.",
    }
    cards = []
    for index, (key, strategy) in enumerate(summarize_article.STRATEGIES.items(), 1):
        fields = "".join(
            f"<li><strong>{html.escape(name.replace('_', ' '))}</strong> — {html.escape(desc)}</li>"
            for name, desc in strategy.fields.items()
        )
        sections = "".join(
            f'<span class="pill">{html.escape(section)}</span>'
            for section in strategy.sections
        )
        cards.append(f"""
        <article class="type-card">
          <div class="type-top"><span class="type-index">{index:02d}</span><span class="type-key">{html.escape(key)}</span></div>
          <h2>{html.escape(strategy.label)}</h2>
          <p class="blurb">{html.escape(blurbs.get(key, ''))}</p>
          <p class="technique">{html.escape(strategy.technique)}</p>
          <h3>Looks for</h3>
          <ul class="fields">{fields}</ul>
          <h3>Sections</h3>
          <div class="pills">{sections}</div>
        </article>""")
    return TYPES_TEMPLATE.replace("__CARDS__", "".join(cards))


TYPES_PAGE = _types_page()


EXTENSION_TEMPLATE = r"""<!doctype html>
<html lang="en">
<head>
<base href="__BASE_HREF__">
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Chrome extension · Wisdom Extractor</title>
<link rel="icon" type="image/svg+xml" href="favicon.svg">
<link rel="apple-touch-icon" href="apple-touch-icon.png">
<script>
(function(){try{var p=localStorage.getItem("wisdom-theme")||"system",v={system:1,paper:1,obsidian:1,midnight:1,forest:1,sandstone:1};if(!v[p])p="system";var t=p==="system"?(matchMedia("(prefers-color-scheme: dark)").matches?"obsidian":"paper"):p;document.documentElement.dataset.themePref=p;document.documentElement.dataset.theme=t;}catch(e){}})();
</script>
<link rel="stylesheet" href="theme.css">
<style>
  a { color: var(--accent-text); }
  .page { max-width: 1020px; margin: 0 auto; padding: 38px 24px 76px; }
  .hero { max-width: 760px; margin-bottom: 34px; }
  .hero h2 {
    margin: 0 0 14px;
    font-size: clamp(32px, 4.5vw, 48px); font-weight: 700; line-height: 1.08;
    letter-spacing: -.035em; color: var(--ink);
  }
  .hero p { margin: 0 0 22px; max-width: 660px; color: var(--ink-soft); font-size: 16px; line-height: 1.65; }
  .download {
    padding: 13px 22px; border-radius: 12px; font-size: 14.5px;
  }
  .download small {
    font: 600 11px/1 var(--font-mono); padding: 3px 7px; border-radius: 999px;
    background: rgba(255, 255, 255, .18);
  }
  .origin { margin: 14px 0 0; font-size: 13px; color: var(--muted); }
  .origin code { font-size: 12px; }

  .panel { display: grid; grid-template-columns: minmax(0, 1.25fr) minmax(280px, .75fr); gap: 20px; align-items: start; }
  .card {
    background: var(--surface); border: 1px solid var(--border);
    border-radius: 20px; padding: 26px;
    box-shadow: var(--shadow), inset 0 1px 0 var(--surface-highlight);
  }
  .card h3 {
    margin: 0 0 18px; font-size: 20px; font-weight: 680; line-height: 1.25;
    letter-spacing: -.02em; color: var(--ink);
  }
  .steps { margin: 0; padding: 0; list-style: none; counter-reset: step; }
  .steps li {
    position: relative; counter-increment: step;
    margin: 0 0 18px; padding-left: 38px; color: var(--ink-soft); line-height: 1.6;
  }
  .steps li:last-child { margin-bottom: 0; }
  .steps li::before {
    content: counter(step);
    position: absolute; left: 0; top: 1px;
    width: 24px; height: 24px; border-radius: 8px;
    display: grid; place-items: center;
    background: var(--accent-soft); border: 1px solid var(--accent-border);
    color: var(--accent-text); font: 650 12px/1 var(--font-mono);
  }
  .steps strong { display: block; color: var(--ink); font-size: 14.5px; margin-bottom: 2px; }

  .side h3 { font-size: 19px; }
  .side ul { margin: 0; padding-left: 18px; color: var(--ink-soft); line-height: 1.6; }
  .side li { margin: 0 0 11px; }
  .side li:last-child { margin-bottom: 0; }
  .side strong { color: var(--ink); }
  .note {
    margin: 20px 0 0; padding: 15px 17px; border-radius: 12px;
    border: 1px solid var(--accent-border); border-left: 3.5px solid var(--accent-text);
    background: var(--accent-soft);
    color: var(--ink-soft); font-size: 13.5px; line-height: 1.58;
  }
  .fine { margin: 26px 0 0; color: var(--muted); font-size: 12.5px; line-height: 1.65; }
  .fine code { font-size: 11.5px; }
  @media (max-width: 760px) {
    .page { padding: 24px 16px 56px; }
    .panel { grid-template-columns: 1fr; }
    .card { padding: 20px; border-radius: 16px; }
  }
</style>
</head>
<body>
<header class="subpage-header">
  <div class="subpage-header-inner">
    <a class="brand" href="./">
      <div class="brand-mark" aria-hidden="true">__BRAND_MARK__</div>
      <div><h1 class="brand-name">Wisdom Extractor</h1><p class="brand-sub">Chrome extension</p></div>
    </a>
    <nav class="subpage-nav" aria-label="Primary navigation">
      <a href="./">Summaries</a>
      <a href="types">Types</a>
      <a href="extension" class="active" aria-current="page">Extension</a>
      __NAV_SIGNOUT__
    </nav>
    <div class="subpage-right">
      <div data-theme-picker></div>
    </div>
  </div>
</header>

<div class="page">
  <section class="hero">
    <p class="eyebrow">Read it in place</p>
    <h2>Summarize the page you're reading.</h2>
    <p>Click the toolbar icon on any article. The extension reads the active page, sends its text to your
    Wisdom Extractor server, and confirms the send with a small toast. You stay on the page — nothing redirects.
    On a YouTube video it sends the transcript, read in your browser, so the server never has to reach YouTube.</p>
    <a class="primary download" id="download" href="extension/download" download>
      <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M21 15v4a2 2 0 01-2 2H5a2 2 0 01-2-2v-4M7 10l5 5 5-5M12 15V3"/></svg>
      <span>Download extension</span>
      <small>.zip</small>
    </a>
    <p class="origin">This download is configured to send pages to
    <code id="server-origin">__SERVER_ORIGIN__</code>.</p>
  </section>

  <div class="panel">
    <section class="card">
      <h3>Install it</h3>
      <ol class="steps">
        <li><strong>Download the zip</strong> (<code>__ARCHIVE_NAME__</code>) using the button above, then unzip it.
        You should see a folder named <code>wisdom-extractor-chrome</code>.</li>
        <li><strong>Open Chrome's extension page</strong> at <code>chrome://extensions</code>.</li>
        <li><strong>Turn on Developer mode</strong> in the top-right corner.</li>
        <li><strong>Click Load unpacked</strong> and choose the <code>wisdom-extractor-chrome</code> folder.</li>
        <li><strong>Open the extension's options</strong>: on <code>chrome://extensions</code>, click
        <strong>Details</strong> on Wisdom Extractor, then <strong>Extension options</strong>. Check the server
        address (the one you use for the web UI, for example <code>https://orca.example.ts.net/wisdom</code>)
        and, if the server asks you to sign in, enter your username and password there.</li>
        <li><strong>Open an article</strong> and click the Wisdom Extractor icon. A toast confirms that the page
        was sent; the summary appears in the History sidebar when it is ready.</li>
      </ol>
    </section>

    <aside class="card side">
      <h3>What happens when you click</h3>
      <ul>
        <li>Reads the active tab only at the moment you click the icon.</li>
        <li>Sends the page text to <code id="server-origin-detail">__SERVER_ORIGIN__</code>.</li>
        <li>Shows a confirmation toast and a <strong>✓</strong> badge. It does not open a new tab or redirect.</li>
        <li>Shows the request as <strong>Processing</strong> in the web UI's history, then saves the finished summary there.</li>
      </ul>
      <div class="note">The web server must be running with an API key configured. On the server, start it with
      <code>python3 web_ui.py</code> (add <code>--host 0.0.0.0</code> and a username and password for network
      access), then open
      <a href="./">the summaries page</a>.</div>
    </aside>
  </div>

  <p class="fine">The extension lives in <code>chrome-extension/</code> in this project and has no build step.
  The zip served here is configured for the address you used to open this page; the source folder
  defaults to <code>http://127.0.0.1:8000</code>. To change the server address later, open
  <code>chrome://extensions</code>, click <strong>Details</strong> on Wisdom Extractor, then
  <strong>Extension options</strong> and enter the address (for example <code>http://orca:8000</code>, or
  <code>https://orca.example.ts.net/wisdom</code> when the app is served under a path).
  You can also edit <code>SERVER_ORIGIN</code> in <code>background.js</code> and the matching
  <code>host_permissions</code> in <code>manifest.json</code>, then reload the extension.</p>
</div>
<script src="theme.js"></script>
<script>
(function () {
  var requested = new URLSearchParams(window.location.search).get("origin");
  if (requested) return;
  // The server URL is the page's base (origin plus any path prefix, such as
  // https://host/wisdom), without the trailing slash.
  var origin = new URL(".", document.baseURI).href.replace(/\/$/, "");
  var link = document.getElementById("download");
  var label = document.getElementById("server-origin");
  var detail = document.getElementById("server-origin-detail");
  if (link) link.href = "extension/download?origin=" + encodeURIComponent(origin);
  if (label) label.textContent = origin;
  if (detail) detail.textContent = origin;
})();
</script>
</body>
</html>
"""


SIDEBAR_SIGNOUT = """<form class="signout-form" method="post" action="logout">
        <button class="nav-link" type="submit">
          <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M9 21H5a2 2 0 01-2-2V5a2 2 0 012-2h4M16 17l5-5-5-5M21 12H9"/></svg>
          <span>Sign out</span>
        </button>
      </form>"""
NAV_SIGNOUT = """<form class="signout-form" method="post" action="logout"><button type="submit">Sign out</button></form>"""

LOGIN_TEMPLATE = r"""<!doctype html>
<html lang="en">
<head>
<base href="__BASE_HREF__">
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Sign in · Wisdom Extractor</title>
<link rel="icon" type="image/svg+xml" href="favicon.svg">
<link rel="apple-touch-icon" href="apple-touch-icon.png">
<script>
(function(){try{var p=localStorage.getItem("wisdom-theme")||"system",v={system:1,paper:1,obsidian:1,midnight:1,forest:1,sandstone:1};if(!v[p])p="system";var t=p==="system"?(matchMedia("(prefers-color-scheme: dark)").matches?"obsidian":"paper"):p;document.documentElement.dataset.themePref=p;document.documentElement.dataset.theme=t;}catch(e){}})();
</script>
<link rel="stylesheet" href="theme.css">
<style>
  .login-page { min-height: 100vh; display: grid; place-items: center; padding: 24px; }
  .login-card {
    width: min(380px, 100%);
    background: var(--surface); border: 1px solid var(--border);
    border-radius: 20px; padding: 30px 28px;
    box-shadow: var(--shadow), inset 0 1px 0 var(--surface-highlight);
  }
  .login-brand { display: flex; align-items: center; gap: 12px; margin-bottom: 24px; }
  .login-brand h1 { margin: 0; font-size: 19px; letter-spacing: -.02em; color: var(--ink); }
  .login-brand p { margin: 2px 0 0; font-size: 13px; color: var(--muted); }
  .login-card label { display: block; margin: 0 0 6px; font-size: 13px; font-weight: 600; color: var(--ink-soft); }
  .login-card input {
    width: 100%; box-sizing: border-box; margin: 0 0 16px; padding: 10px 12px;
    font: inherit; font-size: 14.5px; color: var(--ink);
    background: var(--surface-2); border: 1px solid var(--border); border-radius: 10px;
  }
  .login-card input:focus { outline: none; border-color: var(--accent-border); box-shadow: 0 0 0 3px var(--ring); }
  .login-card .primary { width: 100%; justify-content: center; margin-top: 4px; }
  .login-error {
    margin: 0 0 18px; padding: 10px 12px; border-radius: 10px; font-size: 13.5px;
    background: var(--err-bg); border: 1px solid var(--err-border); color: var(--err-text);
  }
</style>
</head>
<body>
<main class="login-page">
  <form class="login-card" method="post" action="login">
    <div class="login-brand">
      <div class="brand-mark" aria-hidden="true">__BRAND_MARK__</div>
      <div><h1>Wisdom Extractor</h1><p>Sign in to continue</p></div>
    </div>
    __ERROR__
    <input type="hidden" name="next" value="__NEXT__">
    <label for="username">Username</label>
    <input id="username" name="username" type="text" autocomplete="username" autocapitalize="none"
           spellcheck="false" required autofocus>
    <label for="password">Password</label>
    <input id="password" name="password" type="password" autocomplete="current-password" required>
    <button class="primary" type="submit">Sign in</button>
  </form>
</main>
</body>
</html>
"""


def login_page(next_path: str = "", error: str = "") -> str:
    return (LOGIN_TEMPLATE
            .replace("__NEXT__", html.escape(next_path, quote=True))
            .replace("__ERROR__",
                     f'<p class="login-error" role="alert">{html.escape(error)}</p>' if error else ""))


def _safe_next(value: str | None) -> str:
    """A path inside the app to return to after sign-in, relative to the base path."""
    value = (value or "").strip()
    if (not LOGIN_NEXT_RE.fullmatch(value) or value.startswith("/") or "//" in value
            or ".." in value or value.startswith("login") or value.startswith("logout")):
        return ""
    return value


def extension_page(origin: str) -> str:
    return (EXTENSION_TEMPLATE
            .replace("__ARCHIVE_NAME__", EXTENSION_ARCHIVE_NAME)
            .replace("__SERVER_ORIGIN__", html.escape(origin)))


def _parse_host_hostname(host: str) -> str | None:
    if not host or any(ch.isspace() for ch in host) or "/" in host or "@" in host:
        return None
    try:
        parsed = urlsplit(f"http://{host}")
        parsed.port
    except ValueError:
        return None
    return parsed.hostname.lower() if parsed.hostname else None


def _is_loopback_address(addr: str) -> bool:
    try:
        return ip_address(addr.split("%", 1)[0]).is_loopback
    except ValueError:
        return addr.lower() == "localhost"


def _path_item_id(path: str, prefix: str) -> str | None:
    if not path.startswith(prefix):
        return None
    item_id = path[len(prefix):]
    return item_id if item_id and "/" not in item_id else None


def _path_history_action_id(path: str, action: str) -> str | None:
    suffix = f"/{action}"
    if not path.endswith(suffix):
        return None
    return _path_item_id(path.removesuffix(suffix), "/api/history/")


def _chat_state(entry: dict[str, Any]) -> dict[str, Any] | None:
    """The conversation as the page needs it, or None if the summary was just deleted."""
    state = chat.state(entry["id"])
    return None if state is None else {**state, "has_source": _saved_source(entry) is not None}


class Handler(BaseHTTPRequestHandler):
    server_version = "WisdomExtractorUI"
    client_factory = staticmethod(summarize_article.client_from_env)
    summarizer_status = staticmethod(summarize_article.summarizer_status)
    # Set by main() (or a test) on a subclass.
    base_path = "/"
    auth: Auth | None = None
    trust_proxy = False
    app_version = "development"
    deployed_at = "unavailable"

    def parse_request(self) -> bool:
        if not super().parse_request():
            return False
        # Accept the public path (/wisdom/api/...) and a proxy-stripped one (/api/...).
        self.path = _strip_base_path(self.path, self.base_path)
        return True

    # -- rendering ---------------------------------------------------------

    def _render(self, page: str) -> bytes:
        signed_in = self.auth is not None
        return (page
                .replace("__BASE_HREF__", html.escape(self.base_path, quote=True))
                .replace("__BRAND_MARK__", BRAND_MARK_SVG)
                .replace("__CHAT_MAX_CHARS__", str(chat.MAX_QUESTION_CHARS))
                .replace("__CHAT_LEVEL_LABELS__",
                         json.dumps({key: level.label for key, level in chat.LEVELS.items()}))
                .replace("__SIDEBAR_SIGNOUT__", SIDEBAR_SIGNOUT if signed_in else "")
                .replace("__NAV_SIGNOUT__", NAV_SIGNOUT if signed_in else "")
                .replace("__DEPLOYED_AT__", html.escape(self.deployed_at))
                .replace("__APP_VERSION__", html.escape(self.app_version))
                .encode("utf-8"))

    def _html(self, status: int, page: str, headers: dict[str, str] | None = None) -> None:
        self._send(status, self._render(page), "text/html; charset=utf-8", headers)

    def _redirect(self, target: str, headers: dict[str, str] | None = None) -> None:
        """303 to ``target``, a path relative to the base path."""
        self._send(303, b"", "text/plain; charset=utf-8",
                   {**(headers or {}), "Location": self.base_path + target})

    # -- authentication ----------------------------------------------------

    def _client_address(self) -> str:
        if self.trust_proxy:
            # The proxy appends the address it saw; earlier entries are client-supplied.
            forwarded = self.headers.get("X-Forwarded-For", "").split(",")[-1].strip()
            if forwarded:
                return forwarded
        return self.client_address[0]

    def _is_https(self) -> bool:
        if not self.trust_proxy:
            return False
        proto = self.headers.get("X-Forwarded-Proto", "").split(",", 1)[0].strip().lower()
        return proto == "https"

    def _session_cookie(self, token: str, max_age: int) -> str:
        path = self.base_path.rstrip("/") or "/"
        cookie = (f"{SESSION_COOKIE}={token}; Path={path}; Max-Age={max_age}; "
                  "HttpOnly; SameSite=Lax")
        return cookie + "; Secure" if self._is_https() else cookie

    def _cookie_token(self) -> str | None:
        raw = self.headers.get("Cookie")
        if not raw:
            return None
        try:
            jar = SimpleCookie(raw)
        except CookieError:
            return None
        morsel = jar.get(SESSION_COOKIE)
        return morsel.value if morsel else None

    def _authenticated(self) -> bool:
        if self.auth is None:
            return True
        header = self.headers.get("Authorization", "")
        if header[:7].lower() == "bearer " and self.auth.verify(header[7:].strip()):
            return True
        return self.auth.verify(self._cookie_token())

    def _require_auth(self, path: str) -> bool:
        """True when the request may proceed; otherwise answers it and returns False."""
        if self._authenticated():
            return True
        if self.command == "GET" and not path.startswith("/api/"):
            query = urlsplit(self.path).query
            target = _safe_next(path.lstrip("/") + ("?" + query if query else ""))
            self._redirect("login" + ("?next=" + quote(target, safe="") if target else ""))
        else:
            self._json(401, {"error": "Sign in to Wisdom Extractor first.", "sign_in_required": True})
        return False

    def _read_login_form(self) -> dict[str, str]:
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            length = -1
        if length < 0 or length > MAX_LOGIN_BODY_BYTES:
            raise ValueError("Invalid sign-in request.")
        fields = parse_qs(self.rfile.read(length).decode("utf-8"), keep_blank_values=True)
        return {key: values[0] for key, values in fields.items() if values}

    def _attempt_login(self, username: Any, password: Any) -> tuple[int, str]:
        """(status, error message); status 200 means the credentials are right."""
        assert self.auth is not None
        client = self._client_address()
        wait = self.auth.retry_after(client)
        if wait:
            minutes = max(1, math.ceil(wait / 60))
            return 429, f"Too many failed sign-ins. Try again in {minutes} minute{'s' if minutes > 1 else ''}."
        if (not isinstance(username, str) or not isinstance(password, str)
                or not self.auth.check(username, password)):
            self.auth.record_failure(client)
            return 401, "Wrong username or password."
        self.auth.clear_failures(client)
        return 200, ""

    def _handle_login_form(self) -> None:
        if self.auth is None:
            self._redirect("")
            return
        try:
            self._check_origin(allow_extension=False, require_json=False)
            if self.headers.get_content_type() != "application/x-www-form-urlencoded":
                raise ValueError("Invalid sign-in request.")
            form = self._read_login_form()
        except PermissionError as exc:
            self._json(403, {"error": str(exc)})
            return
        except (ValueError, UnicodeError):
            self._html(400, login_page(error="Invalid sign-in request."))
            return
        next_path = _safe_next(form.get("next"))
        status, error = self._attempt_login(form.get("username"), form.get("password"))
        if status != 200:
            self._html(status, login_page(next_path, error))
            return
        token, _expires = self.auth.issue()
        self._redirect(next_path, {"Set-Cookie": self._session_cookie(token, self.auth.ttl)})

    def _handle_api_login(self) -> None:
        """Sign-in for the Chrome extension: returns a bearer token."""
        if self.auth is None:
            self._json(200, {"token": None, "sign_in_required": False})
            return
        try:
            self._check_origin(allow_extension=True, require_json=True)
            payload = self._read_payload()
            if not isinstance(payload, dict):
                raise ValueError("Request body must be a JSON object.")
        except PermissionError as exc:
            self._json(403, {"error": str(exc)})
            return
        except (OverflowError, ValueError, UnicodeError):
            self._json(400, {"error": "Request body must be valid UTF-8 JSON."})
            return
        status, error = self._attempt_login(payload.get("username"), payload.get("password"))
        if status != 200:
            self._json(status, {"error": error})
            return
        token, expires = self.auth.issue()
        self._json(200, {
            "token": token,
            "expires_at": datetime.fromtimestamp(expires, timezone.utc).isoformat(timespec="seconds"),
        })

    def _handle_logout(self) -> None:
        try:
            self._check_origin(allow_extension=False, require_json=False)
        except PermissionError as exc:
            self._json(403, {"error": str(exc)})
            return
        if self.auth is None:
            self._redirect("")
            return
        self._redirect("login", {"Set-Cookie": self._session_cookie("", 0)})

    def _send(self, status: int, body: bytes, content_type: str,
              headers: dict[str, str] | None = None) -> None:
        headers = dict(headers or {})
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        for name, value in headers.items():
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(body)

    def _cors_headers(self) -> dict[str, str]:
        # The Chrome extension posts from a chrome-extension:// origin. Echo
        # only that origin so ordinary web pages cannot read API responses.
        origin = self.headers.get("Origin", "")
        if CHROME_EXTENSION_ORIGIN_RE.fullmatch(origin):
            return {"Access-Control-Allow-Origin": origin, "Vary": "Origin"}
        return {}

    def _json(self, status: int, data: Any) -> None:
        body = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self._send(status, body, "application/json; charset=utf-8", self._cors_headers())

    def _check_origin(self, *, allow_extension: bool, require_json: bool) -> tuple[str, str | None]:
        host = self.headers.get("Host", "").strip()
        origin = self.headers.get("Origin")
        hostname = _parse_host_hostname(host)
        if not host or hostname is None:
            raise PermissionError("Request must include a valid Host header.")
        if origin is not None:
            hosts = {host}
            if self.trust_proxy:
                forwarded = self.headers.get("X-Forwarded-Host", "").split(",", 1)[0].strip()
                if forwarded:
                    hosts.add(forwarded)
            same_origin = origin in {scheme + h for h in hosts for scheme in ("http://", "https://")}
            ext_origin = allow_extension and bool(CHROME_EXTENSION_ORIGIN_RE.fullmatch(origin))
            if not (same_origin or ext_origin):
                raise PermissionError("Cross-origin requests from this origin are not allowed.")
        if require_json and self.headers.get_content_type() != "application/json":
            raise PermissionError("Requests must use application/json.")
        if _is_loopback_address(self.server.server_address[0]):
            if hostname not in {"localhost", "127.0.0.1", "::1"}:
                raise PermissionError("Use localhost when the server is bound to localhost.")
        return host, origin

    def _request_origin(self) -> str:
        """The server URL the reader used (origin plus base path), so the
        downloaded extension can match it."""
        query = parse_qs(urlsplit(self.path).query)
        requested = _valid_server_url((query.get("origin") or [None])[0])
        if requested:
            return requested
        return self._host_origin() + self.base_path.rstrip("/")

    def _host_origin(self) -> str:

        forwarded_host = self.headers.get("X-Forwarded-Host", "").split(",", 1)[0].strip()
        host = forwarded_host or self.headers.get("Host", "").strip()
        if host == "0.0.0.0" or host.startswith("0.0.0.0:"):
            host = "127.0.0.1" + host[len("0.0.0.0"):]
        elif host == "[::]" or host.startswith("[::]:"):
            host = "[::1]" + host[4:]
        if host:
            proto = self.headers.get("X-Forwarded-Proto", "").split(",", 1)[0].strip().lower()
            if proto not in ("http", "https"):
                proto = "https" if self.headers.get("X-Forwarded-Ssl", "").lower() == "on" else "http"
            origin = _valid_origin(f"{proto}://{host}")
            if origin:
                return origin
        return DEFAULT_SERVER_ORIGIN

    def _config(self) -> dict[str, Any]:
        return {
            "summarizer": self.summarizer_status(),
            "chat_levels": chat.available_levels(),
            "timing": history.timing(),
            "history_count": len(_history_entries()),
        }

    def do_GET(self) -> None:  # noqa: N802 (http.server naming)
        path = self.path.split("?", 1)[0]
        # Public routes: the health check, the sign-in page, and its stylesheet.
        if path == "/healthz":
            self._json(200, {"status": "ok"})
            return
        if path == "/theme.css":
            self._send(200, THEME_CSS.encode("utf-8"), "text/css; charset=utf-8")
            return
        if path == "/theme.js":
            self._send(200, THEME_JS.encode("utf-8"), "application/javascript; charset=utf-8")
            return
        if path == "/favicon.svg":
            self._send(200, FAVICON_SVG.encode("utf-8"), "image/svg+xml; charset=utf-8")
            return
        if path == "/apple-touch-icon.png":
            icon_path = EXTENSION_DIR / "icons" / "icon128.png"
            if icon_path.is_file():
                self._send(200, icon_path.read_bytes(), "image/png")
            else:
                self._json(404, {"error": "Icon not found."})
            return
        if path == "/login":
            next_path = _safe_next((parse_qs(urlsplit(self.path).query).get("next") or [""])[0])
            if self._authenticated():
                self._redirect(next_path)
            else:
                self._html(200, login_page(next_path))
            return
        if not self._require_auth(path):
            return
        if path in ("/", "/index.html"):
            self._html(200, PAGE)
        elif path == "/api/config":
            self._json(200, self._config())
        elif path == "/types":
            self._html(200, TYPES_PAGE)
        elif path == "/extension":
            self._html(200, extension_page(self._request_origin()))
        elif path == "/extension/download":
            try:
                archive = extension_archive(self._request_origin())
            except FileNotFoundError:
                self._json(404, {"error": "The Chrome extension files are not available."})
            else:
                self._send(200, archive, "application/zip", {
                    "Content-Disposition":
                        f'attachment; filename="{EXTENSION_ARCHIVE_NAME}"',
                })
        elif path == "/api/history":
            try:
                wanted = history.normalize_tags(parse_qs(urlsplit(self.path).query).get("tag", []))
            except ValueError as exc:
                self._json(400, {"error": str(exc)})
                return
            entries = _history_entries()
            if wanted:
                entries = [entry for entry in entries
                           if set(wanted) <= set(entry.get("tags") or [])]
            self._json(200, {"entries": entries})
        elif (entry_id := _path_item_id(path, "/api/history/")) is not None:
            entry = _pending_entry(entry_id) or history.get(entry_id)
            if entry is None:
                self._json(404, {"error": "Summary not found."})
            else:
                entry["redo_options"] = _redo_options(entry)
                if (entry.get("status") or "done") == "done":
                    entry["chat"] = _chat_state(entry)
                source = entry.pop("source_payload", None)
                if entry.get("status") == "error":
                    entry["can_retry"] = bool(source)
                self._json(200, entry)
        elif (chat_id := _path_history_action_id(path, "chat")) is not None:
            entry = history.get(chat_id)
            state = _chat_state(entry) if entry else None
            if state is None:
                self._json(404, {"error": "Summary not found."})
            else:
                self._json(200, state)
        elif (job_id := _path_item_id(path, "/api/jobs/")) is not None:
            with _jobs_lock:
                job = _jobs.get(job_id)
            if job is None:
                self._json(404, {"error": "Job not found."})
                return
            self._json(200, job.snapshot())
        else:
            self._json(404, {"error": "Not found."})

    def do_OPTIONS(self) -> None:  # noqa: N802
        path = self.path.split("?", 1)[0]
        if not path.startswith("/api/"):
            self._json(404, {"error": "Not found."})
            return
        origin = self.headers.get("Origin", "")
        if not CHROME_EXTENSION_ORIGIN_RE.fullmatch(origin):
            self._json(403, {"error": "Origin not allowed."})
            return
        self.send_response(204)
        self.send_header("Access-Control-Allow-Origin", origin)
        self.send_header("Vary", "Origin")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, DELETE, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, Authorization")
        self.send_header("Access-Control-Max-Age", "600")
        if self.headers.get("Access-Control-Request-Private-Network") == "true":
            self.send_header("Access-Control-Allow-Private-Network", "true")
        self.end_headers()

    def do_DELETE(self) -> None:  # noqa: N802
        path = self.path.split("?", 1)[0]
        if not self._require_auth(path):
            return
        entry_id = _path_item_id(path, "/api/history/")
        if entry_id is not None:
            try:
                self._check_origin(allow_extension=True, require_json=False)
            except PermissionError as exc:
                self._json(403, {"error": str(exc)})
                return
            if history.delete(entry_id):
                chat.discard(entry_id)
                self._json(200, {"deleted": entry_id})
            else:
                self._json(404, {"error": "Summary not found."})
        elif (chat_id := _path_history_action_id(path, "chat")) is not None:
            try:
                self._check_origin(allow_extension=False, require_json=False)
            except PermissionError as exc:
                self._json(403, {"error": str(exc)})
                return
            if chat.clear(chat_id):
                self._json(200, {"cleared": chat_id})
            else:
                self._json(404, {"error": "Summary not found."})
        else:
            self._json(404, {"error": "Not found."})

    def _read_payload(self) -> Any:
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            length = -1
        if length < 0:
            raise ValueError("Invalid Content-Length.")
        if length > MAX_BODY_BYTES:
            raise OverflowError("Text is too large (limit 5 MB).")
        return json.loads(self.rfile.read(length).decode("utf-8"))

    def _redo_payload(self, entry_id: str, request: dict[str, Any]) -> dict[str, Any] | None:
        direction = request.get("direction")
        if direction not in ("more", "less"):
            raise ValueError("direction must be more or less.")
        entry = history.get(entry_id)
        if entry is None:
            self._json(404, {"error": "Summary not found."})
            return None
        source = _saved_source(entry)
        if not source:
            self._json(409, {"error": "Create a new summary from the original source to change its detail."})
            return None
        detail = _redo_options(entry).get(direction)
        if detail is None:
            self._json(409, {"error": "This summary is already at that detail limit."})
            return None
        return {**source, "detail": detail, "tags": entry["tags"]}

    def _retry_payload(self, entry_id: str) -> dict[str, Any] | None:
        entry = history.get(entry_id)
        if entry is None:
            self._json(404, {"error": "Summary not found."})
            return None
        source = _saved_source(entry)
        if entry.get("status") != "error" or not source:
            self._json(409, {"error": "Only failed summaries with a saved source can be retried."})
            return None
        payload = {**source, "detail": entry.get("detail") or "standard"}
        if not entry.get("tag_on_retry"):
            payload["tags"] = entry["tags"]
        return payload

    def _ask(self, entry_id: str, request: Any) -> None:
        """Start answering a question about a finished summary."""
        if not isinstance(request, dict):
            raise ValueError("Request body must be a JSON object.")
        question = chat.clean_question(request.get("message"))
        level = chat.clean_level(request.get("level"))
        if _pending_entry(entry_id) is not None:
            self._json(409, {"error": "Wait for the summary to finish before asking about it."})
            return
        entry = history.get(entry_id)
        if entry is None:
            self._json(404, {"error": "Summary not found."})
            return
        if (entry.get("status") or "done") != "done":
            self._json(409, {"error": "Only finished summaries can be discussed."})
            return
        try:
            client = self.client_factory(**chat.client_options(level))
            chat.start(entry, _saved_source(entry), question, client, _job_timeout(), level)
        except chat.ChatBusyError as exc:
            self._json(409, {"error": str(exc)})
            return
        state = _chat_state(entry)
        if state is None:
            self._json(404, {"error": "Summary not found."})
        else:
            self._json(202, state)

    def do_POST(self) -> None:  # noqa: N802
        path = self.path.split("?", 1)[0]
        if path == "/login":
            self._handle_login_form()
            return
        if path == "/api/login":
            self._handle_api_login()
            return
        if path == "/logout":
            self._handle_logout()
            return
        if not self._require_auth(path):
            return
        star_id = _path_history_action_id(path, "star")
        tags_id = _path_history_action_id(path, "tags")
        redo_id = _path_history_action_id(path, "redo")
        retry_id = _path_history_action_id(path, "retry")
        chat_id = _path_history_action_id(path, "chat")
        if not (star_id or tags_id or redo_id or retry_id or chat_id or path == "/api/summarize"):
            self._json(404, {"error": "Not found."})
            return
        try:
            if star_id is not None:
                self._check_origin(allow_extension=True, require_json=True)
                payload = self._read_payload()
                if not isinstance(payload, dict) or not isinstance(payload.get("starred"), bool):
                    raise ValueError("starred must be a boolean.")
                updated = history.set_starred(star_id, payload["starred"])
                if updated is None:
                    self._json(404, {"error": "Summary not found."})
                else:
                    self._json(200, updated)
                return
            if tags_id is not None:
                self._check_origin(allow_extension=True, require_json=True)
                payload = self._read_payload()
                if not isinstance(payload, dict) or "tags" not in payload:
                    raise ValueError("tags must be a list of strings.")
                if _pending_entry(tags_id) is not None:
                    self._json(409, {"error": "Wait for the summary to finish before tagging it."})
                    return
                updated = history.set_tags(tags_id, payload["tags"])
                if updated is None:
                    self._json(404, {"error": "Summary not found."})
                else:
                    self._json(200, updated)
                return
            if chat_id is not None:
                self._check_origin(allow_extension=False, require_json=True)
                self._ask(chat_id, self._read_payload())
                return
            if path == "/api/summarize":
                self._check_origin(allow_extension=True, require_json=True)
            elif redo_id is not None or retry_id is not None:
                self._check_origin(allow_extension=False, require_json=True)
            payload = self._read_payload()
            if not isinstance(payload, dict):
                raise ValueError("Request body must be a JSON object.")
            if redo_id is not None:
                payload = self._redo_payload(redo_id, payload)
                if payload is None:
                    return
            elif retry_id is not None:
                payload = self._retry_payload(retry_id)
                if payload is None:
                    return
            else:
                # Source metadata and regeneration settings come from the server.
                payload.pop("source", None)
                payload.pop("source_context", None)
                payload.pop("detail", None)
                if "youtube" in payload:
                    payload = prepare_youtube_payload(payload)
            if "tags" in payload:
                payload["tags"] = history.normalize_tags(payload["tags"])
            if not isinstance(payload.get("text"), str):
                raise ValueError("text must be a string.")
            if not payload["text"].strip():
                raise ValueError("Paste some text first.")
            if len(payload["text"]) > summarize_article.MAX_SOURCE_CHARS:
                kind = "Transcript" if _payload_source_type(payload) == "youtube" else "Article"
                raise ValueError(
                    f"{kind} is too long ({len(payload['text']):,} characters). "
                    f"The summarizer accepts up to {summarize_article.MAX_SOURCE_CHARS:,}."
                )
            for key in ("title", "url"):
                if key in payload and not isinstance(payload[key], str):
                    raise ValueError(f"{key} must be a string.")
            client = self.client_factory()
            job = SummaryJob(payload, client)
            with _jobs_lock:
                _prune_jobs()
                _jobs[job.id] = job
            threading.Thread(target=job.run, daemon=True).start()
            self._json(202, {"job_id": job.id})
        except OverflowError as exc:
            self._json(413, {"error": str(exc)})
        except (UnicodeError, json.JSONDecodeError):
            self._json(400, {"error": "Request body must be valid UTF-8 JSON."})
        except ValueError as exc:
            self._json(400, {"error": str(exc)})
        except PermissionError as exc:
            self._json(403, {"error": str(exc)})
        except summarize_article.SummarizerConfigError as exc:
            self._json(503, {"error": str(exc)})
        except summarize_article.SummarizerError as exc:
            self._json(502, {"error": str(exc)})
        except RuntimeError as exc:
            self._json(500, {"error": str(exc)})


def main(argv: Sequence[str] | None = None) -> int:
    summarize_article.load_dotenv()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", default="127.0.0.1", help="Interface to bind (default: 127.0.0.1)")
    parser.add_argument("--port", type=int, default=8000, help="Port to listen on (default: 8000)")
    parser.add_argument("--base-path", default=None,
                        help="URL path the app is served under, such as /wisdom/ "
                             "(default: WISDOM_BASE_PATH or /)")
    parser.add_argument("--no-auth", action="store_true",
                        help="Serve on a non-localhost address without a username and password")
    args = parser.parse_args(argv)
    try:
        base_path = normalize_base_path(
            args.base_path if args.base_path is not None else os.environ.get("WISDOM_BASE_PATH"))
        auth = auth_from_env()
    except ValueError as exc:
        parser.exit(2, f"{parser.prog}: error: {exc}\n")
    if auth is None and not args.no_auth and not _is_loopback_address(args.host):
        parser.exit(2, (
            f"{parser.prog}: error: refusing to serve on {args.host} without sign-in. "
            "Set WISDOM_USERNAME and WISDOM_PASSWORD, or pass --no-auth.\n"))
    handler = type("ConfiguredHandler", (Handler,), {
        "base_path": base_path,
        "auth": auth,
        "trust_proxy": _env_flag("WISDOM_TRUST_PROXY"),
    })
    try:
        server = ThreadingHTTPServer((args.host, args.port), handler)
    except OSError as exc:
        parser.exit(2, f"{parser.prog}: error: {exc}\n")
    handler.app_version = os.environ.get("WISDOM_APP_VERSION") or app_version.source_version(
        Path(__file__).resolve().parent)
    history_path = history.history_file()
    handler.deployed_at = app_version.deployed_at(
        handler.app_version, history_path.with_name(history_path.name + ".deployment"))
    print(f"Serving on http://{args.host}:{server.server_port}{base_path} (Ctrl+C to stop)")
    print(f"Sign-in required as {auth.username}." if auth else "Sign-in is off.")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
