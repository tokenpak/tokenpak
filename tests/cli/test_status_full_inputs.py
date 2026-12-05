"""Every run_full ingress uses synthetic HTTP, including its real pricing/renderer helpers."""

from __future__ import annotations

import copy
import io
import json
import urllib.error
from argparse import Namespace

import pytest

from tests.session_economics_fixtures import (
    available_payload,
    learning_payload,
    no_data_payload,
    soft_block_payload,
    time_available_payload,
)
from tokenpak.cli.commands import status
from tokenpak.core.contracts.session_economics import SessionEconomics
from tokenpak.core.contracts.session_economics_renderer import render_block

MISSING = object()


class Unsupported:
    def __repr__(self):
        return "<unsupported object>"


SHAPES = [
    ("missing", MISSING),
    ("null", None),
    ("list", []),
    ("object", {}),
    ("nonempty-list", [1]),
    ("nonempty-object", {"x": 1}),
    ("false", False),
    ("true", True),
    ("zero", 0),
    ("positive", 1),
    ("float-zero", 0.0),
    ("whole-float", 1.0),
    ("negative", -1),
    ("negative-fraction", -0.5),
    ("fraction", 1.5),
    ("nan", float("nan")),
    ("infinity", float("inf")),
    ("negative-infinity", -float("inf")),
    ("huge", 10**400),
    ("max-float", float.fromhex("0x1.fffffffffffffp+1023")),
    ("text-zero", "0"),
    ("text-minus-zero", "-0"),
    ("text-space-zero", " 0 "),
    ("unknown", "unknown"),
    ("empty-text", ""),
    ("surrogate", "\ud800"),
    ("foreign", Unsupported()),
]
SESSION = {
    "session_requests": 7,
    "tokens_raw": 1000,
    "tokens_saved": 200,
    "cache_read_tokens": 300,
    "errors": 0,
    "total_cost": 0.1234,
    "session_total_saved": 0.0234,
    "avg_savings_pct": 20.0,
}
EVENT = {
    "timestamp": "2026-12-05T12:34:56+00:00",
    "event_type": "compression_failure",
    "detail": "request still served",
    "recovered": True,
}
DEGRADATION = {
    "message": "operating with fallback",
    "status": "degraded",
    "lifetime_compression_failures": 2,
    "lifetime_provider_failovers": 1,
    "recent_events": [EVENT],
}


@pytest.fixture
def ingress(monkeypatch, tmp_path):
    # No configuration, session selection, sockets or proxy reads from the host.
    monkeypatch.setenv("TOKENPAK_HOME", str(tmp_path))
    monkeypatch.delenv("CODEX_THREAD_ID", raising=False)
    monkeypatch.delenv("TOKENPAK_COMPANION_SESSION_DIR", raising=False)
    monkeypatch.setattr(status, "_session_economics_enabled", lambda: True)
    monkeypatch.setattr(status, "_SELECTED_SESSION", type("Selection", (), {"get": lambda _: ""})())
    payloads = {
        "/health": {"status": "ok", "uptime_seconds": 60, "is_degraded": False},
        "/stats/session": copy.deepcopy(SESSION),
        "/degradation": {},
        "/v1/messages/session-economics": no_data_payload(),
    }
    requests = []
    decoder = json.loads
    objects = {}

    def loads(raw, *args, **kwargs):
        if isinstance(raw, bytes) and raw in objects:
            return objects[raw]
        return decoder(raw, *args, **kwargs)

    def urlopen(request, **kwargs):
        url = request if isinstance(request, str) else request.full_url
        path = url.removeprefix("http://127.0.0.1:8766")
        assert path in payloads, path
        requests.append(path)
        payload = payloads[path]
        if payload is MISSING:
            raise urllib.error.URLError("synthetic absence")
        if isinstance(payload, bytes):
            return io.BytesIO(payload)
        try:
            raw = json.dumps(payload).encode()
        except TypeError:
            # Unsupported objects cannot cross HTTP; inject only at decode boundary.
            raw = b"foreign:" + path.encode()
            objects[raw] = payload
        return io.BytesIO(raw)

    monkeypatch.setattr(status.json, "loads", loads)
    monkeypatch.setattr(status.urllib.request, "urlopen", urlopen)
    return payloads, requests


def set_field(payload, field, value):
    if value is MISSING:
        payload.pop(field, None)
    else:
        payload[field] = value


@pytest.mark.parametrize("branch", ["minimal", "fallback", "pricing"])
@pytest.mark.parametrize("field", list(SESSION))
@pytest.mark.parametrize("shape,value", SHAPES, ids=[s for s, _ in SHAPES])
def test_session_fields(ingress, capsys, branch, field, shape, value):
    payloads, _ = ingress
    session = payloads["/stats/session"]
    if branch == "fallback":
        session.pop("cache_read_tokens")
    set_field(session, field, value)
    # An explicit shape table specifies the accepted domain independently of the parser.
    valid = {"zero", "positive", "float-zero", "whole-float"}
    if field in {"total_cost", "session_total_saved", "avg_savings_pct"}:
        valid.add("fraction")
        if field != "avg_savings_pct":
            valid.add("max-float")
    else:
        valid.update({"huge", "max-float"})
    expected = value if shape in valid else MISSING
    status.run_full(minimal=branch == "minimal")
    actual = capsys.readouterr().out
    actual.encode("utf-8")
    # Invalid inputs must use exactly the existing missing-measurement fallback.
    set_field(session, field, expected)
    status.run_full(minimal=branch == "minimal")
    assert actual == capsys.readouterr().out
    if shape not in valid:
        assert "nan" not in actual and "$inf" not in actual
    if field == "session_requests" and shape in valid:
        assert f"{int(value):,}" in actual


@pytest.mark.parametrize("shape,value", SHAPES, ids=[s for s, _ in SHAPES])
def test_pricing_model(ingress, capsys, shape, value):
    payloads, _ = ingress
    session = payloads["/stats/session"]
    set_field(session, "model", value)
    status.run_full()
    actual = capsys.readouterr().out
    actual.encode("utf-8")
    if shape not in {"text-zero", "text-minus-zero", "text-space-zero", "unknown", "empty-text"}:
        session.pop("model", None)
    status.run_full()
    assert actual == capsys.readouterr().out
    assert "Session Savings" in actual


@pytest.mark.parametrize("shape,value", SHAPES, ids=[s for s, _ in SHAPES])
def test_pricing_model_selection(ingress, monkeypatch, capsys, shape, value):
    from tokenpak.telemetry import pricing_rates

    payloads, _ = ingress
    set_field(payloads["/stats/session"], "model", value)
    selected = []

    def rates(model):
        selected.append(model)
        return {"input": 3.0, "cached": 0.3}

    monkeypatch.setattr(pricing_rates, "get_rates", rates)
    status.run_full()
    capsys.readouterr().out.encode("utf-8")
    assert selected == [value if shape.startswith("text-") or shape == "unknown" else None]


@pytest.mark.parametrize("degraded", [False, True])
@pytest.mark.parametrize("field", list(DEGRADATION))
@pytest.mark.parametrize("shape,value", SHAPES, ids=[s for s, _ in SHAPES])
def test_degradation_fields(ingress, capsys, degraded, field, shape, value):
    payloads, _ = ingress
    payloads["/health"]["is_degraded"] = degraded
    degradation = copy.deepcopy(DEGRADATION)
    payloads["/degradation"] = degradation
    set_field(degradation, field, value)
    status.run_full()
    actual = capsys.readouterr().out
    actual.encode("utf-8")
    if field == "status":  # The legacy status read has no visible effect.
        expected = value
    elif field == "recent_events":
        expected = []  # [1] is a list containing no displayable record.
    elif field == "message":
        expected = (
            value if shape.startswith("text-") or shape in {"unknown", "empty-text"} else MISSING
        )
    else:
        expected = value if shape in {"zero", "positive", "huge"} else MISSING
    set_field(degradation, field, expected)
    status.run_full()
    assert actual == capsys.readouterr().out


@pytest.mark.parametrize("field", list(EVENT))
@pytest.mark.parametrize("shape,value", SHAPES, ids=[s for s, _ in SHAPES])
def test_degradation_event_fields(ingress, capsys, field, shape, value):
    payloads, _ = ingress
    event = copy.deepcopy(EVENT)
    payloads["/degradation"] = {"recent_events": [event]}
    set_field(event, field, value)
    status.run_full()
    actual = capsys.readouterr().out
    actual.encode("utf-8")
    valid = (
        {"true", "false"}
        if field == "recovered"
        else {"text-zero", "text-minus-zero", "text-space-zero", "unknown", "empty-text"}
    )
    set_field(event, field, value if shape in valid else MISSING)
    status.run_full()
    assert actual == capsys.readouterr().out


@pytest.mark.parametrize("shape,value", SHAPES, ids=[s for s, _ in SHAPES])
def test_degradation_records_keep_neighbors(ingress, capsys, shape, value):
    payloads, _ = ingress
    records = [value, EVENT] if value is not MISSING else [EVENT]
    payloads["/degradation"] = {"recent_events": records}
    status.run_full()
    actual = capsys.readouterr().out
    actual.encode("utf-8")
    assert "request still served" in actual
    assert actual.count("  ✅ [") == 1
    assert actual.count("  ❌ [") == (1 if shape in {"object", "nonempty-object"} else 0)


@pytest.mark.parametrize("mode", ["full", "minimal", "raw"])
@pytest.mark.parametrize(
    "endpoint", ["/health", "/stats/session", "/degradation", "/v1/messages/session-economics"]
)
@pytest.mark.parametrize(
    "body",
    [
        MISSING,
        b"",
        b"\xef\xbb\xbf",
        b"{",
        b"\xff",
        b"[]",
        b"[1]",
        b"true",
        b"0",
        b"null",
        b'"text"',
        b"{}",
    ],
)
def test_endpoint_bodies(ingress, capsys, mode, endpoint, body):
    payloads, requests = ingress
    payloads[endpoint] = body
    if endpoint == "/health" and body != b"{}":
        with pytest.raises(SystemExit) as error:
            status.run_full(raw=mode == "raw", minimal=mode == "minimal")
        assert error.value.code == 1
        assert "proxy unreachable" in capsys.readouterr().out
    else:
        status.run_full(raw=mode == "raw", minimal=mode == "minimal")
        output = capsys.readouterr().out
        output.encode("utf-8")
        if mode == "raw":
            assert json.loads(output)["health"] is not None
    if mode != "full":
        assert "/v1/messages/session-economics" not in requests


def rich_economics():
    payload = available_payload()
    payload["time_forecast"] = time_available_payload()["time_forecast"]
    payload["recorded_usage"] = {
        "requests_total": 3,
        "requests_observed": 2,
        "failed_requests": 1,
        "facts": copy.deepcopy(payload["facts"]),
    }

    # Include every optional text key that from_dict reads, also if not rendered.
    def add_optional(node):
        if not isinstance(node, dict):
            return
        if "state" in node and isinstance(node["state"], str):
            for key in ("source", "reason"):
                node.setdefault(key, "fixture")
            if "basis" not in node:
                node.setdefault("unit", "")
                if "value" in node:
                    node.setdefault("confidence", "fixture")
        if "status" in node or "identity_state" in node:
            node.setdefault("reason", "fixture")
        for value in node.values():
            add_optional(value)

    add_optional(payload)
    return payload


def paths(node, prefix=()):
    for key, value in node.items():
        path = (*prefix, key)
        yield path
        if isinstance(value, dict):
            yield from paths(value, path)


ECONOMICS_PATHS = list(paths(rich_economics()))


@pytest.mark.parametrize("path", ECONOMICS_PATHS, ids=[".".join(p) for p in ECONOMICS_PATHS])
@pytest.mark.parametrize("shape,value", SHAPES, ids=[s for s, _ in SHAPES])
def test_economics_fields(ingress, capsys, path, shape, value):
    payloads, _ = ingress
    payload = rich_economics()
    node = payload
    for key in path[:-1]:
        node = node[key]
    set_field(node, path[-1], value)
    payloads["/v1/messages/session-economics"] = payload
    status.run_full()
    actual = capsys.readouterr().out
    actual.encode("utf-8")
    # Reuse the unchanged contract as the oracle, through its real renderer.
    # This also pins accepted defaults/unknowns without tightening that contract.
    try:
        expected = render_block(SessionEconomics.from_dict(payload))
    except Exception:
        assert "unavailable (payload failed contract validation:" in actual
    else:
        assert "📟  " + expected.replace("\n", "\n  ") + "\n" in actual


@pytest.mark.parametrize(
    "factory",
    [
        learning_payload,
        no_data_payload,
        soft_block_payload,
        available_payload,
        time_available_payload,
        rich_economics,
    ],
)
def test_valid_economics_branches(ingress, capsys, factory):
    payloads, _ = ingress
    payload = factory()
    payloads["/v1/messages/session-economics"] = payload
    expected = render_block(SessionEconomics.from_dict(payload))
    status.run_full()
    assert "📟  " + expected.replace("\n", "\n  ") + "\n" in capsys.readouterr().out


@pytest.mark.parametrize(
    "scenario",
    [
        "error",
        "subscription",
        "provider-bill",
        "complete-coverage",
        "learning-runway",
        "learning-time",
        "old-record",
    ],
)
def test_economics_other_valid_branches(ingress, capsys, scenario):
    payloads, _ = ingress
    payload = learning_payload()
    if scenario in {"error", "subscription", "provider-bill"}:
        payload = no_data_payload()
        payload["session"] = learning_payload()["session"]
        if scenario == "error":
            payload["runway"]["status"] = "error"
            payload["forecast"]["status"] = "error"
            payload["facts"]["input_tokens"] = {
                "state": "error",
                "value": None,
                "reason": "synthetic missing usage",
            }
            payload["facts"]["cost_usd"].update(state="error", reason="synthetic missing cost")
        elif scenario == "subscription":
            payload["facts"]["cost_usd"]["basis"] = "subscription"
        else:
            payload["facts"]["cost_usd"].update(
                state="observed", value=0, basis="provider_bill", source="provider"
            )
            payload["state"]["burn_usd_per_turn"] = {
                "state": "observed",
                "value": 0,
                "source": "provider",
            }
    elif scenario == "complete-coverage":
        payload = rich_economics()
        payload["recorded_usage"]["requests_observed"] = 3
    elif scenario == "learning-runway":
        payload["runway"] = dict(no_data_payload()["runway"], status="learning")
    elif scenario == "learning-time":
        payload = time_available_payload()
        payload["time_forecast"]["status"] = "learning"
    else:
        payload["session"]["model"].pop("effort")
        payload["time_forecast"]["cell"].pop("effort")
        payload["time_forecast"]["cell"].pop("stream_mode")
        payload["forecast"]["coverage"].pop("history_n")
        payload["forecast"]["coverage"].pop("drift_state")
    payloads["/v1/messages/session-economics"] = payload
    expected = render_block(SessionEconomics.from_dict(payload))
    status.run_full()
    assert "📟  " + expected.replace("\n", "\n  ") + "\n" in capsys.readouterr().out


@pytest.mark.parametrize("mode", ["full", "minimal", "raw"])
@pytest.mark.parametrize(
    "scenario",
    [
        "zero",
        "default",
        "old-summary",
        "events",
        "event-limit",
        "unknown-event",
        "model",
        "no-pricing",
        "no-economics",
    ],
)
def test_valid_outputs(ingress, monkeypatch, capsys, mode, scenario):
    payloads, requests = ingress
    if scenario == "zero":
        payloads["/stats/session"] = dict.fromkeys(SESSION, 0)
    elif scenario == "old-summary":
        payloads["/stats/session"] = {"session_requests": 0}
    elif scenario in {"events", "event-limit", "unknown-event"}:
        payloads["/degradation"] = copy.deepcopy(DEGRADATION)
        if scenario == "event-limit":
            payloads["/degradation"]["recent_events"] = [EVENT] * 6
        elif scenario == "unknown-event":
            payloads["/degradation"]["recent_events"][0]["event_type"] = "new-event-kind"
    elif scenario == "model":
        payloads["/stats/session"]["model"] = "claude-sonnet-4-5"
    elif scenario == "no-pricing":
        monkeypatch.setattr(status, "_estimate_session_savings", lambda _: None)
    elif scenario == "no-economics":
        monkeypatch.setattr(status, "_session_economics_enabled", lambda: False)
    status.run_full(raw=mode == "raw", minimal=mode == "minimal")
    output = capsys.readouterr().out
    output.encode("utf-8")
    if mode == "raw":
        assert json.loads(output) == {
            "health": payloads["/health"],
            "session": payloads["/stats/session"],
            "degradation": payloads["/degradation"],
        }
    elif mode == "minimal":
        assert output == (
            "● Active | 0 req | n/a\n"
            if scenario in {"zero", "old-summary"}
            else "● Active | 7 req | 20.0% saved\n"
        )
    elif scenario == "event-limit":
        assert output.count("request still served") == 5
    if scenario == "no-economics":
        assert "/v1/messages/session-economics" not in requests


@pytest.mark.parametrize("field", ["cache_hit_rate", "total_cost_saved"])
@pytest.mark.parametrize("shape,value", SHAPES, ids=[s for s, _ in SHAPES])
def test_pricing_result_fallback(ingress, monkeypatch, capsys, field, shape, value):
    # A helper's partial/invalid result must not turn back into a bogus measurement.
    result = {"cache_hit_rate": 25.0, "total_cost_saved": 0.1}
    set_field(result, field, value)
    monkeypatch.setattr(status, "_estimate_session_savings", lambda _: result)
    status.run_full()
    output = capsys.readouterr().out
    accepted = {
        "zero",
        "positive",
        "float-zero",
        "whole-float",
        "negative",
        "negative-fraction",
        "fraction",
        "max-float",
    }
    # Keep finite negative helper results: these can arise from rounding or
    # inconsistent but numeric cumulative counters; this pass adds no accounting policy.
    assert ("Session Savings" in output) is (shape in accepted)
    if shape not in accepted:
        assert "Cost (this session):" in output


def test_pricing_overflow_result_uses_simple_summary(ingress, capsys):
    payloads, _ = ingress
    payloads["/stats/session"].update(tokens_raw=1, tokens_saved=0, cache_read_tokens=1e308)
    status.run_full()
    output = capsys.readouterr().out
    assert "Session Savings" not in output
    assert "Cost (this session):" in output
    assert "inf" not in output and "nan" not in output


@pytest.mark.parametrize("field", ["message", "timestamp", "event_type", "detail", "model"])
def test_surrogate_after_display_slice(ingress, capsys, field):
    payloads, _ = ingress
    payloads["/degradation"] = copy.deepcopy(DEGRADATION)
    container = (
        payloads["/stats/session"]
        if field == "model"
        else payloads["/degradation"]
        if field == "message"
        else payloads["/degradation"]["recent_events"][0]
    )
    container[field] = "x" * 100 + "\ud800"
    status.run_full()
    output = capsys.readouterr().out
    output.encode("utf-8")
    assert "x" * 19 not in output


@pytest.mark.parametrize("endpoint", ["/health", "/stats/session", "/degradation"])
@pytest.mark.parametrize(
    "shape,value",
    [(s, v) for s, v in SHAPES if s not in {"foreign", "missing"}],
    ids=[s for s, _ in SHAPES if s not in {"foreign", "missing"}],
)
def test_raw_fields_are_transparent_json(ingress, capsys, endpoint, shape, value):
    payloads, _ = ingress
    payloads[endpoint] = {
        "unknown_field": value,
        "recent_events": value,
        "session_requests": value,
        "status": value,
    }
    status.run_full(raw=True)
    expected = (
        json.dumps(
            {
                "health": payloads["/health"],
                "session": payloads["/stats/session"],
                "degradation": payloads["/degradation"],
            },
            indent=2,
        )
        + "\n"
    )
    assert capsys.readouterr().out == expected


@pytest.mark.parametrize(
    "case", ["requests-inf", "requests-nan", "cost-huge", "events-bool", "event-detail"]
)
def test_savings_verbose_production_caller(ingress, capsys, case):
    from tokenpak.cli.commands.savings import run_savings_cmd

    payloads, _ = ingress
    if case.startswith("requests"):
        payloads["/stats/session"]["session_requests"] = float(case.split("-")[1])
    elif case == "cost-huge":
        payloads["/stats/session"] = {"total_cost": 10**400}
    elif case == "events-bool":
        payloads["/degradation"]["recent_events"] = True
    else:
        payloads["/degradation"]["recent_events"] = [{"detail": True}]
    run_savings_cmd(Namespace(verbose=True, as_json=False))
    output = capsys.readouterr().out
    output.encode("utf-8")
    assert "Status (Full)" in output
