# SPDX-License-Identifier: Apache-2.0
"""A failed DLP scan does not write request text to the log.

An exception from the scanner can quote the text that it read. The log names
the exception class only.
"""

from __future__ import annotations

import dataclasses
import http.client
import logging

import httpx
import pytest

from tokenpak.core.route_plan import Transform
from tokenpak.proxy import server as proxy_server
from tokenpak.security.dlp import DLPScanner

# A synthetic value, split so that static secret scanners do not match it.
_SECRET = "AKIA" + "IOSFODNN7EXAMPLE"
_BODY = {"model": "gpt-4o", "messages": [{"role": "user", "content": "clean"}]}
_CHANGED = {"model": "gpt-4o", "messages": [{"role": "user", "content": f"key={_SECRET}"}]}


def _grant_only_capsule(monkeypatch) -> None:
    original = proxy_server.build_route_plan
    monkeypatch.setattr(
        proxy_server,
        "build_route_plan",
        lambda **kwargs: dataclasses.replace(
            original(**kwargs), allowed_transforms=frozenset({Transform.CAPSULE})
        ),
    )


def _fail_the_scan(monkeypatch, recording_proxy, stage: str, mode: str) -> list[str]:
    """Make the scan of ``stage`` fail with the text it read. Returns the failed scans."""
    failed: list[str] = []
    if stage == "after-transform":
        changed = httpx.Request("POST", "http://127.0.0.1", json=_CHANGED).content
        recording_proxy.request_hook = lambda body, model, trace: (changed, 5, 5, 0)
    for name in ("scan_request_text", "_redact_request_text"):
        original = getattr(DLPScanner, name)

        def scan(self, text, _original=original):
            if _SECRET in text:
                failed.append(text)
                raise RuntimeError("cannot read " + text)
            return _original(self, text)

        monkeypatch.setattr(DLPScanner, name, scan)
    monkeypatch.setenv("TOKENPAK_REROUTE_ENABLED", "0")
    monkeypatch.setenv("TOKENPAK_DLP_ENABLED", "1")
    monkeypatch.setenv("TOKENPAK_DLP_MODE", mode)
    return failed


def _send(recording_proxy, stage: str):
    return recording_proxy.send(
        "POST",
        "https://api.openai.com/v1/chat/completions",
        _CHANGED if stage == "first" else _BODY,
        {"Authorization": "Bearer sk-" + "synthetic"},
    )


def _leave(monkeypatch, failure: str) -> None:
    """Make the client leave while the proxy writes the headers or the body."""

    class LeftClient:
        def write(self, _data):
            raise ConnectionResetError("client left")

        flush = close = lambda self: None
        closed = False

    handler = proxy_server._ProxyHandler
    original = handler.end_headers

    def end_headers(self):
        if failure == "body":
            original(self)
        self.wfile = LeftClient()
        if failure == "headers":
            original(self)

    monkeypatch.setattr(handler, "end_headers", end_headers)


@pytest.mark.parametrize("may_redact", [True, False])
@pytest.mark.parametrize("mode", ["block", "redact", "warn"])
@pytest.mark.parametrize("stage", ["first", "after-transform"])
def test_a_scan_error_is_logged_without_the_request_text(
    monkeypatch, recording_proxy, caplog, stage, mode, may_redact
):
    if not may_redact:
        _grant_only_capsule(monkeypatch)
    failed = _fail_the_scan(monkeypatch, recording_proxy, stage, mode)
    with caplog.at_level(logging.DEBUG, logger="tokenpak.proxy.server"):
        response = _send(recording_proxy, stage)
    # The secret is only in the body of this stage, so its scan ran once and failed.
    assert len(failed) == 1
    assert caplog.text.count("scan error") == (1 if mode != "warn" or stage == "first" else 0)
    assert ("post-transform scan error" in caplog.text) == (
        stage == "after-transform" and mode != "warn"
    )
    assert response.status == (200 if mode == "warn" else 403)
    assert len(recording_proxy.received) == (1 if mode == "warn" else 0)
    assert _SECRET.encode() not in response.body
    assert _SECRET not in caplog.text
    if mode != "warn":
        assert "RuntimeError" in caplog.text


@pytest.mark.parametrize("failure", ["headers", "body"])
@pytest.mark.parametrize("may_redact", [True, False])
@pytest.mark.parametrize("mode", ["block", "redact"])
@pytest.mark.parametrize("stage", ["first", "after-transform"])
def test_a_client_that_left_does_not_put_the_request_text_in_a_traceback(
    monkeypatch, recording_proxy, capsys, stage, mode, may_redact, failure
):
    if not may_redact:
        _grant_only_capsule(monkeypatch)
    failed = _fail_the_scan(monkeypatch, recording_proxy, stage, mode)

    _leave(monkeypatch, failure)
    with pytest.raises((http.client.HTTPException, OSError)):
        _send(recording_proxy, stage)
    printed = capsys.readouterr()
    assert len(failed) == 1
    assert recording_proxy.received == []
    assert "ConnectionResetError" in printed.err
    assert _SECRET not in printed.err + printed.out
    assert "cannot read" not in printed.err + printed.out


@pytest.mark.parametrize("may_redact", [True, False])
@pytest.mark.parametrize(
    ("stage", "mode"),
    [
        ("first", "block"),
        ("first", "redact"),
        ("first", "warn"),
        ("after-transform", "block"),
        ("after-transform", "redact"),
    ],
)
def test_a_failing_log_handler_does_not_print_the_request_text(
    monkeypatch, recording_proxy, capsys, stage, mode, may_redact
):
    if not may_redact:
        _grant_only_capsule(monkeypatch)
    failed = _fail_the_scan(monkeypatch, recording_proxy, stage, mode)

    class FullDisk:
        def write(self, _text):
            raise OSError(28, "no space left")

        def flush(self):
            pass

    log = logging.getLogger("tokenpak.proxy.server")
    handler = logging.StreamHandler(FullDisk())
    monkeypatch.setattr(log, "level", logging.DEBUG)
    log.manager._clear_cache()
    log.addHandler(handler)
    try:
        response = _send(recording_proxy, stage)
    finally:
        log.removeHandler(handler)
        monkeypatch.undo()
        log.manager._clear_cache()
    printed = capsys.readouterr()
    assert len(failed) == 1
    assert response.status == (200 if mode == "warn" else 403)
    # The handler did fail on the message about the scan.
    assert "--- Logging error ---" in printed.err
    assert "scan error" in printed.err
    assert _SECRET not in printed.err + printed.out
    assert "cannot read" not in printed.err + printed.out


@pytest.mark.parametrize("failure", ["headers", "body"])
@pytest.mark.parametrize(
    ("mode", "may_redact"), [("block", True), ("block", False), ("redact", False)]
)
@pytest.mark.parametrize("stage", ["first", "after-transform"])
def test_a_failed_write_of_a_finding_is_not_a_scan_error(
    monkeypatch, recording_proxy, caplog, stage, mode, may_redact, failure
):
    if not may_redact:
        _grant_only_capsule(monkeypatch)
    if stage == "after-transform":
        changed = httpx.Request("POST", "http://127.0.0.1", json=_CHANGED).content
        recording_proxy.request_hook = lambda body, model, trace: (changed, 5, 5, 0)
    monkeypatch.setenv("TOKENPAK_REROUTE_ENABLED", "0")
    monkeypatch.setenv("TOKENPAK_DLP_ENABLED", "1")
    monkeypatch.setenv("TOKENPAK_DLP_MODE", mode)
    answers: list[int] = []
    original = proxy_server._ProxyHandler.send_response

    def send_response(self, code, message=None):
        answers.append(code)
        original(self, code, message)

    monkeypatch.setattr(proxy_server._ProxyHandler, "send_response", send_response)
    _leave(monkeypatch, failure)
    with caplog.at_level(logging.DEBUG, logger="tokenpak.proxy.server"):
        with pytest.raises((http.client.HTTPException, OSError)):
            _send(recording_proxy, stage)
    assert answers == [403]
    assert "scan error" not in caplog.text
    assert recording_proxy.received == []
