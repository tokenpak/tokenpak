# SPDX-License-Identifier: Apache-2.0
"""The text of a scanner error is in no output, because it can quote the request.

A WebSocket closes after the error is handled, so a failed write or a failing log
handler has no scanner error in its traceback.
"""

from __future__ import annotations

import asyncio
import json
import sys

import pytest

from tokenpak.security.dlp import DLPScanner

_MARK = "text-of-the-request"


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
