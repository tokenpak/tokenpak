"""Offline regressions for the cache invalidator memory bound."""

from __future__ import annotations

import contextlib
import http.client
import json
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
        "model": "claude-opus-4-8",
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
    """A real in-process ProxyServer in front of the stub upstream; yields its port."""
    from tests.proxy._proxy_subprocess import free_port
    from tokenpak.proxy import cache_invalidator, router
    from tokenpak.proxy import server as server_module
    from tokenpak.proxy.monitor import Monitor
    from tokenpak.proxy.server import ProxyServer

    db = tmp_path / "monitor.db"
    Monitor(str(db))
    monkeypatch.setenv("TOKENPAK_DB", str(db))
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


def _post_messages(port: int, body: bytes, headers: dict[str, str]) -> int:
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=60)
    try:
        conn.request(
            "POST",
            "/v1/messages",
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
    entry = cache_invalidator._get_session_cache().get(session)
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
    entries = {session: cache.get(session) for session in sessions}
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
        _write_cache_invalidator_events(db, None, "first", _diff_signatures(before, after))
        assert conn.execute(
            "SELECT event_type, before_value, after_value FROM cache_invalidator_events"
        ).fetchall() == [("system_changed", f'"{before_text}"', f'"{after_text}"')]
    finally:
        conn.close()

    assert cache.nbytes == before.nbytes == budget
    cache.put("second", after)
    assert cache.get("first") is None
    assert cache.get("second") == after
    assert cache.nbytes == sum(sys.getsizeof(field) for field in after[:4]) <= budget
    cache.put("second", None)
    assert cache.nbytes == 0
