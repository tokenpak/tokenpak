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


@dataclass
class RequestView:
    request_id: str
    model: str
    input_tokens: int
    output_tokens: int
    cache_read: int
    saved_cost: float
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
    try:
        return int(value)
    except Exception:
        return 0


def _safe_float(value: Any) -> float:
    try:
        amount = float(value)
        return amount if math.isfinite(amount) else 0.0
    except Exception:
        return 0.0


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
    for row in _request_rows(path or REQUESTS_PATH):
        if row.get("id") == request_id:
            return row
    return None


def _label(value: object) -> str:
    return str(value) if isinstance(value, (str, int)) else ""


def to_view(row: dict[str, Any]) -> RequestView:
    return RequestView(
        request_id=_label(row.get("id", "")),
        model=_label(row.get("model", "")),
        input_tokens=_safe_int(row.get("input_tokens")),
        output_tokens=_safe_int(row.get("output_tokens")),
        cache_read=_safe_int(row.get("cache_read")),
        saved_cost=_safe_float(row.get("saved_cost")),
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
