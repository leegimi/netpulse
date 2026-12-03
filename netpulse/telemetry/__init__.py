"""Allowlisted values shared by the local telemetry readers."""

import math
import re
from datetime import datetime, timezone
from typing import Any

_MODEL_ID = re.compile(
    r"(?:gpt-(?:[0-9]|oss)|gemini-[0-9]|claude-(?:opus|sonnet|haiku)-[0-9]"
    r"|codex-(?:auto-review|mini)|o[1-9])[a-z0-9.-]{0,64}"
)
EFFORTS = frozenset({
    "none", "minimal", "low", "medium", "high", "xhigh", "max", "default",
    "tiered-low", "tiered-medium", "tiered-high", "tiered-xhigh",
})


def model_id(value: Any, default: str = "unknown") -> str:
    if isinstance(value, str):
        clean = value.strip().lower()
        if _MODEL_ID.fullmatch(clean):
            return clean
    return default


def effort_id(value: Any) -> str:
    return value if isinstance(value, str) and value in EFFORTS else ""


def token_count(value: Any) -> int:
    return value if type(value) is int and 0 <= value < 2**53 else 0


def number(value: Any) -> float | None:
    if type(value) in (int, float) and -1e100 < value < 1e100 and math.isfinite(value):
        return float(value)
    return None


def as_utc(value: Any) -> datetime | None:
    try:
        if isinstance(value, str):
            dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
            return dt.astimezone(timezone.utc) if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
        timestamp = number(value)
        if timestamp is not None:
            if abs(timestamp) >= 1e12:
                timestamp /= 1000
            return datetime.fromtimestamp(timestamp, tz=timezone.utc)
    except (ValueError, OSError, OverflowError):
        return None
    return None


def iso_utc(dt: datetime) -> str:
    return dt.isoformat(timespec="microseconds")
