"""request_explorer.py — Utilities for live request exploration."""

from __future__ import annotations

import json
import math
import sys
from collections import deque
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

from tokenpak import _paths

REQUESTS_PATH = _paths.resolve_existing("requests.jsonl") or _paths.write_home() / "requests.jsonl"

# Journal entries name the same fields in more than one way. The first key
# with a recorded (non-null) value wins, as in the request receipt.
_ID_KEYS = ("id", "request_id")
_INPUT_KEYS = ("input_tokens", "tokens_in")
_OUTPUT_KEYS = ("output_tokens", "tokens_out")
_CACHE_READ_KEYS = ("cache_read", "cache_read_tokens")
# The widest count a TokenPak store records (a signed 64-bit SQLite integer).
_MAX_COUNT = 2**63 - 1


@dataclass
class RequestView:
    request_id: str
    model: str
    input_tokens: int
    output_tokens: int
    cache_read: int
    saved_cost: float | int
    status: str
    timestamp: str
    session_id: str = ""


def _parse_iso(ts: str) -> Optional[datetime]:
    if not ts:
        return None
    try:
        return datetime.fromisoformat(ts.replace("Z", "+00:00"))
    except Exception:
        return None


def _safe_int(value: Any) -> int:
    """Read a count. Booleans, negatives and counts beyond 64 bits read as 0."""
    if isinstance(value, bool):
        return 0
    try:
        count = int(value)
    except Exception:
        return 0
    return count if 0 <= count <= _MAX_COUNT else 0


def _coerce_saved_cost(value: Any) -> float | int:
    if isinstance(value, bool):
        return 0.0
    # Integers beyond this magnitude round or overflow as floats, so keep them exact.
    if type(value) is int and abs(value) > 2**53:
        return value
    try:
        amount = float(value)
        return amount if math.isfinite(amount) else 0.0
    except Exception:
        return 0.0


def _recorded(row: dict[str, Any], keys: tuple[str, ...]) -> Any:
    for key in keys:
        value = row.get(key)
        if value is not None:
            return value
    return None


def _request_rows(path: Path) -> Iterator[dict[str, Any]]:
    """Read one JSON object per line. Only a leading file signature is special."""
    if not path.exists():
        return
    with path.open("r", encoding="utf-8-sig", errors="replace") as stream:
        for line in stream:
            if not line.strip():
                continue
            try:
                row = json.loads(line)
            except (ValueError, RecursionError):
                continue
            if isinstance(row, dict):
                yield row


def load_requests(path: Optional[Path] = None, limit: Optional[int] = None) -> list[dict[str, Any]]:
    rows = _request_rows(path or REQUESTS_PATH)
    if limit and limit > 0:
        return list(deque(rows, maxlen=min(limit, sys.maxsize)))
    return list(rows)[-limit:] if limit else list(rows)


def get_request_by_id(request_id: str, path: Optional[Path] = None) -> Optional[dict[str, Any]]:
    """Find the first entry whose displayed ID equals ``request_id``."""
    wanted = str(request_id)
    if not wanted:
        return None
    for row in _request_rows(path or REQUESTS_PATH):
        if _label(_recorded(row, _ID_KEYS)) == wanted:
            return row
    return None


def _label(value: object) -> str:
    """Show text or a whole number. Other types, and digits past Python's limit, are blank."""
    if isinstance(value, str):
        return value
    if not isinstance(value, int) or isinstance(value, bool):
        return ""
    try:
        return str(value)
    except ValueError:
        return ""


def to_view(row: dict[str, Any]) -> RequestView:
    return RequestView(
        request_id=_label(_recorded(row, _ID_KEYS)),
        model=_label(row.get("model", "")),
        input_tokens=_safe_int(_recorded(row, _INPUT_KEYS)),
        output_tokens=_safe_int(_recorded(row, _OUTPUT_KEYS)),
        cache_read=_safe_int(_recorded(row, _CACHE_READ_KEYS)),
        saved_cost=_coerce_saved_cost(row.get("saved_cost")),
        status=_label(row.get("status", "")),
        timestamp=_label(row.get("timestamp", "")),
        session_id=_label(row.get("session_id", "")),
    )


def request_metadata(row: dict[str, Any]) -> dict[str, object]:
    """Export only display metadata, even when the journal includes payloads."""
    view = to_view(row)
    return {
        "request_id": view.request_id,
        "model": view.model,
        "timestamp": view.timestamp,
        "input_tokens": view.input_tokens,
        "output_tokens": view.output_tokens,
        "cache_read": view.cache_read,
        "saved_cost": view.saved_cost,
        "status": view.status,
    }


def cache_pct(view: RequestView) -> float:
    if view.input_tokens <= 0:
        return 0.0
    return round((view.cache_read / view.input_tokens) * 100, 1)


def status_label(view: RequestView) -> str:
    if view.status and view.status != "success":
        return "error"
    if view.cache_read > 0:
        return "cached"
    return "fresh"


def age_label(timestamp: str) -> str:
    dt = _parse_iso(timestamp)
    if not dt:
        return "?"
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    delta = datetime.now(timezone.utc) - dt
    seconds = int(delta.total_seconds())
    if seconds < 60:
        return f"{seconds}s"
    minutes = seconds // 60
    if minutes < 60:
        return f"{minutes}m"
    hours = minutes // 60
    if hours < 24:
        return f"{hours}h"
    days = hours // 24
    return f"{days}d"


def format_tokens(n: int) -> str:
    if n >= 1_000_000:
        return f"{n / 1_000_000:.1f}M"
    if n >= 1_000:
        return f"{n / 1_000:.0f}K"
    return str(n)


__all__ = [
    "REQUESTS_PATH",
    "RequestView",
    "load_requests",
    "get_request_by_id",
    "to_view",
    "cache_pct",
    "status_label",
    "age_label",
    "format_tokens",
]
