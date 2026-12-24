"""Package the Chrome extension as a zip configured for this server."""

from __future__ import annotations

import io
import json
from pathlib import Path
import re
import zipfile

from server_urls import DEFAULT_SERVER_ORIGIN, url_origin, valid_server_url

EXTENSION_DIR = Path(__file__).resolve().parent / "chrome-extension"
EXTENSION_ARCHIVE_NAME = "wisdom-extractor-chrome.zip"
EXTENSION_ARCHIVE_ROOT = "wisdom-extractor-chrome"


def extension_archive(origin: str | None = None) -> bytes:
    """Return the unpacked Chrome extension as a downloadable zip.

    The served copy is configured for ``origin`` (usually the address the
    reader used to reach the web UI, including any path prefix such as
    ``https://host/wisdom``), so a browser on another machine sends the page
    back to the same server.
    """
    if not EXTENSION_DIR.is_dir():
        raise FileNotFoundError("The chrome-extension directory is missing.")
    configured = valid_server_url(origin) or DEFAULT_SERVER_ORIGIN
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
                hosts = [f"{url_origin(configured)}/*"]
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
                source, replacements = re.subn(
                    r'const FALLBACK_ORIGIN = "[^"]*";',
                    lambda _match: f'const FALLBACK_ORIGIN = "{configured}";',
                    source,
                    count=1,
                )
                if replacements != 1:
                    raise RuntimeError("The extension's fallback origin constant is missing.")
                archive.writestr(name, source.encode("utf-8"))
            elif relative.as_posix() == "README.md":
                text = path.read_text(encoding="utf-8")
                if configured != DEFAULT_SERVER_ORIGIN:
                    text = text.replace(DEFAULT_SERVER_ORIGIN, configured)
                archive.writestr(name, text.encode("utf-8"))
            else:
                archive.write(path, name)
    return buffer.getvalue()
