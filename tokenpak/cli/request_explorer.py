"""request_explorer.py — Utilities for live request exploration."""

from __future__ import annotations

import json
from codecs import BOM_UTF8
from dataclasses import dataclass
from datetime import datetime, timezone
from io import TextIOWrapper
from pathlib import Path
from typing import Any, Optional

from tokenpak import _paths

REQUESTS_PATH = _paths.write_home() / "requests.jsonl"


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
    try:
        return int(value)
    except Exception:
        return 0


def _coerce_saved_cost(value: Any) -> float | int:
    # JSON integers beyond this magnitude can round or overflow as floats.
    if type(value) is int and abs(value) > 2**53:
        return value
    try:
        return float(value)
    except Exception:
        return 0.0


def load_requests(path: Optional[Path] = None, limit: Optional[int] = None) -> list[dict[str, Any]]:
    p = path or REQUESTS_PATH
    if not p.exists():
        return []
    rows: list[dict[str, Any]] = []
    with p.open("rb") as raw:
        # Consume only the file signature and retain the default text decoder.
        if raw.peek(len(BOM_UTF8)).startswith(BOM_UTF8):
            raw.read(len(BOM_UTF8))
        with TextIOWrapper(raw) as stream:
            lines = stream.read().splitlines()
    for line in lines:
        line = line.strip()
        if not line:
            continue
        try:
            rows.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    if limit:
        return rows[-limit:]
    return rows


def get_request_by_id(request_id: str, path: Optional[Path] = None) -> Optional[dict[str, Any]]:
    for row in load_requests(path=path):
        if row.get("id") == request_id:
            return row
    return None


def to_view(row: dict[str, Any]) -> RequestView:
    return RequestView(
        request_id=str(row.get("id", "")),
        model=str(row.get("model", "")),
        input_tokens=_safe_int(row.get("input_tokens")),
        output_tokens=_safe_int(row.get("output_tokens")),
        cache_read=_safe_int(row.get("cache_read")),
        saved_cost=_coerce_saved_cost(row.get("saved_cost")),
        status=str(row.get("status", "")),
        timestamp=str(row.get("timestamp", "")),
        session_id=str(row.get("session_id", "")),
    )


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
