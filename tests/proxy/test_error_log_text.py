# SPDX-License-Identifier: Apache-2.0
"""An unexpected error during a request does not write request text to the log.

The text of an exception can quote what the failing code read. The log and the
console name the exception class only.
"""

from __future__ import annotations

import http.client
import logging
from contextlib import suppress
from importlib import import_module

import pytest

from tokenpak.proxy import degradation
from tokenpak.proxy import server as proxy_server

# A synthetic value, split so that static secret scanners do not match it.
_SECRET = "AKIA" + "IOSFODNN7EXAMPLE"
_GUARD = "tokenpak.proxy.tokenpak_guard"


def _fail(*_args, **_kwargs):
    raise RuntimeError(f"cannot read key={_SECRET}")


@pytest.mark.parametrize(
    ("module", "name", "text", "message"),
    [
        (f"{_GUARD}.provider_answer", "render", "[TPK: cancel]", "failed writing cancel"),
        (_GUARD, "prepare_inbound", "hello", "could not check the limits"),
        ("tokenpak.proxy.reroute", "evaluate_reroute", "hello", "evaluation skipped"),
        ("tokenpak.services.optimization", "run_observe_only", "hello", "pipeline: skipped"),
        (f"{_GUARD}.orchestrator", "prepare_inbound", "hello", "internal error"),
        (f"{_GUARD}.tip_header", "parse_and_strip_tip_header", "hello", "TIP header parse failed"),
        (f"{_GUARD}.rolling_caps", "check_rolling_caps_and_admit", "hello", "rolling-cap check"),
        (f"{_GUARD}._context_window", "get_model_max_context", "hello", "context_window lookup"),
        (f"{_GUARD}.pending.PendingStore", "store", "word " * 4000, "pending-store write failed"),
        (f"{_GUARD}.audit", "write_audit", "word " * 4000, "audit write failed"),
    ],
)
def test_an_error_is_logged_without_its_text(
    monkeypatch, tmp_path, recording_proxy, caplog, capsys, module, name, text, message
):
    _environment(monkeypatch, tmp_path)
    monkeypatch.setattr(_target(module), name, _fail)
    # The proxy closes the connection when it cannot write the answer.
    with suppress(http.client.RemoteDisconnected):
        _send(recording_proxy, caplog, text)
    _check(caplog, capsys, message)


def test_a_guard_that_cannot_start_is_logged_without_its_text(
    monkeypatch, tmp_path, recording_proxy, caplog, capsys
):
    """Without a limit of the user the request goes on."""
    _environment(monkeypatch, tmp_path)
    for name in ("SESSION_BLOCK_COST_USD", "CONTEXT_WINDOW_PERCENT"):
        monkeypatch.delenv(f"TOKENPAK_GUARD_{name}")
    monkeypatch.delenv("TOKENPAK_GUARD_HARD_STOP_CONTEXT_WINDOW_PERCENT")
    monkeypatch.setattr(import_module(_GUARD), "prepare_inbound", _fail)
    assert _send(recording_proxy, caplog, "hello").status == 200
    _check(caplog, capsys, "unexpected proxy-hook error")


def test_a_failed_request_hook_is_logged_without_its_text(
    monkeypatch, tmp_path, recording_proxy, caplog, capsys
):
    _environment(monkeypatch, tmp_path)
    recording_proxy.request_hook = _fail
    assert _send(recording_proxy, caplog, "hello").status == 200
    assert "Compression failed (RuntimeError)" in _check(caplog, capsys, "RuntimeError")


def test_a_failed_send_is_printed_without_its_text(
    monkeypatch, tmp_path, recording_proxy, caplog, capsys
):
    _environment(monkeypatch, tmp_path)
    recording_proxy.answer = _fail
    assert _send(recording_proxy, caplog, "hello").status == 502
    assert "RuntimeError |" in _check(caplog, capsys, "Proxy error")


def test_a_failed_send_is_printed_with_the_host_only(
    monkeypatch, tmp_path, recording_proxy, capsys
):
    _environment(monkeypatch, tmp_path)
    recording_proxy.answer = _fail
    recording_proxy._intercept_hosts = {"gw.example.com"}
    url = "https://gw.example.com/private-name/v1/chat/completions?team=private-team"
    body = {"model": "gpt-4o", "messages": [{"role": "user", "content": "hello"}]}
    assert recording_proxy.send("POST", url, body, {"Authorization": "Bearer sk-x"}).status == 502
    printed = capsys.readouterr()
    assert "Proxy error [POST gw.example.com]" in printed.out
    assert "private-" not in printed.out + printed.err


@pytest.mark.parametrize("name", ["evaluate", "admit_final"])
def test_a_failed_evaluation_is_not_in_the_traceback_of_a_failed_write(
    monkeypatch, tmp_path, recording_proxy, caplog, capsys, name
):
    _environment(monkeypatch, tmp_path)
    monkeypatch.setattr(import_module(_GUARD), name, _fail)

    def client_left(_self):
        raise ConnectionResetError("client left")

    monkeypatch.setattr(proxy_server._ProxyHandler, "end_headers", client_left)
    with pytest.raises((http.client.HTTPException, OSError)):
        _send(recording_proxy, caplog, "hello")
    assert recording_proxy.received == []
    captured = capsys.readouterr()
    output = caplog.text + captured.out + captured.err
    assert "ConnectionResetError" in output
    assert "cannot read" not in output
    assert _SECRET not in output


@pytest.mark.parametrize("broken", ["disk", "handler"])
@pytest.mark.parametrize(
    ("module", "name", "status", "message"),
    [
        ("tokenpak.proxy.reroute", "evaluate_reroute", 200, "evaluation skipped"),
        ("tokenpak.services.optimization", "run_observe_only", 200, "pipeline: skipped"),
        (f"{_GUARD}.rolling_caps", "check_rolling_caps_and_admit", 200, "rolling-cap check"),
        (f"{_GUARD}.pending.PendingStore", "store", 402, "pending-store write failed"),
        (f"{_GUARD}.orchestrator", "prepare_inbound", 402, "internal error"),
        (f"{_GUARD}.tip_header", "parse_and_strip_tip_header", 200, "TIP header parse failed"),
        (f"{_GUARD}._context_window", "get_model_max_context", 200, "context_window lookup"),
        (
            f"{_GUARD}.session_state",
            "session_cumulative_cost",
            402,
            "could not check the session cap",
        ),
        (f"{_GUARD}.pending.PendingStore", "expire_old", 200, "pending expiry sweep"),
        (f"{_GUARD}.audit", "write_audit", 402, "audit write failed"),
        (_GUARD, "prepare_inbound", 402, "could not check the limits"),
        ("", "request_hook", 200, "compression failed"),
    ],
)
def test_a_failing_log_handler_shows_no_error_text_and_keeps_the_answer(
    monkeypatch, tmp_path, recording_proxy, caplog, capsys, module, name, status, message, broken
):
    _environment(monkeypatch, tmp_path)
    target = _target(module) if module else recording_proxy
    monkeypatch.setattr(target, name, _fail)
    text = "word " * 4000 if name in ("store", "write_audit") else "hello"
    failed: list[str] = []

    class FullDisk:
        def write(self, _text):
            raise OSError(28, "no space left")

        def flush(self):
            pass

    class Broken(logging.StreamHandler):
        def emit(self, record):
            if message in record.getMessage():
                failed.append(record.getMessage())
                if broken == "handler":
                    raise OSError("no log")
                super().emit(record)

    handler = Broken(FullDisk())
    logging.getLogger("tokenpak").addHandler(handler)
    try:
        response = _send(recording_proxy, caplog, text)
    finally:
        logging.getLogger("tokenpak").removeHandler(handler)
    assert response.status == status
    assert len(recording_proxy.received) == (1 if status == 200 else 0)
    assert len(failed) == 1
    printed = capsys.readouterr()
    assert ("--- Logging error ---" in printed.err) == (broken == "disk")
    assert "cannot read" not in printed.err + printed.out
    assert _SECRET not in printed.err + printed.out


def test_the_degradation_list_has_no_text_of_a_failed_hook(monkeypatch, tmp_path, recording_proxy):
    tracker = degradation.DegradationTracker()
    monkeypatch.setattr(proxy_server, "get_degradation_tracker", lambda: tracker)
    _environment(monkeypatch, tmp_path)
    recording_proxy.request_hook = _fail
    body = {"model": "gpt-4o", "messages": [{"role": "user", "content": "hello"}]}
    url = "https://api.openai.com/v1/chat/completions"
    headers = {"Authorization": "Bearer sk-" + "synthetic"}
    assert recording_proxy.send("POST", url, body, headers).status == 200
    assert [event["detail"] for event in tracker.get_recent()] == ["RuntimeError"]


def test_the_request_log_has_no_text_of_a_failed_send(monkeypatch, tmp_path, recording_proxy):
    records: list[dict] = []
    monkeypatch.setattr(proxy_server, "log_request", lambda **fields: records.append(fields))
    _environment(monkeypatch, tmp_path)
    recording_proxy.answer = _fail
    body = {"model": "gpt-4o", "messages": [{"role": "user", "content": "hello"}]}
    headers = {"Authorization": "Bearer sk-" + "synthetic"}
    url = "https://api.openai.com/v1/chat/completions"
    assert recording_proxy.send("POST", url, body, headers).status == 502
    assert [r["extra"]["error_message"] for r in records] == ["RuntimeError"]
    assert "cannot read" not in str(records)


def _target(module: str):
    if module.endswith("PendingStore"):
        return import_module(f"{_GUARD}.pending").PendingStore
    return import_module(module)


def _environment(monkeypatch, tmp_path) -> None:
    # A failed send keeps its share of the rolling cap for later requests.
    monkeypatch.setattr(import_module(f"{_GUARD}.rolling_caps"), "_INFLIGHT", {})
    monkeypatch.setattr(import_module(f"{_GUARD}.orchestrator"), "_LAST_EXPIRE_SWEEP", 0.0)
    monkeypatch.setenv("TOKENPAK_GUARD_ENABLED", "1")
    monkeypatch.setenv("TOKENPAK_GUARD_SESSION_BLOCK_COST_USD", "1000")
    monkeypatch.setenv("TOKENPAK_GUARD_AUDIT_DB", str(tmp_path / "guard.db"))
    monkeypatch.setenv("TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT", "1")
    monkeypatch.setenv("TOKENPAK_GUARD_HARD_STOP_CONTEXT_WINDOW_PERCENT", "99")
    monkeypatch.setenv("TOKENPAK_GUARD_ROLLING_CAPS_ENABLED", "1")
    monkeypatch.setenv("TOKENPAK_GUARD_RESERVATIONS_ENABLED", "0")


def _send(proxy, caplog, text: str):
    with caplog.at_level(logging.DEBUG, logger="tokenpak"):
        return proxy.send(
            "POST",
            "https://api.openai.com/v1/chat/completions",
            {"model": "gpt-4o", "messages": [{"role": "user", "content": text}]},
            {
                "Authorization": "Bearer sk-" + "synthetic",
                "X-TokenPak-Session": "log-session",
                "X-TokenPak-Agent": "log-agent",
            },
        )


def _check(caplog, capsys, message: str) -> str:
    captured = capsys.readouterr()
    output = caplog.text + captured.out + captured.err
    assert message in output
    assert "RuntimeError" in output
    assert _SECRET not in output
    return output
