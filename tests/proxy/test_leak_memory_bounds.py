"""Offline regressions for the cache invalidator memory bound."""

from __future__ import annotations

import contextlib
import hashlib
import http.client
import json
import logging
import sys
from typing import Iterator

import pytest

# ---------------------------------------------------------------------------
# Cache-invalidator session cache
# ---------------------------------------------------------------------------


def test_session_cache_holds_at_most_its_byte_cap(monkeypatch) -> None:
    from tokenpak.proxy.cache_invalidator import _body_signature, _SessionBodyCache

    monkeypatch.setenv("TOKENPAK_CACHE_INVALIDATOR_MAX_BYTES", str(4 << 20))
    cache = _SessionBodyCache(maxsize=100)
    for i in range(20):
        cache.put(f"session-{i}", _body_signature(_body([], system="x" * (1 << 20))))
    retained = [cache.get(f"session-{i}") for i in range(20)]
    held = sum(v.nbytes for v in retained if v is not None)
    assert held <= 4 << 20
    # The most recent sessions survive, the oldest are evicted first.
    assert retained[-1] is not None and retained[0] is None


def test_oversized_entry_is_not_kept(monkeypatch) -> None:
    from tokenpak.proxy.cache_invalidator import _body_signature, _SessionBodyCache

    monkeypatch.setenv("TOKENPAK_CACHE_INVALIDATOR_MAX_BYTES", "1024")
    cache = _SessionBodyCache(maxsize=1)
    small = _body_signature(_body([]))
    huge = _body_signature(_body([], system="z" * 4096))
    assert small is not None and huge is not None
    cache.put("small", small)
    cache.put("huge", huge)
    assert cache.get("huge") is None
    assert cache.get("small") == small
    cache.put("small", huge)
    assert cache.get("small") is None
    assert cache.nbytes == 0


def test_cache_hit_refreshes_eviction_order() -> None:
    from tokenpak.proxy.cache_invalidator import _body_signature, _SessionBodyCache

    signature = _body_signature(_body([]))
    assert signature is not None
    cache = _SessionBodyCache(max_bytes=2 * signature.nbytes)
    cache.put("first", signature)
    cache.put("second", signature)
    assert cache.get("first") == signature
    cache.put("third", signature)
    assert cache.get("second") is None
    assert cache.get("first") == cache.get("third") == signature


MODEL = "claude-opus-4-8"
# Request streams are keyed by the first 256 bytes of the system prompt
# (cache_invalidator._tracking_key), so system prompts that are compared share
# a prefix longer than that.
SYSTEM_PREFIX = "You are a test assistant. " * 12


def _key(session: str, body: bytes, model: str = MODEL) -> tuple:
    """The session cache key the proxy uses for ``body`` in ``session``."""
    from tokenpak.proxy.cache_invalidator import _body_signature, _tracking_key

    signature = _body_signature(body)
    assert signature is not None
    return _tracking_key(session, model, signature)


def _body(
    tools: list[str],
    *,
    system: str = "sys",
    size: int = 0,
    images: bool = False,
    stream: bool | None = None,
) -> bytes:
    content: list[dict[str, object]] = [{"type": "text", "text": "q" * size}]
    if images:
        content.append({"type": "image", "source": {"type": "base64", "data": "AA=="}})
    request: dict[str, object] = {
        "model": MODEL,
        "system": system,
        "tools": [{"name": t, "input_schema": {"type": "object"}} for t in tools],
        "messages": [{"role": "user", "content": content}],
    }
    if stream is not None:
        request["stream"] = stream
    return json.dumps(request).encode()


@pytest.mark.parametrize(
    "prev,curr,expected",
    [
        (_body(["a", "b"]), _body(["a", "b"], size=50), []),
        (_body(["a", "b"]), _body(["b", "a"]), []),
        (_body(["a"]), _body(["a", "c"]), ["tools_changed"]),
        (_body(["a"], system="one"), _body(["a"], system="two"), ["system_changed"]),
        (_body(["a"]), _body(["a"], images=True), ["image_mode_changed"]),
        (
            b'{"thinking":{"budget_tokens":1000}}',
            b'{"thinking":{"budget_tokens":2000}}',
            ["thinking_mode_changed"],
        ),
        (
            b'{"tool_choice":{"type":"auto"}}',
            b'{"tool_choice":{"type":"any"}}',
            ["tool_choice_changed"],
        ),
        (b"not json", _body(["a"]), []),
        (_body(["a"]), b"[1, 2]", []),
    ],
    ids=[
        "same",
        "reordered-tools",
        "added-tool",
        "system",
        "images",
        "thinking",
        "tool-choice",
        "bad-prev",
        "non-object",
    ],
)
def test_signature_diff_matches_the_body_detector(
    prev: bytes, curr: bytes, expected: list[str]
) -> None:
    from tokenpak.proxy.cache_invalidator import (
        _body_signature,
        _detect_cache_invalidators,
        _diff_signatures,
    )

    assert [event.event_type for event in _detect_cache_invalidators(prev, curr)] == expected
    p, c = _body_signature(prev), _body_signature(curr)
    via_signatures = _diff_signatures(p, c) if p is not None and c is not None else []
    assert via_signatures == _detect_cache_invalidators(prev, curr)


@contextlib.contextmanager
def _running_proxy(tmp_path, monkeypatch, stub_upstream) -> Iterator[int]:
    """A real in-process ProxyServer in front of the stub upstream; yields its port.

    The proxy shares state with every other test in the process, so each run
    gets its own and leaves the process's as it found it:

    - Degradation events go to one tracker, and ``/health`` reports
      ``degraded`` for 10 minutes after one. A body that is not a JSON object,
      sent on a route other than Claude Code's, makes the compression hook fail
      and records such an event.
    - The circuit breaker and rate-limit registries keep a breaker for each
      upstream host, here ``127.0.0.1``; an open one from another test would
      refuse these requests.
    - Events are written to ``config.MONITOR_DB``, which resolves
      ``TOKENPAK_DB`` again on each read unless a value is set on the module.
      Undoing ``monkeypatch.setattr`` of it in another test leaves that test's
      path set there, so the run sets its own path in the module's namespace,
      which ``monkeypatch.setitem`` puts back exactly, absent or not.
    """
    from tests.proxy._proxy_subprocess import free_port
    from tokenpak.proxy import cache_invalidator, circuit_breaker, degradation, router
    from tokenpak.proxy import config as proxy_config
    from tokenpak.proxy import server as server_module
    from tokenpak.proxy.monitor import Monitor
    from tokenpak.proxy.server import ProxyServer

    process_tracker = degradation.get_degradation_tracker()
    process_events = process_tracker.get_recent(limit=degradation.DegradationTracker._MAX_EVENTS)
    process_registries = (circuit_breaker._registry, circuit_breaker._rl_registry)
    process_breakers = [
        None if registry is None else sorted(registry.all_statuses())
        for registry in process_registries
    ]
    monkeypatch.setattr(degradation, "_tracker", degradation.DegradationTracker())
    monkeypatch.setattr(circuit_breaker, "_registry", circuit_breaker.CircuitBreakerRegistry())
    monkeypatch.setattr(
        circuit_breaker, "_rl_registry", circuit_breaker.RateLimitCircuitBreakerRegistry()
    )
    db = tmp_path / "monitor.db"
    Monitor(str(db))
    monkeypatch.setenv("TOKENPAK_DB", str(db))
    monkeypatch.setitem(vars(proxy_config), "MONITOR_DB", str(db))
    monkeypatch.setenv("TOKENPAK_CAPSULE_BUILDER", "0")
    monkeypatch.setenv("TOKENPAK_SPEND_GUARD_ENABLED", "0")
    monkeypatch.setenv("TOKENPAK_DLP_ENABLED", "0")
    monkeypatch.setitem(
        router.PROVIDER_URLS, "anthropic", f"http://127.0.0.1:{stub_upstream.server_port}"
    )
    monkeypatch.setattr(cache_invalidator, "_SESSION_CACHE", None)
    http_server_type = server_module._ThreadedHTTPServer
    monkeypatch.setattr(
        server_module,
        "_ThreadedHTTPServer",
        lambda address, handler: http_server_type((address[0], 0), handler),
    )
    proxy = ProxyServer(host="127.0.0.1", port=free_port())
    # Log the stub upstream exactly like a provider host.
    proxy._intercept_hosts = set(router.INTERCEPT_HOSTS) | {"127.0.0.1"}
    proxy.start(blocking=False)
    try:
        assert proxy._server is not None
        yield int(proxy._server.server_address[1])
    finally:
        proxy.stop()
    assert degradation.get_degradation_tracker() is not process_tracker
    assert (
        process_tracker.get_recent(limit=degradation.DegradationTracker._MAX_EVENTS)
        == process_events
    )
    run_registries = (circuit_breaker._registry, circuit_breaker._rl_registry)
    assert all(run is not process for run, process in zip(run_registries, process_registries))
    assert [
        None if registry is None else sorted(registry.all_statuses())
        for registry in process_registries
    ] == process_breakers


def _post_messages(
    port: int, body: bytes, headers: dict[str, str], *, path: str = "/v1/messages"
) -> int:
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=60)
    try:
        conn.request(
            "POST",
            path,
            body=body,
            headers={
                "Content-Type": "application/json",
                "x-api-key": "test-key",
                "anthropic-version": "2023-06-01",
                **headers,
            },
        )
        resp = conn.getresponse()
        resp.read()
        return resp.status
    finally:
        conn.close()


@pytest.mark.timeout(180)
def test_proxy_caches_a_signature_not_the_request_body(
    tmp_path, monkeypatch, stub_upstream
) -> None:
    from tokenpak.proxy import cache_invalidator

    session = "signature-session"
    with _running_proxy(tmp_path, monkeypatch, stub_upstream) as port:
        for _ in range(3):
            body = _body(["read", "write"], size=256 << 10)
            assert _post_messages(port, body, {"X-Claude-Code-Session-Id": session}) == 200
    entry = cache_invalidator._get_session_cache().get(_key(session, _body(["read", "write"])))
    assert entry is not None
    assert entry == cache_invalidator._body_signature(_body(["read", "write"]))
    assert entry.nbytes < 1024


def _retained_size(entry: object) -> int:
    """Bytes a session cache entry keeps alive, whatever form the cache stores."""
    size = sys.getsizeof(entry)
    if isinstance(entry, tuple):
        size += sum(sys.getsizeof(field) for field in entry if isinstance(field, (bytes, str)))
    return size


@pytest.mark.timeout(180)
@pytest.mark.parametrize(
    "session_header",
    ["X-Claude-Code-Session-Id", "X-TokenPak-Session"],
    ids=["claude-code-route", "tokenpak-route"],
)
def test_proxy_session_cache_does_not_keep_large_request_bodies(
    tmp_path, monkeypatch, stub_upstream, session_header: str
) -> None:
    """Large conversations through the proxy leave only small per-session entries.

    The cache once kept each session's last raw request body. In the memory
    replay (2.5 MB Claude Code turns across 120 sessions) that held 100 bodies,
    266 MB, after the run. Both request routes and both response modes write
    the cache, so each is driven here; the measure does not depend on what
    type the cache stores.
    """
    from tokenpak.proxy import cache_invalidator

    sessions = [f"large-body-{i}" for i in range(3)]
    body_size = 512 << 10
    with _running_proxy(tmp_path, monkeypatch, stub_upstream) as port:
        for turn, stream in enumerate((False, True)):
            for session in sessions:
                body = _body(["read", "write"], size=body_size + turn, stream=stream)
                assert _post_messages(port, body, {session_header: session}) == 200

    cache = cache_invalidator._get_session_cache()
    entries = {session: cache.get(_key(session, _body(["read", "write"]))) for session in sessions}
    # Every session stays tracked, so the detector still sees its next turn.
    assert all(entry is not None for entry in entries.values()), entries.keys()
    retained = {session: _retained_size(entry) for session, entry in entries.items()}
    assert sum(retained.values()) < 16 << 10, retained


def test_byte_cap_counts_bytes_not_characters(monkeypatch) -> None:
    """The cache counts UTF-8 bytes for non-ASCII prompts."""
    import sys

    from tokenpak.proxy.cache_invalidator import _body_signature, _SessionBodyCache

    monkeypatch.setenv("TOKENPAK_CACHE_INVALIDATOR_MAX_BYTES", str(256 << 10))
    cache = _SessionBodyCache(maxsize=100)
    for i in range(20):
        # 20,000 characters, 80 KB in UTF-8.
        sig = _body_signature(_body(["a"], system=f"{i} " + "\U0001d11e" * 20_000))
        assert sig is not None and sig.nbytes >= 4 * 20_000
        cache.put(f"session-{i}", sig)
    held = [cache.get(f"session-{i}") for i in range(20)]
    real = sum(sum(sys.getsizeof(f) for f in e[:4]) for e in held if e is not None)
    assert cache.nbytes <= 256 << 10
    assert real <= 256 << 10
    assert held[-1] is not None and held[0] is None


def test_unicode_event_write_preserves_cache_budget(tmp_path) -> None:
    import sqlite3
    import sys

    from tokenpak.proxy.cache_invalidator import (
        _body_signature,
        _diff_signatures,
        _SessionBodyCache,
        _stored_event_values,
        _write_cache_invalidator_events,
    )

    before_text = "\U0001d11e" * 20_000
    after_text = "\U0001f600" * 20_000
    before = _body_signature(_body([], system=before_text))
    after = _body_signature(_body([], system=after_text))
    assert before is not None and after is not None
    budget = before.nbytes
    cache = _SessionBodyCache(max_bytes=budget)
    cache.put("first", before)

    db = str(tmp_path / "monitor.db")
    conn = sqlite3.connect(db)
    try:
        conn.execute(
            "CREATE TABLE cache_invalidator_events "
            "(request_id, session_id, timestamp, event_type, before_value, after_value)"
        )
        events = _diff_signatures(before, after)
        assert [(e.before_value, e.after_value) for e in events] == [
            (f'"{before_text}"', f'"{after_text}"')
        ]
        _write_cache_invalidator_events(db, None, "first", events)
        rows = conn.execute(
            "SELECT event_type, before_value, after_value FROM cache_invalidator_events"
        ).fetchall()
        # Only digests are stored, never the system prompt text.
        assert rows == [("system_changed", *_stored_event_values(events[0]))]
        assert all(before_text[:1] not in v and after_text[:1] not in v for v in rows[0][1:])
    finally:
        conn.close()

    assert cache.nbytes == before.nbytes == budget
    cache.put("second", after)
    assert cache.get("first") is None
    assert cache.get("second") == after
    assert cache.nbytes == sum(sys.getsizeof(field) for field in after[:4]) <= budget
    cache.put("second", None)
    assert cache.nbytes == 0


# ---------------------------------------------------------------------------
# Default session limit
# ---------------------------------------------------------------------------


def _small_signatures(count: int) -> list:
    """Distinct signatures of small requests, far below the byte budget together."""
    from tokenpak.proxy.cache_invalidator import _body_signature

    signatures = [_body_signature(_body([f"tool-{i}"], system=f"system-{i}")) for i in range(count)]
    assert all(signature is not None for signature in signatures)
    return signatures


def _entries(cache: object, sessions: list[str]) -> list:
    """Each session's entry. Read oldest first, the reads keep the eviction order."""
    return [cache.get(session) for session in sessions]  # type: ignore[attr-defined]


@pytest.mark.parametrize("source", ["constructor", "proxy-singleton"])
def test_default_cache_keeps_100_small_sessions_and_evicts_the_oldest_at_101(
    monkeypatch, source: str
) -> None:
    from tokenpak.proxy import cache_invalidator

    monkeypatch.delenv("TOKENPAK_CACHE_INVALIDATOR_MAX_BYTES", raising=False)
    monkeypatch.setattr(cache_invalidator, "_SESSION_CACHE", None)
    if source == "constructor":
        cache = cache_invalidator._SessionBodyCache()
    else:
        cache = cache_invalidator._get_session_cache()
    signatures = _small_signatures(101)
    sessions = [f"session-{i}" for i in range(101)]

    for session, signature in zip(sessions[:100], signatures[:100]):
        cache.put(session, signature)
    assert len(cache) == 100
    assert _entries(cache, sessions[:100]) == signatures[:100]
    held = sum(signature.nbytes for signature in signatures[:100])
    assert cache.nbytes == held
    # The byte budget stays out of reach, so only the session limit can evict.
    assert held + signatures[100].nbytes < cache_invalidator.DEFAULT_CACHE_MAX_BYTES // 100

    cache.put(sessions[100], signatures[100])
    assert len(cache) == 100
    assert cache.get(sessions[0]) is None
    assert _entries(cache, sessions[1:]) == signatures[1:]
    assert cache.nbytes == held - signatures[0].nbytes + signatures[100].nbytes


def test_default_session_limit_evicts_the_least_recently_used_session(monkeypatch) -> None:
    from tokenpak.proxy.cache_invalidator import _SessionBodyCache

    monkeypatch.delenv("TOKENPAK_CACHE_INVALIDATOR_MAX_BYTES", raising=False)
    cache = _SessionBodyCache()
    signatures = _small_signatures(102)
    for i in range(100):
        cache.put(f"session-{i}", signatures[i])

    # Replacing a stored session's signature evicts nothing.
    cache.put("session-50", signatures[101])
    assert len(cache) == 100
    assert cache.get("session-0") == signatures[0]  # now the most recently used
    cache.put("session-100", signatures[100])
    assert len(cache) == 100
    assert cache.get("session-1") is None
    assert cache.get("session-0") == signatures[0]
    assert cache.get("session-50") == signatures[101]
    assert cache.get("session-100") == signatures[100]


def _events(db: object) -> list[tuple[str, str, str, str]]:
    import sqlite3

    from tokenpak.proxy.cache_invalidator import _flush_cache_invalidator_writes

    # The proxy writes events on a background thread.
    assert _flush_cache_invalidator_writes(30.0)
    with contextlib.closing(sqlite3.connect(str(db))) as conn:
        return conn.execute(
            "SELECT session_id, event_type, before_value, after_value "
            "FROM cache_invalidator_events ORDER BY id"
        ).fetchall()


def _expected_events(session: str, prev: bytes, curr: bytes) -> list[tuple[str, str, str, str]]:
    """The rows the proxy stores for ``prev`` then ``curr``: digests, never raw text."""
    from tokenpak.proxy.cache_invalidator import (
        _body_signature,
        _diff_signatures,
        _stored_event_values,
    )

    p, c = _body_signature(prev), _body_signature(curr)
    assert p is not None and c is not None
    return [(session, e.event_type, *_stored_event_values(e)) for e in _diff_signatures(p, c)]


@pytest.mark.timeout(180)
def test_proxy_default_session_limit_keeps_the_100_most_recent_sessions(
    tmp_path, monkeypatch, stub_upstream
) -> None:
    from tokenpak.proxy import cache_invalidator

    monkeypatch.delenv("TOKENPAK_CACHE_INVALIDATOR_MAX_BYTES", raising=False)
    sessions = [f"limit-{i}" for i in range(101)]
    bodies = [_body([f"tool-{i}"], system=f"{SYSTEM_PREFIX}system-{i}") for i in range(101)]
    changed = [_body([f"tool-{i}"], system=f"{SYSTEM_PREFIX}changed-{i}") for i in range(2)]
    keys = [_key(session, body) for session, body in zip(sessions, bodies)]
    with _running_proxy(tmp_path, monkeypatch, stub_upstream) as port:
        for session, body in zip(sessions[:100], bodies[:100]):
            assert _post_messages(port, body, {"X-Claude-Code-Session-Id": session}) == 200
        cache = cache_invalidator._get_session_cache()
        assert len(cache) == 100
        held = cache.nbytes
        assert held < cache_invalidator.DEFAULT_CACHE_MAX_BYTES // 100

        assert _post_messages(port, bodies[100], {"X-Claude-Code-Session-Id": sessions[100]}) == 200
        assert len(cache) == 100
        assert cache.get(keys[0]) is None
        expected = [cache_invalidator._body_signature(body) for body in bodies[1:]]
        assert _entries(cache, keys[1:]) == expected

        # The oldest survivor is still compared; the evicted session starts over.
        for session, body in ((sessions[1], changed[1]), (sessions[0], changed[0])):
            assert _post_messages(port, body, {"X-Claude-Code-Session-Id": session}) == 200
    assert _events(tmp_path / "monitor.db") == _expected_events(sessions[1], bodies[1], changed[1])


@pytest.mark.timeout(180)
def test_proxy_body_without_a_signature_leaves_the_cache_unchanged(
    tmp_path, monkeypatch, stub_upstream
) -> None:
    """A non-object body has no system prompt, so it belongs to no request stream.

    Streams are keyed by session, model and system prompt prefix. A body
    without a signature cannot name its stream, so it neither refreshes nor
    replaces any entry, and the least recently compared stream is evicted.
    """
    from tokenpak.proxy import cache_invalidator

    monkeypatch.delenv("TOKENPAK_CACHE_INVALIDATOR_MAX_BYTES", raising=False)
    sessions = [f"recent-{i}" for i in range(101)]
    bodies = [_body([f"tool-{i}"], system=f"system-{i}") for i in range(101)]
    keys = [_key(session, body) for session, body in zip(sessions, bodies)]
    with _running_proxy(tmp_path, monkeypatch, stub_upstream) as port:
        for session, body in zip(sessions[:100], bodies[:100]):
            assert _post_messages(port, body, {"X-Claude-Code-Session-Id": session}) == 200
        assert _post_messages(port, b"[1]", {"X-Claude-Code-Session-Id": sessions[0]}) == 200
        cache = cache_invalidator._get_session_cache()
        assert len(cache) == 100
        assert _post_messages(port, bodies[100], {"X-Claude-Code-Session-Id": sessions[100]}) == 200
        assert len(cache) == 100
        assert cache.get(keys[0]) is None
        expected = [cache_invalidator._body_signature(body) for body in bodies[1:]]
        assert _entries(cache, keys[1:]) == expected


# ---------------------------------------------------------------------------
# A request that is not a JSON object between two valid requests
# ---------------------------------------------------------------------------

# Bodies that parse as JSON but not as an object, one for each JSON value type.
NON_OBJECT_BODIES = {
    "array-empty": b"[]",
    "array": b"[1, 2]",
    "array-of-a-request": b"[" + _body(["read"]) + b"]",
    "string": b'"text"',
    "string-empty": b'""',
    "string-lone-surrogate": b'"\\ud800"',
    "zero": b"0",
    "negative": b"-1",
    "fraction": b"1.5",
    "float-overflow": b"1e400",
    "true": b"true",
    "false": b"false",
    "null": b"null",
    "nan": b"NaN",
    "infinity": b"Infinity",
    "negative-infinity": b"-Infinity",
    "array-too-deep": b"[" * 100_000 + b"]" * 100_000,
}


def _with_code_unit(unit: bytes, encoding: str) -> bytes:
    """``{"system": "<unit>"}`` in ``encoding``, with ``unit`` as raw bytes."""
    return '{"system": "'.encode(encoding) + unit + '"}'.encode(encoding)


# Bodies the detector cannot read at all. Lone surrogates encoded in each
# encoding json.loads detects are unreadable: json.loads would accept them,
# the detector decodes strictly (cache_invalidator module docstring).
UNREADABLE_BODIES = {
    "not-json": b"not json",
    "whitespace": b"   ",
    "truncated-object": b'{"system": "a"',
    "trailing-data": b'{"system": "a"} x',
    "invalid-utf8": b'{"system": "\xff"}',
    "encoded-surrogate": b'{"system": "\xed\xa0\x80"}',
    "encoded-surrogate-pair": b'{"system": "\xed\xa0\xbd\xed\xb8\x80"}',
    "utf-16-lone-surrogate": b"\xff\xfe" + _with_code_unit(b"\x00\xd8", "utf-16-le"),
    "utf-16-le-lone-surrogate": _with_code_unit(b"\x00\xdc", "utf-16-le"),
    "utf-16-be-lone-surrogate": _with_code_unit(b"\xd8\x00", "utf-16-be"),
    "utf-16-odd-length": '{"system": "a"}'.encode("utf-16-le") + b"\x00",
    "utf-32-surrogate": b"\xff\xfe\x00\x00" + _with_code_unit(b"\x00\xd8\x00\x00", "utf-32-le"),
    "utf-32-be-surrogate": _with_code_unit(b"\x00\x00\xd8\x00", "utf-32-be"),
    "integer-over-digit-limit": b"1" * 5000,
    "object-integer-over-digit-limit": b'{"system": ' + b"1" * 5000 + b"}",
    "object-too-deep": b'{"system": ' + b"[" * 100_000 + b"]" * 100_000 + b"}",
}
NO_SIGNATURE_BODIES = {**NON_OBJECT_BODIES, **UNREADABLE_BODIES}


def _request(**fields: object) -> bytes:
    request: dict[str, object] = {
        "model": MODEL,
        "system": SYSTEM_PREFIX + "before",
        "tools": [{"name": "read", "input_schema": {"type": "object"}}],
        "messages": [{"role": "user", "content": [{"type": "text", "text": "hello"}]}],
    }
    request.update(fields)
    return json.dumps(request).encode()


FIRST = _request()
# Same signature as FIRST: only the message text differs.
EQUIVALENT = _request(messages=[{"role": "user", "content": "another question"}])
# Every compared field differs from FIRST.
CHANGED = _request(
    system=SYSTEM_PREFIX + "after",
    tools=[
        {"name": "read", "input_schema": {"type": "object"}},
        {"name": "write", "input_schema": {"type": "object"}},
    ],
    thinking={"type": "enabled", "budget_tokens": 2048},
    tool_choice={"type": "any"},
    messages=[
        {
            "role": "user",
            "content": [{"type": "image", "source": {"type": "base64", "data": "AA=="}}],
        }
    ],
)


@pytest.mark.parametrize("body", list(NO_SIGNATURE_BODIES.values()), ids=list(NO_SIGNATURE_BODIES))
def test_body_without_an_object_has_no_signature(body: bytes) -> None:
    from tokenpak.proxy.cache_invalidator import _body_signature, _detect_cache_invalidators

    assert _body_signature(body) is None
    assert _detect_cache_invalidators(FIRST, body) == []
    assert _detect_cache_invalidators(body, CHANGED) == []


def test_utf8_byte_order_mark_is_ignored() -> None:
    from tokenpak.proxy.cache_invalidator import _body_signature

    assert _body_signature(b"\xef\xbb\xbf" + FIRST) == _body_signature(FIRST) is not None
    assert _body_signature(bytearray(FIRST)) == _body_signature(FIRST.decode()) is not None


# Each encoding that json.loads detects from the first bytes of a body, as the
# request hook reads it. utf-8-sig is UTF-8 after a byte order mark.
DETECTED_ENCODINGS = [
    "utf-8-sig",
    "utf-16",
    "utf-16-le",
    "utf-16-be",
    "utf-32",
    "utf-32-le",
    "utf-32-be",
]
# A request outside ASCII and the Basic Multilingual Plane, so UTF-16 needs a
# surrogate pair for it.
NON_ASCII = _request(system="caf\u00e9 \U0001d11e")


@pytest.mark.parametrize("encoding", DETECTED_ENCODINGS)
def test_each_detected_encoding_is_read_like_utf8(encoding: str) -> None:
    from tokenpak.proxy.cache_invalidator import _body_signature, _detect_cache_invalidators

    for body in (FIRST, CHANGED, NON_ASCII):
        encoded = body.decode().encode(encoding)
        assert _body_signature(encoded) == _body_signature(body) is not None
    assert _detect_cache_invalidators(FIRST, CHANGED.decode().encode(encoding)) == (
        _detect_cache_invalidators(FIRST, CHANGED)
    )
    assert _detect_cache_invalidators(NON_ASCII.decode().encode(encoding), NON_ASCII) == []


@pytest.mark.parametrize("wrap", [bytearray, memoryview])
def test_other_byte_buffers_are_read_like_bytes(wrap: type) -> None:
    from tokenpak.proxy.cache_invalidator import _body_signature

    assert _body_signature(wrap(FIRST)) == _body_signature(FIRST) is not None
    for encoding in DETECTED_ENCODINGS:
        encoded = NON_ASCII.decode().encode(encoding)
        assert _body_signature(wrap(encoded)) == _body_signature(NON_ASCII) is not None
    for body in UNREADABLE_BODIES.values():
        assert _body_signature(wrap(body)) is None


def test_released_memoryview_has_no_signature() -> None:
    from tokenpak.proxy.cache_invalidator import _body_signature

    view = memoryview(FIRST)
    view.release()
    assert _body_signature(view) is None


UNSUPPORTED_BODIES = {
    "none": None,
    "true": True,
    "zero": 0,
    "int": 123,
    "float": 1.5,
    "list-of-ints": [123, 125],
    "tuple-of-ints": (123, 125),
    "dict": {"system": "a"},
    "object": object(),
}


@pytest.mark.parametrize("body", list(UNSUPPORTED_BODIES.values()), ids=list(UNSUPPORTED_BODIES))
def test_body_of_an_unsupported_type_is_refused(body: object) -> None:
    """Only a str or a bytes-like body is read; ``bytes()`` would turn ints into bytes.

    ``json.loads`` raises TypeError for these types, and so does the detector.
    """
    from tokenpak.proxy.cache_invalidator import _body_signature, _detect_cache_invalidators

    with pytest.raises(TypeError):
        _body_signature(body)  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        _detect_cache_invalidators(FIRST, body)  # type: ignore[arg-type]


def test_changed_request_differs_in_every_compared_field() -> None:
    assert [event[1] for event in _expected_events("s", FIRST, CHANGED)] == [
        "tools_changed",
        "system_changed",
        "thinking_mode_changed",
        "tool_choice_changed",
        "image_mode_changed",
    ]
    assert _expected_events("s", FIRST, EQUIVALENT) == []


@pytest.mark.timeout(180)
@pytest.mark.parametrize("outcome", ["equivalent", "changed"])
def test_proxy_compares_across_a_request_that_is_not_a_json_object(
    tmp_path, monkeypatch, stub_upstream, outcome: str
) -> None:
    """A request without a signature leaves the session's last signature in place.

    The detector compares the cache-relevant fields of a session's requests. A
    body that is not a JSON object has none of those fields and is not a
    request a provider can serve, so the next valid request is compared with
    the last valid one. A changed request then logs each change and an
    equivalent request logs none. Each body without a signature sits between
    the two valid requests of its own session.
    """
    from tokenpak.proxy import cache_invalidator

    last = CHANGED if outcome == "changed" else EQUIVALENT
    expected: list[tuple[str, str, str, str]] = []
    with _running_proxy(tmp_path, monkeypatch, stub_upstream) as port:
        for name, middle in NO_SIGNATURE_BODIES.items():
            session = f"{name}-{outcome}"
            headers = {"X-Claude-Code-Session-Id": session}
            for body in (FIRST, middle, last):
                assert _post_messages(port, body, headers) == 200, (session, body[:40])
            entry = cache_invalidator._get_session_cache().get(_key(session, last))
            assert entry == cache_invalidator._body_signature(last), session
            expected += _expected_events(session, FIRST, last)
        assert stub_upstream.request_count == 3 * len(NO_SIGNATURE_BODIES)
    assert len(expected) == (5 if outcome == "changed" else 0) * len(NO_SIGNATURE_BODIES)
    assert _events(tmp_path / "monitor.db") == expected


@pytest.mark.timeout(180)
@pytest.mark.parametrize(
    "path",
    [
        "/v1/messages",
        "/v1/chat/completions",
        "/v1/responses",
        "/v1beta/models/gemini-test:generateContent",
        "/v1beta/models/gemini-test:streamGenerateContent",
    ],
)
@pytest.mark.parametrize(
    "session_header",
    ["X-Claude-Code-Session-Id", "X-TokenPak-Session", "session-id", "thread-id", None],
    ids=["claude-code", "tokenpak", "codex-session", "codex-thread", "model-fallback"],
)
def test_proxy_session_routes_compare_across_a_non_object_request(
    tmp_path, monkeypatch, stub_upstream, session_header: str | None, path: str
) -> None:
    """Each model route preserves the signature and enforces the byte cap."""
    from tokenpak.proxy import cache_invalidator

    if path != "/v1/messages":
        path = f"http://127.0.0.1:{stub_upstream.server_port}{path}"
    # A Gemini address names the model of the request.
    in_url = "/models/gemini-test:" in path
    model = "gemini-test" if in_url else "claude-route-check"
    first, changed = _request(model=model), _request(model=model, system=SYSTEM_PREFIX + "after")
    headers = {session_header: "route-session"} if session_header else {}
    session = "route-session" if session_header else model
    other_model = "gemini-other" if in_url else "claude-route-other"
    other_path = path.replace("gemini-test", other_model)
    other = _request(model=other_model)
    other_headers = {session_header: "other-session"} if session_header else {}
    other_session = "other-session" if session_header else other_model
    first_sig = cache_invalidator._body_signature(first)
    changed_sig = cache_invalidator._body_signature(changed)
    other_sig = cache_invalidator._body_signature(other)
    assert first_sig is not None and changed_sig is not None and other_sig is not None
    budget = max(first_sig.nbytes, changed_sig.nbytes, other_sig.nbytes)
    monkeypatch.setenv("TOKENPAK_CACHE_INVALIDATOR_MAX_BYTES", str(budget))

    with _running_proxy(tmp_path, monkeypatch, stub_upstream) as port:
        assert _post_messages(port, first, headers, path=path) == 200
        cache = cache_invalidator._get_session_cache()
        key = _key(session, first, model)
        assert key == _key(session, changed, model)
        for body in (b"[1, 2]", b"null"):
            assert _post_messages(port, body, headers, path=path) == 200
            assert cache.get(key) == first_sig
        assert _post_messages(port, changed, headers, path=path) == 200
        assert cache.get(key) == changed_sig
        assert _post_messages(port, other, other_headers, path=other_path) == 200
        assert cache.get(key) is None
        assert cache.get(_key(other_session, other, other_model)) == other_sig
        assert cache.nbytes == other_sig.nbytes <= budget
    assert _events(tmp_path / "monitor.db") == _expected_events(session, first, changed)


@pytest.mark.timeout(180)
@pytest.mark.parametrize("encoding", ["utf-16", "utf-16-be", "utf-32"])
@pytest.mark.parametrize(
    "session_header",
    ["X-TokenPak-Session", "X-Claude-Code-Session-Id"],
    ids=["tokenpak", "claude-code"],
)
def test_proxy_compares_a_request_sent_in_utf16_or_utf32(
    tmp_path, monkeypatch, stub_upstream, session_header: str, encoding: str
) -> None:
    """A changed request in another encoding json.loads detects is logged.

    On a route other than Claude Code's, the request hook adds cache markers
    to this request's tools and system prompt, so it re-encodes the body and
    the provider gets the changed request as UTF-8 JSON; not logging it would
    be a false negative. The Claude Code route forwards the bytes unchanged,
    and a change logged there is at most a false positive.
    """
    headers = {session_header: "encoded"}
    with _running_proxy(tmp_path, monkeypatch, stub_upstream) as port:
        assert _post_messages(port, FIRST, headers) == 200
        assert _post_messages(port, CHANGED.decode().encode(encoding), headers) == 200
        forwarded = stub_upstream.last_request_body
        assert _post_messages(port, FIRST, headers) == 200
    if session_header == "X-TokenPak-Session":
        # The hook adds cache markers, so compare what the request changed.
        sent = json.loads(forwarded.decode("utf-8"))
        assert [tool["name"] for tool in sent["tools"]] == ["read", "write"]
        assert sent["tool_choice"] == {"type": "any"}
    assert _events(tmp_path / "monitor.db") == (
        _expected_events("encoded", FIRST, CHANGED) + _expected_events("encoded", CHANGED, FIRST)
    )


# ---------------------------------------------------------------------------
# Text that UTF-8 cannot encode in an event value or the session id
# ---------------------------------------------------------------------------

LONE_SURROGATE = "\ud800"
# The same six characters as text, which JSON writes with an escaped backslash.
LITERAL_ESCAPE = "\\ud800"
# Each compared field that reaches an event value, holding a given text.
TEXT_FIELDS = {
    "tools": (
        "tools_changed",
        lambda text: {
            "tools": [{"name": "read", "description": text, "input_schema": {"type": "object"}}]
        },
    ),
    "system": ("system_changed", lambda text: {"system": f"{SYSTEM_PREFIX}after {text}"}),
    "thinking": (
        "thinking_mode_changed",
        lambda text: {"thinking": {"type": "enabled", "budget_tokens": 1024, "note": text}},
    ),
    "tool_choice": (
        "tool_choice_changed",
        lambda text: {"tool_choice": {"type": "tool", "name": text}},
    ),
}
WITH_IMAGE = [
    {"role": "user", "content": [{"type": "image", "source": {"type": "base64", "data": "AA=="}}]}
]


def _cache_invalidator_warnings(caplog) -> list[str]:
    return [
        record.getMessage()
        for record in caplog.records
        if record.name == "tokenpak.proxy.cache_invalidator" and record.levelno == logging.WARNING
    ]


DIGEST_KEYS = {"blocks", "bytes", "changed_block_index", "sha256", "tokens_est"}


def _digest(value: str | bytes) -> dict[str, object]:
    raw = value if isinstance(value, bytes) else value.encode("utf-8", "surrogatepass")
    return {
        "sha256": hashlib.sha256(raw).hexdigest(),
        "bytes": len(raw),
        "tokens_est": (len(raw) + 3) // 4,
    }


def _assert_digest(stored: object, value: str | bytes) -> dict[str, object]:
    """``stored`` is the digest of ``value``: hash and counts, no request text."""
    assert isinstance(stored, str)
    parsed = json.loads(stored)
    assert set(parsed) == DIGEST_KEYS
    assert {k: parsed[k] for k in ("sha256", "bytes", "tokens_est")} == _digest(value)
    return parsed


@pytest.mark.timeout(180)
@pytest.mark.parametrize("field", list(TEXT_FIELDS))
@pytest.mark.parametrize(
    "session_header",
    ["X-Claude-Code-Session-Id", "X-TokenPak-Session"],
    ids=["claude-code", "tokenpak"],
)
def test_proxy_stores_a_lone_surrogate_value_as_a_digest_and_keeps_sibling_events(
    tmp_path, monkeypatch, stub_upstream, caplog, session_header: str, field: str
) -> None:
    """A lone surrogate in one compared field does not lose the request's events.

    Values are stored as SHA-256 digests of their UTF-8 bytes, with the
    surrogate encoded as ``surrogatepass`` writes it, so nothing is refused,
    nothing is reported, and the surrogate's digest stays apart from the digest
    of the same escape written as text. The clean image event of the same
    request keeps its labels. Requests are served as before.
    """
    caplog.set_level(logging.WARNING, logger="tokenpak.proxy.cache_invalidator")
    event_type, fields = TEXT_FIELDS[field]
    malformed = _request(**fields(LONE_SURROGATE), messages=WITH_IMAGE)
    literal = _request(**fields(LITERAL_ESCAPE), messages=WITH_IMAGE)
    assert LONE_SURROGATE.encode("utf-8", "surrogatepass") not in malformed
    session = f"text-{field}"
    with _running_proxy(tmp_path, monkeypatch, stub_upstream) as port:
        for body in (FIRST, b"[1, 2]", malformed, literal):
            assert _post_messages(port, body, {session_header: session}) == 200
    expected = _expected_events(session, FIRST, malformed) + _expected_events(
        session, malformed, literal
    )
    rows = _events(tmp_path / "monitor.db")
    assert rows == expected
    assert [row[1] for row in rows] == [event_type, "image_mode_changed", event_type]
    # The clean sibling event of the same request keeps its labels.
    assert rows[1] == (session, "image_mode_changed", "no_images", "has_images")
    # The surrogate's digest is the same on both sides and differs from the
    # digest of the escape written as text.
    for value in (rows[0][2], rows[0][3], rows[2][2], rows[2][3]):
        assert set(json.loads(value)) == DIGEST_KEYS
    assert rows[0][3] == rows[2][2] != rows[2][3]
    assert _cache_invalidator_warnings(caplog) == []


@pytest.mark.timeout(180)
def test_proxy_reports_a_session_id_with_a_lone_surrogate_and_writes_other_sessions(
    tmp_path, monkeypatch, stub_upstream, caplog
) -> None:
    """Without a session header the session id is the model, which JSON can make a lone surrogate.

    A session id is plain text, so no spelling of the surrogate would stay
    apart from a model that spells the escape literally. Its events are
    reported, naming session_id, and not written; the literal session is
    written as before, and every request is served.
    """
    caplog.set_level(logging.WARNING, logger="tokenpak.proxy.cache_invalidator")
    surrogate_model, literal_model = f"claude-{LONE_SURROGATE}", f"claude-{LITERAL_ESCAPE}"
    with _running_proxy(tmp_path, monkeypatch, stub_upstream) as port:
        for model in (surrogate_model, literal_model):
            for body in (
                _request(model=model),
                b"[1, 2]",
                json.dumps({**json.loads(CHANGED), "model": model}).encode(),
            ):
                assert _post_messages(port, body, {}) == 200
    literal_first = _request(model=literal_model)
    literal_changed = json.dumps({**json.loads(CHANGED), "model": literal_model}).encode()
    assert _events(tmp_path / "monitor.db") == _expected_events(
        literal_model, literal_first, literal_changed
    )
    assert [
        w for w in _cache_invalidator_warnings(caplog) if "session_id holds a lone surrogate" in w
    ] == [
        "cache_invalidator_events: session_id holds a lone surrogate, which UTF-8 cannot encode; "
        "5 event(s) not written"
    ]


def _write_and_read(tmp_path, session_id, events) -> list[tuple[str, str, str, str]]:
    from tokenpak.proxy.cache_invalidator import _write_cache_invalidator_events
    from tokenpak.proxy.monitor import Monitor

    db = tmp_path / "monitor.db"
    Monitor(str(db))
    _write_cache_invalidator_events(str(db), None, session_id, events)
    return _events(db)


def test_values_with_lone_surrogates_are_stored_as_digests_and_siblings_are_written(
    tmp_path, caplog
) -> None:
    """Text UTF-8 cannot encode is hashed as ``surrogatepass`` bytes and not reported.

    Two surrogates side by side hash apart from the character they would
    join into, and a value too deep to parse has no block count.
    """
    from tokenpak.proxy.cache_invalidator import CacheInvalidatorEvent

    caplog.set_level(logging.WARNING, logger="tokenpak.proxy.cache_invalidator")
    joined = '"' + chr(0xD83D) + chr(0xDE00) + '"'
    deep = "[" * 100_000 + json.dumps(LONE_SURROGATE, ensure_ascii=False) + "]" * 100_000
    nan = '{"budget_tokens": NaN, "note": "' + LONE_SURROGATE + '"}'
    events = [
        CacheInvalidatorEvent("system_changed", '"a"', joined),
        CacheInvalidatorEvent("tool_choice_changed", "null", "not json " + LONE_SURROGATE),
        CacheInvalidatorEvent("tools_changed", '"a"', deep),
        CacheInvalidatorEvent("thinking_mode_changed", "null", nan),
        CacheInvalidatorEvent("image_mode_changed", "no_images", "has_images"),
    ]
    rows = _write_and_read(tmp_path, "s", events)
    assert [row[:2] for row in rows] == [("s", event.event_type) for event in events]
    for row, event in zip(rows[:4], events[:4]):
        assert _assert_digest(row[2], event.before_value)["blocks"] is None
        assert _assert_digest(row[3], event.after_value)["blocks"] is None
        assert LONE_SURROGATE not in row[3] and "not json" not in row[3]
    assert _digest(joined) != _digest('"\U0001f600"')
    assert rows[4] == ("s", "image_mode_changed", "no_images", "has_images")
    assert _cache_invalidator_warnings(caplog) == []


def test_values_that_are_not_text_are_stored_as_digests(tmp_path, caplog) -> None:
    """None stays NULL; bytes and numbers are hashed. No caller passes them."""
    from tokenpak.proxy.cache_invalidator import CacheInvalidatorEvent

    caplog.set_level(logging.WARNING, logger="tokenpak.proxy.cache_invalidator")
    events = [
        CacheInvalidatorEvent("system_changed", None, b"x"),  # type: ignore[arg-type]
        CacheInvalidatorEvent("thinking_mode_changed", 5, 1.5),  # type: ignore[arg-type]
        CacheInvalidatorEvent("image_mode_changed", "no_images", "has_images"),
    ]
    rows = _write_and_read(tmp_path, "s", events)
    assert rows[0][:3] == ("s", "system_changed", None)
    _assert_digest(rows[0][3], b"x")
    _assert_digest(rows[1][2], "5")
    _assert_digest(rows[1][3], "1.5")
    assert rows[2] == ("s", "image_mode_changed", "no_images", "has_images")
    assert _cache_invalidator_warnings(caplog) == []


def test_ordinary_values_and_a_missing_session_id_are_stored_as_digests(tmp_path, caplog) -> None:
    from tokenpak.proxy.cache_invalidator import CacheInvalidatorEvent

    caplog.set_level(logging.WARNING, logger="tokenpak.proxy.cache_invalidator")
    literal_json = json.dumps(LITERAL_ESCAPE)
    text = '"caf\u00e9 \U0001d11e"'
    events = [
        CacheInvalidatorEvent("system_changed", text, literal_json),
        CacheInvalidatorEvent("image_mode_changed", "no_images", "has_images"),
        # Labels are kept only for image events; elsewhere they are hashed.
        CacheInvalidatorEvent("system_changed", "no_images", "has_images"),
    ]
    rows = _write_and_read(tmp_path, None, events)
    assert [row[:2] for row in rows] == [(None, e.event_type) for e in events]
    _assert_digest(rows[0][2], text)
    _assert_digest(rows[0][3], literal_json)
    assert rows[1] == (None, "image_mode_changed", "no_images", "has_images")
    _assert_digest(rows[2][2], "no_images")
    _assert_digest(rows[2][3], "has_images")
    assert _cache_invalidator_warnings(caplog) == []


def test_tool_list_digest_names_the_first_changed_block(tmp_path) -> None:
    """A JSON list value records its block count and the first block that differs."""
    from tokenpak.proxy.cache_invalidator import CacheInvalidatorEvent

    secret = "tool description that must not be stored"
    before = json.dumps([{"name": "read"}, {"name": "write", "description": secret}])
    after = json.dumps(
        [{"name": "read"}, {"name": "write", "description": secret + "!"}, {"name": "x"}]
    )
    grown = json.dumps([{"name": "read"}])
    rows = _write_and_read(
        tmp_path,
        "s",
        [
            CacheInvalidatorEvent("tools_changed", before, after),
            CacheInvalidatorEvent("tools_changed", grown, before),
            CacheInvalidatorEvent("tools_changed", "[]", "[]"),
        ],
    )
    first_before, first_after = (
        _assert_digest(rows[0][2], before),
        _assert_digest(rows[0][3], after),
    )
    assert (first_before["blocks"], first_after["blocks"]) == (2, 3)
    assert first_before["changed_block_index"] == first_after["changed_block_index"] == 1
    assert json.loads(rows[1][3])["changed_block_index"] == 1
    assert json.loads(rows[2][3])["changed_block_index"] is None
    assert all(secret not in value for row in rows for value in row[2:])


def test_background_writer_writes_off_the_calling_thread(tmp_path, monkeypatch) -> None:
    """The proxy queues events; a full queue drops the batch without blocking."""
    import threading

    from tokenpak.proxy import cache_invalidator
    from tokenpak.proxy.cache_invalidator import CacheInvalidatorEvent
    from tokenpak.proxy.monitor import Monitor

    db = tmp_path / "monitor.db"
    Monitor(str(db))
    threads: list[str] = []
    real_write = cache_invalidator._write_cache_invalidator_events

    def record(*args: object) -> None:
        threads.append(threading.current_thread().name)
        real_write(*args)  # type: ignore[arg-type]

    monkeypatch.setattr(cache_invalidator, "_write_cache_invalidator_events", record)
    event = CacheInvalidatorEvent("system_changed", '"a"', '"b"')
    assert cache_invalidator._submit_cache_invalidator_events(str(db), None, "s", [event])
    assert not cache_invalidator._submit_cache_invalidator_events(str(db), None, "s", [])
    assert cache_invalidator._flush_cache_invalidator_writes(30.0)
    assert threads == ["tokenpak-cache-invalidator-writer"]
    assert [row[:2] for row in _events(db)] == [("s", "system_changed")]

    # A full queue drops the batch and returns at once.
    import queue as queue_module

    full: queue_module.Queue = queue_module.Queue(maxsize=1)
    full.put(object())
    monkeypatch.setattr(cache_invalidator, "_writer", lambda: full)
    dropped = cache_invalidator._dropped_writes
    assert not cache_invalidator._submit_cache_invalidator_events(str(db), None, "s", [event])
    assert cache_invalidator._dropped_writes == dropped + 1


@pytest.mark.timeout(180)
@pytest.mark.parametrize("left", ["set", "absent"])
def test_proxy_run_writes_events_to_its_own_db_and_restores_the_db_path(
    tmp_path, monkeypatch, stub_upstream, left: str
) -> None:
    """Undoing ``monkeypatch.setattr(config, "MONITOR_DB", ...)`` leaves a path set.

    Whether another test left one set or not, the run writes to its own
    database and leaves the module's namespace as it found it.
    """
    from tokenpak.proxy import config as proxy_config

    elsewhere = str(tmp_path / "elsewhere" / "monitor.db")
    if left == "set":
        monkeypatch.setitem(vars(proxy_config), "MONITOR_DB", elsewhere)
    else:
        monkeypatch.delitem(vars(proxy_config), "MONITOR_DB", raising=False)
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    with monkeypatch.context() as run_patch:
        with _running_proxy(run_dir, run_patch, stub_upstream) as port:
            for body in (FIRST, CHANGED):
                assert _post_messages(port, body, {"X-Claude-Code-Session-Id": "db-path"}) == 200
    assert _events(run_dir / "monitor.db") == _expected_events("db-path", FIRST, CHANGED)
    assert vars(proxy_config).get("MONITOR_DB") == (elsewhere if left == "set" else None)


@pytest.mark.timeout(180)
def test_proxy_run_uses_its_own_breakers_and_keeps_open_ones(
    tmp_path, monkeypatch, stub_upstream
) -> None:
    """Open breakers for the stub's host, left by another test, neither refuse nor change."""
    from tokenpak.proxy import circuit_breaker

    breakers = circuit_breaker.CircuitBreakerRegistry()
    assert breakers.enabled
    for _ in range(100):
        breakers.record_failure("127.0.0.1")
    rate_limits = circuit_breaker.RateLimitCircuitBreakerRegistry(threshold=1)
    rate_limits.record_429("127.0.0.1")
    assert breakers.get_state("127.0.0.1") == circuit_breaker.CircuitState.OPEN
    assert rate_limits.is_open("127.0.0.1")
    monkeypatch.setattr(circuit_breaker, "_registry", breakers)
    monkeypatch.setattr(circuit_breaker, "_rl_registry", rate_limits)
    with _running_proxy(tmp_path, monkeypatch, stub_upstream) as port:
        assert _post_messages(port, FIRST, {"X-Claude-Code-Session-Id": "breakers"}) == 200
    assert stub_upstream.request_count == 1
    assert breakers.get_state("127.0.0.1") == circuit_breaker.CircuitState.OPEN
    assert rate_limits.is_open("127.0.0.1")
    assert sorted(breakers.all_statuses()) == sorted(rate_limits.all_statuses()) == ["127.0.0.1"]


# A missing field means what its default means in the request: no tools, no
# system prompt, no thinking, no tool_choice and no images.
MISSING_FIELDS = {
    "tools": ([], [{"name": "read"}], "tools_changed"),
    "system": ("", "sys", "system_changed"),
    "thinking": (None, {"type": "enabled", "budget_tokens": 1024}, "thinking_mode_changed"),
    "tool_choice": (None, {"type": "auto"}, "tool_choice_changed"),
    "messages": (
        [],
        [{"role": "user", "content": [{"type": "image", "source": {}}]}],
        "image_mode_changed",
    ),
}


@pytest.mark.parametrize("field", list(MISSING_FIELDS))
def test_missing_field_compares_as_its_default_on_each_side(field: str) -> None:
    from tokenpak.proxy.cache_invalidator import _body_signature, _diff_signatures

    default, other, event_type = MISSING_FIELDS[field]
    missing = json.dumps({"model": "m"}).encode()
    with_default = json.dumps({"model": "m", field: default}).encode()
    with_other = json.dumps({"model": "m", field: other}).encode()

    def types(prev: bytes, curr: bytes) -> list[str]:
        p, c = _body_signature(prev), _body_signature(curr)
        assert p is not None and c is not None
        return [event.event_type for event in _diff_signatures(p, c)]

    assert types(missing, missing) == []
    assert types(missing, with_default) == types(with_default, missing) == []
    assert types(missing, with_other) == types(with_other, missing) == [event_type]


def test_integer_past_float_range_is_compared_exactly() -> None:
    from tokenpak.proxy.cache_invalidator import _body_signature, _diff_signatures

    def thinking(budget: int) -> bytes:
        return b'{"thinking": {"budget_tokens": %d}}' % budget

    big = _body_signature(thinking(10**400))
    bigger = _body_signature(thinking(10**400 + 1))
    assert big is not None and bigger is not None
    assert _diff_signatures(big, _body_signature(thinking(10**400))) == []
    events = _diff_signatures(big, bigger)
    assert [event.event_type for event in events] == ["thinking_mode_changed"]
    assert json.loads(events[0].after_value) == {"budget_tokens": 10**400 + 1}


# ---------------------------------------------------------------------------
# Configured budgets
# ---------------------------------------------------------------------------

DEFAULT_BYTES = 32 * 1024 * 1024


@pytest.mark.parametrize(
    "raw,expected",
    [
        (None, DEFAULT_BYTES),
        ("", DEFAULT_BYTES),
        ("   ", DEFAULT_BYTES),
        ("abc", DEFAULT_BYTES),
        ("1.5", DEFAULT_BYTES),
        ("1e6", DEFAULT_BYTES),
        ("0x10", DEFAULT_BYTES),
        ("NaN", DEFAULT_BYTES),
        ("inf", DEFAULT_BYTES),
        ("9" * 5000, DEFAULT_BYTES),
        ("-" + "9" * 5000, DEFAULT_BYTES),
        ("2048", 2048),
        ("1", 1),
        ("1073741824", 1 << 30),
        ("1073741825", DEFAULT_BYTES),
        (" 2048", DEFAULT_BYTES),
        ("2048 ", DEFAULT_BYTES),
        ("2048\n", DEFAULT_BYTES),
        ("+2048", DEFAULT_BYTES),
        ("02048", DEFAULT_BYTES),
        ("2_048", DEFAULT_BYTES),
        ("\u0662048", DEFAULT_BYTES),
        ("2\u066048", DEFAULT_BYTES),
        ("1" + "0" * 400, DEFAULT_BYTES),
        ("0", DEFAULT_BYTES),
        ("-0", DEFAULT_BYTES),
        (" 0 ", DEFAULT_BYTES),
        ("-1", DEFAULT_BYTES),
        ("-2048", DEFAULT_BYTES),
        ("-" + "9" * 400, DEFAULT_BYTES),
    ],
)
def test_budget_setting_values(monkeypatch, raw: str | None, expected: int) -> None:
    from tokenpak.proxy.cache_invalidator import (
        DEFAULT_CACHE_MAX_BYTES,
        _cache_max_bytes,
        _SessionBodyCache,
    )

    assert DEFAULT_CACHE_MAX_BYTES == DEFAULT_BYTES
    if raw is None:
        monkeypatch.delenv("TOKENPAK_CACHE_INVALIDATOR_MAX_BYTES", raising=False)
    else:
        monkeypatch.setenv("TOKENPAK_CACHE_INVALIDATOR_MAX_BYTES", raw)
    assert _cache_max_bytes() == expected

    cache = _SessionBodyCache()
    small = _small_signatures(1)[0]
    cache.put("session", small)
    assert cache.get("session") == (small if expected >= small.nbytes else None)
    assert len(cache) == (1 if expected >= small.nbytes else 0)


@pytest.mark.parametrize(
    "limits",
    [
        {"max_bytes": 0},
        {"max_bytes": -1},
        {"max_bytes": -(10**400)},
        {"maxsize": 0},
        {"maxsize": -1},
        {"maxsize": 0, "max_bytes": 0},
    ],
    ids=["bytes-0", "bytes-negative", "bytes-huge-negative", "size-0", "size-negative", "both-0"],
)
def test_nonpositive_limit_disables_the_cache(limits: dict[str, int]) -> None:
    from tokenpak.proxy.cache_invalidator import _SessionBodyCache

    cache = _SessionBodyCache(**limits)
    small = _small_signatures(1)[0]
    for _ in range(2):
        cache.put("session", small)
        assert cache.get("session") is None
        assert len(cache) == 0 and cache.nbytes == 0
    cache.put("session", None)
    assert len(cache) == 0 and cache.nbytes == 0


def test_budget_smaller_than_one_signature_keeps_nothing() -> None:
    from tokenpak.proxy.cache_invalidator import _body_signature, _SessionBodyCache

    smallest = _body_signature(b"{}")
    assert smallest is not None and smallest.nbytes == 144
    too_small = _SessionBodyCache(max_bytes=smallest.nbytes - 1)
    too_small.put("session", smallest)
    assert too_small.get("session") is None and len(too_small) == 0
    exact = _SessionBodyCache(max_bytes=smallest.nbytes)
    exact.put("session", smallest)
    assert exact.get("session") == smallest and exact.nbytes == smallest.nbytes


def test_larger_replacement_evicts_other_sessions_to_fit_the_byte_budget() -> None:
    from tokenpak.proxy.cache_invalidator import _body_signature, _SessionBodyCache

    small = _body_signature(_body([]))
    big = _body_signature(_body([], system="b" * 1000))
    assert small is not None and big is not None
    cache = _SessionBodyCache(max_bytes=small.nbytes + big.nbytes - 1)
    cache.put("first", small)
    cache.put("second", small)
    cache.put("second", big)
    assert cache.get("first") is None
    assert cache.get("second") == big
    assert len(cache) == 1 and cache.nbytes == big.nbytes


@pytest.mark.timeout(180)
@pytest.mark.parametrize("raw", [None, "0", "-0", "-1", "1"], ids=["unset", "0", "-0", "-1", "1"])
def test_proxy_uses_the_default_budget_for_invalid_settings(
    tmp_path, monkeypatch, stub_upstream, raw: str | None
) -> None:
    from tokenpak.proxy import cache_invalidator

    if raw is None:
        monkeypatch.delenv("TOKENPAK_CACHE_INVALIDATOR_MAX_BYTES", raising=False)
    else:
        monkeypatch.setenv("TOKENPAK_CACHE_INVALIDATOR_MAX_BYTES", raw)
    with _running_proxy(tmp_path, monkeypatch, stub_upstream) as port:
        for body in (FIRST, CHANGED, FIRST):
            assert _post_messages(port, body, {"X-Claude-Code-Session-Id": "budget"}) == 200
        cache = cache_invalidator._get_session_cache()
        held = cache.get(_key("budget", FIRST))
        size = len(cache)
    assert stub_upstream.request_count == 3
    if raw != "1":
        assert held == cache_invalidator._body_signature(FIRST) and size == 1
        assert _events(tmp_path / "monitor.db") == (
            _expected_events("budget", FIRST, CHANGED) + _expected_events("budget", CHANGED, FIRST)
        )
    else:
        assert held is None and size == 0
        assert _events(tmp_path / "monitor.db") == []
