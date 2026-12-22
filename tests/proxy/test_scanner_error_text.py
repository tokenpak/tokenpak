# SPDX-License-Identifier: Apache-2.0
"""The text of a scanner error is in no output, because it can quote the request.

Only the class name of the error is kept. The log, the refusal and the return come
after the error is handled, so a failed write or a failing log handler has no
scanner error in its traceback.
"""

from __future__ import annotations

import asyncio
import http.client
import json
import logging
import sys

import pytest

from tokenpak.proxy import server as proxy_server
from tokenpak.security.dlp import DLPScanner

_MARK = "text-of-the-request"
_ROUTES = {
    "openai": (
        "https://api.openai.com/v1/chat/completions",
        {"Authorization": "Bearer sk-" + "proj-example-not-real-000000"},
    ),
    "subscription": (
        "https://api.anthropic.com/v1/messages",
        {"Authorization": "Bearer sk-ant-" + "oat01-example-not-real-0000"},
    ),
}


@pytest.fixture(params=["warn", "redact", "block"])
def mode(request, monkeypatch):
    monkeypatch.setenv("TOKENPAK_DLP_ENABLED", "1")
    monkeypatch.setenv("TOKENPAK_DLP_MODE", request.param)
    monkeypatch.setenv("TOKENPAK_REROUTE_ENABLED", "0")
    return request.param


@pytest.fixture
def failed(monkeypatch):
    """Each scan fails with an error that quotes the text it read."""
    texts = []

    def scan(self, text):
        texts.append(text)
        raise RuntimeError("cannot read " + text)

    monkeypatch.setattr(DLPScanner, "scan_request_text", scan)
    monkeypatch.setattr(DLPScanner, "_redact_request_text", scan)
    return texts


@pytest.fixture
def add_handler():
    log, added = logging.getLogger("tokenpak.proxy.server"), []
    level = log.level

    def add(handler):
        log.setLevel(logging.DEBUG)
        log.addHandler(handler)
        added.append(handler)

    yield add
    log.setLevel(level)
    for handler in added:
        log.removeHandler(handler)


def _send(proxy, route):
    url, headers = _ROUTES[route]
    body = {"model": "m", "max_tokens": 5, "messages": [{"role": "user", "content": _MARK}]}
    return proxy.send("POST", url, body, headers)


def _check(proxy, response, mode):
    assert response.status == (200 if mode == "warn" else 403)
    assert len(proxy.received) == (1 if mode == "warn" else 0)
    assert _MARK.encode() not in response.body
    if mode != "warn":
        assert json.loads(response.body)["error"]["type"] == "dlp_scan_error"


@pytest.mark.parametrize("route", list(_ROUTES))
def test_the_log_names_only_the_class_of_the_error(
    recording_proxy, caplog, capsys, failed, mode, route
):
    with caplog.at_level(logging.DEBUG, logger="tokenpak.proxy.server"):
        response = _send(recording_proxy, route)
    printed = capsys.readouterr()
    assert len(failed) == 1
    _check(recording_proxy, response, mode)
    [record] = [r for r in caplog.records if "scan error" in r.getMessage()]
    assert "RuntimeError" in record.getMessage()
    assert record.levelno == (logging.DEBUG if mode == "warn" else logging.WARNING)
    assert record.exc_info is None
    assert _MARK not in caplog.text + printed.out + printed.err


@pytest.mark.parametrize("route", list(_ROUTES))
@pytest.mark.parametrize("kind", ["raises", "cannot-write"])
def test_a_failing_log_handler_changes_nothing_and_shows_no_text(
    recording_proxy, capsys, failed, add_handler, mode, route, kind
):
    class Raises(logging.Handler):
        def emit(self, record):
            if "tokenpak.dlp" in record.getMessage():
                raise OSError("the log is gone")

    class Closed:
        def write(self, _text):
            raise OSError("the log is gone")

        def flush(self):
            pass

    add_handler(Raises() if kind == "raises" else logging.StreamHandler(Closed()))
    response = _send(recording_proxy, route)
    printed = capsys.readouterr()
    assert len(failed) == 1
    _check(recording_proxy, response, mode)
    if kind == "cannot-write":
        assert "Logging error" in printed.err  # logging itself reports it
    assert _MARK not in printed.out + printed.err


@pytest.mark.parametrize("route", list(_ROUTES))
@pytest.mark.parametrize("part", ["headers", "body"])
@pytest.mark.parametrize("mode_", ["redact", "block"])
def test_a_client_that_left_shows_no_text(
    monkeypatch, recording_proxy, capsys, failed, route, part, mode_
):
    monkeypatch.setenv("TOKENPAK_DLP_ENABLED", "1")
    monkeypatch.setenv("TOKENPAK_DLP_MODE", mode_)

    class LeftClient:
        closed = False

        def write(self, _data):
            raise ConnectionResetError("client left")

        flush = close = lambda self: None

    original = proxy_server._ProxyHandler.end_headers

    def end_headers(self):
        if part == "body":
            original(self)
        self.wfile = LeftClient()
        if part == "headers":
            original(self)

    monkeypatch.setattr(proxy_server._ProxyHandler, "end_headers", end_headers)
    with pytest.raises((http.client.HTTPException, OSError)):
        _send(recording_proxy, route)
    printed = capsys.readouterr()
    assert len(failed) == 1
    assert recording_proxy.received == []
    assert "ConnectionResetError" in printed.err
    assert _MARK not in printed.out + printed.err


@pytest.mark.parametrize("mode_", ["redact", "block"])
def test_a_websocket_closes_after_the_scanner_error_is_handled(monkeypatch, failed, mode_):
    from tokenpak.proxy import websocket

    monkeypatch.setenv("TOKENPAK_DLP_ENABLED", "1")
    monkeypatch.setenv("TOKENPAK_DLP_MODE", mode_)

    closed = []

    class Socket:
        class request:
            path = "/ws"
            headers = {"x-api-key": "sk-ant-" + "api03-example-not-real-0000"}

        async def recv(self):
            return json.dumps({"model": "m", "messages": [{"role": "user", "content": _MARK}]})

        async def send(self, _data):
            raise AssertionError("nothing is sent")

        async def close(self, code, reason):
            closed.append((code, reason, sys.exc_info()[0]))

    asyncio.run(websocket._ws_handler(Socket(), lambda body: (body, 1, 1, 0)))
    assert len(failed) == 1
    assert closed == [(1008, "DLP scanner error (fail-closed)", None)]
