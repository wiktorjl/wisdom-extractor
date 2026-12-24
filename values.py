"""Small checks shared by modules that handle text and numbers from outside."""

from __future__ import annotations

import math
from typing import Any


def finite_nonneg(value: Any) -> float | None:
    """``value`` as a float if it is a finite number of at least zero, else None."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        result = float(value)
    except OverflowError:
        return None
    return result if math.isfinite(result) and result >= 0 else None


def repair_text(text: str) -> str:
    """Join split surrogate pairs and replace lone ones, which UTF-8 cannot encode.

    JSON escapes can carry half of an emoji, for example from a title that was
    cut in the middle of one.
    """
    return text.encode("utf-16", "surrogatepass").decode("utf-16", "replace")


def repair_json(value: Any) -> Any:
    """Apply ``repair_text`` to every string in a decoded JSON value."""
    if isinstance(value, str):
        return value if value.isascii() else repair_text(value)
    if isinstance(value, list):
        return [repair_json(item) for item in value]
    if isinstance(value, dict):
        return {repair_json(key): repair_json(item) for key, item in value.items()}
    return value
