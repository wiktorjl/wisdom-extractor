"""Persist user-controlled settings beside history.json.

Every setting in ``settings.json`` is optional: an omitted or ``null`` value
falls back to the corresponding environment variable and then the built-in
default. API keys saved here are stored with ``0600`` permissions and are never
returned to API callers.
"""

from __future__ import annotations

import json
import logging
import math
import os
from pathlib import Path
import tempfile
import threading
from typing import Any

import history
import jev
import summarize_article

DEFAULT_TEMPLATE = "auto"
DEFAULT_DETAIL = "standard"
DEFAULT_CHAT_LEVEL = "fast"
DEFAULT_CHAT_CONTEXT_MESSAGES = 20
DEFAULT_HISTORY_LIMIT = 100
DEFAULT_MAX_JOBS = 8
DEFAULT_JOB_TIMEOUT = 480.0

CHAT_LEVEL_KEYS = ("fast", "balanced", "smart")
REASONING_CHOICES = ("default", *summarize_article.REASONING_EFFORTS)

MIN_HISTORY_LIMIT = 10
MAX_HISTORY_LIMIT = 1000
MIN_MAX_JOBS = 1
MAX_MAX_JOBS = 32
MIN_CHAT_CONTEXT = 2
MAX_CHAT_CONTEXT = 100
MIN_TIMEOUT = 5.0
MAX_TIMEOUT = 600.0
MIN_RETRIES = 0
MAX_RETRIES = 5
MIN_DEADLINE = 30.0
MAX_DEADLINE = 3600.0
MIN_JOB_TIMEOUT = 30.0
MAX_JOB_TIMEOUT = 3600.0

SECRET_KEYS = frozenset({"summarizer_api_key", "jev_api_key"})
PUBLIC_KEYS = (
    "summarizer_base_url",
    "summarizer_model",
    "summarizer_reasoning",
    "default_template",
    "default_detail",
    "default_chat_level",
    "chat_model_fast",
    "chat_model_balanced",
    "chat_model_smart",
    "chat_context_messages",
    "auto_tag_enabled",
    "history_limit",
    "max_jobs",
    "summarizer_timeout",
    "summarizer_retries",
    "summarizer_deadline",
    "summarizer_job_timeout",
)
ALL_KEYS = frozenset(PUBLIC_KEYS) | SECRET_KEYS

_lock = threading.Lock()
_cache_lock = threading.Lock()
_cache: tuple[tuple[Any, ...], dict[str, Any]] | None = None
_log = logging.getLogger(__name__)


class SettingsError(RuntimeError):
    """The settings file could not be read or written."""


def settings_file() -> Path:
    override = os.environ.get("WISDOM_EXTRACTOR_SETTINGS")
    if override:
        return Path(override)
    return history.history_file().with_name("settings.json")


def _invalidate_cache() -> None:
    global _cache
    with _cache_lock:
        _cache = None


def _parse(raw: bytes) -> dict[str, Any]:
    data = json.loads(raw.decode("utf-8"))
    if not isinstance(data, dict):
        raise ValueError("the settings file is not a JSON object")
    return {key: value for key, value in data.items() if key in ALL_KEYS}


def _read() -> dict[str, Any]:
    path = settings_file()
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        return {}
    except OSError as exc:
        raise SettingsError(f"The settings file cannot be read ({exc.strerror or exc}).") from exc
    try:
        return _parse(raw)
    except ValueError as exc:
        _log.warning("Ignoring damaged settings file %s (%s).", path, exc)
        return {}


def load() -> dict[str, Any]:
    """Read saved overrides, stat-cached across calls."""
    global _cache
    path = settings_file()

    def key(info: os.stat_result) -> tuple[Any, ...]:
        return (str(path), info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)

    with _cache_lock:
        try:
            if _cache is not None and _cache[0] == key(os.stat(path)):
                return dict(_cache[1])
            with open(path, "rb") as handle:
                current = key(os.fstat(handle.fileno()))
                data = _parse(handle.read())
        except FileNotFoundError:
            _cache = None
            return {}
        except OSError as exc:
            _log.warning("Could not read settings file %s (%s).", path, exc)
            return {}
        except ValueError as exc:
            _log.warning("Ignoring damaged settings file %s (%s).", path, exc)
            _cache = None
            return {}
        else:
            _cache = (current, data)
            return dict(data)


def _write(data: dict[str, Any]) -> None:
    path = settings_file()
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
            if os.name == "posix":
                os.chmod(tmp.name, 0o600)
            with tmp:
                json.dump(data, tmp, ensure_ascii=False, indent=2)
                tmp.write("\n")
                tmp.flush()
                os.fsync(tmp.fileno())
            os.replace(tmp.name, path)
        finally:
            Path(tmp.name).unlink(missing_ok=True)
    except (OSError, ValueError) as exc:
        _log.error("Could not save settings (%s).", type(exc).__name__)
        reason = getattr(exc, "strerror", None) or exc
        raise SettingsError(f"Settings could not be saved ({reason}).") from exc
    _invalidate_cache()


def _clean_optional_token(value: Any, label: str, max_len: int = 200) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError(f"{label} must be a string.")
    cleaned = value.strip()
    if not cleaned:
        return None
    if len(cleaned) > max_len:
        raise ValueError(f"{label} is too long (at most {max_len} characters).")
    if any(ord(ch) < 33 or ord(ch) > 126 for ch in cleaned):
        raise ValueError(f"Invalid {label}: remove spaces and control characters.")
    return cleaned


def _clean_optional_base_url(value: Any) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError("API base URL must be a string.")
    cleaned = value.strip()
    if not cleaned:
        return None
    if len(cleaned) > 500:
        raise ValueError("API base URL is too long.")
    try:
        return summarize_article._valid_base_url(cleaned)
    except summarize_article.SummarizerConfigError:
        raise ValueError("API base URL must be an http:// or https:// URL.") from None


def _clean_optional_int(value: Any, label: str, minimum: int, maximum: int) -> int | None:
    if value is None or value == "":
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{label} must be a whole number between {minimum} and {maximum}.")
    if isinstance(value, float) and (not math.isfinite(value) or not value.is_integer()):
        raise ValueError(f"{label} must be a whole number between {minimum} and {maximum}.")
    number = int(value)
    if number < minimum or number > maximum:
        raise ValueError(f"{label} must be between {minimum} and {maximum}.")
    return number


def _clean_optional_number(value: Any, label: str, minimum: float, maximum: float) -> float | None:
    if value is None or value == "":
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{label} must be a number between {int(minimum)} and {int(maximum)}.")
    number = float(value)
    if not math.isfinite(number) or number < minimum or number > maximum:
        raise ValueError(f"{label} must be between {int(minimum)} and {int(maximum)}.")
    return int(number) if number.is_integer() else round(number, 2)


def validate_patch(patch: Any) -> dict[str, Any]:
    """Validate a partial settings update and return normalized values."""
    if not isinstance(patch, dict):
        raise ValueError("Settings update must be a JSON object.")
    unknown = sorted(set(patch) - ALL_KEYS)
    if unknown:
        raise ValueError("Unknown setting: " + ", ".join(unknown) + ".")
    cleaned: dict[str, Any] = {}
    for key, value in patch.items():
        if key == "summarizer_base_url":
            cleaned[key] = _clean_optional_base_url(value)
        elif key == "summarizer_api_key":
            cleaned[key] = _clean_optional_token(value, "API key", max_len=500)
        elif key == "jev_api_key":
            cleaned[key] = _clean_optional_token(value, "Jev API key", max_len=500)
        elif key == "summarizer_model":
            cleaned[key] = _clean_optional_token(value, "Model ID")
        elif key == "summarizer_reasoning":
            if value is None or value == "":
                cleaned[key] = None
            elif isinstance(value, str) and value.strip().lower() in REASONING_CHOICES:
                cleaned[key] = value.strip().lower()
            else:
                raise ValueError(
                    "Model thinking must be default or one of: "
                    + ", ".join(summarize_article.REASONING_EFFORTS) + ".")
        elif key == "default_template":
            if value is None or value == "" or value == "auto":
                cleaned[key] = None
            elif isinstance(value, str) and value in summarize_article.STRATEGIES:
                cleaned[key] = value
            else:
                raise ValueError(
                    "Default template must be auto or one of: "
                    + ", ".join(summarize_article.STRATEGIES) + ".")
        elif key == "default_detail":
            if value is None or value == "":
                cleaned[key] = None
            elif isinstance(value, str) and value in summarize_article.DETAIL_LEVELS:
                cleaned[key] = None if value == DEFAULT_DETAIL else value
            else:
                raise ValueError(
                    "Default detail level must be one of: "
                    + ", ".join(summarize_article.DETAIL_LEVELS) + ".")
        elif key == "default_chat_level":
            if value is None or value == "":
                cleaned[key] = None
            elif isinstance(value, str) and value in CHAT_LEVEL_KEYS:
                cleaned[key] = None if value == DEFAULT_CHAT_LEVEL else value
            else:
                raise ValueError(
                    "Default chat intelligence must be one of: "
                    + ", ".join(CHAT_LEVEL_KEYS) + ".")
        elif key in ("chat_model_fast", "chat_model_balanced", "chat_model_smart"):
            label = key.replace("_", " ").capitalize()
            cleaned[key] = _clean_optional_token(value, label)
        elif key == "chat_context_messages":
            cleaned[key] = _clean_optional_int(
                value, "Chat context messages", MIN_CHAT_CONTEXT, MAX_CHAT_CONTEXT)
        elif key == "auto_tag_enabled":
            if value is None:
                cleaned[key] = None
            elif isinstance(value, bool):
                cleaned[key] = None if value is True else False
            else:
                raise ValueError("Auto-tagging must be true or false.")
        elif key == "history_limit":
            cleaned[key] = _clean_optional_int(
                value, "History limit", MIN_HISTORY_LIMIT, MAX_HISTORY_LIMIT)
        elif key == "max_jobs":
            cleaned[key] = _clean_optional_int(
                value, "Max concurrent summaries", MIN_MAX_JOBS, MAX_MAX_JOBS)
        elif key == "summarizer_timeout":
            cleaned[key] = _clean_optional_number(
                value, "Per-call timeout", MIN_TIMEOUT, MAX_TIMEOUT)
        elif key == "summarizer_retries":
            cleaned[key] = _clean_optional_int(
                value, "Automatic retries", MIN_RETRIES, MAX_RETRIES)
        elif key == "summarizer_deadline":
            cleaned[key] = _clean_optional_number(
                value, "Pipeline deadline", MIN_DEADLINE, MAX_DEADLINE)
        elif key == "summarizer_job_timeout":
            cleaned[key] = _clean_optional_number(
                value, "Hard job timeout", MIN_JOB_TIMEOUT, MAX_JOB_TIMEOUT)
    return cleaned


def update(patch: dict[str, Any]) -> dict[str, Any]:
    """Validate and merge ``patch`` into ``settings.json``."""
    cleaned = validate_patch(patch)
    with _lock:
        current = _read()
        for key, value in cleaned.items():
            if value is None:
                current.pop(key, None)
            else:
                current[key] = value
        _write(current)
        return dict(current)


def reset() -> None:
    """Clear all saved setting overrides so env vars and defaults apply."""
    with _lock:
        path = settings_file()
        try:
            path.unlink(missing_ok=True)
        except OSError as exc:
            raise SettingsError(f"Settings could not be reset ({exc.strerror or exc}).") from exc
        _invalidate_cache()


# -- effective values & env merging ----------------------------------------

def effective_env() -> dict[str, str]:
    """Environment mapping with saved summarizer/chat overrides applied."""
    env = dict(os.environ)
    saved = load()
    mapping = (
        ("summarizer_base_url", "SUMMARIZER_BASE_URL"),
        ("summarizer_api_key", "SUMMARIZER_API_KEY"),
        ("summarizer_model", "SUMMARIZER_MODEL"),
        ("summarizer_reasoning", "SUMMARIZER_REASONING"),
        ("chat_model_fast", "CHAT_MODEL_FAST"),
        ("chat_model_balanced", "CHAT_MODEL_BALANCED"),
        ("chat_model_smart", "CHAT_MODEL_SMART"),
        ("summarizer_timeout", "SUMMARIZER_TIMEOUT"),
        ("summarizer_retries", "SUMMARIZER_RETRIES"),
        ("summarizer_deadline", "SUMMARIZER_DEADLINE"),
        ("summarizer_job_timeout", "SUMMARIZER_JOB_TIMEOUT"),
        ("max_jobs", "WISDOM_MAX_JOBS"),
    )
    for setting_key, env_key in mapping:
        value = saved.get(setting_key)
        if value is not None and value != "":
            env[env_key] = str(value)
    return env


def client_from_env(model: str | None = None,
                    reasoning: str | None = None) -> summarize_article.ChatClient:
    return summarize_article.client_from_env(model=model, reasoning=reasoning, env=effective_env())


def summarizer_status() -> dict[str, Any]:
    return summarize_article.summarizer_status(env=effective_env())


def default_template() -> str:
    value = load().get("default_template")
    return value if isinstance(value, str) and value in summarize_article.STRATEGIES else DEFAULT_TEMPLATE


def default_detail() -> str:
    value = load().get("default_detail")
    return value if isinstance(value, str) and value in summarize_article.DETAIL_LEVELS else DEFAULT_DETAIL


def default_chat_level() -> str:
    value = load().get("default_chat_level")
    return value if isinstance(value, str) and value in CHAT_LEVEL_KEYS else DEFAULT_CHAT_LEVEL


def chat_model(level: str) -> str | None:
    saved = load().get(f"chat_model_{level}")
    if isinstance(saved, str) and saved.strip():
        return saved.strip()
    env_val = (os.environ.get(f"CHAT_MODEL_{level.upper()}") or "").strip()
    return env_val or None


def chat_context_messages() -> int:
    value = load().get("chat_context_messages")
    if isinstance(value, int) and not isinstance(value, bool) and MIN_CHAT_CONTEXT <= value <= MAX_CHAT_CONTEXT:
        return value
    return DEFAULT_CHAT_CONTEXT_MESSAGES


def auto_tag_enabled() -> bool:
    value = load().get("auto_tag_enabled")
    return value if isinstance(value, bool) else True


def jev_api_key() -> str:
    saved = load().get("jev_api_key")
    if isinstance(saved, str) and saved.strip():
        return saved.strip()
    return jev.api_key_from_env()


def active_jev_api_key() -> str:
    return jev_api_key() if auto_tag_enabled() else ""


def history_limit_override() -> int | None:
    value = load().get("history_limit")
    if isinstance(value, int) and not isinstance(value, bool) and MIN_HISTORY_LIMIT <= value <= MAX_HISTORY_LIMIT:
        return value
    return None


def max_jobs() -> int:
    value = load().get("max_jobs")
    if isinstance(value, int) and not isinstance(value, bool) and MIN_MAX_JOBS <= value <= MAX_MAX_JOBS:
        return value
    try:
        return max(1, int((os.environ.get("WISDOM_MAX_JOBS") or "").strip()))
    except ValueError:
        return DEFAULT_MAX_JOBS


def job_timeout() -> float:
    value = load().get("summarizer_job_timeout")
    if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value):
        return max(MIN_JOB_TIMEOUT, float(value))
    raw = (os.environ.get("SUMMARIZER_JOB_TIMEOUT") or "").strip()
    if not raw:
        return DEFAULT_JOB_TIMEOUT
    try:
        parsed = float(raw)
    except ValueError:
        return DEFAULT_JOB_TIMEOUT
    return max(MIN_JOB_TIMEOUT, parsed) if math.isfinite(parsed) else DEFAULT_JOB_TIMEOUT


def pipeline_deadline(current_job_timeout: float | None = None) -> float:
    saved = load().get("summarizer_deadline")
    if isinstance(saved, (int, float)) and not isinstance(saved, bool) and math.isfinite(saved):
        return max(MIN_DEADLINE, float(saved))
    deadline = summarize_article.configured_deadline()
    if (os.environ.get("SUMMARIZER_DEADLINE") or "").strip():
        return deadline
    cap = job_timeout() if current_job_timeout is None else current_job_timeout
    return max(deadline, cap - 60.0)


# -- API snapshot (never includes raw secrets) -----------------------------

def _env_defaults() -> dict[str, Any]:
    env = os.environ
    base_override = (env.get("SUMMARIZER_BASE_URL") or "").strip()
    if (env.get("SUMMARIZER_API_KEY") or "").strip():
        base = base_override or "https://openrouter.ai/api/v1"
        default_model = (summarize_article.DEFAULT_OPENAI_MODEL
                         if "api.openai.com" in base else summarize_article.DEFAULT_OPENROUTER_MODEL)
    elif (env.get("OPENROUTER_API_KEY") or "").strip():
        base = base_override or "https://openrouter.ai/api/v1"
        default_model = summarize_article.DEFAULT_OPENROUTER_MODEL
    elif (env.get("OPENAI_API_KEY") or "").strip():
        base = base_override or "https://api.openai.com/v1"
        default_model = summarize_article.DEFAULT_OPENAI_MODEL
    else:
        base = base_override or "https://openrouter.ai/api/v1"
        default_model = summarize_article.DEFAULT_OPENROUTER_MODEL

    env_reasoning = (env.get("SUMMARIZER_REASONING") or "").strip().lower()
    if env_reasoning not in REASONING_CHOICES:
        env_reasoning = summarize_article.DEFAULT_REASONING

    try:
        env_max_jobs = max(1, int((env.get("WISDOM_MAX_JOBS") or "").strip()))
    except ValueError:
        env_max_jobs = DEFAULT_MAX_JOBS

    raw_jt = (env.get("SUMMARIZER_JOB_TIMEOUT") or "").strip()
    try:
        parsed_jt = float(raw_jt)
        env_job_timeout = max(MIN_JOB_TIMEOUT, parsed_jt) if math.isfinite(parsed_jt) else DEFAULT_JOB_TIMEOUT
    except ValueError:
        env_job_timeout = DEFAULT_JOB_TIMEOUT

    return {
        "summarizer_base_url": base,
        "summarizer_model": (env.get("SUMMARIZER_MODEL") or "").strip() or default_model,
        "summarizer_reasoning": env_reasoning,
        "default_template": DEFAULT_TEMPLATE,
        "default_detail": DEFAULT_DETAIL,
        "default_chat_level": DEFAULT_CHAT_LEVEL,
        "chat_model_fast": (env.get("CHAT_MODEL_FAST") or "").strip(),
        "chat_model_balanced": (env.get("CHAT_MODEL_BALANCED") or "").strip(),
        "chat_model_smart": (env.get("CHAT_MODEL_SMART") or "").strip(),
        "chat_context_messages": DEFAULT_CHAT_CONTEXT_MESSAGES,
        "auto_tag_enabled": True,
        "history_limit": history.MAX_ENTRIES,
        "max_jobs": env_max_jobs,
        "summarizer_timeout": summarize_article._env_number(
            "SUMMARIZER_TIMEOUT", summarize_article.DEFAULT_TIMEOUT, float),
        "summarizer_retries": summarize_article._env_number(
            "SUMMARIZER_RETRIES", summarize_article.DEFAULT_RETRIES, int, allow_zero=True),
        "summarizer_deadline": summarize_article.configured_deadline(),
        "summarizer_job_timeout": env_job_timeout,
    }


def _secret_status(saved: dict[str, Any]) -> dict[str, Any]:
    env = os.environ
    env_provider = None
    if (env.get("SUMMARIZER_API_KEY") or "").strip():
        env_provider = "Custom (SUMMARIZER_API_KEY)"
    elif (env.get("OPENROUTER_API_KEY") or "").strip():
        env_provider = "OpenRouter"
    elif (env.get("OPENAI_API_KEY") or "").strip():
        env_provider = "OpenAI"

    saved_llm = bool((saved.get("summarizer_api_key") or "").strip())
    env_llm = env_provider is not None
    llm_configured = saved_llm or env_llm

    saved_jev = bool((saved.get("jev_api_key") or "").strip())
    env_jev = bool(jev.api_key_from_env())
    jev_configured = saved_jev or env_jev

    return {
        "summarizer_api_key": {
            "configured": llm_configured,
            "source": "settings" if saved_llm else ("env" if env_llm else "none"),
            "saved": saved_llm,
            "env_configured": env_llm,
            "env_provider": env_provider,
            "masked": "********" if llm_configured else "",
        },
        "jev_api_key": {
            "configured": jev_configured,
            "source": "settings" if saved_jev else ("env" if env_jev else "none"),
            "saved": saved_jev,
            "env_configured": env_jev,
            "masked": "********" if jev_configured else "",
        },
    }


def snapshot() -> dict[str, Any]:
    """Return user-visible settings, defaults, effective values, and secret status."""
    saved = load()
    defaults = _env_defaults()
    values: dict[str, Any] = {}
    effective: dict[str, Any] = {}
    for key in PUBLIC_KEYS:
        override = saved.get(key)
        values[key] = override
        if key == "auto_tag_enabled":
            effective[key] = override if isinstance(override, bool) else True
        elif override is not None:
            effective[key] = override
        else:
            effective[key] = defaults[key]
    # Recompute effective base_url/model from effective_env when base_url changed without model override.
    eff_env = effective_env()
    try:
        client = summarize_article.client_from_env(env=eff_env)
        effective["summarizer_base_url"] = client.base_url
        effective["summarizer_model"] = client.model
    except summarize_article.SummarizerConfigError:
        pass
    return {
        "values": values,
        "defaults": defaults,
        "effective": effective,
        "secrets": _secret_status(saved),
        "has_overrides": bool(saved),
    }
