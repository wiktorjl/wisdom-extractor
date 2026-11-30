"""Turn YouTube caption cues into summarizable text.

The server never contacts YouTube. YouTube blocks most datacenter IP ranges and
gates its caption endpoint behind proof-of-origin tokens, so a server on a VPS
cannot fetch transcripts reliably. Instead the Chrome extension reads the
captions in the user's own browser session and posts the cues here; this
module validates them and lays them out as lines of prose for the summarizer.
"""

from __future__ import annotations

import html
import math
import re
from typing import Any
from urllib.parse import parse_qs, urlsplit

MAX_CUES = 50_000
MAX_CUE_CHARS = 2_000
MAX_META_CHARS = 300

# A transcript line ends at a sentence end once it is this long, and is cut
# at the next cue boundary once it reaches the hard limit. Auto-generated
# captions often have no punctuation, so only the hard limit applies to them.
SOFT_LINE_CHARS = 280
HARD_LINE_CHARS = 700
# A pause this long between cues starts a new line.
PAUSE_MS = 4_000

_VIDEO_ID = re.compile(r"^[A-Za-z0-9_-]{11}$")
_YOUTUBE_HOSTS = {"youtube.com", "www.youtube.com", "m.youtube.com", "music.youtube.com"}
_PATH_PREFIXES = ("shorts", "live", "embed", "v")
# Cues that only describe sound: [Music], [Applause], (laughs), ♪ ♪.
_SOUND_ONLY = re.compile(r"^(?:\s*(?:\[[^\]]{1,40}\]|\([^)]{1,40}\)|[♪♫]+)\s*)+$")
# Sound tags that automatic captions put inside speech: "it [music] is".
_INLINE_SOUND = re.compile(
    r"\[(?:music|applause|laughter|laughs|laughing|cheering|cheers|inaudible|silence|"
    r"noise|foreign|sound|music playing|background music)\]",
    re.IGNORECASE,
)
_SENTENCE_END = re.compile(r"[.!?…][\"'”’)\]]*$")
_SPEAKER_CHANGE = re.compile(r"^(?:>>|-\s)")


class TranscriptError(ValueError):
    """The submitted transcript is missing or malformed."""


def video_id_from_url(url: str | None) -> str | None:
    """Return the 11-character video id of a YouTube video URL, else None."""
    if not isinstance(url, str) or not url.strip():
        return None
    try:
        parts = urlsplit(url.strip())
    except ValueError:
        return None
    if parts.scheme not in ("http", "https"):
        return None
    host = (parts.hostname or "").lower()
    path = [piece for piece in parts.path.split("/") if piece]
    candidate = None
    if host in ("youtu.be", "www.youtu.be"):
        candidate = path[0] if path else None
    elif host in _YOUTUBE_HOSTS:
        if path == ["watch"]:
            candidate = (parse_qs(parts.query).get("v") or [None])[0]
        elif len(path) >= 2 and path[0] in _PATH_PREFIXES:
            candidate = path[1]
    if candidate and _VIDEO_ID.match(candidate):
        return candidate
    return None


def _number(value: Any, name: str, index: int) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value < 0:
        raise TranscriptError(f"Cue {index + 1} has an invalid {name}.")
    return float(value)


def _meta(raw: dict[str, Any], key: str) -> str | None:
    value = raw.get(key)
    if value is None:
        return None
    if not isinstance(value, str):
        raise TranscriptError(f"youtube.{key} must be a string.")
    if key == "title":
        value = " ".join(value.splitlines()).strip()
    else:
        value = " ".join(value.split())
    value = value[:MAX_META_CHARS]
    return value or None


def source_title(payload: Any) -> str | None:
    """Return the title from a prepared or saved YouTube source payload."""
    if not isinstance(payload, dict):
        return None
    source = payload.get("source")
    if isinstance(source, dict) and source.get("type") == "youtube":
        title = payload.get("title")
        if isinstance(title, str):
            return _meta(payload, "title")
    return None


def apply_summary_title(result: dict[str, Any], title: str) -> None:
    """Use the video title in the summary and its Markdown export."""
    summary = result.get("summary")
    if isinstance(summary, dict):
        result["summary"] = {**summary, "title": title}
    markdown = result.get("markdown")
    if isinstance(markdown, str) and markdown.startswith("# "):
        _, newline, body = markdown.partition("\n")
        result["markdown"] = f"# {title}{newline}{body}"


def clean_cue_text(text: str) -> str:
    """Collapse whitespace and decode entities left in caption text."""
    text = html.unescape(text) if "&" in text else text
    text = _INLINE_SOUND.sub(" ", text)
    return " ".join(text.replace("\u200b", "").split())


def normalize_cues(raw_cues: Any) -> list[dict[str, Any]]:
    """Validate cues and return them sorted, cleaned, and without sound-only cues."""
    if not isinstance(raw_cues, list) or not raw_cues:
        raise TranscriptError("youtube.cues must be a non-empty list.")
    if len(raw_cues) > MAX_CUES:
        raise TranscriptError(f"The transcript has too many cues (limit {MAX_CUES:,}).")
    cues = []
    for index, cue in enumerate(raw_cues):
        if not isinstance(cue, dict):
            raise TranscriptError(f"Cue {index + 1} must be an object.")
        text = cue.get("text")
        if not isinstance(text, str):
            raise TranscriptError(f"Cue {index + 1} must have a text string.")
        if len(text) > MAX_CUE_CHARS:
            raise TranscriptError(f"Cue {index + 1} is longer than {MAX_CUE_CHARS:,} characters.")
        start = _number(cue.get("start_ms", 0), "start_ms", index)
        duration = _number(cue.get("duration_ms", 0), "duration_ms", index)
        text = clean_cue_text(text)
        if not text or _SOUND_ONLY.match(text):
            continue
        cues.append({"start_ms": start, "duration_ms": duration, "text": text})
    if not cues:
        raise TranscriptError("The transcript has no spoken text.")
    cues.sort(key=lambda cue: cue["start_ms"])
    return cues


def transcript_text(cues: list[dict[str, Any]]) -> str:
    """Join cues into lines of roughly a few sentences each.

    Lines break at speaker changes (">>"), at long pauses, at sentence ends once
    a line is long enough, and at a hard length limit for unpunctuated text.
    """
    lines: list[str] = []
    current: list[str] = []
    length = 0
    previous_end: float | None = None

    def flush() -> None:
        nonlocal current, length
        if current:
            lines.append(" ".join(current))
        current, length = [], 0

    for cue in cues:
        text = cue["text"]
        speaker_change = bool(_SPEAKER_CHANGE.match(text))
        if speaker_change:
            text = _SPEAKER_CHANGE.sub("", text).strip()
            if not text:
                continue
        paused = previous_end is not None and cue["start_ms"] - previous_end >= PAUSE_MS
        if current and (speaker_change or paused or length >= HARD_LINE_CHARS):
            flush()
        current.append(text)
        length += len(text) + 1
        previous_end = cue["start_ms"] + cue["duration_ms"]
        if length >= SOFT_LINE_CHARS and _SENTENCE_END.search(text):
            flush()
    flush()
    return "\n".join(lines)


def _format_duration(seconds: float) -> str:
    seconds = int(seconds)
    hours, rest = divmod(seconds, 3600)
    minutes, secs = divmod(rest, 60)
    return f"{hours}:{minutes:02d}:{secs:02d}" if hours else f"{minutes}:{secs:02d}"


def build_source(raw: Any) -> dict[str, Any]:
    """Validate a `youtube` request object and build the text to summarize.

    Returns ``text`` (the transcript), ``title``, ``url``, ``context`` (a note
    for the classifier describing where the text came from), and ``meta``.
    """
    if not isinstance(raw, dict):
        raise TranscriptError("youtube must be an object.")
    video_id = raw.get("video_id")
    if not isinstance(video_id, str) or not _VIDEO_ID.match(video_id):
        raise TranscriptError("youtube.video_id must be an 11-character YouTube video id.")
    kind = raw.get("caption_kind")
    if kind not in (None, "manual", "asr"):
        raise TranscriptError('youtube.caption_kind must be "manual" or "asr".')
    language = _meta(raw, "language")
    if language and not re.fullmatch(r"[A-Za-z]{2,3}(?:[-_][A-Za-z0-9]{1,8})*", language):
        raise TranscriptError("youtube.language must be a language code.")
    title = _meta(raw, "title")
    channel = _meta(raw, "channel")
    published = _meta(raw, "published")
    duration = raw.get("duration_seconds")
    if duration is not None:
        if isinstance(duration, bool) or not isinstance(duration, (int, float)) \
                or not math.isfinite(duration) or duration < 0:
            raise TranscriptError("youtube.duration_seconds must be a non-negative number.")
        duration = float(duration)

    cues = normalize_cues(raw.get("cues"))
    text = transcript_text(cues)

    details = [f'Source: transcript of the YouTube video "{title}"' if title
               else "Source: transcript of a YouTube video"]
    if channel:
        details.append(f"channel (publisher): {channel}")
    if published:
        details.append(f"published: {published}")
    if duration:
        details.append(f"length: {_format_duration(duration)}")
    if language:
        details.append(f"caption language: {language}")
    context = "; ".join(details) + "."
    if kind == "asr":
        context += (" The captions were generated automatically by speech recognition, so they may "
                    "lack punctuation and capitalization and may misspell names; speaker names are "
                    "usually not marked.")
    context += " Line breaks mark pauses or speaker changes, not paragraphs written by the author."

    return {
        "text": text,
        "title": title,
        "url": f"https://www.youtube.com/watch?v={video_id}",
        "context": context,
        "meta": {
            "type": "youtube",
            "video_id": video_id,
            "channel": channel,
            "language": language,
            "caption_kind": kind,
            "duration_seconds": duration,
            "cues": len(cues),
        },
    }
