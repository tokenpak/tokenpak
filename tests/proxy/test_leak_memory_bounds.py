"""Offline regressions for the cache invalidator memory bound."""

from __future__ import annotations

import http.client
import json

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


def _body(tools: list[str], *, system: str = "sys", size: int = 0, images: bool = False) -> bytes:
    content: list[dict[str, object]] = [{"type": "text", "text": "q" * size}]
    if images:
        content.append({"type": "image", "source": {"type": "base64", "data": "AA=="}})
    return json.dumps(
        {
            "model": "claude-opus-4-8",
            "system": system,
            "tools": [{"name": t, "input_schema": {"type": "object"}} for t in tools],
            "messages": [{"role": "user", "content": content}],
        }
    ).encode()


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


@pytest.mark.timeout(180)
def test_proxy_caches_a_signature_not_the_request_body(
    tmp_path, monkeypatch, stub_upstream
) -> None:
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
        port = int(proxy._server.server_address[1])
        session = "signature-session"
        for _ in range(3):
            body = _body(["read", "write"], size=256 << 10)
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
                        "X-Claude-Code-Session-Id": session,
                    },
                )
                resp = conn.getresponse()
                resp.read()
                assert resp.status == 200
            finally:
                conn.close()
    finally:
        proxy.stop()
    entry = cache_invalidator._get_session_cache().get(session)
    assert entry is not None
    assert entry == cache_invalidator._body_signature(_body(["read", "write"]))
    assert entry.nbytes < 1024


def test_byte_cap_counts_bytes_not_characters(monkeypatch) -> None:
    """A non-ASCII prompt takes up to four bytes per character; the cap sees that."""
    import sys

    from tokenpak.proxy.cache_invalidator import _body_signature, _SessionBodyCache

    monkeypatch.setenv("TOKENPAK_CACHE_INVALIDATOR_MAX_BYTES", str(256 << 10))
    cache = _SessionBodyCache(maxsize=100)
    for i in range(20):
        # 20,000 characters, 80 KB as a Python string.
        sig = _body_signature(_body(["a"], system=f"{i} " + "\U0001d11e" * 20_000))
        assert sig is not None and sig.nbytes >= 4 * 20_000
        cache.put(f"session-{i}", sig)
    held = [cache.get(f"session-{i}") for i in range(20)]
    real = sum(sum(sys.getsizeof(f) for f in e[:4]) for e in held if e is not None)
    assert cache.nbytes <= 256 << 10
    assert real <= 256 << 10
    assert held[-1] is not None and held[0] is None
