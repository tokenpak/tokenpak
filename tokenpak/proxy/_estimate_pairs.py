# SPDX-License-Identifier: Apache-2.0
"""Pairs of a TokenPakGuard estimate and the input that the provider counted.

Off by default (``estimate_pairs.enabled``). A row has numbers and fixed words, and the
name of a model of the catalog: no text, session, path or file name. A thread
measures the request after its answer was sent. Nothing here decides about a request or
changes one, and no error leaves this module. ``scripts/eval/guard_pairs.py`` reads the rows.
"""

from __future__ import annotations

import atexit
import json
import logging
import queue
import sqlite3
import threading
import time
from collections.abc import Mapping
from contextlib import closing, suppress
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any

from tokenpak import _paths
from tokenpak.core import config_loader

if TYPE_CHECKING:
    from .tokenpak_guard.usage_anchor import UsageAnchor

__all__: list[str] = []

_log = logging.getLogger(__name__)

FILE = "estimate_pairs.db"
_ENV_VAR = "TOKENPAK_ESTIMATE_PAIRS"
_KEEP_SECONDS = 90 * 24 * 3600
_KEEP_ROWS = 20_000
# Bodies that wait for the thread stay in memory. More than this are skipped and counted.
_MOST_WAITING = 8
_MOST_BYTES = 32 * 1024 * 1024
# The shortest time after which a provider lets a cached prompt go.
_CACHE_SECONDS = 300
_OFFICIAL = {
    "anthropic": ("anthropic.com",),
    "openai": ("openai.com", "chatgpt.com"),
    "openai-codex": ("openai.com", "chatgpt.com"),
    "google": ("googleapis.com",),
}
_COMPACTED = ("compaction", "compaction_summary", "context_compaction")


@dataclass(frozen=True)
class _Before:
    """What the guard knew when it let the request go."""

    session: str
    counts: dict[str, tuple[UsageAnchor, ...]]
    # Input, output, allowance and encrypted reasoning. None: a replaced ``evaluate`` decided.
    estimate: tuple[int, int, int, int] | None


@dataclass(frozen=True)
class _Job:
    before: _Before
    body: bytes
    sent: bytes
    model: str
    provider: str
    target_url: str
    usage: Mapping[str, object] | None
    observed: Mapping[str, object]
    started_at: float
    mixed: bool = False


_jobs: queue.Queue[_Job] = queue.Queue(maxsize=_MOST_WAITING)
_lock = threading.Lock()
_worker: threading.Thread | None = None
_waiting_bytes = 0
_skipped = 0
# Sessions with a model for which the guard kept a count of another server than the provider. It
# keeps the counts of 256, so a note outlives the count.
_mixed: dict[int, bool] = {}
_MOST_MIXED = 4_096


def is_enabled() -> bool:
    return config_loader.get("estimate_pairs.enabled", False, _ENV_VAR, bool) is True


def before(headers: Mapping[str, str], decision: object) -> _Before | None:
    """The estimate and the earlier counts of a request that goes on. None when off."""
    try:
        if not is_enabled():
            return None
        from .request_pipeline import _resolve_session_id
        from .tokenpak_guard.usage_anchor import counts_of

        session = _resolve_session_id(headers, "")
        risk: Any = getattr(decision, "risk", None)
        return _Before(
            session,
            counts_of(session) if session else {},
            risk
            and (
                risk.projected_input_tokens,
                risk.projected_output_tokens,
                risk.unreadable_input_tokens,
                risk.encrypted_reasoning_tokens,
            ),
        )
    except Exception as exc:
        _log.debug("estimate pairs: not prepared: %s", type(exc).__name__)
        return None


def note_count(session: str, model: str, usage: object, provider: str, target_url: str) -> None:
    """Before the guard keeps a count: note a session and model with one of another server."""
    try:
        if not (session and usage and provider in _OFFICIAL and is_enabled()):
            return
        with _lock:
            key = hash((session, model))
            if _mixed.pop(key, False) or _target(provider, target_url) != "provider":
                _mixed[key] = True  # The last one now.
                if len(_mixed) > _MOST_MIXED:
                    del _mixed[next(iter(_mixed))]
    except Exception as exc:
        _log.debug("estimate pairs: not noted: %s", type(exc).__name__)


def after(before: _Before, **answer: Any) -> None:
    """Queue the pair of an answered request. ``usage`` None: no complete count came."""
    global _worker, _waiting_bytes, _skipped
    try:
        job = _Job(before, **answer)
        # Only the providers themselves count every file, as for the usage anchor.
        if job.provider not in _OFFICIAL:
            return
        with _lock:
            job = replace(job, mixed=hash((before.session, job.model)) in _mixed)
            if _waiting_bytes + len(job.body) > _MOST_BYTES or _jobs.full():
                _skipped += 1
                return
            if _worker is None or not _worker.is_alive():
                started = threading.Thread(target=_work, name="tokenpak-pairs", daemon=True)
                started.start()
                if _worker is None:
                    atexit.register(flush, 2.0)
                _worker = started
            _waiting_bytes += len(job.body)
            _jobs.put_nowait(job)
    except Exception as exc:
        _log.debug("estimate pairs: not queued: %s", type(exc).__name__)


def flush(timeout: float = 5.0) -> bool:
    """Wait until every queued pair is written. False on a timeout."""
    until = time.monotonic() + timeout
    with _jobs.all_tasks_done:
        while _jobs.unfinished_tasks:
            left = until - time.monotonic()
            if left <= 0:
                return False
            _jobs.all_tasks_done.wait(left)
    return True


def _work() -> None:
    global _waiting_bytes, _skipped
    while True:
        job = _jobs.get()
        size = len(job.body)
        with _lock:
            skipped, _skipped = _skipped, 0
        try:
            row = _pair(job)
            if row is not None:
                row["skipped_before"] = skipped
                _write(row, job.started_at)
                skipped = 0
        except Exception as exc:
            skipped += 1
            _log.debug("estimate pairs: not written: %s", type(exc).__name__)
        finally:
            del job
            with _lock:
                _skipped += skipped
                _waiting_bytes -= size
            _jobs.task_done()


def _write(row: dict[str, Any], ts: float) -> None:
    path = _paths.write_home() / FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    if not path.exists():
        with suppress(FileExistsError):  # Another proxy was faster.
            _paths._create_private_file(path)
    with closing(sqlite3.connect(path, timeout=5.0)) as conn, conn:
        conn.execute(
            "CREATE TABLE IF NOT EXISTS estimate_pairs "
            "(id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL NOT NULL, "
            "estimator INTEGER NOT NULL, data TEXT NOT NULL)"
        )
        conn.execute("CREATE INDEX IF NOT EXISTS idx_estimate_pairs_ts ON estimate_pairs(ts)")
        added = conn.execute(
            "INSERT INTO estimate_pairs (ts, estimator, data) VALUES (?, ?, ?)",
            (ts, row.pop("estimator"), json.dumps(row, allow_nan=False)),
        )
        _forget(conn, (added.lastrowid or 0) - _KEEP_ROWS)


def _forget(conn: sqlite3.Connection, last_id: int = 0) -> None:
    conn.execute(
        "DELETE FROM estimate_pairs WHERE ts < ? OR id <= ?", (time.time() - _KEEP_SECONDS, last_id)
    )


def forget_old() -> None:
    """At the start of the proxy, also when the setting is off: remove the rows of old requests."""
    try:
        path = _paths.write_home() / FILE
        if path.is_file():
            with closing(sqlite3.connect(path, timeout=1.0)) as conn, conn:
                _forget(conn)
    except Exception as exc:
        _log.debug("estimate pairs: old rows stay: %s", type(exc).__name__)


def _pair(job: _Job) -> dict[str, Any] | None:
    """The row of a request, or None for a body that is no conversation."""
    from .tokenpak_guard import shadow_projection as shadow
    from .tokenpak_guard import usage_anchor as anchors
    from .tokenpak_guard._context_window import get_model_max_context
    from .tokenpak_guard.estimator import ESTIMATOR_VERSION, estimate

    body, model, session = job.body, job.model, job.before.session
    try:
        parsed, field, history = anchors._shape(body)
    except ValueError:
        return None
    same = job.before.counts.get(model, ())
    projection = anchors.project(body, model, session, known_counts=same)
    numbers = job.before.estimate
    if numbers is None:
        risk = estimate(body, model, projection=projection)
        numbers = (
            risk.projected_input_tokens,
            risk.projected_output_tokens,
            risk.unreadable_input_tokens,
            risk.encrypted_reasoning_tokens,
        )
    parts = shadow.decompose_request(body, model, provider=job.provider)
    state = _history(job, parsed, history, parts.standalone_input)
    opaque = shadow.opaque_tokens_in_items(state.pop("rest"), field, provider=job.provider)
    counted = anchors._observed_input(job.usage, job.provider) if job.usage else 0
    read = job.observed.get("provider_cache_read_tokens") if counted else None
    wrote = job.observed.get("provider_output_tokens") if counted else None
    files = parts.files + parts.allowance
    tools = parts.tools + parts.tool_history
    target = _target(job.provider, job.target_url)
    return {
        "estimator": ESTIMATOR_VERSION,
        "route": _route(job.provider, field, body),
        "model": _shown(model),
        "window": get_model_max_context(model),
        # The guard can use an earlier count of the other server in this estimate.
        "target": "other" if job.mixed and target == "provider" else target,
        "sent_as_measured": job.sent == body,
        "provider_input": counted or None,
        "provider_cached": read,
        "provider_output": wrote,
        "missing_usage": not counted,
        # What the guard used, the request alone, and the last count plus the new part.
        "estimate": numbers[0],
        "standalone": parts.standalone_input,
        "anchored": projection.input_tokens if projection and projection.counted_tokens else None,
        "counted_before": projection.counted_tokens if projection else None,
        "output_allowance": numbers[1],
        "estimate_allowance": numbers[2],
        "estimate_encrypted": numbers[3],
        "visible": parts.visible_and_structure,
        "opaque": parts.opaque,
        "tools": parts.tools,
        "tool_history": parts.tool_history,
        "files": parts.files,
        "allowance": parts.allowance,
        "cached_estimate": parts.estimated_cached,
        "shape": _shape_class(
            text=parts.visible_and_structure, opaque=parts.opaque, tools=tools, files=files
        ),
        **state,
        "new_opaque": opaque,
        "cache": _cache(read, state),
    }


def _history(
    job: _Job, parsed: dict[str, Any], history: list[Any], standalone: int
) -> dict[str, Any]:
    """How the request continues the earlier ones of its session.

    Only digests of whole earlier requests are known. So a history that continues none of
    them is ``unmatched``: rewritten, or another conversation of the session.
    """
    from .tokenpak_guard import usage_anchor as anchors

    same = job.before.counts.get(job.model, ())
    others = [
        one for model, found in job.before.counts.items() if model != job.model for one in found
    ]
    prefixes = anchors._prefixes(history, {one.history_count for one in (*same, *others)})
    known = anchors._continued(same, prefixes)
    elsewhere = anchors._continued(tuple(others), prefixes)
    longest = max(known, key=lambda one: one.history_count, default=None)
    latest = max(same, key=lambda one: one.started_at, default=None)
    if anchors._continues_stored_history(parsed) or anchors._stored_input(parsed, history):
        kind = "stored"
    elif elsewhere and (
        longest is None or max(one.history_count for one in elsewhere) > longest.history_count
    ):
        kind = "model_change"
    elif latest is None:
        kind = "first"
    elif latest in known:
        kind = "continued"
    else:
        kind = "branched" if known else "unmatched"
    rewritten = kind in ("branched", "unmatched")
    marked = any(
        isinstance(block, dict) and block.get("type") in _COMPACTED
        for item in history
        for block in (
            item,
            *(item["content"] if _has_blocks(item) else ()),
        )
    )
    smaller = rewritten and latest is not None and 2 * standalone <= latest.estimated_tokens
    last = longest or latest
    return {
        "history": kind,
        "rewritten_prefix": rewritten,
        "model_change": kind == "model_change",
        "compaction": "marked" if marked else "likely" if smaller else "",
        "idle_seconds": max(0, int(job.started_at - last.started_at)) if last else None,
        "rest": anchors._rest(history, prefixes[longest.history_count]) if longest else history,
    }


def _has_blocks(item: object) -> bool:
    return isinstance(item, dict) and isinstance(item.get("content"), list)


def _cache(read: object, state: dict[str, Any]) -> str:
    if type(read) is not int:
        return "unknown"
    if read:
        return "warm"
    if state["history"] != "continued":
        return "cold"
    return "expired" if state["idle_seconds"] >= _CACHE_SECONDS else "missed"


def _shape_class(**parts: int) -> str:
    """The part that has at least half of the input, or ``mixed``."""
    name, most = max(parts.items(), key=lambda part: part[1])
    return name if most and 2 * most >= sum(parts.values()) else "mixed"


def _route(provider: str, field: str, body: bytes) -> str:
    if provider == "anthropic":
        return "anthropic_messages"
    if provider == "google":
        # The guard reads ``contents`` as ``messages``. Google also has a copy of the Chat API.
        return "google_chat" if "messages" in json.loads(body) else "google_generate"
    if field == "input":
        return "codex_responses" if provider == "openai-codex" else "openai_responses"
    return "openai_chat"


def _shown(model: str) -> str:
    """The name in the catalog. Another one is text of the client, such as a path."""
    from tokenpak.models import get_registry

    return get_registry()._catalog_name(model) or "other"


def _target(provider: str, url: str) -> str:
    """Whose count it is: of the ``provider`` itself, of a ``loopback`` server or of an ``other``."""
    from tokenpak.core._local_http_guard import _is_loopback

    from .circuit_breaker import _host_matches_domain, _url_hostname

    host = _url_hostname(url)
    if _host_matches_domain(host, "localhost") or _is_loopback(host):
        return "loopback"
    official = any(_host_matches_domain(host, domain) for domain in _OFFICIAL[provider])
    return "provider" if official else "other"
