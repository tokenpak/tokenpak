"""Contract tests for the modular TokenPak WebSocket proxy handler."""

from __future__ import annotations

import asyncio
import inspect
import json
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

pytest.importorskip(
    "websockets",
    reason="websockets is the optional transport backend exercised by this module",
)

from tokenpak.proxy import websocket as ws_proxy


class _Response:
    def __init__(self, status: int = 200, chunks: list[bytes] | None = None) -> None:
        self.status = status
        self._chunks = iter(chunks or [b"data: {}\n\n", b""])

    def read(self, _size: int = 4096) -> bytes:
        return next(self._chunks, b"")


class _InlineExecutor:
    """Execute handler blocking-call adapters inline for deterministic unit tests."""

    async def run_in_executor(self, _executor, func, *args):
        return func(*args)


def _websocket(*, path: str = "/ws", payload: dict | None = None):
    ws = SimpleNamespace()
    ws.request = SimpleNamespace(path=path, headers={})
    ws.recv = AsyncMock(
        return_value=json.dumps(payload or {"model": "claude-sonnet-4-6", "messages": []})
    )
    ws.send = AsyncMock()
    ws.close = AsyncMock()
    return ws


def _connection(response: _Response) -> MagicMock:
    conn = MagicMock()
    conn.getresponse.return_value = response
    return conn


def _run_handler(ws, compact, response: _Response | None = None) -> MagicMock:
    conn = _connection(response or _Response())
    with (
        patch.object(ws_proxy.http.client, "HTTPSConnection", return_value=conn),
        patch.object(ws_proxy.ssl, "create_default_context"),
        patch.object(ws_proxy.asyncio, "get_event_loop", return_value=_InlineExecutor()),
    ):
        asyncio.run(ws_proxy._ws_handler(ws, compact))
    return conn


@pytest.fixture(autouse=True)
def _reset_active_connections():
    ws_proxy._ws_active_connections = 0
    yield
    ws_proxy._ws_active_connections = 0


def test_ws_connect_and_stream():
    ws = _websocket()
    compact = MagicMock(return_value=(b'{"stream":true}', 10, 10, 0))
    response = _Response(chunks=[b'data: {"type":"content_block_delta"}\n\n', b""])

    _run_handler(ws, compact, response)

    ws.send.assert_awaited_once()
    assert "content_block_delta" in ws.send.await_args.args[0]
    ws.close.assert_awaited_with(1000, "Done")
    assert ws_proxy._ws_active_connections == 0


def test_ws_compression_applied_and_forwarded():
    raw_payload = {
        "model": "claude-sonnet-4-6",
        "messages": [{"role": "user", "content": "hello " * 50}],
    }
    compressed = b'{"model":"claude-sonnet-4-6","messages":[],"stream":true}'
    ws = _websocket(payload=raw_payload)
    compact = MagicMock(return_value=(compressed, 5, 100, 0))

    conn = _run_handler(ws, compact)

    compact.assert_called_once()
    submitted = json.loads(compact.call_args.args[0])
    assert submitted["stream"] is True
    assert conn.request.call_args.kwargs["body"] == compressed


@pytest.mark.parametrize(
    ("mode", "secret", "sent"),
    [
        ("block-keys", True, False),
        ("block", True, False),
        ("redact", True, False),
        ("warn", True, True),
        ("block-keys", False, True),
        ("redact", False, True),
    ],
)
def test_ws_scans_what_the_compression_step_adds(monkeypatch, mode, secret, sent):
    monkeypatch.setenv("TOKENPAK_DLP_MODE", mode)
    text = "gh" + "p_" + "aB3" * 12 if secret else "a plain sentence"
    ws = _websocket(
        payload={
            "model": "claude-sonnet-4-6",
            "messages": [{"role": "user", "content": "ADD-HERE"}],
        }
    )

    conn = _run_handler(ws, lambda body: (body.replace(b"ADD-HERE", text.encode()), 1, 1, 0))

    assert conn.request.called is sent
    assert ws.close.call_args.args[0] == (1000 if sent else 1008)
    assert text not in str(ws.close.call_args)


KEY = "gh" + "p_" + "aB3" * 12


@pytest.mark.parametrize(
    "added",
    [
        json.dumps({"messages": [], KEY: "a name"}).encode(),
        json.dumps(
            {
                "messages": [
                    {
                        "role": "assistant",
                        "content": [{"type": "thinking", "thinking": KEY, "signature": "c2ln"}],
                    }
                ]
            }
        ).encode(),
        f"no JSON {KEY}".encode(),
        b'{"messages": "\xff"}',
    ],
    ids=["name of a field", "signed thinking", "no JSON", "no UTF-8"],
)
@pytest.mark.parametrize("mode", ["block-keys", "block", "redact"])
def test_ws_refuses_also_what_cannot_be_redacted(monkeypatch, mode, added):
    """Such a secret stays in the text, so ``redact`` names it and does not change the text."""
    monkeypatch.setenv("TOKENPAK_DLP_MODE", mode)
    ws = _websocket()
    conn = _run_handler(ws, lambda _body: (added, 1, 1, 0))
    assert not conn.request.called
    assert ws.close.call_args.args[0] == 1008
    assert KEY not in str(ws.close.call_args)


def test_ws_disconnects_on_upstream_error():
    ws = _websocket()
    compact = MagicMock(return_value=(b"{}", 1, 1, 0))

    _run_handler(ws, compact, _Response(status=500, chunks=[b'{"error":"upstream"}', b""]))

    ws.close.assert_awaited_with(1011, "Upstream error 500")
    ws.send.assert_awaited_once_with('{"error":"upstream"}')


def test_ws_rejects_connection_over_limit():
    ws = _websocket()
    compact = MagicMock()
    ws_proxy._ws_active_connections = 2

    with patch.object(ws_proxy, "WS_MAX_CONNECTIONS", 2):
        asyncio.run(ws_proxy._ws_handler(ws, compact))

    ws.close.assert_awaited_once_with(1008, "Too many connections")
    compact.assert_not_called()


def test_ws_rejects_non_ws_path():
    ws = _websocket(path="/")
    compact = MagicMock()

    asyncio.run(ws_proxy._ws_handler(ws, compact))

    ws.close.assert_awaited_once_with(1008, "Not found")
    compact.assert_not_called()


def test_ws_reconnects_after_clean_close():
    compact = MagicMock(return_value=(b"{}", 1, 1, 0))
    first = _websocket()
    second = _websocket()

    _run_handler(first, compact)
    assert ws_proxy._ws_active_connections == 0
    _run_handler(second, compact)

    first.close.assert_awaited_with(1000, "Done")
    second.close.assert_awaited_with(1000, "Done")
    assert compact.call_count == 2
    assert ws_proxy._ws_active_connections == 0


# ---------------------------------------------------------------------------
# Bind-host regression tests (backbone audit finding 4.7-1)
# ---------------------------------------------------------------------------


def test_start_ws_server_default_host_param_is_loopback():
    """start_ws_server's default bind host must be loopback, not 0.0.0.0.

    Regression guard: this shim previously hardcoded "0.0.0.0" with no way
    to override it. It should mirror ProxyServer.__init__'s safe default.
    """
    sig = inspect.signature(ws_proxy.start_ws_server)
    assert sig.parameters["host"].default == "127.0.0.1"


def test_start_ws_server_binds_to_loopback_by_default(monkeypatch):
    """Calling start_ws_server() with no explicit host must pass loopback to ws_serve."""
    captured: dict = {}

    class _ImmediateFailCtx:
        async def __aenter__(self):
            # Fail fast so the daemon thread's event loop exits cleanly
            # instead of blocking forever on asyncio.Future().
            raise RuntimeError("test-stop")

        async def __aexit__(self, *exc_info):
            return False

    def _fake_serve(_handler, host, port, **kwargs):
        captured["host"] = host
        captured["port"] = port
        return _ImmediateFailCtx()

    fake_module = SimpleNamespace(serve=_fake_serve)
    monkeypatch.setitem(sys.modules, "websockets.asyncio.server", fake_module)

    thread = ws_proxy.start_ws_server(MagicMock())
    assert thread is not None
    thread.join(timeout=5.0)
    assert not thread.is_alive()
    assert captured["host"] == "127.0.0.1"


def test_start_ws_server_honors_explicit_host_override(monkeypatch):
    """An explicit host argument must be forwarded to ws_serve unchanged."""
    captured: dict = {}

    class _ImmediateFailCtx:
        async def __aenter__(self):
            raise RuntimeError("test-stop")

        async def __aexit__(self, *exc_info):
            return False

    def _fake_serve(_handler, host, port, **kwargs):
        captured["host"] = host
        return _ImmediateFailCtx()

    fake_module = SimpleNamespace(serve=_fake_serve)
    monkeypatch.setitem(sys.modules, "websockets.asyncio.server", fake_module)

    thread = ws_proxy.start_ws_server(MagicMock(), host="192.0.2.1")
    assert thread is not None
    thread.join(timeout=5.0)
    assert not thread.is_alive()
    assert captured["host"] == "192.0.2.1"
