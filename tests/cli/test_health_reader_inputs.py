# SPDX-License-Identifier: Apache-2.0
"""Exercise health reporting with synthetic responses and no running proxy."""

from __future__ import annotations

import io
import json
import math
from types import SimpleNamespace
from urllib.error import HTTPError, URLError

import pytest

from tokenpak import _cli_core
from tokenpak.cli import daily_report
from tokenpak.cli.commands import doctor
from tokenpak.proxy.stats import CompressionStats
from tokenpak.telemetry import query_dsl

MISSING = object()
NONFINITE = [float("nan"), float("inf"), float("-inf")]
INVALID = [MISSING, None, [], [0], {}, {"value": 0}, True, "bad", "\ud800", *NONFINITE]
HUGE = 10**400
CANONICAL = {
    "status": "ok",
    "uptime_seconds": 3661,
    "requests_total": 11,
    "requests_errors": 2,
    "compression_ratio_avg": 0.25,
    "version": "1.0",
    "timestamp": "2026-01-01T00:00:00Z",
    "pid": 1,
    "is_degraded": False,
    "is_shutting_down": False,
    "in_flight_requests": 0,
    "memory_guard": {},
    "admission": {},
    "agent_concurrency": {},
    "connection_pool": {},
    "circuit_breakers": {},
}


def changed(field, value):
    payload = CANONICAL.copy()
    if value is MISSING:
        del payload[field]
    else:
        payload[field] = value
    return payload


@pytest.fixture
def read_health(monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("TOKENPAK_HOME", str(tmp_path))
    monkeypatch.setenv("NO_COLOR", "1")
    monkeypatch.setattr(doctor, "_custom_provider_counts", lambda: (0, 0, ""))
    monkeypatch.setattr(
        doctor.socket,
        "socket",
        lambda *args: SimpleNamespace(
            settimeout=lambda timeout: None, connect_ex=lambda address: 111, close=lambda: None
        ),
    )
    monkeypatch.setattr("tokenpak.creds.doctor.run", lambda *args, **kwargs: [])
    monkeypatch.setattr(query_dsl, "get_savings_report", lambda **kwargs: None)
    monkeypatch.setattr(daily_report, "_get_model_compression_breakdown", lambda: [])
    monkeypatch.setattr(
        CompressionStats,
        "get_stats",
        lambda self: {"requests_total": 7, "requests_errors": 3, "avg_ratio": 0.5},
    )

    def read(reader, payload, ready=None):
        def urlopen(url, **kwargs):
            if url.endswith("/health"):
                return io.BytesIO(json.dumps(payload).encode())
            if url.endswith("/ready") and ready is not None:
                status, body = ready
                if status == 200:
                    return io.BytesIO(body)
                raise HTTPError(url, status, "", {}, io.BytesIO(body))
            raise URLError("synthetic endpoint unavailable")

        monkeypatch.setattr("urllib.request.urlopen", urlopen)
        if reader == "daily":
            return daily_report.generate_report("json")
        if reader == "doctor":
            doctor.run_doctor(output_json=True)
            checks = json.loads(capsys.readouterr().out)["checks"]
            if ready is not None:
                return [check for check in checks if check["check"] == "proxy_ready"]
            return next(check for check in checks if check["check"] == "proxy_health")
        if reader == "stats":
            _cli_core.cmd_stats(SimpleNamespace(raw=True))
            return json.loads(capsys.readouterr().out)
        output_mode = "raw" if reader == "legacy_raw" else "normal"

        def unavailable(**kwargs):
            raise RuntimeError("synthetic legacy fallback")

        monkeypatch.setattr("tokenpak.cli.commands.status.run", unavailable)
        _cli_core.cmd_status(SimpleNamespace(output=output_mode, raw=reader == "legacy_raw"))
        return capsys.readouterr().out

    return read


@pytest.mark.parametrize(
    ("value", "daily", "stats", "legacy"),
    [
        (3661.5, (1, 1), "1h 01m", "1h 01m"),
        (0, (0, 0), "0m", "0m"),
        (-1, (0, 0), "-1h 59m", "0m"),
        (" 3661 ", ("unknown", "unknown"), "1h 01m", "unknown"),
        ("-0", ("unknown", "unknown"), "0m", "unknown"),
        (HUGE, ("unknown", "unknown"), f"{HUGE // 3600}h 46m", "unknown"),
        *[
            (value, ("unknown", "unknown"), "n/a (proxy not running)", "unknown")
            for value in INVALID
        ],
    ],
)
@pytest.mark.parametrize("reader", ["daily", "stats", "legacy"])
def test_uptime(read_health, reader, value, daily, stats, legacy):
    payload = changed("uptime_seconds", value)
    report = read_health(reader, payload)
    if reader == "daily":
        assert (report["uptime_hours"], report["uptime_minutes"]) == daily
    elif reader == "stats":
        assert report["uptime"] == stats
    else:
        assert f"Uptime:          {legacy}\n" in report


@pytest.mark.parametrize("field", ["requests_total", "requests_errors"])
@pytest.mark.parametrize("value", [12.5, 0, -1, HUGE, "0", *INVALID])
@pytest.mark.parametrize("reader", ["daily", "stats", "legacy"])
def test_request_counts(read_health, reader, field, value):
    payload = changed(field, value)
    report = read_health(reader, payload)
    total = field == "requests_total"
    number = type(value) is int or (type(value) is float and math.isfinite(value))
    if reader == "daily":
        assert report["requests" if total else "errors"] == (int(value) if number else "unknown")
    elif reader == "stats":
        assert report[field] == (value if number else (7 if total else 3))
    else:
        label = "Requests:        " if total else "Errors:          "
        assert f"{label}{value if number else 'unknown'}\n" in report


@pytest.mark.parametrize("value", [0, 0.25, -0.25, 1e308, HUGE, "0", *INVALID])
def test_stats_ratio(read_health, value):
    report = read_health("stats", changed("compression_ratio_avg", value))
    expected = value if value in (0, 0.25, -0.25) and type(value) is not bool else 0.5
    assert report["avg_ratio"]["value"] == (expected or None)


@pytest.mark.parametrize("root", [None, [], [1], {}, 1, True, "legacy"])
def test_stats_health_root_uses_file_fallback(read_health, root):
    report = read_health("stats", root)
    assert (report["requests_total"], report["requests_errors"], report["uptime"]) == (
        7,
        3,
        "n/a (proxy not running)",
    )


@pytest.mark.parametrize("root", [None, [], [1], {}, 1, True, "legacy"])
def test_other_readers_handle_noncanonical_health_root(read_health, root):
    assert read_health("daily", root)["uptime_hours"] == "unknown"
    assert read_health("doctor", root)["status"] != "pass"
    assert "Proxy: not reachable" in read_health("legacy", root)


DOCTOR_VALID = {
    "status": ["ok", "degraded", "shutting_down"],
    "version": ["legacy", "1.2"],
    "timestamp": ["legacy", "2026-01-01T00:00:00Z"],
    "pid": [1, HUGE],
    "is_degraded": [False, True],
    "is_shutting_down": [False, True],
    **{
        field: [0, 1.25, HUGE]
        for field in (
            "uptime_seconds",
            "requests_total",
            "requests_errors",
            "compression_ratio_avg",
            "in_flight_requests",
        )
    },
    **{
        field: [{}, {"example": True}]
        for field in (
            "memory_guard",
            "admission",
            "agent_concurrency",
            "connection_pool",
            "circuit_breakers",
        )
    },
}

DOCTOR_INVALID = {
    "status": [*INVALID, "unknown", "", 0, -1, 1.5, HUGE],
    "version": [MISSING, None, "", [], {}, False, 0, 1.5, HUGE, *NONFINITE],
    "timestamp": [MISSING, None, "", [], {}, False, 0, 1.5, HUGE, *NONFINITE],
    "pid": [*INVALID, 0, -1, 1.5, "1"],
    "is_degraded": [MISSING, None, [], {}, 0, -1, 1.5, HUGE, "true", *NONFINITE],
    "is_shutting_down": [MISSING, None, [], {}, 0, -1, 1.5, HUGE, "true", *NONFINITE],
    **{
        field: [*INVALID, -1, "0"]
        for field in ("uptime_seconds", "requests_total", "requests_errors", "in_flight_requests")
    },
    "compression_ratio_avg": [*INVALID, "0"],
    **{
        field: [MISSING, None, [], [0], True, 0, -1, 1.5, HUGE, "legacy", *NONFINITE]
        for field in (
            "memory_guard",
            "admission",
            "agent_concurrency",
            "connection_pool",
            "circuit_breakers",
        )
    },
}


@pytest.mark.parametrize(
    ("field", "value", "status"),
    [
        (field, value, status)
        for cases, status in [(DOCTOR_VALID, "pass"), (DOCTOR_INVALID, "warn")]
        for field, values in cases.items()
        for value in values
    ],
)
def test_doctor_health_fields(read_health, field, value, status):
    payload = changed(field, value)
    check = read_health("doctor", payload)
    assert check["status"] == status
    if status == "warn":
        assert "health payload unavailable" in check["message"]
    else:
        assert (
            f"status={payload['status']}, {payload['requests_total']} reqs, "
            f"{payload['requests_errors']} errors"
        ) in check["message"]


@pytest.mark.parametrize(
    "value",
    [
        MISSING,
        None,
        False,
        [],
        [1],
        "legacy",
        1,
        HUGE,
        *NONFINITE,
        {},
        {"providers": None},
        {"providers": []},
        {"providers": {"anthropic": []}},
        {"providers": {"\ud800": {"state": "closed"}}},
    ],
)
def test_legacy_status_circuit_breaker_fallback(read_health, value):
    payload = changed("circuit_breakers", value)
    output = read_health("legacy", payload)
    assert "Providers: none configured" in output
    assert "Circuits:" not in output
    assert json.loads(read_health("legacy_raw", payload))["active_providers"] == []


def test_legacy_status_displays_configured_circuit(read_health):
    output = read_health(
        "legacy", changed("circuit_breakers", {"providers": {"anthropic": {"state": "open"}}})
    )
    assert "Providers: 1 active (anthropic)" in output
    assert "Circuits:        anthropic 🔴" in output


def reject_constant(value):
    raise ValueError(f"Non-JSON constant: {value}")


@pytest.mark.parametrize("value", NONFINITE)
@pytest.mark.parametrize(
    "field",
    [
        "uptime_seconds",
        "requests_total",
        "requests_errors",
        "compression_ratio_avg",
        "in_flight_requests",
        "canonical nested",
        "extra nested",
    ],
)
def test_legacy_raw_health_nonfinite(read_health, field, value):
    if field == "canonical nested":
        payload = changed("memory_guard", {"values": [0, {"value": value}, value]})
        expected = changed("memory_guard", {"values": [0, {"value": None}, None]})
    elif field == "extra nested":
        payload = CANONICAL | {"extra": [value, {"values": [value, 1]}]}
        expected = CANONICAL | {"extra": [None, {"values": [None, 1]}]}
    else:
        payload = changed(field, value)
        expected = changed(field, None)
    output = json.loads(read_health("legacy_raw", payload), parse_constant=reject_constant)
    assert output["proxy"] == expected


def test_legacy_raw_health_preserves_valid_values(read_health):
    payload = CANONICAL | {
        "requests_total": 0,
        "uptime_seconds": 0,
        "memory_guard": {"values": [0, 1.25, -2, HUGE, None, False, {"label": "café"}]},
        "extra": ["legacy text", {"label": "NaN, Infinity, -Infinity"}, [], {}],
    }
    output = json.loads(read_health("legacy_raw", payload), parse_constant=reject_constant)
    assert output["proxy"] == payload


@pytest.mark.parametrize("payload", [None, {}, [], "legacy"])
def test_legacy_raw_health_preserves_unavailable_response(read_health, payload):
    output = json.loads(read_health("legacy_raw", payload), parse_constant=reject_constant)
    assert output["proxy"] == ({} if payload == {} else None)
    assert output["active_providers"] == []


@pytest.mark.parametrize(
    "value",
    [*INVALID, 0, -1, 1.5, HUGE, "", "unknown", "OPEN", "0"],
)
def test_legacy_circuit_invalid_state(read_health, value):
    record = {} if value is MISSING else {"state": value}
    payload = changed("circuit_breakers", {"providers": {"bad": record}})
    output = read_health("legacy", payload)
    assert "Providers: none configured" in output
    assert "Circuits:" not in output
    raw = json.loads(read_health("legacy_raw", payload), parse_constant=reject_constant)
    assert raw["active_providers"] == []


@pytest.mark.parametrize("reader", ["legacy", "legacy_raw"])
@pytest.mark.parametrize("name", ["", "\ud800", pytest.param("\udc00", id="low-surrogate")])
def test_legacy_circuit_invalid_name(read_health, name, reader):
    payload = changed("circuit_breakers", {"providers": {name: {"state": "closed"}}})
    output = read_health(reader, payload)
    if reader == "legacy_raw":
        raw = json.loads(output, parse_constant=reject_constant)
        assert raw["active_providers"] == []
    else:
        assert "Providers: none configured" in output
        assert "Circuits:" not in output


def test_legacy_circuit_preserves_recognized_states(read_health):
    payload = changed(
        "circuit_breakers",
        {
            "providers": {
                "zeta": {"state": "open"},
                "alpha": {"state": "closed", "extra": [0, False]},
                "éclair": {"state": "half_open"},
            },
        },
    )
    output = read_health("legacy", payload)
    assert "Providers: 3 active (alpha, zeta, éclair)" in output
    assert "Circuits:        zeta 🔴 | alpha ✅ | éclair ✅" in output
    raw = json.loads(read_health("legacy_raw", payload), parse_constant=reject_constant)
    assert raw["proxy"] == payload
    assert raw["active_providers"] == ["alpha", "zeta", "éclair"]


def test_legacy_circuit_mixed_records(read_health):
    payload = changed(
        "circuit_breakers",
        {
            "providers": {
                "kept": {"state": "half_open"},
                "missing": {},
                "unknown": {"state": "unknown"},
                "container": {"state": []},
                "": {"state": "open"},
            },
        },
    )
    output = read_health("legacy", payload)
    assert "Providers: 1 active (kept)" in output
    assert "Circuits:        kept ✅\n" in output
    raw = json.loads(read_health("legacy_raw", payload), parse_constant=reject_constant)
    assert raw["active_providers"] == ["kept"]
    assert raw["proxy"] == payload


@pytest.mark.parametrize("status", [200, 503])
def test_doctor_names_each_problem(read_health, status):
    problems = [{"code": "a", "message": "One."}, {"code": "b", "message": "Two."}]
    found = read_health("doctor", CANONICAL, (status, json.dumps({"problems": problems}).encode()))
    assert [(check["status"], check["detail"]) for check in found] == [("warn", "a"), ("warn", "b")]
    assert found[0]["message"].endswith("One.")


@pytest.mark.parametrize("status", [200, 404, 503])
@pytest.mark.parametrize(
    "body",
    [
        *(b"", b"x", b"\xff", b"null", b"[]", b"{}", b"1", b"[" * 100_000),
        *(b'{"problems": %s}' % value for value in (b"null", b"1", b"[1]", b"[{}]", b"[]", b"{}")),
    ],
)
def test_doctor_accepts_a_proxy_without_this_answer(read_health, status, body):
    assert read_health("doctor", CANONICAL, (status, body)) == []
