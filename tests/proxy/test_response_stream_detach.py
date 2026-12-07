"""Closed upstream responses release their request bodies without cyclic GC."""

from __future__ import annotations

import asyncio
import gc
import json
import threading
import weakref
from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import pytest
from starlette.requests import Request

from tokenpak.proxy import connection_pool, server_async
from tokenpak.proxy.connection_pool import ConnectionPool, PoolConfig

_URL = "https://api.anthropic.com/v1/messages"
_REPLY = b'{"usage":{"output_tokens":1},"content":[]}'


class _Lifetime:
    pass


class _Body(bytes):
    """Bytes cannot be weak-referenced; an owned witness tracks their lifetime."""

    def __new__(cls, streaming=False):
        body = super().__new__(
            cls, json.dumps({"stream": streaming, "padding": "x" * (1024 * 1024)}).encode()
        )
        body.lifetime = _Lifetime()
        return body


@contextmanager
def _without_gc():
    enabled = gc.isenabled()
    gc.collect()
    gc.disable()
    try:
        yield
    finally:
        if enabled:
            gc.enable()


def _upstream(refs, statuses=None, reply=_REPLY):
    statuses = iter(statuses or [])

    def handle(request):
        # The request stream retains the input bytes even when read() joins
        # them into a plain bytes object for request.content.
        body = next(iter(request.stream))
        assert isinstance(body, _Body)
        assert request.content == body
        refs.append(weakref.ref(body.lifetime))
        response = httpx.Response(
            next(statuses, 201),
            headers={"content-type": "application/json", "x-upstream": "preserved"},
            stream=httpx.ByteStream(reply),
            extensions={"http_version": b"HTTP/1.1"},
        )
        refs.append(weakref.ref(response))
        return response

    return handle


def _assert_response(response):
    assert response.status_code == 201
    assert response.headers["x-upstream"] == "preserved"
    assert response.content == _REPLY
    assert response.http_version == "HTTP/1.1"
    assert response.elapsed.total_seconds() >= 0
    assert response.is_closed


@pytest.mark.parametrize("streaming", [False, True], ids=["buffered", "streamed"])
def test_sync_retention_without_collection(monkeypatch, streaming):
    refs = []
    pool = ConnectionPool(PoolConfig(http2=False))
    monkeypatch.setattr(
        pool, "_make_client", lambda: httpx.Client(transport=httpx.MockTransport(_upstream(refs)))
    )
    try:
        with _without_gc():
            for _ in range(3):
                body = _Body(streaming)
                if streaming:
                    with pool.stream("POST", _URL, content=body) as response:
                        response.read()
                else:
                    response = pool.request("POST", _URL, content=body)
                _assert_response(response)
                del response, body
            assert len(refs) == 6
            assert all(ref() is None for ref in refs), [type(ref()).__name__ for ref in refs]
    finally:
        pool.close()


def _async_setup(monkeypatch):
    monkeypatch.setattr(server_async, "_proxy_server_ref", SimpleNamespace())
    monkeypatch.setattr(server_async, "_record_telemetry", lambda *args: None)
    monkeypatch.setattr(server_async, "_run_pipeline_sync", lambda ps, body, *args: (body, 1, 1, 0))
    monkeypatch.setattr(server_async, "_async_upstream_semaphores", {})
    monkeypatch.setattr(server_async, "_async_upstream_inflight", {})
    monkeypatch.setattr(server_async, "_async_upstream_sem_lock", asyncio.Lock())
    monkeypatch.setenv("TOKENPAK_UPSTREAM_RETRY_BASE_WAIT", "0")


async def _forward(streaming):
    request = Request({"type": "http", "method": "POST", "path": "/v1/messages", "headers": []})
    request._body = _Body(streaming)
    response = await server_async._forward_request(request, _URL)
    assert response.status_code == 201
    assert response.headers["x-upstream"] == "preserved"
    if streaming:
        content = b"".join([chunk async for chunk in response.body_iterator])
    else:
        content = response.body
    assert content == _REPLY


@pytest.mark.parametrize("streaming", [False, True], ids=["buffered", "streamed"])
def test_async_retention_without_collection(monkeypatch, streaming):
    async def run():
        _async_setup(monkeypatch)
        refs = []
        async with httpx.AsyncClient(transport=httpx.MockTransport(_upstream(refs))) as client:
            monkeypatch.setattr(server_async, "_async_client", client)
            with _without_gc():
                for _ in range(3):
                    await _forward(streaming)
                # Let the completed pipeline executor's scheduled callback
                # release its result; this does not run cyclic collection.
                await asyncio.sleep(0)
                assert len(refs) == 6
                assert all(ref() is None for ref in refs), [type(ref()).__name__ for ref in refs]
        assert not server_async._async_upstream_inflight

    asyncio.run(run())


@pytest.mark.parametrize("streaming", [False, True], ids=["buffered", "streamed"])
def test_async_retry_preserves_response(monkeypatch, streaming):
    async def run():
        _async_setup(monkeypatch)
        refs = []
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(_upstream(refs, [503, 201]))
        ) as client:
            monkeypatch.setattr(server_async, "_async_client", client)
            await _forward(streaming)
        assert len(refs) == 4
        assert not server_async._async_upstream_inflight

    asyncio.run(run())


@pytest.mark.parametrize("streaming", [False, True], ids=["buffered", "streamed"])
def test_sync_response_preserved(monkeypatch, streaming):
    pool = ConnectionPool(PoolConfig(http2=False))
    monkeypatch.setattr(
        pool, "_make_client", lambda: httpx.Client(transport=httpx.MockTransport(_upstream([])))
    )
    try:
        if streaming:
            with pool.stream("POST", _URL, content=_Body()) as response:
                response.read()
        else:
            response = pool.request("POST", _URL, content=_Body())
        _assert_response(response)
    finally:
        pool.close()


def test_downstream_error_releases_once(monkeypatch):
    pool = ConnectionPool(PoolConfig(http2=False))
    monkeypatch.setattr(
        pool, "_make_client", lambda: httpx.Client(transport=httpx.MockTransport(_upstream([])))
    )
    release = Mock(wraps=pool._release_client)
    monkeypatch.setattr(pool, "_release_client", release)
    try:
        with pytest.raises(BrokenPipeError, match="downstream closed"):
            with pool.stream("POST", _URL, content=_Body()) as response:
                response.read()
                raise BrokenPipeError("downstream closed")
        release.assert_called_once()
        assert not pool._session_client_refs
        assert pool._metrics.errors == 0
        _assert_response(response)
    finally:
        pool.close()


def test_exit_error_keeps_cleanup(monkeypatch):
    with httpx.Client(transport=httpx.MockTransport(_upstream([]))) as client:
        complete, release = Mock(), Mock()
        metrics = connection_pool.PoolMetrics()
        context = connection_pool._StreamingContext(
            client,
            "POST",
            _URL,
            _Body(),
            None,
            metrics,
            threading.Lock(),
            on_complete=complete,
            on_release=release,
        )
        response = context.__enter__()
        response.read()
        original = context._ctx

        def failing_exit(*args):
            original.__exit__(*args)
            raise RuntimeError("close failed")

        monkeypatch.setattr(context, "_ctx", SimpleNamespace(__exit__=failing_exit))
        with pytest.raises(RuntimeError, match="close failed"):
            context.__exit__(httpx.ReadError, httpx.ReadError("read failed"), None)
        complete.assert_called_once()
        release.assert_called_once()
        assert metrics.errors == 1
        _assert_response(response)


def test_detach_ignores_open_responses_and_doubles():
    helper = connection_pool._detach_closed_response_stream
    response = httpx.Response(200, stream=httpx.ByteStream(b"unread"))
    stream = response.stream
    helper(response)
    assert response.stream is stream
    for double in (None, object(), SimpleNamespace(is_closed=True), Mock(spec=httpx.Response)):
        before = vars(double).copy() if hasattr(double, "__dict__") else None
        helper(double)
        if before is not None:
            assert vars(double) == before


def test_detach_never_raises():
    class UnassignableResponse(httpx.Response):
        def __setattr__(self, name, value):
            if name == "stream" and getattr(self, "is_closed", False):
                raise RuntimeError("stream is read-only")
            super().__setattr__(name, value)

    response = UnassignableResponse(200, stream=httpx.ByteStream(b""))
    response.close()
    connection_pool._detach_closed_response_stream(response)


@pytest.mark.parametrize("streaming", [False, True], ids=["buffered", "streamed"])
def test_async_retry_releases_every_attempt(monkeypatch, streaming):
    async def run():
        _async_setup(monkeypatch)
        refs = []
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(_upstream(refs, [503, 201] * 3))
        ) as client:
            monkeypatch.setattr(server_async, "_async_client", client)
            with _without_gc():
                for _ in range(3):
                    await _forward(streaming)
                await asyncio.sleep(0)
                assert len(refs) == 12
                assert all(ref() is None for ref in refs)
        assert not server_async._async_upstream_inflight

    asyncio.run(run())


def test_async_exhausted_truncated_response_releases_body(monkeypatch):
    async def run():
        _async_setup(monkeypatch)
        monkeypatch.setattr(
            server_async,
            "_proxy_server_ref",
            SimpleNamespace(_session_lock=threading.Lock(), session={"errors": 0}),
        )
        monkeypatch.setattr(server_async, "persist_failed_request_metadata", lambda **kwargs: None)
        refs = []
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(_upstream(refs, reply=b'{"incomplete":'))
        ) as client:
            monkeypatch.setattr(server_async, "_async_client", client)
            with _without_gc():
                request = Request(
                    {"type": "http", "method": "POST", "path": "/v1/messages", "headers": []}
                )
                request._body = _Body()
                response = await server_async._forward_request(request, _URL)
                assert response.status_code == 502
                del response, request
                await asyncio.sleep(0)
                assert len(refs) >= 2
                assert all(ref() is None for ref in refs)
        assert not server_async._async_upstream_inflight

    asyncio.run(run())


def test_async_close_error_detaches_and_propagates():
    class FailingStream(httpx.ByteStream):
        async def aclose(self):
            raise RuntimeError("close failed")

    async def run():
        refs = []

        def handle(request):
            response = httpx.Response(200, stream=FailingStream(b"reply"))
            refs.append(weakref.ref(response))
            return response

        async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
            response = await client.send(client.build_request("POST", _URL), stream=True)
            with pytest.raises(RuntimeError, match="close failed"):
                await server_async._close_async_response(response)
            assert response.is_closed
            assert response.elapsed.total_seconds() >= 0
            del response
            assert refs[0]() is None

    with _without_gc():
        asyncio.run(run())
