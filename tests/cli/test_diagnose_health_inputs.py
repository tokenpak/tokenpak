# SPDX-License-Identifier: Apache-2.0
"""Exercise Diagnose with synthetic HTTP and TCP results."""

import io
import json
import socket
import urllib.request
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from tokenpak import _cli_core
from tokenpak.cli import cli_diagnose

MISSING = object()
LARGE = 10**400


@pytest.fixture
def diagnose(monkeypatch, capsys):
    other_check = cli_diagnose.DiagResult("other", cli_diagnose.OK, "Other check")
    for name in ("_check_config", "_check_vault_index", "_check_cache", "_check_permissions"):
        monkeypatch.setattr(cli_diagnose, name, Mock(return_value=other_check))
    monkeypatch.setattr(cli_diagnose, "_check_disk_space", Mock(return_value=[]))
    monkeypatch.setenv("TOKENPAK_PORT", "8766")

    def run(wire, *, tcp_result=1, json_output=True):
        urlopen = Mock(side_effect=OSError("health unavailable"))
        if wire is not None:
            urlopen = Mock(return_value=io.BytesIO(wire))
        tcp = Mock()
        tcp.return_value.connect_ex.return_value = tcp_result
        monkeypatch.setattr(urllib.request, "urlopen", urlopen)
        monkeypatch.setattr(socket, "socket", tcp)
        _cli_core.cmd_diagnose(SimpleNamespace(json_output=json_output, verbose=False))
        urlopen.assert_called_once_with("http://127.0.0.1:8766/health", timeout=2)
        output = capsys.readouterr().out
        if json_output:
            output = next(
                check for check in json.loads(output)["checks"] if check["check"] == "proxy"
            )
        return output, tcp

    return run


@pytest.mark.parametrize(
    ("value", "seconds", "suffix"),
    [
        (3661, 3661, ", up 1h 1m"),
        (0, 0, ", up 0h 0m"),
        (3660.9, 3660.9, ", up 1h 1m"),
        ("3661", "3661", ", up 1h 1m"),
        (True, True, ", up 0h 0m"),
        (-1, -1, ", up -1h 59m"),
        (LARGE, LARGE, f", up {LARGE // 3600}h {(LARGE % 3600) // 60}m"),
        *[
            (value, None, "")
            for value in (
                MISSING,
                None,
                "bad",
                "1.5",
                "\ud800",
                [],
                [1],
                {},
                {"x": 1},
                float("nan"),
                float("inf"),
                -float("inf"),
            )
        ],
    ],
)
def test_reachable_health_preserves_uptime_contract(diagnose, value, seconds, suffix):
    health = {"status": "degraded", "requests_total": 0}
    if value is not MISSING:
        health["uptime_seconds"] = value
    wire = json.dumps(health).encode()
    proxy, tcp = diagnose(wire)
    tcp.assert_not_called()
    message = f"Proxy: Listening on 127.0.0.1:8766 (status=degraded, 0 requests{suffix})"
    assert proxy["severity"] == "ok"
    assert proxy["message"] == message
    assert {
        key: proxy[key] for key in ("port", "running", "status", "requests_total", "uptime_seconds")
    } == {
        "port": 8766,
        "running": True,
        "status": "degraded",
        "requests_total": 0,
        "uptime_seconds": seconds,
    }
    output, tcp = diagnose(wire, json_output=False)
    tcp.assert_not_called()
    assert message in output


@pytest.mark.parametrize("field", ["status", "requests_total"])
@pytest.mark.parametrize(
    "value",
    [MISSING, None, "legacy", "unknown", "\ud800", [], {}, True, -1, 1.5, LARGE, float("inf")],
)
def test_other_health_fields_keep_existing_pass_through(diagnose, field, value):
    health = {"uptime_seconds": 0}
    if value is not MISSING:
        health[field] = value
    proxy, tcp = diagnose(json.dumps(health).encode())
    tcp.assert_not_called()
    assert proxy["running"] is True
    assert proxy["status"] == health.get("status", "unknown")
    assert proxy["requests_total"] == health.get("requests_total")
    assert proxy["message"].endswith(", up 0h 0m)")


@pytest.mark.parametrize(
    "wire",
    [
        None,
        b"",
        b"\xff",
        b"{",
        b"[]",
        b"null",
        b'"legacy"',
        b"1",
        b"true",
        b'{"uptime_seconds":' + b"9" * 5000 + b"}",
        b"[" * 100_000 + b"]" * 100_000,
    ],
    ids=[
        "absent",
        "empty",
        "invalid-utf8",
        "invalid-json",
        "list",
        "null",
        "string",
        "numeric",
        "bool",
        "integer-limit",
        "nested",
    ],
)
@pytest.mark.parametrize("tcp_result", [0, 1])
def test_unavailable_health_uses_tcp(diagnose, wire, tcp_result):
    proxy, tcp = diagnose(wire, tcp_result=tcp_result)
    tcp.assert_called_once_with(socket.AF_INET, socket.SOCK_STREAM)
    tcp.return_value.connect_ex.assert_called_once_with(("127.0.0.1", 8766))
    assert proxy["port"] == 8766
    assert proxy["running"] is (tcp_result == 0)
    assert "uptime_seconds" not in proxy
    assert proxy["severity"] == ("ok" if tcp_result == 0 else "warning")
