"""Validate and normalize the server's own addresses and URL prefix."""

from __future__ import annotations

from ipaddress import ip_address
import re
from urllib.parse import urlsplit

DEFAULT_SERVER_ORIGIN = "http://127.0.0.1:8000"
EXTENSION_HOST_PATTERN = re.compile(r"^[A-Za-z0-9.\-:\[\]]+$")


def valid_origin(value: str | None) -> str | None:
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


def valid_server_url(value: str | None) -> str | None:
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
    origin = valid_origin(f"{parsed.scheme}://{parsed.netloc}")
    if origin is None:
        return None
    return origin + parsed.path.rstrip("/")


def url_origin(server_url: str) -> str:
    parsed = urlsplit(server_url)
    return f"{parsed.scheme}://{parsed.netloc}"


# The first path segment of a prefix must not be one of the app's own routes,
# so a request is unambiguous whether or not the proxy strips the prefix.
RESERVED_BASE_SEGMENTS = {"api", "healthz", "login", "logout", "types", "extension", "settings"}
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


def strip_base_path(request_path: str, base_path: str) -> str:
    """Remove the prefix from a request a proxy forwarded without stripping it."""
    prefix = base_path.rstrip("/")
    if not prefix:
        return request_path
    path, sep, query = request_path.partition("?")
    if path == prefix or path.startswith(prefix + "/"):
        path = path[len(prefix):] or "/"
    return path + sep + query


def parse_host_hostname(host: str) -> str | None:
    if not host or any(ch.isspace() for ch in host) or "/" in host or "@" in host:
        return None
    try:
        parsed = urlsplit(f"http://{host}")
        parsed.port
    except ValueError:
        return None
    return parsed.hostname.lower() if parsed.hostname else None


def is_loopback_address(addr: str) -> bool:
    try:
        return ip_address(addr.split("%", 1)[0]).is_loopback
    except ValueError:
        return addr.lower() == "localhost"
