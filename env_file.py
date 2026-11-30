"""Load KEY=VALUE pairs from a local .env file."""

from __future__ import annotations

import os
from pathlib import Path


def load_dotenv(path: Path | None = None) -> Path | None:
    """Load KEY=VALUE pairs from a .env file into os.environ.

    Existing environment variables win, so a shell export still overrides the
    file. Without an explicit path, looks in the current directory first, then
    next to this module. Returns the file used, or None.
    """
    candidates = [path] if path is not None else [
        Path.cwd() / ".env",
        Path(__file__).resolve().parent / ".env",
    ]
    env_path = next((p for p in candidates if p.is_file()), None)
    if env_path is None:
        return None
    for raw in env_path.read_text(encoding="utf-8-sig").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export "):].lstrip()
        key, sep, value = line.partition("=")
        key = key.strip()
        if not sep or not key:
            continue
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        os.environ.setdefault(key, value)
    return env_path
