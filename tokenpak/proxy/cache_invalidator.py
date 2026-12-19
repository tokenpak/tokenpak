"""
Cache invalidator detector (log-only).

Detects per-session request changes that would invalidate Claude's prompt cache:
  - tools_changed
  - system_changed
  - thinking_mode_changed
  - tool_choice_changed
  - image_mode_changed

Records events in cache_invalidator_events table. Log-only in Phase 2.
Phase 3 will consume these events to take corrective action. The table never
holds request text: each before/after value is stored as a JSON object with
the value's SHA-256, its byte count, an estimated token count, its number of
top-level blocks and the index of the first changed block
(``_stored_event_values``); the image labels ``has_images``/``no_images`` are
stored as they are. Events are written on a background thread
(``_submit_cache_invalidator_events``), so the request thread never waits on
SQLite; when its queue is full the batch is dropped. A session id holding a
lone surrogate is reported and that request's events are not written
(``_write_cache_invalidator_events``).

Design decision: in-memory LRU keyed on ``(session_id, model,
system_hash_prefix)`` (cap=100 keys, ``_tracking_key``), so a subagent that
shares its parent's session id is not compared with the parent.
Rationale: storing full request bodies in the requests table would require a
large schema change (blob column) and add significant storage overhead. The
in-memory cache is volatile (lost on restart) which is acceptable for Phase 2
telemetry — the goal is validating the detector against real Claude Code
traffic, not guaranteeing 100% coverage across every restart edge case. LRU
cap of 100 keys prevents unbounded memory growth; oldest key is evicted
when the cap is reached.

The cache holds a compact signature of each session's last request (the
UTF-8 encoded tools, system, thinking and tool_choice values and whether images
are present), not the raw body, so each request body is parsed once rather
than the previous body being parsed again on every POST. Entries are also
bounded by total size: ``TOKENPAK_CACHE_INVALIDATOR_MAX_BYTES`` (default
32 MiB) evicts the least recently used sessions first.

``TOKENPAK_CACHE_INVALIDATOR_MAX_BYTES`` is read once, when the detector first
runs: on the first model request with a body outside transparent mode. It
takes 1 through 1 GiB in bytes, written in ASCII decimal digits with a
nonzero first digit. An unset value or any value outside that format or
range uses the default. A budget smaller than one signature keeps none
(the smallest, for ``{}``, is 144 bytes on CPython). Requests are still
served as usual, but detection is off and no ``cache_invalidator_events``
rows are written. A single signature larger than the budget is not kept
either: its session then has no signature, and the session's next request is
not compared.

Request body bytes are decoded in the encoding that ``json.loads`` detects
from their first bytes (UTF-8, UTF-16 or UTF-32, a byte order mark ignored),
as the proxy's request hook reads them before forwarding. On routes other
than Claude Code's, the hook re-encodes a UTF-16 or UTF-32 request as UTF-8
JSON when it adds cache markers (to a request with tools or a system prompt),
and the provider gets that request, so such a request is compared like any
other. A body the hook leaves unchanged is forwarded as it is, and a change
logged for it is at most a false positive. Unlike ``json.loads``,
the detector decodes strictly: an encoded lone surrogate makes the body
unreadable. The hook cannot re-encode one, so the proxy forwards those bytes
unchanged, and they are not valid JSON text for a provider (RFC 8259). A
request body that is not a JSON object (an array, a string, a number,
``true``, ``false`` or ``null``), or that the detector cannot read (not JSON,
bytes that are not valid in the detected encoding, nesting deeper than the
JSON parser allows, or an integer over the digit limit) has no signature; a
body that is not a ``str``, ``bytes``, ``bytearray`` or ``memoryview`` raises
``TypeError``, as ``json.loads`` does, and the proxy skips the detector. A body
without a signature leaves the stored signatures in place, so the next
request is compared with the last request of its key that had one. A
non-object body has
none of the compared fields, so neither it nor an unreadable body is a
request a provider can serve or one that changed the prompt cache; clearing
the signature instead would hide a change made by the next request. For an
object the detector cannot read, a change it made is logged at the next
readable request, and a change logged for a UTF-16 or UTF-32 body that the
proxy forwards unchanged, as the Claude Code route always does, is a false
positive; false positives are acceptable in this log-only phase, false
negatives are not. An empty body skips the detector.
"""

from __future__ import annotations

import atexit
import collections
import hashlib
import json
import logging
import os
import queue
import re
import sqlite3
import sys
import threading
from contextlib import closing
from typing import Any, Hashable, List, NamedTuple, Optional, Union

from tokenpak.core import shared_json

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Event representation
# ---------------------------------------------------------------------------


class CacheInvalidatorEvent(NamedTuple):
    event_type: str  # tools_changed | system_changed | thinking_mode_changed | ...
    before_value: str  # JSON or summary string
    after_value: str


# ---------------------------------------------------------------------------
# In-memory LRU session cache
# Caps: 100 sessions and TOKENPAK_CACHE_INVALIDATOR_MAX_BYTES of entries.
# ---------------------------------------------------------------------------

DEFAULT_CACHE_MAX_BYTES = 32 * 1024 * 1024
_MAX_CONFIGURED_CACHE_BYTES = 1 << 30


def _cache_max_bytes() -> int:
    """Read a positive ASCII decimal byte budget up to 1 GiB."""
    raw = os.environ.get("TOKENPAK_CACHE_INVALIDATOR_MAX_BYTES", "")
    if len(raw) > len(str(_MAX_CONFIGURED_CACHE_BYTES)) or not re.fullmatch(r"[1-9][0-9]*", raw):
        return DEFAULT_CACHE_MAX_BYTES
    value = int(raw)
    return value if value <= _MAX_CONFIGURED_CACHE_BYTES else DEFAULT_CACHE_MAX_BYTES


class _BodySignature(NamedTuple):
    """The request fields the detector compares, in canonical form."""

    tools: bytes
    system: bytes
    thinking: bytes
    tool_choice: bytes
    has_images: bool

    @property
    def nbytes(self) -> int:
        # Bytes have a stable size. SQLite can cache an additional UTF-8
        # representation on a str when binding it as an event value.
        return (
            sys.getsizeof(self.tools)
            + sys.getsizeof(self.system)
            + sys.getsizeof(self.thinking)
            + sys.getsizeof(self.tool_choice)
        )


class _SessionBodyCache:
    """Thread-safe in-memory LRU cache of the last request seen per session_id.

    Bounded by entry count (``maxsize``, 100 sessions by default) and by
    total entry size (``max_bytes``); the least recently used session is
    evicted first, and an entry larger than ``max_bytes`` on its own is not
    kept. Replacing a stored session's entry does not add a session; a larger
    replacement can still evict other sessions to stay within ``max_bytes``.
    A ``maxsize`` or ``max_bytes`` of 0 or less keeps nothing: ``put`` stores
    no entry, ``get`` returns None, and the cache stays empty.
    """

    def __init__(self, maxsize: int = 100, max_bytes: Optional[int] = None):
        self._maxsize = max(0, maxsize)
        self._max_bytes = _cache_max_bytes() if max_bytes is None else max(0, max_bytes)
        self._bytes = 0
        self._cache: collections.OrderedDict[Hashable, _BodySignature] = collections.OrderedDict()
        self._lock = threading.Lock()

    def get(self, session_id: Hashable) -> Optional[_BodySignature]:
        """Return the stored entry for session_id, or None."""
        with self._lock:
            if session_id not in self._cache:
                return None
            self._cache.move_to_end(session_id)
            return self._cache[session_id]

    def put(self, session_id: Hashable, signature: Optional[_BodySignature]) -> None:
        """Replace the last request's signature if it fits the cache."""
        size = signature.nbytes if signature is not None else 0
        with self._lock:
            previous = self._cache.pop(session_id, None)
            if previous is not None:
                self._bytes -= previous.nbytes
            if signature is None or size > self._max_bytes:
                return
            self._cache[session_id] = signature
            self._bytes += size
            while self._bytes > self._max_bytes or len(self._cache) > self._maxsize:
                _, evicted = self._cache.popitem(last=False)
                self._bytes -= evicted.nbytes

    @property
    def nbytes(self) -> int:
        with self._lock:
            return self._bytes

    def __len__(self) -> int:
        with self._lock:
            return len(self._cache)


_SESSION_CACHE: Optional[_SessionBodyCache] = None
_SESSION_CACHE_LOCK = threading.Lock()


def _get_session_cache() -> _SessionBodyCache:
    """Return the module-level singleton session body cache.

    It holds up to 100 sessions within the byte budget read on creation.
    """
    global _SESSION_CACHE
    if _SESSION_CACHE is None:
        with _SESSION_CACHE_LOCK:
            if _SESSION_CACHE is None:
                _SESSION_CACHE = _SessionBodyCache(maxsize=100)
    return _SESSION_CACHE


# ---------------------------------------------------------------------------
# Comparison helpers
# ---------------------------------------------------------------------------


def _canonical_tools(tools: Any) -> str:
    """Normalize tools array to a canonical JSON string for stable comparison.

    Sorts by tool name so insertion-order differences don't produce false positives.
    """
    if not tools:
        return "[]"
    try:
        normalized = sorted(
            tools,
            key=lambda t: t.get("name", "") if isinstance(t, dict) else str(t),
        )
        return json.dumps(normalized, sort_keys=True, ensure_ascii=False)
    except Exception:
        return json.dumps(tools, sort_keys=True, ensure_ascii=False)


def _has_images(messages: Any) -> bool:
    """Return True if any message content block has type 'image'."""
    if not isinstance(messages, list):
        return False
    for msg in messages:
        if not isinstance(msg, dict):
            continue
        content = msg.get("content", "")
        if isinstance(content, list):
            for block in content:
                if isinstance(block, dict) and block.get("type") == "image":
                    return True
    return False


# ---------------------------------------------------------------------------
# Main detector
# ---------------------------------------------------------------------------


def _canonical_json_bytes(value: Any) -> bytes:
    return json.dumps(value, sort_keys=True, ensure_ascii=False).encode("utf-8", "surrogatepass")


def _body_signature(
    body: Union[bytes, bytearray, memoryview, str],
) -> Optional[_BodySignature]:
    """Parse a request body once into the fields the detector compares.

    Bytes are decoded strictly in the encoding ``json.loads`` detects. Returns
    None when the body is not a JSON object or cannot be read, including JSON
    nested too deeply to parse (module docstring). Raises TypeError, as
    ``json.loads`` does, for a body that is not a str or bytes-like.
    """
    if not isinstance(body, (str, bytes, bytearray, memoryview)):
        # bytes() would turn an int or a list of ints into a body.
        raise TypeError(f"request body must be str or bytes-like, not {type(body).__name__}")
    try:
        if not isinstance(body, str):
            raw = bytes(body)
            # The encoding json.loads(bytes) detects, as the request hook
            # reads the body, but without its "surrogatepass": the proxy
            # forwards a body with an encoded lone surrogate unchanged.
            raw.decode(json.detect_encoding(raw))
        parsed = json.loads(body) if isinstance(body, str) else shared_json.read(raw)
    except (ValueError, RecursionError):
        # ValueError covers undecodable bytes, invalid JSON and integers over
        # Python's digit limit.
        return None
    if not isinstance(parsed, dict):
        return None
    return _BodySignature(
        tools=_canonical_tools(parsed.get("tools", [])).encode("utf-8", "surrogatepass"),
        system=_canonical_json_bytes(parsed.get("system", "")),
        thinking=_canonical_json_bytes(parsed.get("thinking")),
        tool_choice=_canonical_json_bytes(parsed.get("tool_choice")),
        has_images=_has_images(parsed.get("messages", [])),
    )


def _diff_signatures(
    prev: _BodySignature,
    curr: _BodySignature,
) -> List[CacheInvalidatorEvent]:
    """Events for the cache-relevant fields that differ between two requests."""
    events: List[CacheInvalidatorEvent] = []
    for event_type, before, after in (
        ("tools_changed", prev.tools, curr.tools),
        ("system_changed", prev.system, curr.system),
        ("thinking_mode_changed", prev.thinking, curr.thinking),
        ("tool_choice_changed", prev.tool_choice, curr.tool_choice),
    ):
        if before != after:
            events.append(
                CacheInvalidatorEvent(
                    event_type,
                    before.decode("utf-8", "surrogatepass"),
                    after.decode("utf-8", "surrogatepass"),
                )
            )
    # ── image_mode_changed ─────────────────────────────────────────────────
    if prev.has_images != curr.has_images:
        events.append(
            CacheInvalidatorEvent(
                "image_mode_changed",
                "has_images" if prev.has_images else "no_images",
                "has_images" if curr.has_images else "no_images",
            )
        )
    return events


def _detect_cache_invalidators(
    prev_body: bytes,
    curr_body: bytes,
) -> List[CacheInvalidatorEvent]:
    """Compare two consecutive request bodies and return cache invalidator events.

    Returns a list of CacheInvalidatorEvent(event_type, before_value, after_value).
    Empty list means no invalidators detected.

    False positives are acceptable in Phase 2 (log-only); false negatives are NOT
    — every real invalidator must be caught.

    Event types:
        tools_changed           — tools array differs (count, names, or schemas)
        system_changed          — system block differs
        thinking_mode_changed   — thinking presence/absence or budget_tokens changed
        tool_choice_changed     — tool_choice differs
        image_mode_changed      — image content blocks added or removed

    The proxy keeps each session's signature (``_body_signature``) and calls
    ``_diff_signatures`` directly, so it parses each body only once.
    """
    prev = _body_signature(prev_body)
    if prev is None:
        return []
    curr = _body_signature(curr_body)
    if curr is None:
        return []
    return _diff_signatures(prev, curr)


# ---------------------------------------------------------------------------
# DB write helper
# ---------------------------------------------------------------------------


# A UTF-16 surrogate on its own: text that UTF-8, and so SQLite, cannot encode.
_LONE_SURROGATE = re.compile("[\ud800-\udfff]")

# Event types whose values are request text (tools, system prompt, thinking,
# tool_choice JSON). Only a digest of these is stored.
_DIGESTED_EVENT_TYPES = frozenset(
    {"tools_changed", "system_changed", "thinking_mode_changed", "tool_choice_changed"}
)
# Values the detector itself produces; they hold no request text.
_LABEL_VALUES = frozenset({"has_images", "no_images"})


def _value_bytes(value: Any) -> bytes:
    if isinstance(value, (bytes, bytearray, memoryview)):
        return bytes(value)
    if not isinstance(value, str):
        value = str(value)
    return value.encode("utf-8", "surrogatepass")


def _json_blocks(value: Any) -> Optional[list]:
    """The top-level list a compared JSON value holds, or None."""
    if not isinstance(value, str):
        return None
    try:
        parsed = json.loads(value)
    except (ValueError, RecursionError):
        return None
    return parsed if isinstance(parsed, list) else None


def _first_changed_block(before: Optional[list], after: Optional[list]) -> Optional[int]:
    if before is None or after is None:
        return None
    for index, (old, new) in enumerate(zip(before, after)):
        if old != new:
            return index
    return min(len(before), len(after)) if len(before) != len(after) else None


def _value_digest(value: Any, blocks: Optional[list], changed: Optional[int]) -> Optional[str]:
    """Structural metadata for one compared value: no request text.

    The stored JSON object holds the SHA-256 of the value's UTF-8 bytes (a
    lone surrogate encoded as ``surrogatepass`` writes it), its byte count, an
    estimated token count (bytes / 4, rounded up), the number of top-level
    blocks when the value is a JSON list, and the index of the first block
    that differs from the other side of the event.
    """
    if value is None:
        return None
    raw = _value_bytes(value)
    return json.dumps(
        {
            "sha256": hashlib.sha256(raw).hexdigest(),
            "bytes": len(raw),
            "tokens_est": (len(raw) + 3) // 4,
            "blocks": len(blocks) if blocks is not None else None,
            "changed_block_index": changed,
        },
        sort_keys=True,
    )


def _stored_event_values(event: CacheInvalidatorEvent) -> tuple:
    """The before/after columns stored for one event: digests, never raw text.

    The image labels the detector writes are kept as they are; any other value,
    of any event type, is stored as ``_value_digest``.
    """
    before, after = event.before_value, event.after_value
    if (
        event.event_type not in _DIGESTED_EVENT_TYPES
        and before in _LABEL_VALUES
        and after in _LABEL_VALUES
    ):
        return before, after
    before_blocks, after_blocks = _json_blocks(before), _json_blocks(after)
    changed = _first_changed_block(before_blocks, after_blocks)
    return (
        _value_digest(before, before_blocks, changed),
        _value_digest(after, after_blocks, changed),
    )


def _write_cache_invalidator_events(
    db_path: str,
    request_id: Any,
    session_id: Optional[str],
    events: List[CacheInvalidatorEvent],
) -> None:
    """Write detected cache invalidator events to the cache_invalidator_events table.

    Each before/after value is stored as ``_stored_event_values`` gives it: a
    SHA-256 digest with byte, token and block counts, never the request's
    system prompt, tools or other text. Fail-open: exceptions are swallowed so
    a DB write failure never breaks a request. A session id holding a lone
    surrogate is reported and the request's events are not written: a session
    id is plain text, and no spelling of the surrogate would stay apart from a
    session id that spells its escape literally. The proxy calls
    ``_submit_cache_invalidator_events``, which runs this on a background
    thread.
    """
    if not events:
        return
    if isinstance(session_id, str) and _LONE_SURROGATE.search(session_id):
        logger.warning(
            "cache_invalidator_events: session_id holds a lone surrogate, which "
            "UTF-8 cannot encode; %d event(s) not written",
            len(events),
        )
        return
    try:
        rows = [
            (request_id, session_id, event.event_type, *_stored_event_values(event))
            for event in events
        ]
        with closing(sqlite3.connect(str(db_path))) as conn:
            conn.executemany(
                "INSERT INTO cache_invalidator_events "
                "(request_id, session_id, timestamp, event_type, before_value, after_value) "
                "VALUES (?, ?, datetime('now'), ?, ?, ?)",
                rows,
            )
            conn.commit()
    except Exception:
        pass  # fail-open: never break a request over telemetry writes


# ---------------------------------------------------------------------------
# Background writer
# ---------------------------------------------------------------------------

# Pending writes beyond this are dropped (and counted) rather than queued.
_WRITE_QUEUE_MAX = 256
_writer_lock = threading.Lock()
_writer_queue: Optional["queue.Queue[Any]"] = None
_writer_pid: Optional[int] = None
_dropped_writes = 0


def _writer_loop(pending: "queue.Queue[Any]") -> None:
    while True:
        item = pending.get()
        try:
            if isinstance(item, threading.Event):
                item.set()
            else:
                _write_cache_invalidator_events(*item)
        except Exception:
            pass  # fail-open
        finally:
            pending.task_done()


def _writer() -> "queue.Queue[Any]":
    """The background writer's queue, started on first use in each process."""
    global _writer_queue, _writer_pid
    with _writer_lock:
        if _writer_queue is None or _writer_pid != os.getpid():
            pending: "queue.Queue[Any]" = queue.Queue(maxsize=_WRITE_QUEUE_MAX)
            threading.Thread(
                target=_writer_loop,
                args=(pending,),
                name="tokenpak-cache-invalidator-writer",
                daemon=True,
            ).start()
            _writer_queue, _writer_pid = pending, os.getpid()
        return _writer_queue


def _submit_cache_invalidator_events(
    db_path: Any,
    request_id: Any,
    session_id: Optional[str],
    events: List[CacheInvalidatorEvent],
) -> bool:
    """Queue events for ``_write_cache_invalidator_events`` off the request thread.

    Returns False, without blocking, when there is nothing to write or the
    queue is full; a full queue drops the batch and counts it.
    """
    global _dropped_writes
    if not events:
        return False
    try:
        _writer().put_nowait((str(db_path), request_id, session_id, list(events)))
    except queue.Full:
        with _writer_lock:
            _dropped_writes += 1
        logger.debug(
            "cache_invalidator_events: writer queue full; %d event(s) dropped", len(events)
        )
        return False
    return True


def _flush_cache_invalidator_writes(timeout: float = 5.0) -> bool:
    """Wait until every write queued before this call has run (tests, shutdown)."""
    with _writer_lock:
        pending = _writer_queue if _writer_pid == os.getpid() else None
    if pending is None:
        return True
    marker = threading.Event()
    try:
        pending.put(marker, timeout=timeout)
    except queue.Full:
        return False
    return marker.wait(timeout)


atexit.register(_flush_cache_invalidator_writes, 2.0)


# ---------------------------------------------------------------------------
# Tracking key
# ---------------------------------------------------------------------------

# Bytes of the canonical system value that identify a request stream.
_SYSTEM_KEY_PREFIX_BYTES = 256


def _tracking_key(session_id: str, model: Any, signature: _BodySignature) -> tuple:
    """Key a request stream by ``(session_id, model, system_hash_prefix)``.

    A subagent shares its parent's session id but opens with a different
    system prompt (and often another model), so keying by all three keeps
    its requests from being compared with the parent's and logged as false
    invalidations. ``system_hash_prefix`` is the SHA-256 (first 16 hex
    digits) of the first 256 bytes of the canonical system value. The
    tradeoff: a change inside those first bytes starts a new stream and is
    not logged as ``system_changed``; changes after them are.
    """
    prefix = hashlib.sha256(signature.system[:_SYSTEM_KEY_PREFIX_BYTES]).hexdigest()[:16]
    return (session_id, model if isinstance(model, str) else repr(model), prefix)
