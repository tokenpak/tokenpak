# SPDX-License-Identifier: Apache-2.0
"""Mandatory limits go before an enforced Session Reroute.

A limit that no approval can release (hard stop, rolling cap, session cap,
durable reservation cap) must answer the request itself. The retryable reroute
recommendation is for requests that the limits would let through.
"""

from __future__ import annotations

import functools
import gzip
import json
import sqlite3
import ssl
import threading
import time
from contextlib import closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable

import httpx
import pytest

from tokenpak.proxy import circuit_breaker, held_route
from tokenpak.proxy import server as server_module
from tokenpak.proxy import tokenpak_guard as guard
from tokenpak.proxy.monitor import Monitor
from tokenpak.proxy.reroute import ERR_REROUTE_RECOMMENDED
from tokenpak.proxy.server import ProxyServer
from tokenpak.proxy.tokenpak_guard import _sqlite, orchestrator, pending, rolling_caps, usage_anchor
from tokenpak.proxy.tokenpak_guard.intent import approval_turn
from tokenpak.proxy.tokenpak_guard.pending import reset_schema_cache_for_testing
from tokenpak.proxy.tokenpak_guard.reservation import ReservationStore

pytestmark = pytest.mark.needs_proxy

HARD = "tokenpak_spend_guard_hard_blocked"
SOFT = "tokenpak_spend_guard_blocked"
ROLLING = "tokenpak_spend_guard_rolling_cap_blocked"
RESERVED = "tokenpak_spend_guard_reservation_blocked"
_CHUNK = (
    "We are refactoring billing_ledger.py to enforce SQLite WAL transaction locks, idempotent "
    "ledger commits and Stripe invoice reconciliation. Check reconcile_invoice() semantics. "
)


@pytest.fixture(autouse=True)
def _isolated(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy", "ALL_PROXY"):
        monkeypatch.delenv(name, raising=False)
    settings = {
        "TOKENPAK_HOME": str(tmp_path / "home"),
        "TOKENPAK_DB": str(tmp_path / "monitor.db"),
        "TOKENPAK_MONITOR_DB": str(tmp_path / "monitor.db"),
        "TOKENPAK_GUARD_AUDIT_DB": str(tmp_path / "guard.db"),
        "TOKENPAK_GUARD_ENABLED": "1",
        "TOKENPAK_GUARD_RESERVATIONS_ENABLED": "0",
        "TOKENPAK_DLP_ENABLED": "0",
        "TOKENPAK_VAULT_INDEX": "0",
        "TOKENPAK_MODE": "hybrid",
        "TOKENPAK_REROUTE_ENABLED": "1",
        "TOKENPAK_REROUTE_MODE": "enforce",
        "TOKENPAK_REROUTE_WRITE_HANDOFF": "1",
        "TOKENPAK_REROUTE_HANDOFF_DIR": str(tmp_path / "handoffs"),
    }
    for name, value in settings.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setattr("tokenpak.proxy.config.MONITOR_DB", str(tmp_path / "monitor.db"))

    def reset() -> None:
        usage_anchor.reset_for_testing()
        reset_schema_cache_for_testing()
        rolling_caps.reset_caches_for_testing()

    reset()
    yield
    reset()


@functools.lru_cache(maxsize=None)
def _tls() -> ssl.SSLContext:
    """One for all proxies here. To load the trust store takes long, and no case uses TLS."""
    return httpx.create_ssl_context()


class _Rig:
    def __init__(self, tmp_path: Path, hook: Callable[..., Any] | None = None) -> None:
        self.dir = tmp_path
        self.sent: list[bytes] = []
        self.paths: list[str] = []
        self.status = 200
        rig = self

        class _Upstream(BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                rig.paths.append(self.path)
                rig.sent.append(self.rfile.read(int(self.headers.get("Content-Length", "0"))))
                raw = json.dumps(
                    {
                        "id": "chatcmpl-1",
                        "choices": [{"message": {"role": "assistant", "content": "ok"}}],
                        "usage": {"prompt_tokens": 500, "completion_tokens": 5},
                    }
                ).encode()
                self.send_response(rig.status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def log_message(self, *_args: Any) -> None:
                pass

        self.upstream = ThreadingHTTPServer(("127.0.0.1", 0), _Upstream)
        threading.Thread(target=self.upstream.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.upstream.server_address[1]}/v1/chat/completions"
        self.proxy = ProxyServer(
            host="127.0.0.1", port=0, intercept_hosts={"127.0.0.1"}, request_hook=hook
        )
        self.proxy._connection_pool._http1_ssl_context = _tls()
        self.proxy.start(blocking=False)

    def post(
        self, body: dict[str, Any], *, path: str | None = None, **headers: str
    ) -> httpx.Response:
        proxy = f"http://127.0.0.1:{self.proxy.port}"
        target = (
            f"http://127.0.0.1:{self.upstream.server_address[1]}{path}"
            if path is not None
            else self.url
        )
        with httpx.Client(proxy=proxy, timeout=30, verify=_tls()) as client:
            return client.post(
                target,
                json=body,
                headers={
                    "Authorization": "Bearer " + "sk-" + "test",
                    **{"X-TokenPak-Session": "sess-limits"},
                    **{k.replace("_", "-"): v for k, v in headers.items()},
                },
            )

    def rows(self, table: str, column: str) -> list[Any]:
        path = self.dir / "guard.db"
        if not path.exists():
            return []
        with closing(sqlite3.connect(path)) as conn:
            if not conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)
            ).fetchone():
                return []
            return [row[0] for row in conn.execute(f"SELECT {column} FROM {table}")]

    @property
    def audits(self) -> list[Any]:
        return self.rows("spend_guard_audit", "event_type")

    @property
    def holds(self) -> list[Any]:
        return self.rows("pending_requests", "status")

    @property
    def handoffs(self) -> list[Path]:
        return list((self.dir / "handoffs" / "checked").glob("*"))

    def close(self) -> None:
        self.proxy.stop()
        self.upstream.shutdown()
        self.upstream.server_close()


@pytest.fixture
def rig(tmp_path: Path):
    made: list[_Rig] = []

    def make(hook: Callable[..., Any] | None = None) -> _Rig:
        made.append(_Rig(tmp_path, hook))
        return made[-1]

    yield make
    for item in made:
        item.close()


def _request(last: str = "Now write a haiku about autumn leaves.", **extra: Any) -> dict[str, Any]:
    """About 25,000 input tokens of history, which Session Reroute would shed."""
    return {
        "model": "gpt-4o",
        "max_tokens": 128,
        "messages": [
            {"role": "user", "content": "Audit billing_ledger.py."},
            {"role": "assistant", "content": _CHUNK * 600},
            {"role": "user", "content": last},
        ],
        **extra,
    }


def _error(resp: httpx.Response) -> dict[str, Any]:
    assert resp.status_code == 402, resp.text[:300]
    return resp.json()["error"]


_HARD_STOP = {
    "TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT": "5",
    "TOKENPAK_GUARD_HARD_STOP_CONTEXT_WINDOW_PERCENT": "10",
}
_LIMITS = {
    "context_hard_stop": (_HARD_STOP, "gpt-4o", {}, HARD, ["hard_block"]),
    "hard_dollar_stop": (
        {"TOKENPAK_GUARD_HARD_BLOCK_COST_USD": "0.01"},
        "gpt-4o",
        {},
        HARD,
        ["hard_block"],
    ),
    "hard_token_stop_unknown_window": (
        {"TOKENPAK_GUARD_BLOCK_TOKENS": "5000", "TOKENPAK_GUARD_HARD_BLOCK_TOKENS": "10000"},
        "acme-model-without-window",
        {},
        HARD,
        ["hard_block"],
    ),
    "session_cap": (
        {"TOKENPAK_GUARD_SESSION_BLOCK_COST_USD": "0.01"},
        "gpt-4o",
        {},
        SOFT,
        ["block"],
    ),
    "agent_dollar_cap": (
        {"TOKENPAK_GUARD_ROLLING_PER_AGENT_COST_USD": "0.01"},
        "gpt-4o",
        {"X_TokenPak_Agent": "builder"},
        ROLLING,
        ["rolling_cap_block"],
    ),
    "agent_token_cap": (
        {"TOKENPAK_GUARD_ROLLING_PER_AGENT_TOKENS": "1000"},
        "gpt-4o",
        {"X_TokenPak_Agent": "builder"},
        ROLLING,
        ["rolling_cap_block"],
    ),
    "explicit_fleet_dollar_cap": (
        {"TOKENPAK_GUARD_ROLLING_PER_FLEET_COST_USD": "0.01"},
        "gpt-4o",
        {},
        ROLLING,
        ["rolling_cap_block"],
    ),
    "explicit_fleet_token_cap": (
        {"TOKENPAK_GUARD_ROLLING_PER_FLEET_TOKENS": "1000"},
        "gpt-4o",
        {},
        ROLLING,
        ["rolling_cap_block"],
    ),
    "durable_reservation_cap": (
        {
            "TOKENPAK_GUARD_RESERVATIONS_ENABLED": "1",
            "TOKENPAK_GUARD_ROLLING_PER_AGENT_COST_USD": "0.01",
        },
        "gpt-4o",
        {"X_TokenPak_Agent": "builder"},
        RESERVED,
        ["reservation_block"],
    ),
}


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("limit", sorted(_LIMITS))
def test_mandatory_limit_answers_before_enforced_reroute(
    rig, monkeypatch: pytest.MonkeyPatch, limit: str, stream: bool
):
    env, model, headers, error_type, audits = _LIMITS[limit]
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    r = rig()
    error = _error(r.post(_request(model=model, stream=stream), **headers))
    assert error["type"] == error_type
    if error_type == SOFT:
        assert error["reason"] == "session_cumulative_cost_exceeded"
    assert (r.sent, r.audits, r.holds, r.handoffs) == ([], audits, [], [])
    assert rolling_caps._INFLIGHT == {}
    assert r.rows("budget_reservations", "status") == []


@pytest.mark.parametrize("reservations", ["0", "1"])
@pytest.mark.parametrize("soft_limit", [False, True])
def test_reroute_still_pauses_below_the_mandatory_limits(
    rig, monkeypatch: pytest.MonkeyPatch, soft_limit: bool, reservations: str
):
    """The check before the pause leaves no hold, audit row, ticket or reservation."""
    monkeypatch.setenv("TOKENPAK_GUARD_RESERVATIONS_ENABLED", reservations)
    if soft_limit:
        monkeypatch.setenv("TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT", "5")
    r = rig()
    resp = r.post(_request(), X_TokenPak_Agent="builder")
    error = _error(resp)
    assert error["type"] == ERR_REROUTE_RECOMMENDED
    assert resp.headers["X-TokenPak-Reroute-Mode"] == "enforce"
    assert [str(p) for p in r.handoffs] == [error["handoff_pak_path"]]
    assert resp.headers["X-TokenPak-Reroute-Handoff-Path"] == error["handoff_pak_path"]
    saved = json.loads(r.handoffs[0].read_text(encoding="utf-8"))
    assert saved["seed_prompt"] == error["seed_prompt"]
    assert (r.sent, r.audits, r.holds) == ([], [], [])
    assert rolling_caps._INFLIGHT == {}
    assert r.rows("budget_reservations", "status") == []


@pytest.mark.parametrize("reservations", ["0", "1"])
@pytest.mark.parametrize("text", ["[TPK: reason=private]", "[TPK: allow=once] [TPK: max=$5]"])
def test_a_message_with_only_directives_gets_no_pause(
    rig, monkeypatch: pytest.MonkeyPatch, text: str, reservations: str
):
    """It sends nothing, so there is nothing to hand off. A limit still answers first."""
    monkeypatch.setenv("TOKENPAK_GUARD_RESERVATIONS_ENABLED", reservations)
    r = rig()
    resp = r.post(_request(text))
    assert resp.status_code == 200
    assert "Write your question" in resp.json()["choices"][0]["message"]["content"]
    assert not [name for name in resp.headers if name.lower().startswith("x-tokenpak-reroute")]
    assert (r.sent, r.audits, r.holds, r.handoffs) == ([], ["reprompt"], [], [])
    assert rolling_caps._INFLIGHT == {}
    assert _error(r.post(_request()))["type"] == ERR_REROUTE_RECOMMENDED
    monkeypatch.setenv("TOKENPAK_GUARD_HARD_BLOCK_COST_USD", "0.01")
    assert _error(r.post(_request(text)))["type"] == HARD
    assert r.sent == []


@pytest.mark.parametrize("times", [1, 10, 12])
def test_a_skip_of_an_earlier_question_does_not_count_again(rig, times):
    """The message with only a directive goes away, and the earlier one skips no pause."""
    r = rig()
    body = _request("[TPK: reroute=skip] Look at the file.")
    for name in map(str, range(times)):
        call = {"id": name, "type": "function", "function": {"name": "f", "arguments": "{}"}}
        body["messages"] += [
            {"role": "assistant", "content": None, "tool_calls": [call]},
            {"role": "tool", "tool_call_id": name, "content": "r"},
            {"role": "user", "content": "[TPK: reason=private]"},
        ]
    assert _error(r.post(body))["type"] == ERR_REROUTE_RECOMMENDED
    assert r.sent == []


def _replace_history(content: str, model: str = "gpt-4o") -> Callable[..., Any]:
    def hook(body: bytes, _model: str, _trace: Any) -> tuple[bytes, int, int, int]:
        data = json.loads(body)
        data["messages"][1]["content"] = content
        data["model"] = model
        return json.dumps(data).encode(), 100, 100, 0

    return hook


@pytest.mark.parametrize(
    ("hook", "expected"),
    [
        (_replace_history(_CHUNK * 2400), HARD),  # Grows past the hard stop.
        (_replace_history(_CHUNK * 600, "gpt-4"), HARD),  # Changes to a small window.
        (_replace_history("short"), ERR_REROUTE_RECOMMENDED),  # Shrinks below it.
    ],
    ids=["grows", "smaller_window", "shrinks"],
)
def test_limits_are_checked_on_the_final_body_and_model(
    rig, monkeypatch: pytest.MonkeyPatch, hook: Any, expected: str
):
    percent = "10" if expected == ERR_REROUTE_RECOMMENDED else "60"
    monkeypatch.setenv("TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT", "5")
    monkeypatch.setenv("TOKENPAK_GUARD_HARD_STOP_CONTEXT_WINDOW_PERCENT", percent)
    r = rig(hook)
    assert _error(r.post(_request()))["type"] == expected
    assert r.sent == []
    assert r.audits == (["hard_block"] if expected == HARD else [])
    assert len(r.handoffs) == (0 if expected == HARD else 1)


def test_skip_directive_at_a_hard_stop_writes_no_handoff_file(rig, monkeypatch: pytest.MonkeyPatch):
    for name, value in _HARD_STOP.items():
        monkeypatch.setenv(name, value)
    r = rig()
    assert _error(r.post(_request("[TPK: reroute=skip] Go on.")))["type"] == HARD
    assert (r.sent, r.audits, r.holds, r.handoffs) == ([], ["hard_block"], [], [])


def test_skip_directive_below_the_limits_sends_once_and_keeps_the_file(rig):
    r = rig()
    resp = r.post(_request("[TPK: reroute=skip] Go on."))
    assert resp.status_code == 200
    assert resp.headers["X-TokenPak-Reroute-Bypassed"] == "true"
    assert [str(p) for p in r.handoffs] == [resp.headers["X-TokenPak-Reroute-Handoff-Path"]]
    assert len(r.sent) == 1


def test_skip_without_a_free_slot_writes_no_handoff_file(rig, monkeypatch: pytest.MonkeyPatch):
    class Full:
        def acquire(self, timeout: float = 0) -> bool:
            return False

    monkeypatch.setattr(server_module, "_get_upstream_semaphore", lambda *_a: Full())
    r = rig()
    assert r.post(_request("[TPK: reroute=skip] Go on.")).status_code == 503
    assert (r.sent, r.handoffs) == ([], [])


@pytest.mark.parametrize("wrapped", [False, True])
def test_skip_then_yes_releases_the_hold_with_one_send(rig, monkeypatch, wrapped):
    """The user skipped the reroute for this request, so ``yes`` is not paused again."""
    if wrapped:
        _wrap_evaluate(monkeypatch)
    monkeypatch.setenv("TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT", "5")
    r = rig()
    held = _request("[TPK: reroute=skip] Go on.")
    assert _error(r.post(held))["type"] == SOFT
    assert (r.holds, r.handoffs) == (["pending"], [])
    stored = gzip.decompress(r.rows("pending_requests", "raw_request_blob")[0])
    assert json.loads(stored) == _request("Go on.")
    held["messages"].append({"role": "user", "content": "yes"})
    assert r.post(held).status_code == 200
    assert (r.sent, r.holds, r.handoffs) == ([stored], ["consumed"], [])


def _wrap_evaluate(monkeypatch: pytest.MonkeyPatch) -> None:
    original = guard.evaluate
    monkeypatch.setattr(guard, "evaluate", lambda *args, **kwargs: original(*args, **kwargs))


@pytest.mark.parametrize("wrapped", [False, True])
@pytest.mark.parametrize("reservations", ["0", "1"])
@pytest.mark.parametrize(
    "reply", ["yes", "[TPK: allow=once] continue", "[TIP: allow=once] continue"]
)
def test_replay_rechecks_current_enforcement(rig, monkeypatch, reservations, reply, wrapped):
    """A bare yes for the existing hold does not also skip a newly required pause."""
    if wrapped:
        _wrap_evaluate(monkeypatch)
    monkeypatch.setenv("TOKENPAK_GUARD_RESERVATIONS_ENABLED", reservations)
    monkeypatch.setenv("TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT", "5")
    monkeypatch.setenv("TOKENPAK_REROUTE_MODE", "advise")
    r = rig()
    original = _request()
    assert _error(r.post(original))["type"] == SOFT
    stored = gzip.decompress(r.rows("pending_requests", "raw_request_blob")[0])
    initial = r.rows("pending_requests", "pending_id")
    assert len(initial) == 1
    monkeypatch.setenv("TOKENPAK_REROUTE_MODE", "enforce")
    approval = _request()
    approval["messages"].append({"role": "user", "content": reply})
    error = _error(r.post(approval))
    assert error["type"] == ERR_REROUTE_RECOMMENDED
    assert error["pending_id"] == initial[0]
    assert "allow=once reroute=skip" in error["message"]
    assert not error["seed_prompt"] and not error["handoff_pak_path"]
    assert r.rows("pending_requests", "pending_id") == initial
    assert (r.holds, r.sent, r.handoffs) == (["pending"], [], [])
    assert r.rows("budget_reservations", "status") == []
    prefix = "TPK" if reservations == "1" else "TIP"
    approval["messages"][-1]["content"] = f"[{prefix}: allow=once reroute=skip] continue"
    assert r.post(approval).status_code == 200
    assert (r.sent, r.holds, r.handoffs) == ([stored], ["consumed"], [])
    assert json.loads(r.sent[0]) == original


@pytest.mark.parametrize("wrapped", [False, True])
@pytest.mark.parametrize("omit", [False, True])
def test_held_pause_checks_file_names_on_the_original_request(rig, monkeypatch, wrapped, omit):
    from tokenpak.proxy import reroute

    if wrapped:
        _wrap_evaluate(monkeypatch)
    monkeypatch.setenv("TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT", "5")
    monkeypatch.setenv("TOKENPAK_REROUTE_MODE", "off")
    r = rig()
    original = _request()
    first = _error(r.post(original))
    assert first["type"] == SOFT

    check = reroute._check_request
    inspected = []

    def inspect(body, *args, **kwargs):
        if body == original:
            inspected.append(True)
            if omit:
                raise ValueError("omit request details")
        return check(body, *args, **kwargs)

    monkeypatch.setattr(reroute, "_check_request", inspect)
    monkeypatch.setenv("TOKENPAK_REROUTE_MODE", "enforce")
    reply = _request(messages=[{"role": "user", "content": "yes"}])
    error = _error(r.post(reply))
    assert error["type"] == ERR_REROUTE_RECOMMENDED
    assert error["pending_id"] == first["pending_id"]
    assert (r.holds, r.sent, r.handoffs) == (["pending"], [], [])
    assert not error["seed_prompt"] and not error["handoff_pak_path"]
    drift = error["topic_drift"]
    if omit:
        assert drift["history_files"] == drift["new_files"] == []
        assert "billing_ledger.py" not in json.dumps(error)
        assert reroute.OMITTED_REASON in error["reasons"]
    else:
        assert "billing_ledger.py" in drift["history_files"]
        assert reroute.OMITTED_REASON not in error["reasons"]
    assert inspected


@pytest.mark.parametrize("reply", ["no", "[TPK: cancel]", "[TIP: allow=once reroute=skip] no"])
def test_wrapped_cancel_does_not_pause_or_write_a_handoff(rig, monkeypatch, reply):
    _wrap_evaluate(monkeypatch)
    monkeypatch.setenv("TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT", "5")
    monkeypatch.setenv("TOKENPAK_REROUTE_MODE", "off")
    r = rig()
    assert _error(r.post(_request()))["type"] == SOFT
    monkeypatch.setenv("TOKENPAK_REROUTE_MODE", "enforce")
    approval = _request()
    approval["messages"].append({"role": "user", "content": reply})
    assert r.post(approval).status_code == 200
    assert (r.sent, r.holds, r.handoffs) == ([], ["discarded"], [])


@pytest.mark.parametrize("suffix", ["continue", "Use the original request."])
def test_short_combined_reply_releases_exactly_the_wrapped_hold(rig, monkeypatch, suffix):
    _wrap_evaluate(monkeypatch)
    monkeypatch.setenv("TOKENPAK_GUARD_RESERVATIONS_ENABLED", "1")
    monkeypatch.setenv("TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT", "5")
    monkeypatch.setenv("TOKENPAK_REROUTE_MODE", "off")
    r = rig()
    assert _error(r.post(_request()))["type"] == SOFT
    stored = gzip.decompress(r.rows("pending_requests", "raw_request_blob")[0])
    monkeypatch.setenv("TOKENPAK_REROUTE_MODE", "enforce")
    reply = f"[TPK: allow=once reroute=skip] {suffix}"
    assert r.post(_request(messages=[{"role": "user", "content": reply}])).status_code == 200
    assert (r.sent, r.holds, r.handoffs) == ([stored], ["consumed"], [])
    assert r.audits == ["block", "replay"]
    # Settlement completes after the response has reached the client.
    for _ in range(200):
        if r.rows("budget_reservations", "status") == ["settled"]:
            break
        time.sleep(0.01)
    assert r.rows("budget_reservations", "status") == ["settled"]
    assert r.rows("budget_reservations", "reserved_input_tokens")[0] > 10000


@pytest.mark.parametrize("wrapped", [False, True])
def test_a_repeated_approval_cannot_copy_its_skip_to_the_next_hold(rig, monkeypatch, wrapped):
    if wrapped:
        _wrap_evaluate(monkeypatch)
    monkeypatch.setenv("TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT", "5")
    monkeypatch.setenv("TOKENPAK_REROUTE_MODE", "off")
    r = rig()
    assert _error(r.post(_request()))["type"] == SOFT
    stored = gzip.decompress(r.rows("pending_requests", "raw_request_blob")[0])
    monkeypatch.setenv("TOKENPAK_REROUTE_MODE", "enforce")
    reply = _request()
    reply["messages"].append({"role": "user", "content": "[TPK: allow=once reroute=skip] continue"})
    assert r.post(reply).status_code == 200
    second = _error(r.post(reply))
    assert second["type"] == SOFT
    yes = _request(messages=[{"role": "user", "content": "yes"}])
    pause = _error(r.post(yes))
    assert pause["type"] == ERR_REROUTE_RECOMMENDED
    assert pause["pending_id"] == second["pending_id"]
    assert (r.sent, sorted(r.holds), r.handoffs) == ([stored], ["consumed", "pending"], [])


@pytest.mark.parametrize("initial", ["gpt-4o-mini", "gpt-4o"])
def test_spent_skip_is_not_saved_when_the_hook_changes_the_model(rig, monkeypatch, initial):
    def hook(body, _model, _trace):
        data = json.loads(body)
        data["model"] = "gpt-4o"
        return json.dumps(data).encode(), 100, 100, 0

    monkeypatch.setenv("TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT", "5")
    monkeypatch.setenv("TOKENPAK_REROUTE_MODE", "off")
    r = rig(hook)
    first = _error(r.post(_request(model=initial)))
    assert first["type"] == SOFT
    stored = gzip.decompress(r.rows("pending_requests", "raw_request_blob")[0])
    monkeypatch.setenv("TOKENPAK_REROUTE_MODE", "enforce")
    reply = _request(model="gpt-4o-mini")
    reply["messages"].append({"role": "user", "content": "[TPK: allow=once reroute=skip] continue"})
    assert r.post(reply).status_code == 200
    second = _error(r.post(reply))
    assert second["type"] == SOFT and second["pending_id"] != first["pending_id"]
    # The consumed hold no longer keeps its route. Only the open one does.
    [route] = filter(None, r.rows("pending_requests", "held_route"))
    assert len(json.loads(route)) == 3
    pause = _error(r.post(_request("yes", model="gpt-4")))
    assert pause["type"] == ERR_REROUTE_RECOMMENDED
    assert pause["pending_id"] == second["pending_id"]
    assert (r.sent, sorted(r.holds), r.handoffs) == ([stored], ["consumed", "pending"], [])


def test_wrapped_forward_strips_the_first_block_when_the_reply_is_merged(rig, monkeypatch):
    monkeypatch.setenv("TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT", "5")
    r = rig()
    assert _error(r.post(_request("[TPK: reroute=skip] Go on.")))["type"] == SOFT
    monkeypatch.setattr(
        guard, "evaluate", lambda body, *_a, **_k: guard.GuardOutcome(kind="forward", body=body)
    )
    reply = _request()
    blocks = [
        {"type": "text", "text": "[TPK: reroute=skip] Go on."},
        {"type": "text", "text": "Please elaborate."},
    ]
    reply["messages"][-1]["content"] = blocks
    assert r.post(reply).status_code == 200
    blocks[0]["text"] = "Go on."
    assert [json.loads(raw) for raw in r.sent] == [reply]
    assert r.holds == ["pending"]


def test_wrapped_replay_matching_the_stripped_reply_creates_no_handoff(rig, monkeypatch):
    _wrap_evaluate(monkeypatch)
    monkeypatch.setenv("TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT", "5")
    r = rig()
    assert _error(r.post(_request("[TPK: reroute=skip] Go on.")))["type"] == SOFT
    stored = gzip.decompress(r.rows("pending_requests", "raw_request_blob")[0])
    assert r.post(_request("[TPK: allow=once reroute=skip] Go on.")).status_code == 200
    assert (r.sent, r.holds, r.handoffs) == ([stored], ["consumed"], [])


@pytest.mark.parametrize("wrapped", [False, True])
@pytest.mark.parametrize("second_is_retry", [False, True])
def test_spent_combined_reply_cannot_change_another_pending_hold(
    rig, monkeypatch, wrapped, second_is_retry
):
    if wrapped:
        _wrap_evaluate(monkeypatch)
    monkeypatch.setenv("TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT", "5")
    monkeypatch.setenv("TOKENPAK_REROUTE_MODE", "off")
    r = rig()
    first = _error(r.post(_request()))
    [blob] = r.rows("pending_requests", "raw_request_blob")
    reply = _request()
    reply["messages"].append({"role": "user", "content": "[TPK: allow=once reroute=skip] continue"})
    turn = approval_turn(json.dumps(reply).encode())
    monkeypatch.setenv("TOKENPAK_REROUTE_MODE", "enforce")
    assert r.post(reply).status_code == 200
    assert r.rows("expired_approval_uses", "reply_hash").count(turn) == 1

    # A separate question exercises an attempted approval. A hold created by
    # the retry itself makes the next copy a resend of that pending question.
    monkeypatch.setenv("TOKENPAK_REROUTE_MODE", "off")
    second = _error(r.post(reply if second_is_retry else _request("Write a poem about the ocean.")))
    assert second["type"] == SOFT and second["pending_id"] != first["pending_id"]
    uses = sorted(r.rows("expired_approval_uses", "reply_hash"))
    assert (f"{second['pending_id']}:{turn}" in uses) is second_is_retry
    # The consumed hold no longer keeps its route. Only the open one does.
    [route] = filter(None, r.rows("pending_requests", "held_route"))
    assert len(json.loads(route)) == 3
    monkeypatch.setenv("TOKENPAK_REROUTE_MODE", "enforce")
    retry = _error(r.post(reply))
    assert retry["pending_id"] == second["pending_id"]
    yes = _request(messages=[{"role": "user", "content": "yes"}])
    pause = _error(r.post(yes))
    assert (pause["type"], pause["pending_id"]) == (ERR_REROUTE_RECOMMENDED, second["pending_id"])
    assert sorted(r.rows("expired_approval_uses", "reply_hash")) == uses
    assert list(filter(None, r.rows("pending_requests", "held_route"))) == [route]
    assert r.rows("context_approvals", "scope_key") == []
    assert (r.sent, sorted(r.holds), r.handoffs) == (
        [gzip.decompress(blob)],
        ["consumed", "pending"],
        [],
    )
    assert r.audits.count("replay") == 1


@pytest.mark.parametrize("wrapped", [False, True])
def test_short_approval_rechecks_the_held_body(rig, monkeypatch, wrapped):
    """A new turn with only 'yes' has no costly history of its own."""
    if wrapped:
        _wrap_evaluate(monkeypatch)
    monkeypatch.setenv("TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT", "5")
    monkeypatch.setenv("TOKENPAK_REROUTE_MODE", "off")
    r = rig()
    assert _error(r.post(_request()))["type"] == SOFT
    monkeypatch.setenv("TOKENPAK_REROUTE_MODE", "enforce")
    reply = _request(messages=[{"role": "user", "content": "yes"}])
    assert _error(r.post(reply))["type"] == ERR_REROUTE_RECOMMENDED
    assert (r.sent, r.holds) == ([], ["pending"])
    monkeypatch.setenv("TOKENPAK_REROUTE_MODE", "advise")
    assert r.post(reply).status_code == 200
    assert r.holds == ["consumed"] and len(r.sent) == 1


@pytest.mark.parametrize("status", [402, 503])
def test_wrapped_lookup_exception_preserves_the_hold(rig, monkeypatch, status):
    _wrap_evaluate(monkeypatch)
    monkeypatch.setenv("TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT", "5")
    monkeypatch.setenv("TOKENPAK_REROUTE_MODE", "off")
    r = rig()
    assert _error(r.post(_request()))["type"] == SOFT
    monkeypatch.setenv("TOKENPAK_REROUTE_MODE", "enforce")

    def fail(*_args, **_kwargs):
        if status == 503:
            raise sqlite3.OperationalError("database is locked")
        raise RuntimeError("private lookup details")

    monkeypatch.setattr(guard, "_evaluator_bodies", fail)
    reply = _request()
    reply["messages"].append({"role": "user", "content": "yes"})
    response = r.post(reply)
    assert response.status_code == status and "private lookup details" not in response.text
    assert response.json()["error"]["retryable"] is (status == 503)
    assert (r.sent, r.holds, r.handoffs) == ([], ["pending"], [])


def test_wrapped_fresh_turn_keeps_the_stripped_input(rig, monkeypatch):
    _wrap_evaluate(monkeypatch)
    monkeypatch.setenv("TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT", "5")
    r = rig()
    assert _error(r.post(_request("[TIP: allow=once] Go on.")))["type"] == SOFT
    held = gzip.decompress(r.rows("pending_requests", "raw_request_blob")[0])
    assert json.loads(held) == _request("Go on.")
    assert (r.sent, r.holds, r.handoffs) == ([], ["pending"], [])


@pytest.mark.parametrize("returned", ["body", "none"])
def test_passthrough_evaluator_never_sends_the_reroute_directive(rig, monkeypatch, returned):
    def passthrough(body, *_args, **_kwargs):
        return guard.GuardOutcome(kind="forward", body=body if returned == "body" else None)

    monkeypatch.setattr(guard, "evaluate", passthrough)
    r = rig()
    assert r.post(_request("[TPK: reroute=skip] Go on.")).status_code == 200
    assert len(r.sent) == 1 and json.loads(r.sent[0]) == _request("Go on.")


def test_forwarding_the_reply_instead_of_the_hold_keeps_the_reply_pause(rig, monkeypatch):
    monkeypatch.setenv("TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT", "5")
    monkeypatch.setenv("TOKENPAK_REROUTE_MODE", "off")
    r = rig()
    assert _error(r.post(_request()))["type"] == SOFT
    monkeypatch.setenv("TOKENPAK_REROUTE_MODE", "enforce")
    monkeypatch.setattr(
        guard, "evaluate", lambda body, *_a, **_k: guard.GuardOutcome(kind="forward", body=body)
    )
    reply = _request()
    reply["messages"].append({"role": "user", "content": "no"})
    assert _error(r.post(reply))["type"] == ERR_REROUTE_RECOMMENDED
    assert (r.sent, r.holds) == ([], ["pending"])


@pytest.mark.parametrize("wrapped", [False, True])
def test_mandatory_limit_precedes_a_new_replay_pause(rig, monkeypatch, wrapped):
    if wrapped:
        _wrap_evaluate(monkeypatch)
    monkeypatch.setenv("TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT", "5")
    monkeypatch.setenv("TOKENPAK_REROUTE_MODE", "advise")
    r = rig()
    assert _error(r.post(_request()))["type"] == SOFT
    monkeypatch.setenv("TOKENPAK_GUARD_HARD_STOP_CONTEXT_WINDOW_PERCENT", "10")
    monkeypatch.setenv("TOKENPAK_REROUTE_MODE", "enforce")
    approval = _request(messages=[{"role": "user", "content": "yes"}])
    assert _error(r.post(approval))["type"] == HARD
    assert (r.sent, r.holds) == ([], ["pending"])


@pytest.mark.parametrize("wrapped", [False, True])
@pytest.mark.parametrize(
    "limit",
    [
        "session_cap",
        "durable_session_cap",
        "agent_dollar_cap",
        "agent_token_cap",
        "explicit_fleet_dollar_cap",
        "explicit_fleet_token_cap",
        "durable_reservation_cap",
    ],
)
def test_new_cap_precedes_a_replay_pause(rig, monkeypatch, wrapped, limit):
    if wrapped:
        _wrap_evaluate(monkeypatch)
    monkeypatch.setenv("TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT", "5")
    monkeypatch.setenv("TOKENPAK_REROUTE_MODE", "advise")
    if limit == "durable_session_cap":
        monkeypatch.setenv("TOKENPAK_GUARD_RESERVATIONS_ENABLED", "1")
        limit = "session_cap"
    settings, model, headers, expected, audits = _LIMITS[limit]
    r = rig()
    assert _error(r.post(_request(model=model), **headers))["type"] == SOFT
    initial = list(r.audits)
    for name, value in settings.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setenv("TOKENPAK_REROUTE_MODE", "enforce")
    approval = _request(model=model, messages=[{"role": "user", "content": "yes"}])
    error = _error(r.post(approval, **headers))
    assert (r.sent, r.holds) == ([], ["pending"])
    assert (error["type"], r.audits[len(initial) :]) == (expected, audits)
    if expected == SOFT:
        assert error["reason"] == "session_cumulative_cost_exceeded"
    assert rolling_caps._INFLIGHT == {}
    assert r.rows("budget_reservations", "status") == []
    assert r.handoffs == []


@pytest.mark.parametrize("wrapped", [False, True])
@pytest.mark.parametrize("long_reply", [False, True])
def test_durable_refusal_preserves_approval_when_skipping_a_pause(
    rig, monkeypatch, wrapped, long_reply
):
    if wrapped:
        _wrap_evaluate(monkeypatch)
    monkeypatch.setenv("TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT", "5")
    monkeypatch.setenv("TOKENPAK_REROUTE_MODE", "advise")
    settings, model, headers, expected, audits = _LIMITS["durable_reservation_cap"]
    r = rig()
    assert _error(r.post(_request(model=model), **headers))["type"] == SOFT
    initial = list(r.audits)
    pending = r.rows("pending_requests", "pending_id")
    for name, value in settings.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setenv("TOKENPAK_REROUTE_MODE", "enforce")
    approval = _request(model=model)
    if not long_reply:
        approval["messages"] = []
    approval["messages"].append(
        {"role": "user", "content": "[TPK: allow=once reroute=skip] continue"}
    )
    error = _error(r.post(approval, **headers))
    assert error["type"] == expected
    assert r.sent == []
    assert (r.holds, r.audits[len(initial) :]) == (["pending"], audits)
    assert r.rows("pending_requests", "pending_id") == pending
    assert r.rows("budget_reservations", "status") == []


@pytest.mark.parametrize("wrapped", [False, True])
def test_last_no_in_merged_approval_cancels_without_pausing(rig, monkeypatch, wrapped):
    if wrapped:
        _wrap_evaluate(monkeypatch)
    monkeypatch.setenv("TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT", "5")
    monkeypatch.setenv("TOKENPAK_REROUTE_MODE", "advise")
    r = rig()
    assert _error(r.post(_request()))["type"] == SOFT
    monkeypatch.setenv("TOKENPAK_REROUTE_MODE", "enforce")
    approval = _request()
    approval["messages"].append(
        {
            "role": "user",
            "content": [
                {"type": "text", "text": "[TPK: allow=once] continue"},
                {"type": "text", "text": "no"},
            ],
        }
    )
    response = r.post(approval)
    assert (response.status_code, r.sent, r.holds, r.handoffs) == (200, [], ["discarded"], [])


@pytest.mark.parametrize("wrapped", [False, True])
def test_local_estimate_of_a_hold_never_pauses_for_reroute(rig, monkeypatch, wrapped):
    if wrapped:
        _wrap_evaluate(monkeypatch)
    monkeypatch.setenv("TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT", "5")
    monkeypatch.setenv("TOKENPAK_REROUTE_MODE", "advise")
    r = rig()
    assert _error(r.post(_request()))["type"] == SOFT
    monkeypatch.setenv("TOKENPAK_REROUTE_MODE", "enforce")
    reply = _request(messages=[{"role": "user", "content": "[TPK: estimate=on] yes"}])
    response = r.post(reply)
    assert (response.status_code, r.sent, r.holds, r.handoffs) == (200, [], ["pending"], [])


def _guard_state(r):
    """Each hold and approval, whole."""
    with closing(sqlite3.connect(r.dir / "guard.db")) as db:
        tables = ("pending_requests", "expired_approval_uses", "context_approvals")
        return [db.execute(f"SELECT * FROM {table}").fetchall() for table in tables]


_ESTIMATED_NO = [
    ["[TPK: estimate=on] no"],
    ["[TIP: estimate] cancel"],
    ["[TPK: estimate=on cancel]"],
    ["[TPK: cancel estimate=on]"],
    ["[TPK: cancel estimate=on] no"],
    ["[TPK: estimate=on cancel] Go on."],
    ["[TPK: estimate=on max=900k_tokens] no"],
    ["[TPK: estimate=on max=$5 allow=session] no"],
    ["[TPK: estimate=on allow=once bypass=on] no"],
]
# A live hold asks again after other text. An expired one takes it as a new question.
_ESTIMATES = [(texts, expired) for texts in _ESTIMATED_NO for expired in (False, True)]
_ESTIMATES += [(["[TPK: estimate=on] yes"], True), (["[TPK: estimate=on] Go on."], True)]
_ESTIMATES += [(["[TPK: estimate=on] yes", "no"], True)]


@pytest.mark.parametrize("wrapped", [False, True])
def test_a_no_behind_an_estimate_is_the_answer_to_a_live_hold(rig, monkeypatch, wrapped):
    """The newest text decides, and this one has no directive."""
    if wrapped:
        _wrap_evaluate(monkeypatch)
    monkeypatch.setenv("TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT", "5")
    monkeypatch.setenv("TOKENPAK_REROUTE_MODE", "off")
    r = rig()
    assert _error(r.post(_request()))["type"] == SOFT
    blocks = [{"type": "text", "text": text} for text in ("[TPK: estimate=on] yes", "no")]
    assert r.post(_request(messages=[{"role": "user", "content": blocks}])).status_code == 200
    assert (r.holds, r.sent) == (["discarded"], [])


@pytest.mark.parametrize("wrapped", [False, True])
@pytest.mark.parametrize("mode", ["off", "advise", "enforce"])
@pytest.mark.parametrize("expired", [False, True])
@pytest.mark.parametrize("held", [False, True])
def test_an_estimate_with_a_reroute_skip_is_not_sent(
    rig, monkeypatch, held, expired, mode, wrapped
):
    """The reroute step removes the whole directive, so the evaluator needs the original."""
    if expired and not held:
        pytest.skip("no hold to expire")
    if wrapped:
        _wrap_evaluate(monkeypatch)
    monkeypatch.setenv("TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT", "5")
    monkeypatch.setenv("TOKENPAK_REROUTE_MODE", "off")
    r = rig()
    if held:
        assert _error(r.post(_request()))["type"] == SOFT
        if expired:
            with closing(sqlite3.connect(r.dir / "guard.db")) as db, db:
                db.execute("UPDATE pending_requests SET expires_at=0")
            pending.PendingStore(str(r.dir / "guard.db")).expire_old()
    monkeypatch.setenv("TOKENPAK_REROUTE_MODE", mode)
    before = _guard_state(r) if held else None
    for text in ("no", "Explain this function."):
        content = f"[TPK: estimate=on reroute=skip] {text}"
        response = r.post(_request(messages=[{"role": "user", "content": content}]))
        assert "Nothing was sent." in response.text or response.status_code == 402
        assert r.sent == []
    assert before is None or _guard_state(r) == before


def test_an_estimate_keeps_the_spend_of_a_session_with_its_agent(rig, monkeypatch):
    monkeypatch.setenv("TOKENPAK_REROUTE_MODE", "off")
    monkeypatch.setenv("TOKENPAK_GUARD_RESERVATIONS_ENABLED", "0")
    monkeypatch.setenv("TOKENPAK_GUARD_ROLLING_CAPS_ENABLED", "1")
    monkeypatch.setenv("TOKENPAK_GUARD_ROLLING_PER_AGENT_COST_USD", "1.10")
    r = rig()
    session = "sess-limits"
    rolling_caps.record_session_agent(session, "agent-a")
    owner = dict(rolling_caps._SESSION_AGENT)
    estimate = _request(messages=[{"role": "user", "content": "[TPK: estimate=on] Go on."}])
    response = r.post(estimate, **{"X-TokenPak-Session": session, "X-TokenPak-Agent": "agent-b"})
    assert "Nothing was sent." in response.text and r.sent == []
    assert rolling_caps._SESSION_AGENT == owner


@pytest.mark.parametrize("wrapped", [False, True])
@pytest.mark.parametrize("texts, expired", _ESTIMATES)
def test_an_estimate_with_no_or_cancel_changes_nothing(rig, monkeypatch, texts, expired, wrapped):
    if wrapped:
        _wrap_evaluate(monkeypatch)
    monkeypatch.setenv("TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT", "5")
    monkeypatch.setenv("TOKENPAK_REROUTE_MODE", "off")
    r = rig()

    def reply(*texts, **more):
        blocks = [{"type": "text", "text": text} for text in texts]
        history = _request()["messages"][:-1]
        messages = [*history, {"role": "user", "content": blocks}]
        return r.post(_request(messages=messages, **more))

    # A hold, and a grant for another model of the session: "no" would end both.
    assert reply("[TPK: allow=session] Go on.", model="gpt-4o-mini").status_code == 200
    r.sent.clear()
    assert _error(r.post(_request()))["type"] == SOFT
    if expired:
        with closing(sqlite3.connect(r.dir / "guard.db")) as db, db:
            db.execute("UPDATE pending_requests SET expires_at=0")
        pending.PendingStore(str(r.dir / "guard.db")).expire_old()
    before = _guard_state(r)
    assert before[2] and r.holds == ["expired" if expired else "pending"]
    response = reply(*texts)
    assert response.status_code == 200
    assert "estimate" in response.text.lower() and "Nothing was sent." in response.text
    assert (_guard_state(r), r.sent) == (before, [])
    # The hold still takes an answer.
    assert reply("no").status_code == 200
    assert (r.holds, r.sent, _guard_state(r)[2]) == (["discarded"], [], [])


@pytest.mark.parametrize("fresh", [False, True])
@pytest.mark.parametrize("wrapped", [False, True])
def test_an_estimate_does_not_start_the_expiry_of_holds(rig, monkeypatch, wrapped, fresh):
    """The next other request, or a start of the proxy, does it."""
    if wrapped:
        _wrap_evaluate(monkeypatch)
    monkeypatch.setenv("TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT", "5")
    monkeypatch.setenv("TOKENPAK_REROUTE_MODE", "off")
    r = rig()
    assert _error(r.post(_request()))["type"] == SOFT
    with closing(sqlite3.connect(r.dir / "guard.db")) as db, db:
        db.execute("UPDATE pending_requests SET expires_at=1")
    before = _guard_state(r)
    if fresh:  # the estimate opens the store
        pending.reset_schema_cache_for_testing()
    monkeypatch.setattr(orchestrator, "_LAST_EXPIRE_SWEEP", 0.0)
    history = _request()["messages"][:-1]
    for text in ("[TPK: estimate=on] no", "[TPK: estimate=on]"):
        message = {"role": "user", "content": text}
        response = r.post(_request(messages=[*history, message]))
        assert "Nothing was sent." in response.text
        holds, uses, approvals = _guard_state(r)
        # An estimate alone keeps a row for the hold, so that a later "yes" sends nothing.
        uses = [row for row in uses if not row[0].startswith("limit:")]
        assert ([holds, uses, approvals], r.sent) == (before, [])
    message = {"role": "user", "content": "[TPK: allow=once] Go on."}
    assert r.post(_request(messages=[message])).status_code == 200
    assert r.rows("pending_requests", "length(raw_request_blob)") == [0]


@pytest.mark.parametrize("text", ["[TPK: estimate=on] no", "[TPK: cancel estimate=on]"])
def test_an_estimate_with_no_after_a_model_change_changes_nothing(rig, monkeypatch, text):
    """The hold is of the model that the hook selects, so the proxy finds it later."""
    monkeypatch.setenv("TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT", "5")
    monkeypatch.setenv("TOKENPAK_REROUTE_MODE", "off")

    def change_model(body, _model, _trace):
        data = {**json.loads(body), "model": "gpt-4o-mini"}
        return json.dumps(data).encode(), 100, 100, 0

    r = rig(change_model)
    assert _error(r.post(_request()))["type"] == SOFT
    before = _guard_state(r)
    assert r.post(_request(messages=[{"role": "user", "content": text}])).status_code == 200
    assert (_guard_state(r), r.sent, r.holds) == (before, [], ["pending"])
    assert r.post(_request(messages=[{"role": "user", "content": "no"}])).status_code == 200
    assert (r.sent, r.holds) == ([], ["discarded"])


@pytest.mark.parametrize("reply, kind", [("no", "discarded"), ("yes", "consumed")])
def test_a_reply_to_an_expired_hold_above_the_decompression_limit(rig, monkeypatch, reply, kind):
    """An uncompressed request can be larger than the body that the expiry may unpack."""
    monkeypatch.setattr(pending, "_MAX_EXPIRED_BODY_BYTES", 1024)
    monkeypatch.setenv("TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT", "5")
    monkeypatch.setenv("TOKENPAK_REROUTE_MODE", "off")
    r = rig()
    assert _error(r.post(_request()))["type"] == SOFT
    with closing(sqlite3.connect(r.dir / "guard.db")) as db, db:
        db.execute("UPDATE pending_requests SET expires_at=0")
    assert pending.PendingStore(str(r.dir / "guard.db")).expire_old() == 1
    assert (r.holds, r.rows("pending_requests", "length(raw_request_blob)")) == (["expired"], [0])
    body = _request()
    body["messages"].append({"role": "user", "content": reply})
    assert r.post(body).status_code == 200
    assert (len(r.sent), r.holds) == (reply == "yes", [kind])
    # Only the identity of the question stays, for a later reply.
    [record] = r.rows("pending_requests", "expired_question")
    assert len(json.loads(record)) == 1


@pytest.mark.parametrize("held", [False, True])
def test_fresh_wrapped_directive_is_stripped_before_a_prefix_transform(rig, monkeypatch, held):
    _wrap_evaluate(monkeypatch)
    if held:
        monkeypatch.setenv("TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT", "5")

    def prefix(body, _model, _trace):
        data = json.loads(body)
        message = data["messages"][-1]
        message["content"] = "[VAULT_CTX] " + message["content"]
        return json.dumps(data).encode(), 100, 100, 0

    r = rig(prefix)
    response = r.post(_request("[TPK: reroute=skip] Go on."))
    if held:
        assert _error(response)["type"] == SOFT
        route = json.loads(r.rows("pending_requests", "held_route")[0])
        assert route[3:] == ["reroute=skip"]
        chosen = gzip.decompress(r.rows("pending_requests", "raw_request_blob")[0])
    else:
        assert response.status_code == 200
        (chosen,) = r.sent
    assert json.loads(chosen)["messages"][-1]["content"] == "[VAULT_CTX] Go on."


@pytest.mark.parametrize("wrapped", [False, True])
@pytest.mark.parametrize("mode", ["off", "advise", "enforce"])
@pytest.mark.parametrize("text", ["estimate=on", "estimate=on reroute=skip"])
def test_an_estimate_saves_no_handoff_and_is_not_sent(rig, monkeypatch, wrapped, mode, text):
    """A transform moves the directive, and the history is long enough for a pause."""
    if wrapped:
        _wrap_evaluate(monkeypatch)
    monkeypatch.setenv("TOKENPAK_REROUTE_MODE", mode)

    def prefix(body, _model, _trace):
        data = json.loads(body)
        data["messages"][-1]["content"] = "[VAULT_CTX] " + data["messages"][-1]["content"]
        return json.dumps(data).encode(), 100, 100, 0

    r = rig(prefix)
    response = r.post(_request(f"[TPK: {text}] Go on."))
    assert (response.status_code, r.sent, r.holds, r.handoffs) == (200, [], [], [])
    assert "Nothing was sent." in response.text


@pytest.mark.parametrize("mode", ["advise", "enforce"])
def test_wrapped_directive_before_prefix_with_pending_hold(rig, monkeypatch, mode):
    monkeypatch.setenv("TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT", "5")
    monkeypatch.setenv("TOKENPAK_REROUTE_MODE", "off")
    r = rig()
    assert _error(r.post(_request()))["type"] == SOFT

    def prefix(body, _model, _trace):
        data = json.loads(body)
        message = data["messages"][-1]
        message["content"] = "[VAULT_CTX] " + message["content"]
        return json.dumps(data).encode(), 100, 100, 0

    monkeypatch.setenv("TOKENPAK_REROUTE_MODE", mode)
    r.proxy.request_hook = prefix
    monkeypatch.setattr(
        guard, "evaluate", lambda body, *_a, **_k: guard.GuardOutcome(kind="forward", body=body)
    )
    reply = _request(messages=[{"role": "user", "content": "[TPK: reroute=skip] Go on."}])
    assert r.post(reply).status_code == 200
    (sent,) = r.sent
    assert r.holds == ["pending"]
    assert json.loads(sent)["messages"][-1]["content"] == "[VAULT_CTX] Go on."


@pytest.mark.parametrize("mode", ["advise", "off"])
def test_optional_reroute_numeric_overflow_does_not_block_replay(rig, monkeypatch, tmp_path, mode):
    monkeypatch.setenv("TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT", "5")
    monkeypatch.setenv("TOKENPAK_REROUTE_MODE", "off")
    r = rig()
    assert _error(r.post(_request()))["type"] == SOFT
    before = gzip.decompress(r.rows("pending_requests", "raw_request_blob")[0])
    config = tmp_path / "config.json"
    config.write_text(json.dumps({"reroute": {"min_savings_usd": 10**400}}), encoding="utf8")
    monkeypatch.setenv("TOKENPAK_CONFIG", str(config))
    monkeypatch.setenv("TOKENPAK_REROUTE_MODE", mode)
    reply = _request(messages=[{"role": "user", "content": "yes"}])
    assert r.post(reply).status_code == 200
    assert (r.sent, r.holds) == ([before], ["consumed"])


@pytest.mark.parametrize("wrapped", [False, True])
def test_held_model_no_longer_recommends_reroute_but_still_has_a_cap(rig, monkeypatch, wrapped):
    if wrapped:
        _wrap_evaluate(monkeypatch)
    monkeypatch.setenv("TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT", "5")
    monkeypatch.setenv("TOKENPAK_REROUTE_MODE", "off")

    def change_model_only(body, _model, _trace):
        data = json.loads(body)
        data["model"] = "gpt-4o-mini"
        return json.dumps(data).encode(), 100, 100, 0

    r = rig(change_model_only)
    headers = {"X_TokenPak_Agent": "builder"}
    assert _error(r.post(_request(), **headers))["type"] == SOFT
    monkeypatch.setenv("TOKENPAK_REROUTE_MODE", "enforce")
    monkeypatch.setenv("TOKENPAK_GUARD_RESERVATIONS_ENABLED", "1")
    monkeypatch.setenv("TOKENPAK_GUARD_ROLLING_PER_AGENT_TOKENS", "1000")
    reply = _request()
    reply["messages"].append({"role": "user", "content": "yes"})
    assert _error(r.post(reply, **headers))["type"] == RESERVED
    assert (r.sent, r.holds, r.audits[-1]) == ([], ["pending"], "reservation_block")


def test_unknown_hold_metadata_never_skips_a_replay_pause(rig, monkeypatch):
    monkeypatch.setenv("TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT", "5")
    monkeypatch.setenv("TOKENPAK_REROUTE_MODE", "advise")
    r = rig()
    assert _error(r.post(_request()))["type"] == SOFT
    route = json.loads(r.rows("pending_requests", "held_route")[0])
    assert len(route) == 3
    with closing(sqlite3.connect(r.dir / "guard.db")) as db:
        db.execute("UPDATE pending_requests SET held_route=?", (json.dumps([*route, True]),))
        db.commit()
    monkeypatch.setenv("TOKENPAK_REROUTE_MODE", "enforce")
    approval = _request(messages=[{"role": "user", "content": "yes"}])
    assert _error(r.post(approval))["type"] == ERR_REROUTE_RECOMMENDED
    assert (r.sent, r.holds) == ([], ["pending"])


def test_explicit_skip_is_bound_to_the_original_destination(rig, monkeypatch):
    monkeypatch.setenv("TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT", "5")
    r = rig()
    assert _error(r.post(_request("[TIP: reroute=skip] Go on.")))["type"] == SOFT
    approval = _request(messages=[{"role": "user", "content": "yes"}])
    original = r.url
    r.url = original + "?other=1"
    assert _error(r.post(approval))["type"] == "tokenpak_guard_replay_route_mismatch"
    assert (r.holds, r.sent) == (["pending"], [])
    r.url = original
    assert r.post(approval).status_code == 200
    assert len(r.sent) == 1 and r.holds == ["consumed"]


@pytest.mark.parametrize("wrapped", [False, True])
@pytest.mark.parametrize("mode", ["off", "advise", "enforce"])
def test_replay_when_the_monitor_path_is_unavailable(rig, monkeypatch, mode, wrapped):
    """An optional forecast cannot strand an approved request or block a local estimate."""
    from tokenpak.proxy import config

    if wrapped:
        _wrap_evaluate(monkeypatch)
    monkeypatch.setenv("TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT", "5")
    monkeypatch.setenv("TOKENPAK_REROUTE_MODE", "off")
    r = rig()
    assert _error(r.post(_request()))["type"] == SOFT
    stored = gzip.decompress(r.rows("pending_requests", "raw_request_blob")[0])

    def unavailable():
        raise PermissionError("monitor directory unavailable")

    def reply(text):
        return r.post(_request(messages=[{"role": "user", "content": text}]))

    monkeypatch.setenv("TOKENPAK_REROUTE_MODE", mode)
    # Remove the fixture's fixed path to exercise the dynamic module attribute.
    monkeypatch.delattr(config, "MONITOR_DB")
    monkeypatch.setattr(config, "_resolve_monitor_db", unavailable)
    assert reply("[TPK: estimate=on] yes").status_code == 200
    assert (r.holds, r.sent) == (["pending"], [])
    response = reply("yes")
    if mode == "enforce":
        assert response.status_code == 402
        assert (r.holds, r.sent) == (["pending"], [])
        response = reply("[TPK: allow=once reroute=skip] continue")
    assert response.status_code == 200
    assert (r.holds, r.sent, r.handoffs) == (["consumed"], [stored], [])


def test_replay_forecast_error_preserves_the_hold(rig, monkeypatch):
    from tokenpak.proxy import reroute

    def unavailable(*args, **kwargs):
        raise RuntimeError("forecast unavailable")

    monkeypatch.setenv("TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT", "5")
    monkeypatch.setenv("TOKENPAK_REROUTE_MODE", "off")
    r = rig()
    assert _error(r.post(_request()))["type"] == SOFT
    monkeypatch.setenv("TOKENPAK_REROUTE_MODE", "enforce")
    monkeypatch.setattr(reroute, "evaluate_reroute", unavailable)
    approval = _request(messages=[{"role": "user", "content": "yes"}])
    assert r.post(approval).status_code == 402
    assert (r.holds, r.sent, r.handoffs) == (["pending"], [], [])


@pytest.fixture
def replay_checks(monkeypatch):
    """Keep the real route and forecast checks, recording their order for the held ID."""
    seen = []
    route = held_route.refuse_other_route
    pause = held_route._replay_pause

    def check_route(held, *args):
        seen.append(("route", held.pending_id))
        return route(held, *args)

    def check_pause(held, *args):
        seen.append(("pause", held.pending_id))
        return pause(held, *args)

    monkeypatch.setattr(held_route, "refuse_other_route", check_route)
    monkeypatch.setattr(held_route, "_replay_pause", check_pause)
    return seen


@pytest.mark.parametrize("durable", ["0", "1"])
def test_cross_model_hold_rechecks_enforced_reroute_on_held_bytes(
    rig, monkeypatch, durable, replay_checks
):
    """The inbound model has no hold. Only the final model can find the original request."""
    monkeypatch.setenv("TOKENPAK_GUARD_RESERVATIONS_ENABLED", durable)
    monkeypatch.setenv("TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT", "5")
    monkeypatch.setenv("TOKENPAK_REROUTE_MODE", "off")

    def change_model_only(body, _model, _trace):
        data = json.loads(body)
        data["model"] = "gpt-4o"
        return json.dumps(data).encode(), 100, 100, 0

    r = rig()
    original = _request()
    assert _error(r.post(original))["type"] == SOFT
    [pending] = r.rows("pending_requests", "pending_id")
    [blob] = r.rows("pending_requests", "raw_request_blob")
    held = gzip.decompress(blob)
    assert json.loads(held) == original

    monkeypatch.setenv("TOKENPAK_REROUTE_MODE", "enforce")
    r.proxy.request_hook = change_model_only
    reply = _request(model="gpt-4o-mini", messages=[{"role": "user", "content": "yes"}])
    error = _error(r.post(reply))
    assert (error["type"], error["pending_id"]) == (ERR_REROUTE_RECOMMENDED, pending)
    assert replay_checks == [("route", pending), ("pause", pending)]
    assert (r.holds, r.sent, r.handoffs) == (["pending"], [], [])
    assert r.rows("budget_reservations", "status") == []
    reply["messages"][0]["content"] = "[TPK: allow=once reroute=skip] continue"
    assert r.post(reply).status_code == 200
    assert (r.holds, r.sent, r.handoffs) == (["consumed"], [held], [])


@pytest.mark.parametrize("durable", ["0", "1"])
def test_wrapped_combined_approval_on_the_final_model(rig, monkeypatch, durable):
    """The inbound model has no hold. Only the final model can find the original request."""
    _wrap_evaluate(monkeypatch)
    monkeypatch.setenv("TOKENPAK_GUARD_RESERVATIONS_ENABLED", durable)
    monkeypatch.setenv("TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT", "5")
    monkeypatch.setenv("TOKENPAK_REROUTE_MODE", "off")

    def change_model_only(body, _model, _trace):
        data = json.loads(body)
        data["model"] = "gpt-4o"
        return json.dumps(data).encode(), 100, 100, 0

    r = rig()
    original = _request()
    assert _error(r.post(original))["type"] == SOFT
    [pending] = r.rows("pending_requests", "pending_id")
    [blob] = r.rows("pending_requests", "raw_request_blob")
    held = gzip.decompress(blob)
    assert json.loads(held) == original

    monkeypatch.setenv("TOKENPAK_REROUTE_MODE", "enforce")
    r.proxy.request_hook = change_model_only
    reply = _request(model="gpt-4o-mini", messages=[{"role": "user", "content": "yes"}])
    reply["messages"][0]["content"] = "[TPK: allow=once reroute=skip] continue"
    assert r.post(reply).status_code == 200
    assert (r.holds, r.sent, r.handoffs) == (["consumed"], [held], [])


def test_cross_model_approval_uses_the_held_models_forecast(rig, monkeypatch):
    from tokenpak.proxy import reroute

    monkeypatch.setenv("TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT", "5")
    monkeypatch.setenv("TOKENPAK_REROUTE_MODE", "off")

    def change_model_only(body, _model, _trace):
        data = json.loads(body)
        data["model"] = "gpt-4o-mini"
        return json.dumps(data).encode(), 100, 100, 0

    r = rig(change_model_only)
    assert _error(r.post(_request()))["type"] == SOFT
    [blob] = r.rows("pending_requests", "raw_request_blob")
    held = gzip.decompress(blob)
    forecasts = []
    evaluate = reroute.evaluate_reroute

    def observe(data, **kwargs):
        result = evaluate(data, **kwargs)
        if data == json.loads(held):
            forecasts.append((result.action, result.savings_usd, kwargs["config"].min_savings_usd))
        return result

    monkeypatch.setenv("TOKENPAK_REROUTE_MODE", "enforce")
    monkeypatch.setattr(reroute, "evaluate_reroute", observe)
    response = r.post(_request(messages=[{"role": "user", "content": "yes"}]))
    [forecast] = forecasts
    action, savings, threshold = forecast
    assert action == "continue" and savings < threshold
    assert response.status_code == 200
    assert (r.holds, r.sent, r.handoffs) == (["consumed"], [held], [])


@pytest.mark.parametrize("wrapped", [False, True])
@pytest.mark.parametrize("mode", ["off", "enforce"])
def test_legacy_hold_without_destination_retires_before_replay(
    rig, monkeypatch, wrapped, mode, replay_checks
):
    """An upgraded hold has no destination. It must be retired before reroute or approval."""
    if wrapped:
        _wrap_evaluate(monkeypatch)
    monkeypatch.setenv("TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT", "5")
    monkeypatch.setenv("TOKENPAK_REROUTE_MODE", "off")
    r = rig()
    original = _request()
    assert _error(r.post(original))["type"] == SOFT
    [old] = r.rows("pending_requests", "pending_id")
    with closing(sqlite3.connect(r.dir / "guard.db")) as db:
        [column] = [
            row
            for row in db.execute("PRAGMA table_info(pending_requests)")
            if row[1] == "held_route"
        ]
        assert column[2:5] == ("TEXT", 1, "''")
        with pytest.raises(sqlite3.IntegrityError):
            db.execute("UPDATE pending_requests SET held_route = NULL")
        db.execute("UPDATE pending_requests SET held_route = ''")
        db.commit()
    monkeypatch.setenv("TOKENPAK_REROUTE_MODE", mode)
    reply = _request(messages=[{"role": "user", "content": "yes"}])
    error = _error(r.post(reply))
    assert error["type"] == "tokenpak_guard_replay_route_mismatch"
    assert error["pending_id"] == old and "dropped" in error["message"]
    assert replay_checks == [("route", old)]
    assert (r.holds, r.sent, r.handoffs) == (["retired"], [], [])
    monkeypatch.setenv("TOKENPAK_REROUTE_MODE", "off")
    assert _error(r.post(original))["type"] == SOFT
    assert sorted(r.holds) == ["pending", "retired"]
    assert len(set(r.rows("pending_requests", "pending_id"))) == 2
    assert r.sent == []


@pytest.mark.parametrize("mandatory", [False, True])
def test_wrapped_reply_refusal_releases_the_evaluator_ticket(rig, monkeypatch, mandatory):
    """A wrapper can choose the reply itself after acquiring a rolling spend ticket."""
    monkeypatch.setenv("TOKENPAK_GUARD_RESERVATIONS_ENABLED", "1")
    monkeypatch.setenv("TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT", "5")
    monkeypatch.setenv("TOKENPAK_REROUTE_MODE", "off")
    r = rig()
    assert _error(r.post(_request()))["type"] == SOFT
    tickets = []

    def forward_reply(body, *_args, **_kwargs):
        ticket = rolling_caps.admit_pending_spend("agent", 0.1, 100, 0)
        tickets.append(ticket)
        return guard.GuardOutcome(kind="forward", body=body, admission_ticket=ticket)

    monkeypatch.setattr(guard, "evaluate", forward_reply)
    monkeypatch.setenv("TOKENPAK_REROUTE_MODE", "enforce")
    if mandatory:
        monkeypatch.setenv("TOKENPAK_GUARD_HARD_STOP_CONTEXT_WINDOW_PERCENT", "10")
    reply = _request()
    reply["messages"].append({"role": "user", "content": "no"})
    error = _error(r.post(reply))
    assert error["type"] == (HARD if mandatory else ERR_REROUTE_RECOMMENDED)
    [ticket] = tickets
    assert rolling_caps.get_admitted_projection(ticket) is None
    assert r.rows("budget_reservations", "status") == []
    assert r.rows("budget_guard_coverage", "state") == ["unsent", "unsent"]
    assert (r.holds, r.sent) == (["pending"], [])


@pytest.mark.parametrize("wrapped", [False, True])
@pytest.mark.parametrize("scope", ["15m", "session"])
def test_time_scoped_approval_cannot_supply_the_one_request_reroute_choice(
    rig, monkeypatch, wrapped, scope
):
    if wrapped:
        _wrap_evaluate(monkeypatch)
    monkeypatch.setenv("TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT", "5")
    monkeypatch.setenv("TOKENPAK_REROUTE_MODE", "off")
    r = rig()
    assert _error(r.post(_request()))["type"] == SOFT
    monkeypatch.setenv("TOKENPAK_REROUTE_MODE", "enforce")
    reply = _request(
        messages=[{"role": "user", "content": f"[TPK: allow={scope} reroute=skip] continue"}]
    )
    error = _error(r.post(reply))
    assert error["type"] == ERR_REROUTE_RECOMMENDED
    assert error["bypass_directive"] == "[TPK: allow=once reroute=skip]"
    assert (r.holds, r.sent, r.handoffs) == (["pending"], [], [])
    assert r.rows("context_approvals", "scope_key") == []


@pytest.mark.parametrize("wrapped", [False, True])
def test_a_replay_that_is_found_late_writes_no_handoff(
    rig, monkeypatch: pytest.MonkeyPatch, wrapped: bool
):
    """A replaced evaluate, or a transform that changes the model, finds the hold late."""
    monkeypatch.setenv("TOKENPAK_REROUTE_MODE", "advise")
    monkeypatch.setenv("TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT", "5")
    r = rig(None if wrapped else _replace_history(_CHUNK * 20, "gpt-4"))
    if wrapped:
        _wrap_evaluate(monkeypatch)
    held = _request()
    assert _error(r.post(held))["type"] == SOFT
    assert (r.holds, r.handoffs) == (["pending"], [])
    from tokenpak.proxy import reroute

    stored = json.loads(gzip.decompress(r.rows("pending_requests", "raw_request_blob")[0]))
    forecasts = []
    evaluate = reroute.evaluate_reroute

    def observe(data, **kwargs):
        forecast = evaluate(data, **kwargs)
        if data == stored:
            forecasts.append(forecast.action)
        return forecast

    monkeypatch.setattr(reroute, "evaluate_reroute", observe)
    held["messages"].append({"role": "user", "content": "yes"})
    result = r.post(held)
    assert result.status_code == 200
    assert (len(r.sent), r.holds, r.handoffs) == (1, ["consumed"], [])
    assert json.loads(r.sent[0])["messages"][-1]["content"] != "yes"
    assert forecasts == ["reroute" if wrapped else "continue"]
    assert result.headers["X-TokenPak-Reroute"] == forecasts[0]
    assert "X-TokenPak-Reroute-Handoff-Path" not in result.headers


@pytest.mark.parametrize("last", ["Go on.", "[TPK: reroute=skip] Go on."])
def test_a_hard_stop_answers_before_the_pause_with_a_replaced_evaluate(
    rig, monkeypatch: pytest.MonkeyPatch, last: str
):
    for name, value in _HARD_STOP.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setattr(
        guard, "evaluate", lambda body, *_a, **_k: guard.GuardOutcome(kind="forward", body=body)
    )
    r = rig()
    assert _error(r.post(_request(last)))["type"] == HARD
    assert (r.sent, r.audits, r.holds, r.handoffs) == ([], ["hard_block"], [], [])


_CHECK = "tokenpak.proxy.tokenpak_guard.orchestrator.mandatory_refusal"


@pytest.mark.parametrize(
    ("error", "status"), [(sqlite3.OperationalError("database is locked"), 503), (KeyError(), 402)]
)
def test_failed_limit_check_refuses_and_takes_nothing(
    rig, monkeypatch: pytest.MonkeyPatch, error: Exception, status: int
):
    def fail(*_args: Any, **_kwargs: Any) -> None:
        raise error

    monkeypatch.setattr(guard, "_LOCK_RETRY_BACKOFF_SEC", (0.01,))
    monkeypatch.setattr(_CHECK, fail)
    monkeypatch.setenv("TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT", "5")
    r = rig()
    resp = r.post(_request())
    assert resp.status_code == status
    assert resp.json()["error"]["type"] != ERR_REROUTE_RECOMMENDED
    assert (r.sent, r.audits, r.holds, r.handoffs) == ([], [], [], [])


def _memory() -> tuple[Any, ...]:
    return (
        dict(rolling_caps._SESSION_AGENT),
        dict(rolling_caps._USAGE_CACHE),
        dict(rolling_caps._INFLIGHT),
        dict(usage_anchor._ANCHORS),
    )


def _dump(folder: Path) -> dict[str, list[Any]]:
    tables: dict[str, list[Any]] = {}
    for name in ("guard.db", "monitor.db"):
        with closing(sqlite3.connect(folder / name)) as conn:
            found = conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
            for (table,) in found:
                tables[f"{name}:{table}"] = conn.execute(f"SELECT * FROM {table}").fetchall()
    return tables


@pytest.mark.parametrize("reservations", ["0", "1"])
def test_check_before_the_pause_changes_nothing(
    rig, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, reservations: str
):
    """The same tables and memory before and after.

    Only the durable check writes, in one transaction that it rolls back.
    """
    monkeypatch.setenv("TOKENPAK_GUARD_RESERVATIONS_ENABLED", reservations)
    monkeypatch.setenv("TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT", "5")
    monkeypatch.setenv("TOKENPAK_GUARD_SESSION_BLOCK_COST_USD", "50")
    monkeypatch.setenv("TOKENPAK_GUARD_ROLLING_PER_AGENT_COST_USD", "50")
    rolling_caps.record_session_agent("sess-limits", "planner")
    rolling_caps._INFLIGHT["old"] = ("planner", 1.0, 1, 1, time.time() - 5000)
    ref = object()
    statements: list[str] = []
    results: list[Any] = []
    real, connect = server_module._ProxyHandler._mandatory_refusal, sqlite3.connect

    def traced(*args: Any, **kwargs: Any) -> sqlite3.Connection:
        conn = connect(*args, **kwargs)
        conn.set_trace_callback(statements.append)
        return conn

    def no_writer(*_args: Any, **_kwargs: Any) -> None:
        raise AssertionError("the check opened a write transaction")

    def check(self: Any, *args: Any) -> Any:
        self._guard_accounting.ref = ref
        before = _dump(tmp_path), _memory()
        with monkeypatch.context() as mp:
            mp.setattr(sqlite3, "connect", traced)
            mp.setattr(_sqlite, "writer", no_writer)
            outcome = real(self, *args)
        results.append((outcome, (_dump(tmp_path), _memory()) == before))
        assert self._guard_accounting.ref is ref
        self._guard_accounting.ref = None
        return outcome

    monkeypatch.setattr(server_module._ProxyHandler, "_mandatory_refusal", check)
    r = rig()
    error = _error(r.post(_request("[TPK: max=$5] Go on."), X_TokenPak_Agent="builder"))
    assert error["type"] == ERR_REROUTE_RECOMMENDED
    assert results == [(None, True)]
    assert statements
    reads = [text for text in statements if text.split()[0].upper() in ("SELECT", "PRAGMA")]
    others = [text.upper() for text in statements if text not in reads]
    if reservations == "1":
        start = others.index("BEGIN IMMEDIATE")
        assert others[start:].count("ROLLBACK") == 1
        others = others[:start] + others[others.index("ROLLBACK") + 1 :]
    assert set(others) <= {"BEGIN"}
    assert not [text for text in reads if "=" in text[:40]]
    assert (r.audits, r.holds) == ([], [])


def _record(folder: Path, session: str, cost: float) -> None:
    with closing(sqlite3.connect(folder / "monitor.db")) as conn:
        conn.execute(
            "INSERT INTO requests (timestamp, model, session_id, estimated_cost, input_tokens, "
            "output_tokens, status_code) VALUES (?, 'gpt-4o', ?, ?, 10, 10, 200)",
            (time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(time.time() - 60)), session, cost),
        )
        conn.commit()


def test_paused_request_leaves_the_session_with_its_agent(
    rig, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """The spend of one agent does not move to another agent that was only paused."""
    monkeypatch.setenv("TOKENPAK_GUARD_ROLLING_PER_AGENT_COST_USD", "1.10")
    r = rig()
    rolling_caps.record_session_agent("sess-limits", "agent-a")
    _record(tmp_path, "sess-limits", 1.09)
    monkeypatch.setenv("TOKENPAK_GUARD_ROLLING_PER_AGENT_COST_USD", "50")
    paused = _error(r.post(_request(), X_TokenPak_Agent="agent-b"))
    assert paused["type"] == ERR_REROUTE_RECOMMENDED
    monkeypatch.setenv("TOKENPAK_GUARD_ROLLING_PER_AGENT_COST_USD", "1.10")
    other = {"X_TokenPak_Agent": "agent-a", "X_TokenPak_Session": "sess-other"}
    assert _error(r.post(_request(), **other))["type"] == ROLLING


@pytest.mark.parametrize("cap,refused", [(100, False), (70, True)])
def test_preview_counts_a_request_once_until_its_row_is_reported(
    tmp_path: Path, cap: int, refused: bool
):
    """The row of a request is committed, and the report of it takes long."""
    with closing(sqlite3.connect(tmp_path / "monitor.db")) as conn:
        conn.execute(
            "CREATE TABLE requests (timestamp TEXT, session_id TEXT, input_tokens INTEGER, "
            "output_tokens INTEGER, cache_read_tokens INTEGER, estimated_cost REAL, model TEXT)"
        )
        conn.execute(
            "INSERT INTO requests VALUES (?, 's', 50, 0, 0, 0, 'gpt-4o')",
            (time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(time.time() - 60)),),
        )
        conn.commit()
    rolling_caps.admit_pending_spend("", 0.0, 50, 0)
    breach = rolling_caps._preview_rolling_caps(
        "s",
        agent_id="",
        projected_cost_usd=0.0,
        projected_input_tokens=30,
        projected_output_tokens=0,
        projected_cache_read_tokens=0,
        config=rolling_caps.RollingCapsConfig(per_fleet_max_tokens_total=cap),
    )
    assert (breach is not None) is refused
    assert breach is None or breach.used == 50


def test_spend_that_cannot_be_measured_refuses_before_the_pause(
    rig, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """The check gives the answer of the admission, and writes no handoff file."""
    monkeypatch.setenv("TOKENPAK_GUARD_RESERVATIONS_ENABLED", "1")
    monkeypatch.setenv("TOKENPAK_GUARD_ROLLING_PER_FLEET_COST_USD", "50")
    r = rig()
    _record(tmp_path, "other", -1.0)
    paused = _error(r.post(_request()))
    skipped = _error(r.post(_request("[TPK: reroute=skip] Go on.")))
    assert paused["reason"] == skipped["reason"] == "spend_guard_state_unavailable"
    assert (r.sent, r.handoffs) == ([], [])


def test_session_that_changes_its_agent_counts_at_once(tmp_path: Path):
    """A total of the agent from before that is not used again."""
    with closing(sqlite3.connect(tmp_path / "monitor.db")) as conn:
        conn.execute(
            "CREATE TABLE requests (timestamp TEXT, session_id TEXT, input_tokens INTEGER, "
            "output_tokens INTEGER, cache_read_tokens INTEGER, estimated_cost REAL, model TEXT, "
            "status_code INTEGER)"
        )
        conn.commit()
    _record(tmp_path, "s", 1.09)
    rolling_caps.record_session_agent("s", "planner")

    def cost(agent: str) -> float:
        usage = rolling_caps.compute_rolling_usage(agent, 3600)
        assert usage is not None
        return usage["agent_cost_usd"]

    assert (cost("planner"), cost("builder")) == (1.09, 0.0)
    rolling_caps.record_session_agent("s", "builder")
    assert (cost("planner"), cost("builder")) == (0.0, 1.09)


@pytest.mark.parametrize("wrapped", [False, True])
@pytest.mark.parametrize("chunks,expected", [(600, HARD), (30, "tokenpak_spend_guard_reprompt")])
def test_hard_stop_answers_before_the_question_of_another_hold(
    rig, monkeypatch: pytest.MonkeyPatch, chunks: int, expected: str, wrapped: bool
):
    """A transform moves the request to a model that has a waiting hold."""
    if wrapped:
        _wrap_evaluate(monkeypatch)
    monkeypatch.setenv("TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT", "5")
    monkeypatch.setenv("TOKENPAK_GUARD_HARD_STOP_CONTEXT_WINDOW_PERCENT", "60")
    small = _request("Delete the old ledger.", model="gpt-4")
    small["messages"][1]["content"] = _CHUNK * 20

    def to_gpt_4(body: bytes, _model: str, _trace: Any) -> tuple[bytes, int, int, int]:
        data = json.loads(body)
        data["model"] = "gpt-4"
        data["messages"][1]["content"] = data["messages"][1]["content"][: len(_CHUNK) * chunks]
        return json.dumps(data).encode(), 100, 100, 0

    r = rig(to_gpt_4)
    assert _error(r.post(small))["type"] == SOFT
    assert r.holds == ["pending"]
    assert _error(r.post(_request("What is next?")))["type"] == expected
    assert (r.sent, r.holds) == ([], ["pending"])
    assert r.audits == ["block", "hard_block" if expected == HARD else "reprompt"]


def test_question_of_another_hold_is_judged_on_the_final_body(rig, monkeypatch: pytest.MonkeyPatch):
    """The redaction makes the request small enough, so the question stays."""
    monkeypatch.setenv("TOKENPAK_DLP_ENABLED", "1")
    monkeypatch.setenv("TOKENPAK_DLP_MODE", "redact")
    monkeypatch.setenv("TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT", "5")
    monkeypatch.setenv("TOKENPAK_GUARD_HARD_STOP_CONTEXT_WINDOW_PERCENT", "60")
    secret = "sk-" + "ant-api03-" + "Ab3dEf6hIj9kLm2nOp5q" * 4

    def to_gpt_4(body: bytes, _model: str, _trace: Any) -> tuple[bytes, int, int, int]:
        data = json.loads(body)
        data["model"] = "gpt-4"
        text = data["messages"][1]["content"][: len(_CHUNK) * 30]
        data["messages"][1]["content"] = text + f" {secret}" * 190
        return json.dumps(data).encode(), 100, 100, 0

    r = rig(to_gpt_4)
    small = _request("Delete the old ledger.", model="gpt-4")
    small["messages"][1]["content"] = _CHUNK * 20
    assert _error(r.post(small))["type"] == SOFT
    assert _error(r.post(_request("What is next?")))["type"] == "tokenpak_spend_guard_reprompt"
    assert r.audits == ["block", "reprompt"]


def test_usage_database_is_looked_up_once(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    calls: list[Any] = []
    real = rolling_caps._path
    monkeypatch.setattr(rolling_caps, "_path", lambda path: calls.append(path) or real(path))
    assert rolling_caps.compute_rolling_usage("builder", 3600) is not None
    assert len(calls) == 1


def test_check_counts_the_session_of_the_request_itself(
    rig, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setenv("TOKENPAK_GUARD_ROLLING_PER_AGENT_COST_USD", "1.10")
    r = rig()
    _record(tmp_path, "sess-limits", 1.09)
    error = _error(r.post(_request(), X_TokenPak_Agent="builder"))
    assert (error["type"], r.audits) == (ROLLING, ["rolling_cap_block"])


@pytest.mark.parametrize("directive", ["", "[TPK: reroute=skip] ", "[TPK: allow=once] "])
def test_durable_refusal_makes_no_hold_and_uses_no_approval(
    rig, monkeypatch: pytest.MonkeyPatch, directive: str
):
    """No approval can release a durable cap, so the user is not asked for one."""
    for name, value in _LIMITS["durable_reservation_cap"][0].items():
        monkeypatch.setenv(name, value)
    monkeypatch.setenv("TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT", "5")
    r = rig()
    error = _error(r.post(_request(directive + "Go on."), X_TokenPak_Agent="builder"))
    assert error["type"] == RESERVED
    assert (r.sent, r.audits, r.holds, r.handoffs) == ([], ["reservation_block"], [], [])
    assert r.rows("budget_reservations", "status") == []


@pytest.mark.parametrize("limit", ["durable_reservation_cap", "context_hard_stop"])
def test_open_circuit_does_not_replace_a_known_refusal(
    rig, monkeypatch: pytest.MonkeyPatch, limit: str
):
    env, model, headers, error_type, audits = _LIMITS[limit]
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setattr(
        circuit_breaker.CircuitBreakerRegistry, "allow_request", lambda *_a, **_k: False
    )
    r = rig()
    assert _error(r.post(_request(model=model), **headers))["type"] == error_type
    assert r.audits == audits


def test_cancel_in_a_refused_request_still_ends_the_grant(rig, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT", "5")
    r = rig()
    grant = _request("[TPK: allow=session reroute=skip] Go on.")
    assert r.post(grant).status_code == 200
    assert len(r.rows("context_approvals", "scope_key")) == 1
    monkeypatch.setenv("TOKENPAK_GUARD_HARD_STOP_CONTEXT_WINDOW_PERCENT", "10")
    assert _error(r.post(_request("[TPK: cancel] Write a haiku instead.")))["type"] == HARD
    assert r.rows("context_approvals", "scope_key") == []


@pytest.mark.parametrize("answer", ["check_raises", "pause"])
def test_cancel_counts_whatever_the_answer_is(
    rig, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, answer: str
):
    monkeypatch.setenv("TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT", "5")
    r = rig()
    grant = _request("[TPK: allow=session reroute=skip] Go on.")
    assert r.post(grant).status_code == 200
    assert len(r.rows("context_approvals", "scope_key")) == 1
    monkeypatch.setenv("TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT", "50")
    text, expected = "[TPK: cancel] Write a haiku.", ERR_REROUTE_RECOMMENDED
    if answer == "check_raises":
        monkeypatch.setenv("TOKENPAK_GUARD_RESERVATIONS_ENABLED", "1")
        monkeypatch.setenv("TOKENPAK_GUARD_ROLLING_PER_FLEET_COST_USD", "50")
        _record(tmp_path, "other", -1.0)
        text, expected = "[TPK: cancel reroute=skip] Write a haiku.", SOFT
    assert _error(r.post(_request(text)))["type"] == expected
    assert r.rows("context_approvals", "scope_key") == []
    assert len(r.sent) == 1


def test_check_judges_the_id_of_the_request(rig, monkeypatch: pytest.MonkeyPatch):
    """An id that the admission refuses gives no pause and no handoff file."""
    monkeypatch.setenv("TOKENPAK_GUARD_RESERVATIONS_ENABLED", "1")
    r = rig()
    error = _error(r.post(_request(), X_Request_ID="a" * 513))
    assert error["reason"] == "spend_guard_state_unavailable"
    assert (r.sent, r.handoffs) == ([], [])


@pytest.mark.parametrize("agent", ["builder", ""])
def test_check_and_admission_read_the_same_usage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, agent: str
):
    """Also when a row has left the window and the cached usage still has it."""
    Monitor(tmp_path / "monitor.db")
    _record(tmp_path, "s", 1.09)
    rolling_caps.record_session_agent("s", agent)
    config = rolling_caps.RollingCapsConfig(
        per_agent_max_cost_usd=1.1, per_fleet_max_cost_usd=1.1, window_seconds=120
    )
    check = (agent, 0.06, 10, 10, 0, config)
    names = (
        "agent_id",
        "projected_cost_usd",
        "projected_input_tokens",
        "projected_output_tokens",
        "projected_cache_read_tokens",
        "config",
    )

    def both() -> list[bool]:
        first = rolling_caps._preview_rolling_caps("s", **dict(zip(names, check)))
        second, _ = rolling_caps.check_rolling_caps_and_admit(*check)
        return [first is not None, second is not None]

    assert both() == [True, True]
    with closing(sqlite3.connect(tmp_path / "monitor.db")) as conn:
        conn.execute("DELETE FROM requests")
        conn.commit()
    assert both() == [True, True]
    rolling_caps._USAGE_CACHE.clear()
    assert both() == [False, False]


def test_session_does_not_move_between_the_record_and_the_check(rig, tmp_path: Path, monkeypatch):
    """Another agent takes the session at the worst moment. The spend still counts."""
    monkeypatch.setenv("TOKENPAK_REROUTE_MODE", "off")
    monkeypatch.setenv("TOKENPAK_GUARD_ROLLING_PER_AGENT_COST_USD", "1.10")
    r = rig()
    _record(tmp_path, "sess-limits", 1.09)
    assert _error(r.post(_request("One."), X_TokenPak_Agent="a"))["type"] == ROLLING
    real = rolling_caps.record_session_agent
    other: list[threading.Thread] = []

    def record(session_id: str, agent_id: str) -> None:
        real(session_id, agent_id)
        if agent_id == "a" and not other:
            other.append(threading.Thread(target=real, args=(session_id, "b")))
            other[0].start()
            other[0].join(0.5)

    monkeypatch.setattr(rolling_caps, "record_session_agent", record)
    assert _error(r.post(_request("Two."), X_TokenPak_Agent="a"))["type"] == ROLLING
    other[0].join(10)
    assert (r.sent, rolling_caps._SESSION_AGENT["sess-limits"][0]) == ([], "b")


@pytest.mark.parametrize("limit", ["session_cap", "durable_reservation_cap"])
def test_refusal_of_a_limit_writes_only_its_audit_row(
    rig, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, limit: str
):
    env, _, headers, error_type, audits = _LIMITS[limit]
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    r = rig()
    assert _error(r.post(_request(), **headers))["type"] == error_type
    ignored = {"guard.db:spend_guard_audit", "guard.db:sqlite_sequence"}
    if limit == "durable_reservation_cap":  # Each request opens its coverage row first.
        ignored |= {
            "guard.db:budget_guard_coverage",
            "guard.db:budget_reservation_generation",
        }

    def rest() -> dict[str, list[Any]]:
        return {name: rows for name, rows in _dump(tmp_path).items() if name not in ignored}

    before = rest()
    assert _error(r.post(_request("[TPK: max=$5] Go on."), **headers))["type"] == error_type
    assert rest() == before
    assert r.audits == audits * 2


def test_paused_request_queues_no_cache_event(rig, monkeypatch: pytest.MonkeyPatch):
    """No provider cache sees a paused request, so it invalidates none."""
    queued: list[Any] = []
    monkeypatch.setattr(
        "tokenpak.proxy.cache_invalidator._submit_cache_invalidator_events",
        lambda *args: queued.append(args[-1]),
    )
    r = rig()
    assert r.post(_request("[TPK: reroute=skip] Go on.")).status_code == 200
    changed = {"tool_choice": "none", "tools": [{"type": "function", "function": {"name": "a"}}]}
    assert _error(r.post(_request(**changed)))["type"] == ERR_REROUTE_RECOMMENDED
    assert queued == []
    assert r.post(_request("[TPK: reroute=skip] Go on.", **changed)).status_code == 200
    assert len(queued) == 1


def test_paused_request_is_estimated_once(rig, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("TOKENPAK_GUARD_RESERVATIONS_ENABLED", "1")
    calls: list[int] = []
    real = orchestrator.run_estimate

    def count(*args: Any, **kwargs: Any) -> Any:
        calls.append(1)
        return real(*args, **kwargs)

    monkeypatch.setattr(orchestrator, "run_estimate", count)
    monkeypatch.setattr("tokenpak.proxy.tokenpak_guard.estimator.estimate", count)
    r = rig()
    assert _error(r.post(_request()))["type"] == ERR_REROUTE_RECOMMENDED
    assert len(calls) == 1


@pytest.mark.parametrize("mode", ["off", "advise"])
def test_other_modes_never_run_the_limit_check(rig, monkeypatch: pytest.MonkeyPatch, mode: str):
    calls: list[Any] = []
    monkeypatch.setenv("TOKENPAK_REROUTE_MODE", mode)
    monkeypatch.setattr(
        _CHECK,
        lambda *args, **_kwargs: calls.append(args),
        raising=False,
    )
    r = rig()
    assert r.post(_request()).status_code == 200
    assert (len(r.sent), calls) == (1, [])
    assert len(r.handoffs) == (mode == "advise")


def test_guard_disabled_still_pauses(rig, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("TOKENPAK_GUARD_ENABLED", "0")
    r = rig()
    assert _error(r.post(_request()))["type"] == ERR_REROUTE_RECOMMENDED
    assert (r.sent, r.audits) == ([], [])


def test_session_cap_counts_the_recorded_spend_before_the_reroute(
    rig, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Recorded spend of the session counts, not only the cost of this request."""
    monkeypatch.setenv("TOKENPAK_GUARD_SESSION_BLOCK_COST_USD", "5")
    r = rig()
    assert _error(r.post(_request()))["type"] == ERR_REROUTE_RECOMMENDED
    with closing(sqlite3.connect(tmp_path / "monitor.db")) as conn:
        conn.execute(
            "INSERT INTO requests (timestamp, model, session_id, estimated_cost, input_tokens, "
            "output_tokens, status_code) VALUES (?, 'gpt-4o', 'sess-limits', 4.99, 10, 10, 200)",
            (time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(time.time() - 600)),),
        )
        conn.commit()
    error = _error(r.post(_request()))
    assert (error["type"], error["reason"]) == (SOFT, "session_cumulative_cost_exceeded")
    assert (r.sent, r.audits, r.holds) == ([], ["block"], [])


@pytest.mark.parametrize("stream", [False, True])
def test_request_without_a_recommendation_keeps_its_bytes_under_enforce(
    rig, monkeypatch: pytest.MonkeyPatch, stream: bool
):
    monkeypatch.setenv("TOKENPAK_MODE", "transparent")
    body = _request(stream=stream)
    body["messages"][1]["content"] = "short"
    r = rig()
    resp = r.post(body)
    assert resp.status_code == 200
    assert r.sent == [resp.request.content]
    assert (r.audits, r.holds, r.handoffs) == ([], [], [])


def test_failed_cleanup_leaves_no_reservation_of_a_paused_request(
    rig, monkeypatch: pytest.MonkeyPatch
):
    """The pause comes before the reservation, so there is nothing to clean up."""
    monkeypatch.setenv("TOKENPAK_GUARD_RESERVATIONS_ENABLED", "1")

    def fail(*_args: Any) -> None:
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(ReservationStore, "release_unsent", fail)
    r = rig()
    assert _error(r.post(_request()))["type"] == ERR_REROUTE_RECOMMENDED
    assert r.rows("budget_reservations", "status") == []


def test_reservation_that_a_failed_cleanup_left_ends_at_its_time_limit(
    rig, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Until then it counts against the cap; afterwards it stops no request."""
    monkeypatch.setenv("TOKENPAK_REROUTE_ENABLED", "0")
    monkeypatch.setenv("TOKENPAK_GUARD_RESERVATIONS_ENABLED", "1")
    monkeypatch.setenv("TOKENPAK_GUARD_ROLLING_PER_FLEET_COST_USD", "0.10")

    class Full:
        def acquire(self, timeout: float = 0) -> bool:
            return False

    cleanup_attempted = threading.Semaphore(0)

    def fail(*_args: Any) -> None:
        cleanup_attempted.release()
        raise sqlite3.OperationalError("database is locked")

    r = rig()
    with monkeypatch.context() as mp:
        mp.setattr(server_module, "_get_upstream_semaphore", lambda *_a: Full())
        mp.setattr(ReservationStore, "release_unsent", fail)
        assert r.post(_request()).status_code == 503
        # The refusal tries the cleanup, and the handler tries it again at its end, after
        # the 503 is sent. Keep the simulated lock until both have failed.
        for _ in range(2):
            assert cleanup_attempted.acquire(timeout=10), "a cleanup was not attempted"
    assert r.rows("budget_reservations", "status") == ["active"]
    assert _error(r.post(_request()))["type"] == RESERVED
    with closing(sqlite3.connect(tmp_path / "guard.db")) as conn:
        conn.execute("UPDATE budget_reservations SET expires_at = ?", (time.time() - 1,))
        conn.commit()
    assert r.post(_request()).status_code == 200


@pytest.mark.parametrize("wrapped", [False, True])
@pytest.mark.parametrize("reservations", ["0", "1"])
@pytest.mark.parametrize("mode", ["advise", "off", "unavailable"])
def test_replay_advice_uses_held_request(rig, monkeypatch, wrapped, reservations, mode):
    """A short reply must not supply the forecast for the longer approved request."""
    from tokenpak.proxy import reroute

    if wrapped:
        _wrap_evaluate(monkeypatch)
    monkeypatch.setenv("TOKENPAK_GUARD_RESERVATIONS_ENABLED", reservations)
    monkeypatch.setenv("TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT", "5")
    monkeypatch.setenv("TOKENPAK_REROUTE_MODE", "off")
    r = rig()
    assert _error(r.post(_request()))["type"] == SOFT
    stored = gzip.decompress(r.rows("pending_requests", "raw_request_blob")[0])
    monkeypatch.setenv("TOKENPAK_REROUTE_MODE", "off" if mode == "off" else "advise")
    if mode == "unavailable":

        def unavailable(*args, **kwargs):
            raise RuntimeError("forecast unavailable")

        monkeypatch.setattr(reroute, "evaluate_reroute", unavailable)
    approval = _request(messages=[{"role": "user", "content": "yes"}])
    result = r.post(approval)
    assert result.status_code == 200
    assert (r.holds, r.sent, r.handoffs) == (["consumed"], [stored], [])
    if mode == "advise":
        assert result.headers["X-TokenPak-Reroute"] == "reroute"
        assert result.headers["X-TokenPak-Reroute-Mode"] == "advise"
        assert "X-TokenPak-Reroute-Handoff-Path" not in result.headers
    else:
        assert not any(name.lower().startswith("x-tokenpak-reroute") for name in result.headers)


@pytest.mark.parametrize("evaluator", ["built-in", "wrapped", "passthrough"])
@pytest.mark.parametrize("ended", [False, True], ids=["pending", "expired"])
@pytest.mark.parametrize("mode", ["off", "enforce"])
@pytest.mark.parametrize("history", [False, True], ids=["same-history", "new-history"])
def test_an_estimate_that_only_the_final_model_shows_sends_and_saves_nothing(
    rig, monkeypatch, evaluator, ended, mode, history
):
    """The first look finds no hold on the inbound model and takes the text for a question."""
    monkeypatch.setenv("TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT", "5")
    monkeypatch.setenv("TOKENPAK_REROUTE_MODE", "off")

    def change_model_only(body, _model, _trace):
        data = json.loads(body)
        data["model"] = "gpt-4o"
        if history:
            data["messages"].insert(0, {"role": "system", "content": "Answer concisely."})
        return json.dumps(data).encode(), 100, 100, 0

    r = rig()
    assert _error(r.post(_request()))["type"] == SOFT
    if ended:
        with closing(sqlite3.connect(r.dir / "guard.db")) as db, db:
            db.execute("UPDATE pending_requests SET expires_at=0")
        pending.PendingStore(str(r.dir / "guard.db")).expire_old()
    before = _guard_state(r)
    if evaluator == "wrapped":
        _wrap_evaluate(monkeypatch)
    elif evaluator == "passthrough":
        monkeypatch.setattr(
            guard,
            "evaluate",
            lambda body, *_a, **_k: guard.GuardOutcome(kind="forward", body=body),
        )
    monkeypatch.setenv("TOKENPAK_REROUTE_MODE", mode)
    r.proxy.request_hook = change_model_only
    question = {"type": "text", "text": "Now write a haiku about autumn leaves."}
    reply = {"type": "text", "text": "[TPK: estimate=on] yes"}
    response = r.post(_request([question, reply], model="gpt-4o-mini"))
    assert response.status_code == 200 and "Nothing was sent." in response.text
    assert (_guard_state(r), r.sent, r.handoffs) == (before, [], [])


@pytest.mark.parametrize("evaluator", ["built-in", "wrapped"])
@pytest.mark.parametrize("history", [False, True], ids=["same-history", "new-history"])
@pytest.mark.parametrize("answer", ["yes", "no"])
def test_an_answer_behind_the_question_survives_a_new_history(
    rig, monkeypatch, evaluator, history, answer
):
    monkeypatch.setenv("TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT", "5")
    monkeypatch.setenv("TOKENPAK_REROUTE_MODE", "off")

    def change(body, _model, _trace):
        data = json.loads(body)
        data["model"] = "gpt-4o"
        if history:
            data["messages"].insert(0, {"role": "system", "content": "Answer concisely."})
        return json.dumps(data).encode(), 100, 100, 0

    r = rig()
    assert _error(r.post(_request()))["type"] == SOFT
    if evaluator == "wrapped":
        _wrap_evaluate(monkeypatch)
    r.proxy.request_hook = change
    question = {"type": "text", "text": "Now write a haiku about autumn leaves."}
    reply = {"type": "text", "text": answer}
    r.post(_request([question, reply], model="gpt-4o-mini"))
    # The approval sends the held request itself, a refusal sends nothing.
    assert [json.loads(sent) for sent in r.sent] == ([_request()] if answer == "yes" else [])
    assert r.holds == (["consumed"] if answer == "yes" else ["discarded"])


def _transform(change: str) -> Callable[..., Any]:
    """What a proxy can add to the request of the client before the guard holds it."""

    def hook(body: bytes, _model: str, _trace: Any) -> tuple[bytes, int, int, int]:
        data = json.loads(body)
        if "model" in change:
            data["model"] = "gpt-4o"
        if "system" in change:
            data["messages"].insert(0, {"role": "system", "content": "Answer concisely."})
        if "text" in change:
            [first, *_] = data["messages"]
            first["content"] = "[VAULT_CTX] " + first["content"]
        return json.dumps(data).encode(), 100, 100, 0

    return hook


@pytest.mark.parametrize("wrapped", [False, True], ids=["built-in", "wrapped"])
@pytest.mark.parametrize("ended", [False, True], ids=["live", "expired"])
@pytest.mark.parametrize("change", ["system", "system model", "text", "text model"])
@pytest.mark.parametrize("answer", ["yes", "no", "[TPK: estimate=on] yes"])
@pytest.mark.parametrize("blocks", [False, True], ids=["string", "blocks"])
def test_a_merged_reply_finds_a_question_that_a_transform_changed(
    rig, monkeypatch, wrapped, ended, change, answer, blocks
):
    """The guard holds the transformed request, and the client sends its own one again."""
    monkeypatch.setenv("TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT", "5")
    monkeypatch.setenv("TOKENPAK_REROUTE_MODE", "off")
    if wrapped:
        _wrap_evaluate(monkeypatch)
    r = rig(_transform(change))
    question = {"type": "text", "text": "Now write a haiku about autumn leaves."}
    asked = _request([question] if blocks else question["text"], model="gpt-4o-mini")
    assert _error(r.post(asked))["type"] == SOFT
    [held] = r.rows("pending_requests", "raw_request_blob")
    if ended:
        with closing(sqlite3.connect(r.dir / "guard.db")) as db, db:
            db.execute("UPDATE pending_requests SET expires_at=0")
        assert pending.PendingStore(str(r.dir / "guard.db")).expire_old() == 1
    before = _guard_state(r)
    reply = _request([question, {"type": "text", "text": answer}], model="gpt-4o-mini")
    response = r.post(reply)
    assert response.status_code == 200
    if answer == "no":
        assert (r.sent, r.holds) == ([], ["discarded"])
    elif answer != "yes":
        assert "Nothing was sent." in response.text
        assert (_guard_state(r), r.sent) == (before, [])
    elif not ended:
        assert (r.sent, r.holds) == ([gzip.decompress(held)], ["consumed"])
    else:
        # The held bytes are gone, so the approval is for the request that has the reply.
        sent = _transform(change)(json.dumps(reply).encode(), "", None)[0]
        assert [json.loads(body) for body in r.sent] == [json.loads(sent)]
        assert r.holds == ["consumed"]
    if answer == "yes":  # It approves one request.
        r.post(reply)
        assert len(r.sent) == 1


@pytest.mark.parametrize("wrapped", [False, True], ids=["built-in", "wrapped"])
@pytest.mark.parametrize("ended", [False, True], ids=["live", "expired"])
@pytest.mark.parametrize("change", ["system", "text", "text model"])
def test_a_question_that_a_transform_changed_does_not_approve_itself(
    rig, monkeypatch, wrapped, ended, change
):
    """``continue`` is also an approval, and this directive does not make it a reply."""
    monkeypatch.setenv("TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT", "5")
    monkeypatch.setenv("TOKENPAK_REROUTE_MODE", "off")
    if wrapped:
        _wrap_evaluate(monkeypatch)
    r = rig(_transform(change))
    assert _error(r.post(_request("continue", model="gpt-4o-mini")))["type"] == SOFT
    if ended:
        with closing(sqlite3.connect(r.dir / "guard.db")) as db, db:
            db.execute("UPDATE pending_requests SET expires_at=0")
    again = _request("[TPK: reroute=skip] continue", model="gpt-4o-mini")
    assert r.post(again).status_code == 402
    assert r.sent == []
