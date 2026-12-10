"""Identify the running revision and record when it went live on this deployment."""

from datetime import datetime, timezone
import os
from pathlib import Path
import subprocess
from tempfile import NamedTemporaryFile


def source_version(root: Path) -> str:
    if not (root / ".git").exists():
        return "development"

    def git(*args: str) -> str:
        return subprocess.check_output(
            ["git", *args], cwd=root, text=True, stderr=subprocess.DEVNULL).strip()

    try:
        revision = git("rev-parse", "HEAD")
        if git("rev-parse", "--is-shallow-repository") == "true":
            return revision[:7]
        count = git("rev-list", "--count", revision)
        return f"{count}-{revision[:7]}"
    except (OSError, subprocess.CalledProcessError):
        return "development"


def deployed_at(version: str, marker: Path) -> str:
    """Keep the activation time across restarts until a different revision runs."""
    try:
        with marker.open(encoding="utf-8") as saved:
            if saved.read() == version:
                return _utc_label(os.fstat(saved.fileno()).st_mtime)
    except (OSError, UnicodeError):
        pass

    pending = None
    try:
        marker.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        with NamedTemporaryFile(dir=marker.parent, mode="w", encoding="utf-8", delete=False) as tmp:
            pending = Path(tmp.name)
            tmp.write(version)
        timestamp = pending.stat().st_mtime
        pending.replace(marker)
        return _utc_label(timestamp)
    except OSError:
        return "unavailable"
    finally:
        if pending is not None:
            pending.unlink(missing_ok=True)


def _utc_label(timestamp: float) -> str:
    return datetime.fromtimestamp(timestamp, timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")


if __name__ == "__main__":
    print(source_version(Path(__file__).resolve().parent))
