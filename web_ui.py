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
import gzip
import hashlib
from http.cookies import CookieError, SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import html
from ipaddress import ip_address
import json
import logging
import math
import os
from pathlib import Path
import re
import signal
import socket
import sys
import threading
import time
from typing import Any, Callable, Sequence
from urllib.parse import parse_qs, quote, urlsplit

import app_version
from auth import MAX_LOGIN_BODY_BYTES, SESSION_COOKIE, Auth, auth_from_env, safe_next
import chat
from extension_package import EXTENSION_ARCHIVE_NAME, extension_archive
import history
import jobs
import pages
from server_urls import (
    DEFAULT_SERVER_ORIGIN, is_loopback_address, normalize_base_path, parse_host_hostname,
    strip_base_path, valid_origin, valid_server_url,
)
import settings
import summarize_article
from values import repair_json

MAX_BODY_BYTES = 5 * 1024 * 1024
MIN_GZIP_BYTES = 1024
MIN_PASSWORD_LENGTH = 12
_log = logging.getLogger(__name__)
CHROME_EXTENSION_ORIGIN_RE = re.compile(r"^chrome-extension://[A-Za-z0-9_-]{1,128}$")


class ApiError(Exception):
    """A request that ends with this status and message."""

    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status


class Server(ThreadingHTTPServer):
    """Bounds what clients that open connections and stall can hold.

    Jobs are polled, so no request needs to stay open for long.
    """

    MAX_CONNECTIONS = 64
    MAX_CONNECTION_SECONDS = 120.0

    def __init__(self, *args: Any, **kwargs: Any):
        self._open: dict[socket.socket, float] = {}
        self._open_lock = threading.Lock()
        super().__init__(*args, **kwargs)

    def process_request(self, request: Any, client_address: Any) -> None:
        with self._open_lock:
            full = len(self._open) >= self.MAX_CONNECTIONS
            if not full:
                self._open[request] = time.monotonic()
        if full:
            self.shutdown_request(request)
            return
        super().process_request(request, client_address)

    def shutdown_request(self, request: Any) -> None:
        with self._open_lock:
            self._open.pop(request, None)
        super().shutdown_request(request)

    def service_actions(self) -> None:
        super().service_actions()
        cutoff = time.monotonic() - self.MAX_CONNECTION_SECONDS
        with self._open_lock:
            stale = [request for request, opened in self._open.items() if opened < cutoff]
        for request in stale:
            try:
                request.shutdown(socket.SHUT_RDWR)  # its thread then closes it
            except OSError:
                pass


def _env_flag(name: str) -> bool:
    return (os.environ.get(name) or "").strip().lower() in ("1", "true", "yes", "on")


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


def _entry_payload(entry_id: str, missing: str) -> tuple[dict[str, Any], dict[str, Any]]:
    """An entry and its saved source; ``missing`` explains what needs the source."""
    entry = history.get(entry_id)
    if entry is None:
        raise ApiError(404, "Summary not found.")
    source = history.saved_source(entry)
    if not source:
        raise ApiError(409, missing)
    return entry, source


def _chat_state(entry: dict[str, Any]) -> dict[str, Any] | None:
    """The conversation as the page needs it, or None if the summary was just deleted."""
    state = chat.state(entry["id"])
    return None if state is None else {**state, "has_source": history.saved_source(entry) is not None}


class Handler(BaseHTTPRequestHandler):
    server_version = "WisdomExtractorUI"
    client_factory = staticmethod(settings.client_from_env)
    summarizer_status = staticmethod(settings.summarizer_status)
    # Set by main() (or a test) on a subclass.
    base_path = "/"
    auth: Auth | None = None
    trust_proxy = False
    allowed_hosts: frozenset[str] = frozenset()
    timeout = 30  # seconds a client may stall while sending or receiving
    app_version = "development"
    deployed_at = "unavailable"

    def parse_request(self) -> bool:
        if not super().parse_request():
            return False
        # Accept the public path (/wisdom/api/...) and a proxy-stripped one (/api/...).
        self.path = strip_base_path(self.path, self.base_path)
        return True

    # -- rendering ---------------------------------------------------------

    def _render(self, page: str) -> bytes:
        signed_in = self.auth is not None
        return (page
                .replace("__BASE_HREF__", html.escape(self.base_path, quote=True))
                .replace("__BRAND_MARK__", pages.BRAND_MARK_SVG)
                .replace("__CHAT_MAX_CHARS__", str(chat.MAX_QUESTION_CHARS))
                .replace("__SIDEBAR_SIGNOUT__", pages.SIDEBAR_SIGNOUT if signed_in else "")
                .replace("__NAV_SIGNOUT__", pages.NAV_SIGNOUT if signed_in else "")
                .replace("__DEPLOYED_AT__", html.escape(self.deployed_at))
                .replace("__APP_VERSION__", html.escape(self.app_version))
                .encode("utf-8"))

    def _html(self, status: int, page: str, headers: dict[str, str] | None = None) -> None:
        self._send(status, self._render(page), "text/html; charset=utf-8",
                   {**(headers or {}), "Content-Security-Policy": pages.CONTENT_SECURITY_POLICY})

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

    def _bearer_token(self) -> str | None:
        header = self.headers.get("Authorization", "")
        return header[7:].strip() if header[:7].lower() == "bearer " else None

    def _authenticated(self) -> bool:
        if self.auth is None:
            return True
        return self.auth.verify(self._bearer_token()) or self.auth.verify(self._cookie_token())

    def _check_host(self) -> None:
        """With sign-in off, refuse names a hostile page could point at this server.

        A site can resolve its own name to this machine (DNS rebinding) and
        would then count as the same origin. It cannot do that with localhost,
        an IP address, or a name without a dot.
        """
        if self.auth is not None:
            return
        hostname = parse_host_hostname(self.headers.get("Host", "").strip())
        if hostname is None:
            raise PermissionError("Request must include a valid Host header.")
        if hostname in {"localhost", "127.0.0.1", "::1"} or hostname in self.allowed_hosts:
            return
        if is_loopback_address(self.server.server_address[0]):
            raise PermissionError("Use localhost when the server is bound to localhost, "
                                  "or add this name to WISDOM_ALLOWED_HOSTS.")
        if "." not in hostname and ":" not in hostname:
            return
        try:
            ip_address(hostname)
        except ValueError:
            raise PermissionError("Sign-in is off, so open the server by its IP address, "
                                  "or add this name to WISDOM_ALLOWED_HOSTS.") from None

    def _require_auth(self, path: str) -> bool:
        """True when the request may proceed; otherwise answers it and returns False."""
        if self._authenticated():
            return True
        if self.command == "GET" and not path.startswith("/api/"):
            query = urlsplit(self.path).query
            target = safe_next(path.lstrip("/") + ("?" + query if query else ""))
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
            self._check_origin(allow_extension=False)
            if self.headers.get_content_type() != "application/x-www-form-urlencoded":
                raise ValueError("Invalid sign-in request.")
            form = self._read_login_form()
        except PermissionError as exc:
            self._json(403, {"error": str(exc)})
            return
        except (ValueError, UnicodeError):
            self._html(400, pages.login_page(error="Invalid sign-in request."))
            return
        next_path = safe_next(form.get("next"))
        status, error = self._attempt_login(form.get("username"), form.get("password"))
        if status != 200:
            self._html(status, pages.login_page(next_path, error, form.get("username", "")))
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
            payload = self._read_payload(MAX_LOGIN_BODY_BYTES)
            if not isinstance(payload, dict):
                raise ValueError("Request body must be a JSON object.")
        except PermissionError as exc:
            self._json(403, {"error": str(exc)})
            return
        except (ValueError, UnicodeError):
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
            self._check_origin(allow_extension=False)
        except PermissionError as exc:
            self._json(403, {"error": str(exc)})
            return
        if self.auth is None:
            self._redirect("")
            return
        self.auth.revoke(self._cookie_token())
        self._redirect("login", {"Set-Cookie": self._session_cookie("", 0)})

    # -- responses ---------------------------------------------------------

    def _send(self, status: int, body: bytes, content_type: str,
              headers: dict[str, str] | None = None) -> None:
        headers = {"Cache-Control": "no-store", **(headers or {})}
        if (len(body) >= MIN_GZIP_BYTES and content_type.startswith(("text/", "application/j", "image/svg"))):
            headers["Vary"] = "Accept-Encoding"
            if re.search(r"\bgzip\b(?!\s*;\s*q=0(\.0*)?\s*(,|$))", self.headers.get("Accept-Encoding", "")):
                body = gzip.compress(body, 5)
                headers["Content-Encoding"] = "gzip"
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        # Not no-referrer: the sign-in form's Origin header would then be "null".
        self.send_header("Referrer-Policy", "same-origin")
        for name, value in headers.items():
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(body)

    def _send_cached(self, body: bytes, content_type: str, cache_control: str) -> None:
        """Send ``body``, or an empty 304 if the client already has it."""
        etag = f'W/"{hashlib.sha256(body).hexdigest()[:32]}"'
        headers = {"ETag": etag, "Cache-Control": cache_control}
        known = [value.strip() for value in self.headers.get("If-None-Match", "").split(",")]
        if etag in known or etag[2:] in known:
            self.send_response(304)
            for name, value in headers.items():
                self.send_header(name, value)
            self.end_headers()
            return
        self._send(200, body, content_type, headers)

    def _json(self, status: int, data: Any) -> None:
        self._send(status, json.dumps(data, ensure_ascii=False).encode("utf-8"),
                   "application/json; charset=utf-8")

    def _answer(self, handle: Callable[[], None]) -> None:
        """Run a request handler and turn its exceptions into JSON errors."""
        try:
            self._check_host()
            handle()
        except (ConnectionError, TimeoutError):
            self.close_connection = True  # the client went away
        except ApiError as exc:
            self._json(exc.status, {"error": str(exc)})
        except OverflowError as exc:
            self._json(413, {"error": str(exc)})
        except (UnicodeError, json.JSONDecodeError):
            self._json(400, {"error": "Request body must be valid UTF-8 JSON."})
        except ValueError as exc:
            self._json(400, {"error": str(exc)})
        except PermissionError as exc:
            self._json(403, {"error": str(exc)})
        except (jobs.TooManyJobsError, chat.TooManyChatsError) as exc:
            self._json(429, {"error": str(exc)})
        except (jobs.JobConflictError, chat.ChatBusyError) as exc:
            self._json(409, {"error": str(exc)})
        except summarize_article.SummarizerConfigError as exc:
            self._json(503, {"error": str(exc)})
        except (history.HistoryError, settings.SettingsError) as exc:
            self._json(500, {"error": str(exc)})
        except Exception:
            _log.exception("%s %s failed.", self.command, self.path.split("?", 1)[0])
            self._json(500, {"error": "Something went wrong on the server. Its log has the details."})

    # -- request checks ----------------------------------------------------

    def _check_origin(self, *, allow_extension: bool, require_json: bool = False) -> None:
        """Refuse changes requested by other sites."""
        host = self.headers.get("Host", "").strip()
        origin = self.headers.get("Origin")
        if parse_host_hostname(host) is None:
            raise PermissionError("Request must include a valid Host header.")
        if origin is not None:
            same_origin = origin in {
                scheme + name for name in self._own_hosts() for scheme in ("http://", "https://")}
            ext_origin = allow_extension and bool(CHROME_EXTENSION_ORIGIN_RE.fullmatch(origin))
            if not (same_origin or ext_origin):
                raise PermissionError("Cross-origin requests from this origin are not allowed.")
        if require_json and self.headers.get_content_type() != "application/json":
            raise PermissionError("Requests must use application/json.")

    def _own_hosts(self) -> set[str]:
        """The host names the reader used to reach this server."""
        hosts = {self.headers.get("Host", "").strip()}
        if self.trust_proxy:
            hosts.add(self.headers.get("X-Forwarded-Host", "").split(",", 1)[0].strip())
        return hosts - {""}

    def _request_origin(self) -> str:
        """The server URL the reader used (origin plus base path), so the
        downloaded extension can match it."""
        query = parse_qs(urlsplit(self.path).query)
        requested = valid_server_url((query.get("origin") or [None])[0])
        # Only this app's own page knows a better address than the headers do. A
        # link from elsewhere could name a server that collects what readers send.
        if requested and (urlsplit(requested).netloc in self._own_hosts()
                          or self.headers.get("Sec-Fetch-Site") == "same-origin"):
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
            origin = valid_origin(f"{proto}://{host}")
            if origin:
                return origin
        return DEFAULT_SERVER_ORIGIN

    def _query_values(self, name: str) -> list[str]:
        return parse_qs(urlsplit(self.path).query).get(name, [])

    def _read_payload(self, limit: int = MAX_BODY_BYTES) -> Any:
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            length = -1
        if length < 0:
            raise ValueError("Invalid Content-Length.")
        if length > limit:
            raise OverflowError("Text is too large (limit 5 MB)." if limit == MAX_BODY_BYTES
                                else "The request is too large.")
        return repair_json(json.loads(self.rfile.read(length).decode("utf-8")))

    # -- GET ---------------------------------------------------------------

    def do_GET(self) -> None:  # noqa: N802 (http.server naming)
        self._answer(self._get)

    def _get(self) -> None:
        path = self.path.split("?", 1)[0]
        # Public routes: the health check, the sign-in page, and static files.
        if path == "/healthz":
            self._json(200, {"status": "ok"})
        elif (asset := pages.STATIC_FILES.get(path)) is not None:
            self._send_cached(asset[1], asset[0], "no-cache")
        elif path == "/login":
            next_path = safe_next((self._query_values("next") or [""])[0])
            if self._authenticated():
                self._redirect(next_path)
            else:
                self._html(200, pages.login_page(next_path))
        elif self._require_auth(path):
            self._get_private(path)

    def _get_private(self, path: str) -> None:
        if path in ("/", "/index.html"):
            self._html(200, pages.INDEX_PAGE)
        elif path == "/types":
            self._html(200, pages.TYPES_PAGE)
        elif path == "/settings":
            self._html(200, pages.SETTINGS_PAGE)
        elif path == "/extension":
            self._html(200, pages.extension_page(self._request_origin()))
        elif path == "/extension/download":
            try:
                archive = extension_archive(self._request_origin())
            except FileNotFoundError:
                raise ApiError(404, "The Chrome extension files are not available.") from None
            self._send(200, archive, "application/zip", {
                "Content-Disposition": f'attachment; filename="{EXTENSION_ARCHIVE_NAME}"',
            })
        elif path == "/api/config":
            self._json(200, self._config())
        elif path == "/api/settings":
            self._json(200, self._settings_payload())
        elif path == "/api/settings/export-history":
            self._export_history()
        elif path == "/api/history":
            self._get_history()
        elif (entry_id := _path_item_id(path, "/api/history/")) is not None:
            self._get_entry(entry_id)
        elif (chat_id := _path_history_action_id(path, "chat")) is not None:
            entry = history.get(chat_id)
            state = _chat_state(entry) if entry else None
            if state is None:
                raise ApiError(404, "Summary not found.")
            self._json(200, state)
        elif (job_id := _path_item_id(path, "/api/jobs/")) is not None:
            job = jobs.get(job_id)
            if job is None:
                raise ApiError(404, "Job not found.")
            self._json(200, job.snapshot())
        else:
            raise ApiError(404, "Not found.")

    def _config(self) -> dict[str, Any]:
        return {
            "summarizer": self.summarizer_status(),
            "chat_levels": chat.available_levels(),
            "timing": history.timing(),
            "history_count": len(jobs.history_entries()),
            "history_limit": history.max_entries(),
            "max_jobs": jobs.max_jobs(),
            "defaults": {
                "template": settings.default_template(),
                "detail": settings.default_detail(),
                "chat_level": chat.default_level(),
            },
        }

    def _settings_payload(self) -> dict[str, Any]:
        entries = jobs.history_entries()
        saved_entries = [entry for entry in entries if entry.get("status") != "processing"]
        starred_count = sum(1 for entry in saved_entries if entry.get("starred"))
        data = settings.snapshot()
        data["status"] = {
            "summarizer": self.summarizer_status(),
            "chat_levels": chat.available_levels(),
            "jev_active": bool(settings.active_jev_api_key()),
            "history_count": len(saved_entries),
            "processing_count": len(entries) - len(saved_entries),
            "starred_count": starred_count,
            "tag_count": len(history.existing_tags()),
            "history_limit": history.max_entries(),
            "auth_enabled": self.auth is not None,
            "auth_username": self.auth.username if self.auth is not None else None,
            "base_path": self.base_path,
            "trust_proxy": self.trust_proxy,
            "app_version": self.app_version,
            "deployed_at": self.deployed_at,
        }
        return data

    def _export_history(self) -> None:
        body = json.dumps(history.export_entries(), ensure_ascii=False, indent=2).encode("utf-8")
        self._send(200, body, "application/json; charset=utf-8", {
            "Content-Disposition": 'attachment; filename="wisdom-extractor-history.json"',
        })

    def _get_history(self) -> None:
        wanted = set(history.normalize_tags(self._query_values("tag")))
        entries = [entry for entry in jobs.history_entries() if wanted <= set(entry.get("tags") or [])]
        body = json.dumps({"entries": entries}, ensure_ascii=False).encode("utf-8")
        self._send_cached(body, "application/json; charset=utf-8", "no-store")

    def _get_entry(self, entry_id: str) -> None:
        entry = jobs.pending_entry(entry_id) or history.get(entry_id)
        if entry is None:
            raise ApiError(404, "Summary not found.")
        entry["redo_options"] = jobs.redo_options(entry)
        if (entry.get("status") or "done") == "done":
            entry["chat"] = _chat_state(entry)
        if entry.get("status") == "error":
            entry["can_retry"] = history.saved_source(entry) is not None
        entry.pop("source_payload", None)
        entry.pop("classification", None)
        self._json(200, entry)

    # -- OPTIONS -----------------------------------------------------------

    def do_OPTIONS(self) -> None:  # noqa: N802
        """Refuse every preflight. The Chrome extension's host permission lets it
        reach this server without one; other extensions and sites have no such access."""
        self._answer(self._refuse_preflight)

    def _refuse_preflight(self) -> None:
        raise PermissionError("Cross-origin requests are not allowed.")

    # -- DELETE ------------------------------------------------------------

    def do_DELETE(self) -> None:  # noqa: N802
        self._answer(self._delete)

    def _delete(self) -> None:
        path = self.path.split("?", 1)[0]
        if not self._require_auth(path):
            return
        if (entry_id := _path_item_id(path, "/api/history/")) is not None:
            self._check_origin(allow_extension=True)
            if jobs.pending_entry(entry_id) is not None:
                raise ApiError(409, "Wait for the summary to finish before deleting it.")
            if not history.delete(entry_id):
                raise ApiError(404, "Summary not found.")
            chat.discard(entry_id)
            self._json(200, {"deleted": entry_id})
        elif (chat_id := _path_history_action_id(path, "chat")) is not None:
            self._check_origin(allow_extension=False)
            if not chat.clear(chat_id):
                raise ApiError(404, "Summary not found.")
            self._json(200, {"cleared": chat_id})
        else:
            raise ApiError(404, "Not found.")

    # -- POST --------------------------------------------------------------

    # Action on a history entry -> (method, whether the Chrome extension may use it).
    ENTRY_ACTIONS = {
        "star": ("_star", True),
        "tags": ("_tag", True),
        "chat": ("_ask", False),
        "redo": ("_redo", False),
        "retry": ("_retry", False),
    }

    def do_POST(self) -> None:  # noqa: N802
        self._answer(self._post)

    def _post(self) -> None:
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
        if path == "/api/summarize":
            self._summarize(self._read_action(allow_extension=True))
            return
        if path == "/api/settings":
            self._save_settings(self._read_action(allow_extension=False))
            return
        if path == "/api/settings/reset":
            self._reset_settings(self._read_action(allow_extension=False))
            return
        if path == "/api/settings/clear-history":
            self._clear_history(self._read_action(allow_extension=False))
            return
        if path == "/api/logout":
            self._read_action(allow_extension=True)
            if self.auth is not None:
                self.auth.revoke(self._bearer_token())
            self._json(200, {"signed_out": True})
            return
        for action, (method, allow_extension) in self.ENTRY_ACTIONS.items():
            if (entry_id := _path_history_action_id(path, action)) is not None:
                getattr(self, method)(entry_id, self._read_action(allow_extension=allow_extension))
                return
        raise ApiError(404, "Not found.")

    def _read_action(self, *, allow_extension: bool) -> dict[str, Any]:
        self._check_origin(allow_extension=allow_extension, require_json=True)
        payload = self._read_payload()
        if not isinstance(payload, dict):
            raise ValueError("Request body must be a JSON object.")
        return payload

    def _star(self, entry_id: str, request: dict[str, Any]) -> None:
        if not isinstance(request.get("starred"), bool):
            raise ValueError("starred must be a boolean.")
        updated = history.set_starred(entry_id, request["starred"])
        if updated is None:
            raise ApiError(404, "Summary not found.")
        self._json(200, updated)

    def _tag(self, entry_id: str, request: dict[str, Any]) -> None:
        if "tags" not in request:
            raise ValueError("tags must be a list of strings.")
        if jobs.pending_entry(entry_id) is not None:
            raise ApiError(409, "Wait for the summary to finish before tagging it.")
        updated = history.set_tags(entry_id, request["tags"])
        if updated is None:
            raise ApiError(404, "Summary not found.")
        self._json(200, updated)

    def _ask(self, entry_id: str, request: dict[str, Any]) -> None:
        """Start answering a question about a finished summary."""
        question = chat.clean_question(request.get("message"))
        level = chat.clean_level(request.get("level"))
        if jobs.pending_entry(entry_id) is not None:
            raise ApiError(409, "Wait for the summary to finish before asking about it.")
        entry = history.get(entry_id)
        if entry is None:
            raise ApiError(404, "Summary not found.")
        if (entry.get("status") or "done") != "done":
            raise ApiError(409, "Only finished summaries can be discussed.")
        client = self.client_factory(**chat.client_options(level))
        chat.start(entry, history.saved_source(entry), question, client, jobs.job_timeout(), level)
        state = _chat_state(entry)
        if state is None:
            raise ApiError(404, "Summary not found.")
        self._json(202, state)

    def _save_settings(self, request: dict[str, Any]) -> None:
        settings.update(request)
        self._json(200, self._settings_payload())

    def _reset_settings(self, _request: dict[str, Any]) -> None:
        settings.reset()
        self._json(200, self._settings_payload())

    def _clear_history(self, request: dict[str, Any]) -> None:
        scope = request.get("scope", "unstarred")
        if scope not in ("unstarred", "all"):
            raise ValueError("scope must be unstarred or all.")
        removed = history.clear(
            keep_starred=(scope == "unstarred"),
            exclude_ids=jobs.pending_ids(),
        )
        for entry_id in removed:
            chat.discard(entry_id)
        self._json(200, {
            "deleted": len(removed),
            "settings": self._settings_payload(),
        })

    def _summarize(self, request: dict[str, Any]) -> None:
        # Source metadata and regeneration settings come from the server.
        payload = {key: value for key, value in request.items()
                   if key not in ("source", "source_context", "detail", "classification")}
        if "template" in request and request.get("template") is not None:
            payload["template"] = jobs.clean_template(request.get("template"))
        else:
            payload["template"] = jobs.clean_template(settings.default_template())
        payload["detail"] = settings.default_detail()
        if "youtube" in payload:
            payload = jobs.prepare_youtube_payload(payload)
        self._start_job(payload)

    def _redo(self, entry_id: str, request: dict[str, Any]) -> None:
        """Write a new version from the saved source, with other detail or another template."""
        if ("direction" in request) == ("template" in request):
            raise ValueError("Send either direction or template.")
        direction = request.get("direction")
        if "direction" in request and direction not in ("more", "less"):
            raise ValueError("direction must be more or less.")
        template = jobs.clean_template(request.get("template"))
        entry, source = _entry_payload(
            entry_id, "Create a new summary from the original source to change its detail or template.")
        if (entry.get("status") or "done") != "done":
            raise ApiError(409, "Only finished summaries can be changed. Retry this one instead.")
        detail = entry.get("detail") or "standard"
        if direction:
            template = entry.get("template")
            detail = jobs.redo_options(entry).get(direction)
            if detail is None:
                raise ApiError(409, "This summary is already at that detail limit.")
        payload = {**source, "detail": detail, "tags": entry["tags"], "template": template}
        # Reuse the classifier's report, unless it is asked again after not knowing the type.
        report = entry.get("classification")
        if isinstance(report, dict) and (template or report.get("genre")):
            payload["classification"] = report
        self._start_job(payload)

    def _retry(self, entry_id: str, request: dict[str, Any]) -> None:
        """Run a failed summary again in place."""
        template = jobs.clean_template(request.get("template"))
        missing = "Only failed summaries with a saved source can be retried."
        entry, source = _entry_payload(entry_id, missing)
        if entry.get("status") != "error":
            raise ApiError(409, missing)
        payload = {**source, "detail": entry.get("detail") or "standard",
                   "template": template if "template" in request else entry.get("template")}
        if not entry.get("tag_on_retry"):
            payload["tags"] = entry["tags"]
        self._start_job(payload, history_id=entry_id)

    def _start_job(self, payload: dict[str, Any], history_id: str | None = None) -> None:
        if "tags" in payload:
            payload["tags"] = history.normalize_tags(payload["tags"])
        text = payload.get("text")
        if not isinstance(text, str):
            raise ValueError("text must be a string.")
        if not text.strip():
            raise ValueError("Paste some text first.")
        if len(text) > summarize_article.MAX_SOURCE_CHARS:
            kind = "Transcript" if jobs.payload_source_type(payload) == "youtube" else "Article"
            raise ValueError(
                f"{kind} is too long ({len(text):,} characters). "
                f"The summarizer accepts up to {summarize_article.MAX_SOURCE_CHARS:,}.")
        for key in ("title", "url"):
            if key in payload and not isinstance(payload[key], str):
                raise ValueError(f"{key} must be a string.")
        job = jobs.submit(payload, self.client_factory(), history_id)
        self._json(202, {"job_id": job.id, "history_id": job.history_id})


def _stop_on_sigterm() -> None:
    """Shut down as Ctrl+C does, so that running summaries are kept for a retry."""
    def interrupt(*_args: Any) -> None:
        raise KeyboardInterrupt

    if threading.current_thread() is threading.main_thread():
        signal.signal(signal.SIGTERM, interrupt)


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
    if auth is None and not args.no_auth and not is_loopback_address(args.host):
        parser.exit(2, (
            f"{parser.prog}: error: refusing to serve on {args.host} without sign-in. "
            "Set WISDOM_USERNAME and WISDOM_PASSWORD, or pass --no-auth.\n"))
    if auth is not None and len(os.environ.get("WISDOM_PASSWORD") or "") < MIN_PASSWORD_LENGTH:
        print(f"Warning: WISDOM_PASSWORD is shorter than {MIN_PASSWORD_LENGTH} characters. "
              "Use a long passphrase.", file=sys.stderr)
    trust_proxy = _env_flag("WISDOM_TRUST_PROXY")
    if auth is not None and not trust_proxy and not is_loopback_address(args.host):
        print("Warning: this server speaks plain HTTP, so others on the network can read the password. "
              "Put it behind an HTTPS proxy and set WISDOM_TRUST_PROXY=1.", file=sys.stderr)
    handler = type("ConfiguredHandler", (Handler,), {
        "base_path": base_path,
        "auth": auth,
        "trust_proxy": trust_proxy,
        "allowed_hosts": frozenset(
            name.strip().lower() for name in (os.environ.get("WISDOM_ALLOWED_HOSTS") or "").split(",")
            if name.strip()),
    })
    try:
        server = Server((args.host, args.port), handler)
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
        _stop_on_sigterm()
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        jobs.stop_all()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
