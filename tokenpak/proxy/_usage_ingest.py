# SPDX-License-Identifier: Apache-2.0
"""Local receipt handlers shared by both threaded proxy implementations."""

from __future__ import annotations

import json
from email.message import Message
from typing import TYPE_CHECKING, Any, BinaryIO

if TYPE_CHECKING:
    from tokenpak.proxy.server import ProxyServer


def _save_usage(ps: ProxyServer, path: str, payload: object) -> tuple[int, dict[str, Any]]:
    """Validate the entire request before acknowledging any of its entries."""
    from tokenpak.vault import _entries

    if path == "/ingest" and isinstance(payload, dict) and "events" not in payload:
        events = [payload]
    elif isinstance(payload, dict) and "events" in payload:
        if {"model", "tokens", "cost"}.intersection(payload):
            return 400, {"error": "send either one entry or an events envelope"}
        events = payload["events"]
        if path == "/ingest" and events == []:
            # Older clients use this as a health check. Nothing was recorded.
            return 200, {"status": "ok", "ids": []}
    elif path == "/ingest/batch" and isinstance(payload, list):
        events = payload
    else:
        return 400, {"error": "expected a usage entry or a batch of events"}
    if not isinstance(events, list) or not 1 <= len(events) <= _entries.MAX_ENTRIES:
        return 400, {"error": "expected between 1 and 1000 events"}
    for index, event in enumerate(events):
        if not isinstance(event, dict):
            return 422, {"error": "expected an object", "failed_index": index}
        try:
            _entries.validate(event)
        except ValueError as exc:
            return 422, {"error": str(exc), "failed_index": index}

    folder = _entries.directory()
    status, result = _entries.save(events, folder)
    if result["ids"]:
        with ps._session_lock:
            ps.session["ingest_entries"] += len(result["ids"])
    return status, result


def _read_usage(
    ps: ProxyServer, path: str, headers: Message, stream: BinaryIO
) -> tuple[int, dict[str, Any]]:
    """Read a bounded JSON body without involving a provider or the monitor DB.

    A browser page on any site can send a "simple" cross-origin POST, such as
    ``text/plain``, without a preflight. Refuse every request that carries an
    ``Origin`` header and every media type other than JSON before parsing it.
    """
    try:
        size = int(headers.get("Content-Length", "0"))
    except (ValueError, TypeError):
        return 400, {"error": "invalid Content-Length"}
    if size <= 0:
        return 400, {"error": "expected a nonempty JSON body"}
    if size > 1024 * 1024:
        return 413, {"error": "request body too large (max 1 MiB)"}
    raw = stream.read(size)
    if len(raw) != size:
        return 400, {"error": "incomplete request body"}
    # Checked after the read, so the client receives the refusal rather than a
    # connection reset from closing a socket with unread data.
    if headers.get("Origin") is not None:
        return 403, {"error": "browser_origin_forbidden"}
    if headers.get_content_type() != "application/json":
        return 415, {"error": "expected Content-Type: application/json"}
    try:
        payload = json.loads(raw.decode("utf-8"))
    except (ValueError, OverflowError, RecursionError):
        return 400, {"error": "expected UTF-8 JSON"}
    return _save_usage(ps, path, payload)
