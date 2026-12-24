"""Sign-in: one username and password, signed session tokens, and login throttling."""

from __future__ import annotations

import hashlib
import hmac
from ipaddress import IPv6Address, ip_address
import json
import math
import os
from pathlib import Path
import re
import secrets
import sys
import threading
import time

import history

SESSION_COOKIE = "wisdom_session"
SESSION_TTL_SECONDS = 30 * 24 * 3600
LOGIN_WINDOW_SECONDS = 15 * 60
LOGIN_MAX_FAILURES = 10
MAX_LOGIN_BODY_BYTES = 16 * 1024
LOGIN_NEXT_RE = re.compile(r"^[A-Za-z0-9_./?=&%-]{0,300}$")


def _throttle_key(client: str) -> str:
    """Count one IPv6 network as one client: a single host can use all its addresses."""
    try:
        address = ip_address(client.split("%", 1)[0])
    except ValueError:
        return client
    if isinstance(address, IPv6Address):
        if address.ipv4_mapped:
            return str(address.ipv4_mapped)
        return f"{address.exploded[:19]}::/64"
    return str(address)


class Auth:
    """A single username and password, with signed, expiring session tokens.

    Tokens are ``<expiry>.<nonce>.<signature>``. The signing key is derived
    from a persistent secret and the credentials, so changing the username or
    password signs every browser and extension out. Sessions survive restarts
    and image updates; only the nonces of signed-out ones are stored, in
    ``revoked_path``, until they would have expired.
    """

    def __init__(self, username: str, password: str, secret: bytes,
                 ttl: int = SESSION_TTL_SECONDS, revoked_path: Path | None = None) -> None:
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
        self._revoked_path = revoked_path
        self._revoked = self._load_revoked()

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
        expires, _, nonce = body.partition(".")
        try:
            if int(expires) <= (time.time() if now is None else now):
                return False
        except ValueError:
            return False
        with self._lock:
            return nonce not in self._revoked

    def revoke(self, token: str | None, now: float | None = None) -> None:
        """Sign one session out everywhere its token was copied to."""
        if not self.verify(token, now):
            return
        expires, nonce, _signature = token.split(".")
        now = time.time() if now is None else now
        with self._lock:
            self._revoked = {key: value for key, value in self._revoked.items() if value > now}
            self._revoked[nonce] = int(expires)
            self._save_revoked()

    def _load_revoked(self) -> dict[str, int]:
        if self._revoked_path is None:
            return {}
        try:
            data = json.loads(self._revoked_path.read_text(encoding="ascii"))
            return {str(key): int(value) for key, value in data.items()}
        except FileNotFoundError:
            return {}
        except (OSError, ValueError, TypeError, AttributeError) as exc:
            print(f"Warning: cannot read {self._revoked_path} ({exc}); "
                  "signed-out sessions may work again until they expire.", file=sys.stderr)
            return {}

    def _save_revoked(self) -> None:
        if self._revoked_path is None:
            return
        tmp = self._revoked_path.with_name(self._revoked_path.name + ".tmp")
        try:
            with os.fdopen(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600),
                           "w", encoding="ascii") as handle:
                json.dump(self._revoked, handle)
            os.replace(tmp, self._revoked_path)
        except OSError as exc:
            print(f"Warning: cannot save {self._revoked_path} ({exc}); "
                  "signed-out sessions may work again after a restart.", file=sys.stderr)

    def retry_after(self, client: str, now: float | None = None) -> int:
        """Seconds until ``client`` may try again, or 0 when it may sign in now."""
        now = time.time() if now is None else now
        client = _throttle_key(client)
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
        client = _throttle_key(client)
        with self._lock:
            self._failures.setdefault(client, []).append(time.time() if now is None else now)
            if len(self._failures) > 10_000:  # bound memory under a spray of addresses
                self._failures.pop(next(iter(self._failures)))

    def clear_failures(self, client: str) -> None:
        with self._lock:
            self._failures.pop(_throttle_key(client), None)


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
    return Auth(username, password, load_session_secret(),
                revoked_path=history.history_file().with_name("revoked-sessions.json"))


def safe_next(value: str | None) -> str:
    """A path inside the app to return to after sign-in, relative to the base path."""
    value = (value or "").strip()
    if (not LOGIN_NEXT_RE.fullmatch(value) or value.startswith("/") or "//" in value
            or ".." in value or value.startswith("login") or value.startswith("logout")):
        return ""
    return value
