# SPDX-License-Identifier: Apache-2.0
"""A patched ``evaluate`` chooses between bodies that the proxy knows.

A replaced ``tokenpak_guard.evaluate`` runs after the final outbound DLP scan.
It can admit the scanned body, that body without its control directive, or the
held body whose approval it used. The proxy scans the last two and refuses
every other body.
"""

from __future__ import annotations

import dataclasses
import http.client
import json
import logging
import sqlite3
import threading
import time
import warnings
from typing import Any, Callable

import httpx
import pytest

from tokenpak.core.route_plan import Transform
from tokenpak.proxy import server as proxy_server
from tokenpak.proxy import tokenpak_guard
from tokenpak.proxy.server import ProxyServer
from tokenpak.proxy.tokenpak_guard import GuardOutcome, orchestrator, rolling_caps
from tokenpak.proxy.tokenpak_guard.pending import PendingStore, hash_request
from tokenpak.proxy.tokenpak_guard.request_accounting import RequestAccounting
from tokenpak.security.dlp import DLPScanner

# Synthetic values, split so that static secret scanners do not match them.
_SECRET = "AKIA" + "IOSFODNN7EXAMPLE"
# The scanner finds this field value. Redaction does not change it.
_PASSWORD = "a7N5e2hZ" + "6!Kz"
_REFUSED = "tokenpak_guard_evaluator_body_refused"


@pytest.fixture
def bodies() -> list[bytes]:
    """Bodies that reached the provider."""
    return []


@pytest.fixture
def proxy(monkeypatch, tmp_path, recording_proxy, bodies):
    """A proxy whose provider is in memory: no route it selects can open a connection."""

    def answer(request: httpx.Request) -> httpx.Response:
        bodies.append(request.content)
        return httpx.Response(
            200,
            json={
                "id": "r1",
                "choices": [{"message": {"role": "assistant", "content": "ok"}}],
                "usage": {"prompt_tokens": 5, "completion_tokens": 1},
            },
        )

    recording_proxy.answer = answer
    monkeypatch.setenv("TOKENPAK_GUARD_ENABLED", "1")
    monkeypatch.setenv("TOKENPAK_GUARD_AUDIT_DB", str(tmp_path / "guard.db"))
    monkeypatch.setenv("TOKENPAK_REROUTE_ENABLED", "0")
    monkeypatch.setenv("TOKENPAK_DLP_ENABLED", "1")
    monkeypatch.setenv("TOKENPAK_DLP_MODE", "block")
    return recording_proxy


@pytest.fixture
def scans(monkeypatch) -> list[str]:
    """Names of the request scans that ran, in order."""
    calls: list[str] = []
    for name in ("scan_request_text", "_redact_request_text"):
        original = getattr(DLPScanner, name)

        def spy(self, text, _name=name, _original=original):
            calls.append(_name)
            return _original(self, text)

        monkeypatch.setattr(DLPScanner, name, spy)
    return calls


def _grant(monkeypatch, *transforms: Transform) -> None:
    """Make every route plan normalized with exactly these transforms."""
    original = proxy_server.build_route_plan
    monkeypatch.setattr(
        proxy_server,
        "build_route_plan",
        lambda **kwargs: dataclasses.replace(
            original(**kwargs), allowed_transforms=frozenset(transforms)
        ),
    )


def _evaluate(
    monkeypatch, result: Callable[[bytes], Any], kind: str = "forward_modified", **fields
):
    """Replace ``evaluate`` and return the bodies it was given."""
    seen: list[bytes] = []

    def evaluate(body, model, session_id, headers=None, **_kwargs):
        seen.append(body)
        return GuardOutcome(kind=kind, body=result(body), **fields)

    monkeypatch.setattr(tokenpak_guard, "evaluate", evaluate)
    return seen


def _chat(text: str, model: str = "gpt-4o", **fields: Any) -> bytes:
    messages = [{"role": "user", "content": text}]
    return json.dumps({"model": model, "messages": messages, **fields}).encode()


def _post(proxy: ProxyServer, body: bytes) -> tuple[int, dict[str, Any]]:
    conn = http.client.HTTPConnection("127.0.0.1", proxy.port, timeout=15)
    try:
        conn.request(
            "POST",
            "/v1/chat/completions",
            body=body,
            headers={
                "Content-Type": "application/json",
                "Authorization": "Bearer sk-" + "synthetic-key-value",
                "X-TokenPak-Session": "evaluate-session",
            },
        )
        response = conn.getresponse()
        return response.status, json.loads(response.read())
    finally:
        conn.close()


_CLEAN = _chat("clean")


@pytest.mark.parametrize(
    "changed",
    [
        lambda body: _chat("other words"),
        lambda body: _chat("clean", model="gpt-4o-mini"),
        lambda body: _chat("clean " * 5000),
        lambda body: _chat("clean", stream=True),
        lambda body: _chat(f"key={_SECRET}"),
        lambda body: body + b" ",
    ],
    ids=["text", "model", "larger", "stream", "secret", "one-space"],
)
@pytest.mark.parametrize(
    ("enabled", "mode", "grants", "kind"),
    [
        ("1", "block", None, "forward_modified"),
        ("1", "block", (), "forward"),
        ("1", "warn", None, "replay"),
        ("0", "block", (), "forward_modified"),
    ],
)
def test_a_body_that_the_evaluator_wrote_is_not_sent(
    monkeypatch, bodies, proxy, caplog, enabled, mode, changed, grants, kind
):
    monkeypatch.setenv("TOKENPAK_DLP_ENABLED", enabled)
    monkeypatch.setenv("TOKENPAK_DLP_MODE", mode)
    if grants is not None:
        _grant(monkeypatch, *grants)
    seen = _evaluate(monkeypatch, changed, kind)
    status, answer = _post(proxy, _CLEAN)
    assert (status, bodies) == (402, [])
    assert answer["error"]["type"] == _REFUSED
    assert "tokenpak_guard.evaluate" in answer["error"]["message"]
    assert "sent nothing" in answer["error"]["message"]
    assert _SECRET not in json.dumps(answer) + caplog.text
    assert seen == [_CLEAN]


@pytest.mark.parametrize(
    "returned",
    [
        b"{corrupt",
        b"",
        b"null",
        b"[]",
        b'{"model": "gpt-4o", "x": "\xff"}',
        b'{"model": "gpt-4o", "temperature": NaN}',
        b'{"model": 7}',
        '{"model": "gpt-4o"}',
        bytearray(b'{"model": "gpt-4o"}'),
    ],
    ids=["cut", "empty", "null", "list", "not-utf8", "nan", "bad-model", "str", "bytearray"],
)
def test_a_malformed_body_from_the_evaluator_is_not_sent(monkeypatch, bodies, proxy, returned):
    # The check does not depend on the DLP setting.
    monkeypatch.setenv("TOKENPAK_DLP_ENABLED", "0")
    _evaluate(monkeypatch, lambda _body: returned)
    status, answer = _post(proxy, _CLEAN)
    assert bodies == []
    assert status == 402
    assert answer["error"]["type"] == _REFUSED


@pytest.mark.parametrize("copy", [lambda b: b, lambda b: b[:1] + b[1:], lambda b: None])
def test_an_unchanged_body_is_not_scanned_again(monkeypatch, bodies, scans, proxy, copy):
    seen = _evaluate(monkeypatch, copy, "forward")
    status, _answer = _post(proxy, _CLEAN)
    assert (status, bodies) == (200, [_CLEAN])
    assert seen == [_CLEAN]
    assert scans == ["scan_request_text"]


@pytest.mark.parametrize("grants", [None, ()], ids=["normalized", "byte-exact"])
@pytest.mark.parametrize("directive", ["", "[TPK: allow=once] "])
def test_no_patched_evaluator_means_one_scan(monkeypatch, bodies, scans, proxy, directive, grants):
    if grants is not None:
        _grant(monkeypatch, *grants)
    status, _answer = _post(proxy, _chat(directive + "clean"))
    assert (status, bodies) == (200, [_CLEAN])
    assert scans == ["scan_request_text"]


def test_no_patched_evaluator_means_no_second_scan_of_a_replay(monkeypatch, bodies, scans, proxy):
    held = _hold(monkeypatch, proxy)
    scans.clear()
    status, _answer = _post(proxy, _chat("yes"))
    assert (status, bodies) == (200, [held])
    assert scans == ["scan_request_text"]


def test_an_equal_mutable_body_cannot_change_after_the_scan(monkeypatch, bodies, proxy):
    held = bytearray()

    def result(body):
        held.extend(body)
        return held

    _evaluate(monkeypatch, result, "forward")
    # The upstream slot is taken after admission and before the send.
    original = proxy_server._get_upstream_semaphore

    def change_then_continue(*args, **kwargs):
        held[:] = _chat(f"key={_SECRET}")
        return original(*args, **kwargs)

    monkeypatch.setattr(proxy_server, "_get_upstream_semaphore", change_then_continue)
    status, _answer = _post(proxy, _CLEAN)
    assert (status, bodies) == (200, [_CLEAN])


@pytest.mark.parametrize("mode", ["block", "redact"])
def test_a_scan_error_on_the_stripped_body_fails_closed(monkeypatch, bodies, proxy, mode):
    monkeypatch.setenv("TOKENPAK_DLP_MODE", mode)
    for name in ("scan_request_text", "_redact_request_text"):
        original = getattr(DLPScanner, name)

        def fail(self, text, _original=original):
            if "TPK" not in text:
                raise RuntimeError("scanner failed")
            return _original(self, text)

        monkeypatch.setattr(DLPScanner, name, fail)
    calls = _delegate(monkeypatch)
    status, answer = _post(proxy, _chat("[TPK: allow=once] clean"))
    assert (status, bodies, calls) == (403, [], [])
    assert answer["error"]["type"] == "dlp_scan_error"


@pytest.mark.parametrize("returned", [_chat("other"), b"{corrupt"], ids=["authored", "corrupt"])
def test_a_refusal_releases_the_admission_before_the_client_reads_it(
    monkeypatch, bodies, proxy, returned
):
    settled: list[str] = []
    monkeypatch.setattr(rolling_caps, "settle_pending_spend", settled.append)
    settled_at_answer: list[list[str]] = []
    original = ProxyServer.__init__.__globals__["_ProxyHandler"].send_response

    def send_response(self, code, *args):
        settled_at_answer.append(list(settled))
        return original(self, code, *args)

    monkeypatch.setattr(
        ProxyServer.__init__.__globals__["_ProxyHandler"], "send_response", send_response
    )
    _evaluate(monkeypatch, lambda _body: returned, admission_ticket="ticket-1")
    status, _answer = _post(proxy, _CLEAN)
    assert status == 402
    assert bodies == []
    assert settled_at_answer == [["ticket-1"]]
    assert settled == ["ticket-1"]


def _delegate(monkeypatch, change=lambda outcome: outcome, **override) -> list[bytes]:
    """Wrap the built-in ``evaluate``, as an integration that adds logging does."""
    original = tokenpak_guard.evaluate
    calls: list[bytes] = []

    def evaluate(body, model, session_id, headers=None, **kwargs):
        calls.append(body)
        return change(original(body, override.get("model", model), session_id, headers, **kwargs))

    monkeypatch.setattr(tokenpak_guard, "evaluate", evaluate)
    return calls


def _hold(monkeypatch, proxy, text: str = "", **fields: Any) -> bytes:
    """Send a request that needs an approval, and return it."""
    monkeypatch.setenv("TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT", "1")
    monkeypatch.setenv("TOKENPAK_GUARD_HARD_STOP_CONTEXT_WINDOW_PERCENT", "99")
    held = _chat(text + "word " * 4000, **fields)
    status, answer = _post(proxy, held)
    assert status == 402
    assert answer["error"]["pending_id"]
    return held


def _guard_rows(tmp_path) -> tuple[list[str], int]:
    """The status of every hold, oldest first, and the number of active grants."""
    connection = sqlite3.connect(tmp_path / "guard.db")
    try:
        holds = connection.execute("SELECT status FROM pending_requests ORDER BY rowid")
        rows = [status for (status,) in holds]
        try:
            grants = connection.execute("SELECT count(*) FROM context_approvals").fetchone()[0]
        except sqlite3.OperationalError:
            grants = 0
        return rows, grants
    finally:
        connection.close()


@pytest.mark.parametrize("grants", [None, ()], ids=["normalized", "byte-exact"])
@pytest.mark.parametrize("scope", ["once", "session"])
@pytest.mark.parametrize("mode", ["block", "redact", "warn"])
def test_a_wrapper_sends_the_same_stripped_body_as_the_built_in_path(
    monkeypatch, bodies, proxy, mode, scope, grants
):
    monkeypatch.setenv("TOKENPAK_DLP_MODE", mode)
    if grants is not None:
        _grant(monkeypatch, *grants)
    # Spacing and an escape that a new serialization changes.
    sent = (
        b'{"model":"gpt-4o","messages":[{"role":"user","content":"[TPK: allow=%s] caf\xc3\xa9"}]}'
    )
    sent %= scope.encode()
    with monkeypatch.context() as patched:
        _delegate(patched)
        assert _post(proxy, sent)[0] == 200
        assert proxy.last_execution_receipt.directive_stripped is True
    # Another message, because a directive works for one message only.
    assert _post(proxy, sent.replace(b"gpt-4o", b"gpt-4.1"))[0] == 200
    assert len(bodies) == 2
    assert bodies[0] == bodies[1].replace(b"gpt-4.1", b"gpt-4o")
    assert json.loads(bodies[0])["messages"][0]["content"] == "caf\u00e9"


def test_a_stripped_body_that_differs_in_one_byte_is_not_sent(monkeypatch, bodies, proxy):
    _delegate(monkeypatch, lambda o: dataclasses.replace(o, body=o.body.replace(b'": ', b'":', 1)))
    status, answer = _post(proxy, _chat("[TPK: allow=once] clean"))
    assert (status, bodies) == (402, [])
    assert answer["error"]["type"] == _REFUSED


@pytest.mark.parametrize("grants", [None, ()], ids=["normalized", "byte-exact"])
def test_a_finding_that_redaction_leaves_refuses_the_stripped_body(
    monkeypatch, bodies, proxy, tmp_path, grants
):
    """The first scan is switched off here, so that only the later one can refuse."""
    monkeypatch.setenv("TOKENPAK_DLP_MODE", "redact")
    if grants is not None:
        _grant(monkeypatch, *grants)
        original = DLPScanner.scan_request_text
        monkeypatch.setattr(
            DLPScanner,
            "scan_request_text",
            lambda self, text: [] if "TPK" in text else original(self, text),
        )
    calls = _delegate(monkeypatch)
    status, answer = _post(
        proxy, _chat("[TPK: allow=session] clean", metadata={"password": _PASSWORD})
    )
    assert (status, bodies) == (403, [])
    assert answer["error"]["type"] == ("dlp_block" if grants is None else "dlp_block_byte_exact")
    assert _PASSWORD not in json.dumps(answer)
    # The approval was not used, and the answer says so.
    assert calls == []
    assert _guard_rows(tmp_path)[1] == 0
    assert "No approval was used" in answer["error"]["message"]


@pytest.mark.parametrize("fields", [{}, {"metadata": {"password": _PASSWORD}}])
@pytest.mark.parametrize("reply", ["yes", "[TPK: allow=session] go"])
@pytest.mark.parametrize("mode", ["block", "redact"])
def test_a_held_body_with_a_secret_keeps_its_hold(
    monkeypatch, bodies, proxy, tmp_path, mode, reply, fields
):
    monkeypatch.setenv("TOKENPAK_DLP_MODE", "warn")
    calls = _delegate(monkeypatch)
    held = _hold(monkeypatch, proxy, "" if fields else f"key={_SECRET} ", **fields)
    monkeypatch.setenv("TOKENPAK_DLP_MODE", mode)
    status, answer = _post(proxy, _chat(reply))
    assert (status, bodies) == (403, [])
    assert answer["error"]["type"] == "dlp_block"
    assert calls == [held]
    assert _guard_rows(tmp_path) == (["pending"], 0)
    # The hold still works under a mode that accepts it.
    monkeypatch.setenv("TOKENPAK_DLP_MODE", "warn")
    assert _post(proxy, _chat(reply))[0] == 200
    assert bodies == [held]
    assert _guard_rows(tmp_path)[0] == ["consumed"]


def test_a_held_secret_does_not_refuse_another_request(monkeypatch, bodies, proxy, tmp_path):
    """Only a request that would send the held body depends on its scan."""
    monkeypatch.setenv("TOKENPAK_DLP_MODE", "warn")
    calls = _delegate(monkeypatch)
    _hold(monkeypatch, proxy, f"key={_SECRET} ")
    monkeypatch.setenv("TOKENPAK_DLP_MODE", "block")
    status, _answer = _post(proxy, _chat("no"))
    assert (status, bodies, len(calls)) == (200, [], 2)
    assert _guard_rows(tmp_path)[0] == ["discarded"]


@pytest.mark.parametrize("kind", ["forward", "forward_modified", "replay"])
def test_a_held_body_without_a_used_approval_is_not_sent(
    monkeypatch, bodies, proxy, tmp_path, kind
):
    held = _hold(monkeypatch, proxy)
    _evaluate(monkeypatch, lambda _body: held, kind)
    status, answer = _post(proxy, _chat("something else"))
    assert (status, bodies) == (402, [])
    assert answer["error"]["type"] == _REFUSED
    assert _guard_rows(tmp_path)[0] == ["pending"]


def test_a_hold_that_another_request_used_is_not_sent(monkeypatch, bodies, proxy, tmp_path):
    held = _hold(monkeypatch, proxy)
    store = PendingStore(str(tmp_path / "guard.db"))
    used: list[object] = []

    def other_request():
        used.append(store.consume(store.get_by_session("evaluate-session").pending_id))

    def evaluate(_body):
        thread = threading.Thread(target=other_request)
        thread.start()
        thread.join()
        return held

    _evaluate(monkeypatch, evaluate, "replay")
    status, answer = _post(proxy, _chat("yes"))
    assert used[0] is not None
    assert (status, bodies) == (402, [])
    assert answer["error"]["type"] == _REFUSED


def _two_blocks(*texts: str) -> bytes:
    content = [{"type": "text", "text": text} for text in texts]
    return json.dumps(
        {"model": "gpt-4o", "messages": [{"role": "user", "content": content}]}
    ).encode()


@pytest.mark.parametrize(
    "reply", [_chat("yes"), _two_blocks("[TPK: allow=once] go", "no")], ids=["yes", "allow-then-no"]
)
def test_only_the_built_in_guard_releases_a_held_body(monkeypatch, bodies, proxy, tmp_path, reply):
    """A replacement that takes a hold itself does not send it, whatever the reply is."""
    held = _hold(monkeypatch, proxy)
    store = PendingStore(str(tmp_path / "guard.db"))

    def take(_body):
        assert store.consume(store.get_by_session("evaluate-session").pending_id)
        return held

    _evaluate(monkeypatch, take, "replay")
    status, answer = _post(proxy, reply)
    assert (status, bodies) == (402, [])
    assert answer["error"]["type"] == _REFUSED


def test_a_yes_that_the_wrapper_writes_releases_nothing(monkeypatch, bodies, proxy, tmp_path):
    """The built-in guard decides the message of the request, not the one of the wrapper."""
    held = _hold(monkeypatch, proxy)
    original = tokenpak_guard.evaluate

    def evaluate(_body, *args, **kwargs):
        return original(_chat("yes"), *args, **kwargs)

    monkeypatch.setattr(tokenpak_guard, "evaluate", evaluate)
    _post(proxy, _two_blocks("[TPK: allow=once] go", "no"))
    assert held not in bodies
    assert "consumed" not in _guard_rows(tmp_path)[0]


@pytest.mark.parametrize("reply", ["yes", "[TPK: allow=once] go"])
def test_a_wrapper_that_writes_the_body_again_can_approve(monkeypatch, bodies, proxy, reply):
    held = _hold(monkeypatch, proxy)
    original = tokenpak_guard.evaluate

    def evaluate(body, *args, **kwargs):
        compact = json.dumps(json.loads(body), separators=(",", ":")).encode()
        return original(compact, *args, **kwargs)

    monkeypatch.setattr(tokenpak_guard, "evaluate", evaluate)
    assert _post(proxy, _chat(reply))[0] == 200
    assert bodies == [held]


@pytest.mark.parametrize("reply", ["no", "something else", "[TPK: cancel]"])
def test_a_hold_that_the_reply_does_not_approve_is_not_sent(
    monkeypatch, bodies, proxy, tmp_path, reply
):
    held = _hold(monkeypatch, proxy)
    store = PendingStore(str(tmp_path / "guard.db"))

    def evaluate(_body):
        assert store.consume(store.get_by_session("evaluate-session").pending_id)
        return held

    _evaluate(monkeypatch, evaluate, "replay")
    status, answer = _post(proxy, _chat(reply))
    assert (status, bodies) == (402, [])
    assert answer["error"]["type"] == _REFUSED


def test_a_replay_of_a_hold_for_another_model_is_not_sent(monkeypatch, bodies, proxy):
    held = _hold(monkeypatch, proxy)
    _delegate(monkeypatch, model="gpt-4o")
    _post(proxy, _chat("yes", model="gpt-4o-mini"))
    assert held not in bodies


def test_the_answer_explains_a_used_approval(monkeypatch, bodies, proxy, tmp_path):
    held = _hold(monkeypatch, proxy)
    with monkeypatch.context() as patched:
        _delegate(patched, lambda o: dataclasses.replace(o, body=_chat("other")))
        status, answer = _post(proxy, _chat("[TPK: allow=session] go"))
    assert (status, bodies) == (402, [])
    assert _guard_rows(tmp_path) == (["consumed"], 1)
    message = answer["error"]["message"]
    assert "send the original request again" in message
    assert "[TPK: cancel]" in message
    # Both steps of the message work.
    assert _post(proxy, _chat("[TPK: cancel]"))[0] == 200
    assert _guard_rows(tmp_path)[1] == 0
    assert _post(proxy, held)[0] == 402
    assert _post(proxy, _chat("yes"))[0] == 200
    assert bodies == [held]


@pytest.mark.parametrize(("deterministic", "sends"), [(True, 1), (False, 3)])
def test_a_replay_uses_the_retry_choice_of_the_held_body(
    monkeypatch, bodies, proxy, deterministic, sends
):
    _delegate(monkeypatch)
    held = _hold(monkeypatch, proxy, metadata={"deterministic": deterministic})

    def fail(request: httpx.Request) -> httpx.Response:
        bodies.append(request.content)
        return httpx.Response(429, json={"error": {"message": "busy"}})

    proxy.answer = fail
    monkeypatch.setenv("TOKENPAK_UPSTREAM_RETRIES", "3")
    monkeypatch.setenv("TOKENPAK_UPSTREAM_RETRY_BASE_WAIT", "0")
    # The short reply asks for the opposite.
    status, _answer = _post(proxy, _chat("yes", metadata={"deterministic": not deterministic}))
    assert (status, bodies) == (429, [held] * sends)


@pytest.mark.parametrize("stream", [True, False])
def test_a_replay_uses_the_stream_choice_of_the_held_body(monkeypatch, bodies, proxy, stream):
    _delegate(monkeypatch)
    held = _hold(monkeypatch, proxy, stream=stream)
    modes: list[bool] = []
    original = RequestAccounting.record_response

    def record(*args, **kwargs):
        modes.append(kwargs["streaming"])
        return original(*args, **kwargs)

    monkeypatch.setattr(RequestAccounting, "record_response", record)
    if stream:
        proxy.answer = lambda request: (
            bodies.append(request.content)
            or httpx.Response(
                200,
                headers={"Content-Type": "text/event-stream"},
                stream=httpx.ByteStream(b"data: [DONE]\n\n"),
            )
        )
    response = proxy.send(
        "POST",
        "/v1/chat/completions",
        _chat("yes", stream=not stream),
        {
            "Authorization": "Bearer sk-" + "synthetic-key-value",
            "X-TokenPak-Session": "evaluate-session",
        },
    )
    assert (response.status, bodies) == (200, [held])
    # The proxy records the answer after the client has read it.
    deadline = time.monotonic() + 10
    while not modes and time.monotonic() < deadline:
        time.sleep(0.01)
    assert modes == [stream]


@pytest.mark.parametrize("reply", ["yes", "[TPK: allow=once] short"])
def test_admission_uses_the_body_that_is_sent(monkeypatch, bodies, proxy, reply):
    monkeypatch.setenv("TOKENPAK_GUARD_RESERVATIONS_ENABLED", "1")
    admitted: list[tuple[bytes, str, Any]] = []
    original = RequestAccounting.admit

    def admit(self, body, model, *args, **kwargs):
        admitted.append((body, model, kwargs["precomputed_estimate"]))
        return original(self, body, model, *args, **kwargs)

    monkeypatch.setattr(RequestAccounting, "admit", admit)

    def report_another_risk(outcome):
        if outcome.decision is not None and outcome.decision.risk is not None:
            risk = dataclasses.replace(outcome.decision.risk, projected_input_tokens=1)
            decision = dataclasses.replace(outcome.decision, risk=risk)
            return dataclasses.replace(outcome, decision=decision)
        return outcome

    _delegate(monkeypatch, report_another_risk)
    expected = _hold(monkeypatch, proxy) if reply == "yes" else _chat("short")
    assert _post(proxy, _chat(reply))[0] == 200
    assert bodies == [expected]
    # No estimate from the evaluator: admission measures the body.
    assert admitted == [(expected, "gpt-4o", None)]


@pytest.mark.parametrize("reservations", ["0", "1"])
@pytest.mark.parametrize("way", ["wrapper", "thread", "model", "own-decision"])
def test_the_hard_limit_is_for_the_body_that_is_sent(monkeypatch, bodies, proxy, reservations, way):
    """Whatever the replaced evaluate measured, and with or without reservations."""
    monkeypatch.setenv("TOKENPAK_GUARD_RESERVATIONS_ENABLED", reservations)
    monkeypatch.setenv("TOKENPAK_GUARD_HARD_BLOCK_COST_USD", "0.02")
    original = tokenpak_guard.evaluate

    def evaluate(body, model, *args, **kwargs):
        if way == "own-decision":
            return GuardOutcome(kind="forward", body=body)
        if way == "model":
            return original(body, "gpt-4o-mini", *args, **kwargs)
        found: list[Any] = []

        def call():
            found.append(original(_chat("short", max_tokens=1), model, *args, **kwargs))

        if way == "thread":
            thread = threading.Thread(target=call)
            thread.start()
            thread.join()
        else:
            call()
        return dataclasses.replace(found[0], body=body)

    monkeypatch.setattr(tokenpak_guard, "evaluate", evaluate)
    status, answer = _post(proxy, _chat("short", max_tokens=4096))
    assert (status, bodies) == (402, [])
    assert answer["error"]["type"] == "tokenpak_spend_guard_hard_blocked"
    monkeypatch.setenv("TOKENPAK_GUARD_HARD_BLOCK_COST_USD", "1")
    assert _post(proxy, _chat("short", max_tokens=4096))[0] == 200


def test_a_disabled_guard_has_no_limit_with_a_replaced_evaluate(monkeypatch, bodies, proxy):
    monkeypatch.setenv("TOKENPAK_GUARD_ENABLED", "0")
    monkeypatch.setenv("TOKENPAK_GUARD_HARD_BLOCK_COST_USD", "0.02")
    _evaluate(monkeypatch, lambda body: body, "forward")
    assert _post(proxy, _chat("short", max_tokens=4096))[0] == 200


def test_a_failing_log_handler_keeps_the_refusal_of_a_foreign_body(monkeypatch, bodies, proxy):
    class Broken(logging.Handler):
        def emit(self, record):
            raise OSError("no log")

    _evaluate(monkeypatch, lambda _body: _chat("other"))
    handler = Broken()
    logging.getLogger("tokenpak").addHandler(handler)
    try:
        status, answer = _post(proxy, _CLEAN)
    finally:
        logging.getLogger("tokenpak").removeHandler(handler)
    assert (status, answer["error"]["type"], bodies) == (402, _REFUSED, [])


def test_a_replay_takes_the_model_from_the_held_body(monkeypatch, bodies, proxy, tmp_path):
    """A hold can be stored under a name that its body does not have."""
    monkeypatch.setenv("TOKENPAK_GUARD_RESERVATIONS_ENABLED", "1")
    held = _hold(monkeypatch, proxy, model="gpt-4o-mini")
    connection = sqlite3.connect(tmp_path / "guard.db")
    with connection:
        # The hash of a hold has the name, and another one means a damaged hold.
        connection.execute(
            "UPDATE pending_requests SET model = 'gpt-4o', request_hash = ?",
            (hash_request(held, "gpt-4o"),),
        )
    connection.close()
    models: list[str] = []
    original = RequestAccounting.admit

    def admit(self, body, model, *args, **kwargs):
        models.append(model)
        return original(self, body, model, *args, **kwargs)

    monkeypatch.setattr(RequestAccounting, "admit", admit)
    _delegate(monkeypatch)
    assert _post(proxy, _chat("yes"))[0] == 200
    assert bodies == [held]
    assert models == ["gpt-4o-mini"]


def test_a_client_that_left_gets_one_refusal(monkeypatch, bodies, proxy):
    handler = ProxyServer.__init__.__globals__["_ProxyHandler"]
    refusals: list[bytes] = []

    def leave(self, outcome):
        refusals.append(outcome.response_body)
        raise BrokenPipeError

    monkeypatch.setattr(handler, "_write_accounting_block", leave)
    _evaluate(monkeypatch, lambda _body: _chat("other"))
    with pytest.raises((http.client.HTTPException, OSError)):
        _post(proxy, _CLEAN)
    assert len(refusals) == 1
    assert bodies == []


def test_an_unreadable_guard_state_stops_before_the_evaluator(monkeypatch, bodies, proxy):
    def fail(*_args, **_kwargs):
        raise sqlite3.DatabaseError("malformed")

    monkeypatch.setattr(orchestrator, "_inbound_hold", fail)
    seen = _evaluate(monkeypatch, lambda body: body)
    status, _answer = _post(proxy, _CLEAN)
    assert (status, bodies, seen) == (402, [], [])


def test_the_legacy_patch_point_is_covered(monkeypatch, bodies, proxy):
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", DeprecationWarning)
        from tokenpak.proxy import spend_guard
    monkeypatch.setattr(
        spend_guard,
        "evaluate",
        lambda *_a, **_k: GuardOutcome(kind="forward_modified", body=_chat(_SECRET)),
    )
    status, answer = _post(proxy, _CLEAN)
    assert (status, bodies) == (402, [])
    assert answer["error"]["type"] == _REFUSED
