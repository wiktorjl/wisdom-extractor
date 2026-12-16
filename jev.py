"""Choose a default history tag using TypeSafe's Jev Choice API."""

from __future__ import annotations

from contextlib import closing
import http.client
import json
import logging
import os
import threading
import time
from typing import Any

MAX_CHOICES = 255
TIMEOUT_SECONDS = 3.0
_log = logging.getLogger(__name__)


def api_key_from_env() -> str:
    return (os.environ.get("JEV_API_KEY", "").strip()
            or os.environ.get("TYPESAFE_API_KEY", "").strip())


def _choose(key: str, summary: dict[str, Any], tags: list[str], deadline: float) -> str | None:
    # For large libraries ask about all groups in one request, then choose
    # between their winners. A single Choice can contain at most 255 options.
    while len(tags) > 1:
        questions = {}
        for start in range(0, len(tags), MAX_CHOICES):
            name = "tag" if start == 0 else f"tag_{start}"
            questions[name] = {
                "type": "choice",
                "instructions": "Which tag best describes the main topic of this summary?",
                "criteria": dict.fromkeys(tags[start:start + MAX_CHOICES]),
            }
        body = json.dumps({"model": "jev-latest", "state": summary, "questions": questions})
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return None
        with closing(http.client.HTTPSConnection("api.typesafe.ai", timeout=remaining)) as conn:
            conn.request("POST", "/v1/systemone", body=body.encode("utf-8"), headers={
                "Authorization": f"Bearer {key}", "Content-Type": "application/json",
            })
            with conn.getresponse() as response:
                if response.status != 200:
                    _log.warning("Jev tagging failed (HTTP %d).", response.status)
                    return None
                answers = json.loads(response.read())["answers"]
        tags = []
        for name, question in questions.items():
            answer = answers[name]
            choice = answer["choice"]
            if answer["type"] != "choice" or choice not in question["criteria"]:
                _log.warning("Jev returned an invalid tag choice.")
                return None
            tags.append(choice)
    return tags[0] if tags else None


def choose_tag(key: str, summary: dict[str, Any], tags: list[str], *,
               deadline: float) -> str | None:
    """Bound the extra wait even if DNS or a socket stalls. Never edit history here."""
    if not key or not tags:
        return None
    if len(tags) == 1:
        return tags[0]
    deadline = min(deadline, time.monotonic() + TIMEOUT_SECONDS)
    selected = None

    def work() -> None:
        nonlocal selected
        try:
            selected = _choose(key, summary, tags, deadline)
        except Exception as exc:
            # Provider errors can include credentials or content. Log only the type.
            _log.warning("Jev tagging failed (%s).", type(exc).__name__)

    worker = threading.Thread(target=work, daemon=True)
    worker.start()
    worker.join(max(0, deadline - time.monotonic()))
    if worker.is_alive():
        _log.warning("Jev tagging timed out.")
        return None
    return selected
