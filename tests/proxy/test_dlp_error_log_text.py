# SPDX-License-Identifier: Apache-2.0
"""A failed DLP scan does not write request text to the log.

An exception from the scanner can quote the text that it read. The log names
the exception class only.
"""

from __future__ import annotations

import dataclasses
import gc
import http.client
import logging
import weakref
from collections import OrderedDict

import httpx
import pytest

from tokenpak.core.route_plan import Transform
from tokenpak.proxy import server as proxy_server
from tokenpak.proxy import tokenpak_guard
from tokenpak.security import dlp
from tokenpak.security.dlp import DLPScanner

# A synthetic value, split so that static secret scanners do not match it.
_SECRET = "AKIA" + "IOSFODNN7EXAMPLE"
_BODY = {"model": "gpt-4o", "messages": [{"role": "user", "content": "clean"}]}
_CHANGED = {"model": "gpt-4o", "messages": [{"role": "user", "content": f"key={_SECRET}"}]}
_DIRECTIVE = {
    "model": "gpt-4o",
    "messages": [{"role": "user", "content": "[TPK: allow=once] private words"}],
}


def _grant_only_capsule(monkeypatch) -> None:
    original = proxy_server.build_route_plan
    monkeypatch.setattr(
        proxy_server,
        "build_route_plan",
        lambda **kwargs: dataclasses.replace(
            original(**kwargs), allowed_transforms=frozenset({Transform.CAPSULE})
        ),
    )


def _fail_the_scan(monkeypatch, tmp_path, recording_proxy, stage: str, mode: str) -> list[str]:
    """Make the scan of ``stage`` fail with the text it read. Returns the failed scans."""
    failed: list[str] = []
    if stage == "after-transform":
        changed = httpx.Request("POST", "http://127.0.0.1", json=_CHANGED).content
        recording_proxy.request_hook = lambda body, model, trace: (changed, 5, 5, 0)
    if stage == "after-evaluate":
        built_in = tokenpak_guard.evaluate
        monkeypatch.setattr(tokenpak_guard, "evaluate", lambda *a, **k: built_in(*a, **k))
        monkeypatch.setenv("TOKENPAK_GUARD_ENABLED", "1")
        monkeypatch.setenv("TOKENPAK_GUARD_AUDIT_DB", str(tmp_path / "guard.db"))
    for name in ("scan_request_text", "_redact_request_text"):
        original = getattr(DLPScanner, name)

        def scan(self, text, _original=original):
            # In the last stage only the body without its directive fails.
            if _SECRET in text or ("private words" in text and "TPK" not in text):
                failed.append(text)
                raise RuntimeError(f"cannot read {_SECRET} in {text}")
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
        {"first": _CHANGED, "after-transform": _BODY, "after-evaluate": _DIRECTIVE}[stage],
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
@pytest.mark.parametrize("stage", ["first", "after-transform", "after-evaluate"])
def test_a_scan_error_is_logged_without_the_request_text(
    monkeypatch, tmp_path, recording_proxy, caplog, stage, mode, may_redact
):
    if not may_redact:
        _grant_only_capsule(monkeypatch)
    failed = _fail_the_scan(monkeypatch, tmp_path, recording_proxy, stage, mode)
    with caplog.at_level(logging.DEBUG, logger="tokenpak.proxy.server"):
        response = _send(recording_proxy, stage)
    # Only the body of this stage makes a scan fail, so its scan ran once and failed.
    assert len(failed) == 1
    assert caplog.text.count("scan error") == (1 if mode != "warn" or stage == "first" else 0)
    assert ("post-transform scan error" in caplog.text) == (
        stage == "after-transform" and mode != "warn"
    )
    assert response.status == (200 if mode == "warn" else 403)
    assert len(recording_proxy.received) == (1 if mode == "warn" else 0)
    assert _SECRET.encode() not in response.body
    assert _SECRET not in caplog.text
    assert "private words" not in caplog.text
    if mode != "warn":
        assert "RuntimeError" in caplog.text


@pytest.mark.parametrize("failure", ["headers", "body"])
@pytest.mark.parametrize("may_redact", [True, False])
@pytest.mark.parametrize("mode", ["block", "redact"])
@pytest.mark.parametrize("stage", ["first", "after-transform", "after-evaluate"])
def test_a_client_that_left_does_not_put_the_request_text_in_a_traceback(
    monkeypatch, tmp_path, recording_proxy, capsys, stage, mode, may_redact, failure
):
    if not may_redact:
        _grant_only_capsule(monkeypatch)
    failed = _fail_the_scan(monkeypatch, tmp_path, recording_proxy, stage, mode)

    _leave(monkeypatch, failure)
    with pytest.raises((http.client.HTTPException, OSError)):
        _send(recording_proxy, stage)
    printed = capsys.readouterr()
    assert len(failed) == 1
    assert recording_proxy.received == []
    assert "ConnectionResetError" in printed.err
    assert _SECRET not in printed.err + printed.out
    assert "cannot read" not in printed.err + printed.out
    assert "private words" not in printed.err + printed.out


@pytest.mark.parametrize("may_redact", [True, False])
@pytest.mark.parametrize(
    ("stage", "mode"),
    [
        ("first", "block"),
        ("first", "redact"),
        ("first", "warn"),
        ("after-transform", "block"),
        ("after-transform", "redact"),
        ("after-evaluate", "block"),
        ("after-evaluate", "redact"),
    ],
)
def test_a_failing_log_handler_does_not_print_the_request_text(
    monkeypatch, tmp_path, recording_proxy, capsys, stage, mode, may_redact
):
    if not may_redact:
        _grant_only_capsule(monkeypatch)
    failed = _fail_the_scan(monkeypatch, tmp_path, recording_proxy, stage, mode)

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
    assert "private words" not in printed.err + printed.out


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


@pytest.mark.parametrize("scan", ["fails", "finds"])
@pytest.mark.parametrize("may_redact", [True, False])
@pytest.mark.parametrize("mode", ["block", "redact", "warn"])
@pytest.mark.parametrize("stage", ["first", "after-transform", "after-evaluate"])
def test_a_log_handler_that_raises_does_not_change_the_answer(
    monkeypatch, tmp_path, recording_proxy, capsys, stage, mode, may_redact, scan
):
    if not may_redact:
        _grant_only_capsule(monkeypatch)
    find, redact = DLPScanner.scan_request_text, DLPScanner._redact_request_text
    _fail_the_scan(monkeypatch, tmp_path, recording_proxy, stage, mode)
    if scan == "finds":
        monkeypatch.setattr(DLPScanner, "_redact_request_text", redact)
        monkeypatch.setattr(
            DLPScanner,
            "scan_request_text",
            # In the last stage only the body without its directive has a finding.
            lambda self, text: find(
                self, _SECRET if "private words" in text and "TPK" not in text else text
            ),
        )
    monkeypatch.setattr(dlp, "_warn_state", OrderedDict())
    raised: list[str] = []

    class Raises(logging.Handler):
        def emit(self, record):
            if "tokenpak.dlp" in record.getMessage():
                raised.append(record.getMessage())
                raise OSError("no log")

    handler = Raises()
    log = logging.getLogger("tokenpak.proxy.server")
    monkeypatch.setattr(log, "level", logging.DEBUG)
    log.manager._clear_cache()
    log.addHandler(handler)
    try:
        response = _send(recording_proxy, stage)
    finally:
        log.removeHandler(handler)
        monkeypatch.undo()
        log.manager._clear_cache()
    redacted = scan == "finds" and mode == "redact" and may_redact and stage != "after-evaluate"
    sent = mode == "warn" or redacted
    assert response.status == (200 if sent else 403)
    assert len(recording_proxy.received) == (1 if sent else 0)
    # Two cases have no log line: a scan error in warn mode after the first
    # scan, and a refusal of the second scan on a route that may not redact.
    silent = redacted or (scan == "fails" and mode == "warn" and stage != "first")
    silent = silent or (
        scan == "finds" and mode == "redact" and stage == "after-transform" and not may_redact
    )
    assert len(raised) == (0 if silent else 1)
    printed = capsys.readouterr()
    for text in (_SECRET, "cannot read", "private words"):
        assert text not in printed.err + printed.out


@pytest.mark.parametrize("stage", ["first", "after-transform"])
def test_the_text_of_findings_is_released_before_the_request_is_sent(
    monkeypatch, recording_proxy, stage
):
    if stage == "after-transform":
        changed = httpx.Request("POST", "http://127.0.0.1", json=_CHANGED).content
        recording_proxy.request_hook = lambda body, model, trace: (changed, 5, 5, 0)
    monkeypatch.setenv("TOKENPAK_REROUTE_ENABLED", "0")
    monkeypatch.setenv("TOKENPAK_DLP_ENABLED", "1")
    monkeypatch.setenv("TOKENPAK_DLP_MODE", "warn")
    found: list[weakref.ref] = []
    alive: list[int] = []
    original = DLPScanner.scan_request_text

    def scan(self, text):
        findings = original(self, text)
        found.extend(weakref.ref(finding) for finding in findings)
        return findings

    def answer(_request):
        gc.collect()
        alive.append(sum(ref() is not None for ref in found))
        return httpx.Response(200, json={})

    monkeypatch.setattr(DLPScanner, "scan_request_text", scan)
    recording_proxy.answer = answer
    assert _send(recording_proxy, stage).status == 200
    assert found
    assert alive == [0]
