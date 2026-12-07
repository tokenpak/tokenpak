# SPDX-License-Identifier: Apache-2.0
"""Spend Guard and handoff output must be readable as strict JSON."""

import io
import json
import sqlite3
from contextlib import closing
from dataclasses import replace
from types import SimpleNamespace

import pytest

from tests.json_strict import loads_strict, loads_strict_lines
from tests.proxy.test_app_endpoint_dispatch import _fake_handler
from tests.proxy.test_journal_handoff_capture import FakeHandler
from tokenpak.proxy import app_endpoints
from tokenpak.proxy import server as proxy_server
from tokenpak.proxy.spend_guard import block_response
from tokenpak.proxy.spend_guard.audit import query_recent, write_audit
from tokenpak.proxy.spend_guard.contracts import PreflightDecision, RiskEstimate, TIPDirective
from tokenpak.proxy.spend_guard.pending import PendingStore, reset_schema_cache_for_testing
from tokenpak.proxy.spend_guard.receipt import ProofField, build_request_receipt, render_receipt
from tokenpak.proxy.spend_guard.rolling_caps import CapBreach

NONFINITE = (float("nan"), float("inf"), float("-inf"))
UNAVAILABLE = {"available": False, "reason": "value_not_finite"}


def test_receipt_record():
    nan, inf, neg_inf = NONFINITE
    receipt = build_request_receipt(
        {"input_tokens": nan, "output_tokens": inf, "estimated_cost": neg_inf}
    )
    assert loads_strict(render_receipt(receipt))["cost"] == dict.fromkeys(
        ("input_tokens", "output_tokens", "estimated_cost_usd"), UNAVAILABLE
    )


@pytest.mark.parametrize("value", [0, -1, 1.5, 10**400, False, " 0 ", [], {"other": 2}])
def test_receipt_preserves_recorded_values(value):
    receipt = build_request_receipt({"input_tokens": value})
    field = loads_strict(render_receipt(receipt))["cost"]["input_tokens"]
    assert field == {"available": True, "value": value}
    assert type(field["value"]) is type(value)


@pytest.mark.parametrize("row", [{}, {"input_tokens": None}])
def test_receipt_preserves_missing_values(row):
    receipt = build_request_receipt(row)
    assert loads_strict(render_receipt(receipt))["cost"]["input_tokens"] == {
        "available": False,
        "reason": "input_tokens_not_recorded",
    }


def test_receipt_risk_fallback():
    nan, inf, neg_inf = NONFINITE
    risk = RiskEstimate("model", 1, 1, nan, inf, neg_inf, 0.5)
    decision = PreflightDecision("block", "limit", True, risk=risk)
    receipt = build_request_receipt(None, decision=decision)
    assert loads_strict(render_receipt(receipt))["cost"]["estimated_cost_usd"] == UNAVAILABLE


def test_receipt_nonfinite_values_do_not_use_risk_fallback():
    risk = RiskEstimate("claude-sonnet", 1, 1, 2, 1, 0.5, 0.5)
    decision = PreflightDecision("block", "limit", True, risk=risk)
    receipt = build_request_receipt(
        {"model": NONFINITE[0], "estimated_cost": NONFINITE[1]}, decision=decision
    )
    output = loads_strict(render_receipt(receipt))
    assert output["route"]["model"] == UNAVAILABLE
    assert output["cost"]["estimated_cost_usd"] == UNAVAILABLE


def test_receipt_render_backstop():
    receipt = build_request_receipt({})
    receipt.context = replace(receipt.context, included=ProofField.known({"tokens": NONFINITE}))
    assert loads_strict(render_receipt(receipt))["context"]["included"]["value"] == {
        "tokens": [None, None, None]
    }


@pytest.mark.parametrize("column", ["tip_directive_json", "extra_json"])
def test_audit_json(tmp_path, column):
    nan, inf, neg_inf = NONFINITE
    path = str(tmp_path / "audit.db")
    write_audit(
        path,
        event_type="block",
        session_id="session",
        tip=TIPDirective(max_cost_usd=nan, max_tokens=inf, unknown_keys=[neg_inf]),
        extra={"values": NONFINITE, "original": b"data"},
    )
    (row,) = query_recent(path, session_id="session")
    expected = (
        {"max_cost_usd": None, "max_tokens": None, "unknown_keys": [None]}
        if column == "tip_directive_json"
        else {"values": [None, None, None], "original": "b'data'"}
    )
    assert loads_strict(row[column]) == expected


@pytest.mark.parametrize("legacy", [False, True], ids=["store", "legacy-redaction"])
def test_pending_headers(tmp_path, legacy):
    store = PendingStore(str(tmp_path / "audit.db"))
    request = store.store(
        session_id="session",
        body=b"{}",
        headers={"Authorization": "private", "X-Values": NONFINITE, "X-Text": "finite"},
        target_url="https://example.test",
        provider="test",
        model="model",
        projected_tokens=5,
        projected_cost_usd=0.5,
    )
    if legacy:
        with closing(sqlite3.connect(store.path)) as conn, conn:
            conn.execute("PRAGMA user_version = 0")
            conn.execute(
                "UPDATE pending_requests SET raw_request_headers = ? WHERE pending_id = ?",
                (
                    '{"Authorization":"private","X-Values":[NaN,Infinity,-Infinity],"X-Text":"finite"}',
                    request.pending_id,
                ),
            )
        reset_schema_cache_for_testing()
    loaded = store.get_by_id(request.pending_id)
    with closing(sqlite3.connect(store.path)) as conn:
        (headers,) = conn.execute(
            "SELECT raw_request_headers FROM pending_requests WHERE pending_id = ?",
            (request.pending_id,),
        ).fetchone()
    expected = {"X-Values": [None, None, None], "X-Text": "finite"}
    assert loads_strict(headers) == expected
    assert loaded.raw_request_headers == expected


@pytest.mark.parametrize(
    "builder",
    [
        block_response.block,
        block_response.hard_block,
        block_response.block_store_unavailable,
        block_response.block_session_identity_unavailable,
    ],
)
def test_decision_responses(builder):
    nan, inf, neg_inf = NONFINITE
    risk = RiskEstimate("model", 1, 1, nan, inf, neg_inf, 0.5)
    decision = PreflightDecision("block", "limit", True, risk=risk)
    error = loads_strict(builder(decision))["error"]
    assert [
        error[key]
        for key in ("projected_input_tokens", "projected_output_tokens", "projected_cost_usd")
    ] == [None, None, None]
    assert error["model"] == "model"


@pytest.mark.parametrize("value", NONFINITE)
@pytest.mark.parametrize(
    "builder,section,key",
    [
        (block_response.pending_waiting, "error", "projected_cost_usd"),
        (block_response.cancelled, "spend_guard", "projected_cost_avoided_usd"),
        (block_response.reprompt, "error", "pending_id"),
    ],
)
def test_pending_responses(builder, section, key, value):
    # Reprompt only copies the ID, so inject the float at that boundary.
    pending = SimpleNamespace(
        pending_id=value if key == "pending_id" else "pending",
        expires_at=123,
        projected_cost_usd=value,
        projected_tokens=5,
    )
    assert loads_strict(builder(pending))[section][key] is None


def test_estimate_response():
    nan, inf, neg_inf = NONFINITE
    risk = RiskEstimate("model", 1, 1, nan, inf, neg_inf, 0.5, rates={"input": nan})
    estimate = loads_strict(block_response.estimate_only(risk))["spend_guard"]["estimate"]
    assert estimate["projected_input_tokens"] is None
    assert estimate["projected_output_tokens"] is None
    assert estimate["projected_cost_usd"] is None
    assert estimate["rates"] == {"input": None}
    assert estimate["cache_hit_ratio"] == 0.5


def test_rolling_cap_response():
    nan, inf, neg_inf = NONFINITE
    breach = CapBreach("per_fleet_cost_usd", "agent", 60, nan, inf, neg_inf, 1)
    error = loads_strict(block_response.build_rolling_cap_block(breach))["error"]
    assert [error[key] for key in ("used", "cap", "projected_add", "fleet_used", "fleet_cap")] == [
        None,
        None,
        None,
        None,
        None,
    ]
    assert error["retry_after_seconds"] == 1


@pytest.mark.parametrize("value", NONFINITE)
@pytest.mark.parametrize("artifact", ["current.json", "events.jsonl"])
def test_handoff_json(tmp_path, monkeypatch, artifact, value):
    monkeypatch.setattr(app_endpoints, "_companion_dir", lambda: tmp_path)
    monkeypatch.setattr(
        app_endpoints, "_extract_field", lambda _, key: value if key == "SECRET_DECISION" else ""
    )
    app_endpoints._record_handoff("session", "handoff")
    output = (tmp_path / "run" / "handoff" / artifact).read_text(encoding="utf-8")
    if artifact.endswith(".jsonl"):
        (record,) = loads_strict_lines(output)
    else:
        record = loads_strict(output)
    assert record["secret_decision"] is None
    assert record["summary"] == "handoff"


@pytest.mark.parametrize("field", ["session_id", "content", "entry_type"])
def test_journal_rejects_invalid_utf8(tmp_path, monkeypatch, field):
    monkeypatch.setenv("TOKENPAK_COMPANION_JOURNAL_DIR", str(tmp_path))
    fields = {"session_id": "session", "content": "HANDOFF_MARKER: one", "entry_type": "handoff"}
    fields[field] += "\ud800"
    handler = FakeHandler()
    app_endpoints._handle_journal_post(handler, fields.pop("session_id"), fields)
    assert handler.status == 400
    assert field in loads_strict(handler.wfile.getvalue())["detail"]
    assert not list(tmp_path.iterdir())


def _journal_request(method, path, body=None):
    handler = _fake_handler(path)
    if body is not None:
        handler.headers = {"Content-Length": str(len(body))}
        handler.rfile = io.BytesIO(body)
    getattr(proxy_server._ProxyHandler, f"do_{method}")(handler)
    return handler._status, loads_strict(handler.wfile.getvalue())


def _journal_files(path):
    # SQLite creates and removes its -wal and -shm files as connections open and close.
    return sorted(p.name for p in path.iterdir() if not p.name.endswith(("-wal", "-shm")))


@pytest.fixture
def journal_dir(tmp_path, monkeypatch):
    monkeypatch.setenv("TOKENPAK_COMPANION_JOURNAL_DIR", str(tmp_path))
    monkeypatch.delenv("TOKENPAK_PROXY_KEY", raising=False)
    return tmp_path


def test_journal_metadata_round_trip(journal_dir):
    metadata = {
        "nested": {"values": [0, -1, 1.5, True, False, None, "text é", [], {}]},
        "large": 10**400,
        "": "empty key",
    }
    body = json.dumps({"content": "entry", "metadata": metadata}).encode()
    assert _journal_request("POST", "/tpk/v1/journal/session/entry", body)[0] == 200
    status, output = _journal_request("GET", "/tpk/v1/journal/session")
    assert status == 200
    assert [entry["metadata"] for entry in output["entries"]] == [metadata]


@pytest.mark.parametrize(
    "metadata",
    [
        r'{"text": {"nested": ["\ud800"]}}',
        r'{"\ud800": 1}',
        r'{"nested": {"\ud800": 1}}',
        '{"value": NaN}',
        '{"values": [Infinity]}',
        '{"nested": {"value": -Infinity}}',
        '{"value": 1e400}',
    ],
)
def test_journal_rejects_invalid_metadata_before_writing(journal_dir, metadata):
    first = b'{"content": "kept", "metadata": {"value": 1}}'
    assert _journal_request("POST", "/tpk/v1/journal/session/entry", first)[0] == 200
    before = _journal_request("GET", "/tpk/v1/journal/session")
    files = _journal_files(journal_dir)
    body = (
        '{"content": "HANDOFF_MARKER: one", "entry_type": "handoff", "metadata": %s}' % metadata
    ).encode()
    status, output = _journal_request("POST", "/tpk/v1/journal/session/entry", body)
    assert status == 400
    assert output["error"] == "invalid_metadata"
    assert "metadata" in output["detail"]
    assert _journal_request("GET", "/tpk/v1/journal/session") == before
    assert before[1]["entries"][0]["metadata"] == {"value": 1}
    assert _journal_files(journal_dir) == files
    assert not (journal_dir / "run").exists()


def test_journal_rejects_metadata_too_deep_to_render(journal_dir):
    def post(depth, content='"content": "entry", '):
        nested = "[" * depth + "]" * depth
        body = ('{%s"metadata": {"value": %s}}' % (content, nested)).encode()
        return _journal_request("POST", "/tpk/v1/journal/session/entry", body)

    def get():
        return _journal_request("GET", "/tpk/v1/journal/session")

    # Find the deepest metadata the request parser reads. Without content, nothing is written.
    parsed, unparsed = 1, 2
    while post(unparsed, content="")[1]["error"] == "missing_content":
        parsed, unparsed = unparsed, unparsed * 2
    while unparsed - parsed > 1:
        middle = (parsed + unparsed) // 2
        if post(middle, content="")[1]["error"] == "missing_content":
            parsed = middle
        else:
            unparsed = middle
    # POST and GET run at the same call depth, as the server runs them.
    results = [(post(depth), get()) for depth in range(parsed - 5, parsed + 1)]
    assert {status for (status, _), _ in results} <= {200, 400}
    errors = {
        (output["error"], output["detail"]) for (status, output), _ in results if status == 400
    }
    # At the parser limit, a deeper call stack can make the deepest body unreadable.
    assert errors <= {
        ("invalid_metadata", "metadata is nested too deeply to return"),
        ("invalid_json", "request body must be JSON"),
    }
    assert [status for _, (status, _) in results] == [200] * len(results)
    assert len(results[-1][1][1]["entries"]) == sum(status == 200 for (status, _), _ in results)


@pytest.mark.parametrize("field", ["session_id", "content", "source_tool"])
def test_handoff_rejects_invalid_utf8_before_writing(tmp_path, monkeypatch, field):
    monkeypatch.setenv("TOKENPAK_COMPANION_JOURNAL_DIR", str(tmp_path))
    fields = {"session_id": "session", "content": "HANDOFF_MARKER: one"}
    if field == "source_tool":
        monkeypatch.setattr(app_endpoints.os, "environ", {"TOKENPAK_TOOL": "\ud800"})
    else:
        fields[field] += "\ud800"
    with pytest.raises(ValueError, match=field):
        app_endpoints._record_handoff(**fields)
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize("writer", ["dump", "dumps"])
def test_shared_writer_rejects_nonfinite_keys_and_allow_nan(writer):
    from io import StringIO

    from tokenpak import _json_output

    write = getattr(_json_output, writer)
    args = (StringIO(),) if writer == "dump" else ()
    with pytest.raises(ValueError, match="Out of range float"):
        write({NONFINITE[0]: "value"}, *args)
    with pytest.raises(TypeError, match="allow_nan"):
        write({}, *args, allow_nan=True)
