# SPDX-License-Identifier: Apache-2.0
"""The default down alert measures reachability, not the reported status."""

from __future__ import annotations

import io
import json
import socket
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from unittest.mock import patch

import pytest

import tokenpak.alerts as alerts


@pytest.fixture
def default_rule(monkeypatch, tmp_path):
    monkeypatch.setattr(alerts, "load_config", lambda: {"enabled": True, "rules": []})
    monkeypatch.setattr(alerts, "_get_state_path", lambda: tmp_path / "alert_state.json")
    monkeypatch.setattr(alerts, "_get_proxy_stats", lambda: {"requests": 100, "errors": 0})
    monkeypatch.setattr(
        alerts, "_get_proxy_cache_stats", lambda: {"cache_hits": 100, "cache_misses": 0}
    )
    return next(rule for rule in alerts._get_default_rules() if rule.name == "proxy_down")


@pytest.mark.parametrize("caller", ["evaluate_rule", "check_alerts"])
@pytest.mark.parametrize(
    "body,expected",
    [
        pytest.param(b'{"status":"ok"}', False, id="ok"),
        pytest.param(b'{"status":"degraded"}', False, id="degraded"),
        pytest.param(b'{"status":"shutting_down"}', False, id="shutting_down"),
        pytest.param(b'{"status":"other"}', False, id="other-status"),
        pytest.param(b'{"version":"1"}', False, id="missing-status"),
        pytest.param(b"{}", False, id="empty-object"),
        pytest.param(b'{"status":null}', False, id="null-status"),
        pytest.param(b'{"status":false}', False, id="boolean-status"),
        pytest.param(b'{"status":-1.5}', False, id="number-status"),
        pytest.param(b'{"status":[]}', False, id="list-status"),
        pytest.param(b'{"status":{}}', False, id="object-status"),
        pytest.param(b'{"status":"\\ud800"}', False, id="surrogate-status"),
        pytest.param(None, True, id="timeout-no-answer"),
        pytest.param(b"not json", True, id="invalid-json"),
        pytest.param(b"[]", True, id="array-body"),
        pytest.param(b"null", True, id="null-body"),
        pytest.param(b'"ok"', True, id="string-body"),
        pytest.param(b"1", True, id="number-body"),
        pytest.param(b"true", True, id="boolean-body"),
        pytest.param(b"", True, id="empty-body"),
        pytest.param(b"\xff", True, id="invalid-utf8"),
        pytest.param(b"9" * 5000, True, id="oversized-integer"),
        pytest.param(b"[" * 100_000 + b"]" * 100_000, True, id="deep-array"),
        pytest.param(b'{"x":' * 100_000 + b"0" + b"}" * 100_000, True, id="deep-object"),
    ],
)
def test_default_proxy_down_states(default_rule, monkeypatch, caller, body, expected):
    with patch("urllib.request.urlopen") as urlopen:
        if body is None:
            urlopen.side_effect = TimeoutError("health timed out")
        else:
            urlopen.return_value = io.BytesIO(body)
        health = alerts._get_proxy_health()
    if expected:
        assert health == {}
    else:
        assert health == json.loads(body)

    if caller == "evaluate_rule":
        assert alerts.evaluate_rule(default_rule, {}, health) == (expected, None)
    else:
        monkeypatch.setattr(alerts, "_get_proxy_health", lambda: health)
        fired = alerts.check_alerts()
        assert [rule.name for rule, _ in fired] == (["proxy_down"] if expected else [])


def test_refused_health_fires(default_rule, monkeypatch):
    # Reserve a port without listening so another process cannot claim it.
    with socket.socket() as closed_port:
        closed_port.bind(("127.0.0.1", 0))
        monkeypatch.setenv("TOKENPAK_PORT", str(closed_port.getsockname()[1]))
        health = alerts._get_proxy_health()
        assert health == {}
        assert alerts.evaluate_rule(default_rule, {}, health) == (True, None)
        assert [rule.name for rule, _ in alerts.check_alerts()] == ["proxy_down"]


@pytest.mark.parametrize(
    "status,body,expected",
    [
        pytest.param(503, b'{"status":"ok"}', True, id="http-503"),
        pytest.param(200, b"not json", True, id="invalid-json"),
        pytest.param(200, b"[]", True, id="non-object"),
        pytest.param(200, b"{}", False, id="empty-object"),
    ],
)
def test_http_health_result(default_rule, monkeypatch, status, body, expected):
    class _Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            assert self.path == "/health"
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    with HTTPServer(("127.0.0.1", 0), _Handler) as server:
        monkeypatch.setenv("TOKENPAK_PORT", str(server.server_port))
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            health = alerts._get_proxy_health()
            assert health == {}
            assert alerts.evaluate_rule(default_rule, {}, health) == (expected, None)
            assert [rule.name for rule, _ in alerts.check_alerts()] == (
                ["proxy_down"] if expected else []
            )
        finally:
            server.shutdown()
            thread.join(timeout=5)
        assert not thread.is_alive()


def test_configured_health_condition_keeps_its_meaning(monkeypatch, tmp_path):
    config = tmp_path / "config.yaml"
    config.write_text(
        "alerts:\n"
        "  enabled: true\n"
        "  rules:\n"
        "    - name: proxy_down\n"
        "      condition: health != 'ok'\n"
        "      message: Proxy health changed\n"
        "      cooldown_minutes: 5\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(alerts, "_get_config_path", lambda: config)
    monkeypatch.setattr(alerts, "_get_state_path", lambda: tmp_path / "alert_state.json")
    monkeypatch.setattr(alerts, "_get_proxy_stats", lambda: {})
    with patch("urllib.request.urlopen", return_value=io.BytesIO(b'{"status":"degraded"}')):
        fired = alerts.check_alerts()
    assert [(rule.name, rule.condition) for rule, _ in fired] == [("proxy_down", "health != 'ok'")]


@pytest.mark.parametrize(
    "body,exit_code",
    [
        (b'{"status":"degraded"}', 0),
        (b'{"status":"shutting_down"}', 0),
        (b"{}", 0),
        (b"not json", 1),
    ],
)
def test_cli_uses_default_reachability(default_rule, body, exit_code, capsys):
    from tokenpak._cli_core import cmd_check_alerts

    with patch("urllib.request.urlopen", return_value=io.BytesIO(body)):
        with pytest.raises(SystemExit) as result:
            cmd_check_alerts(None)
    assert result.value.code == exit_code
    output = capsys.readouterr().out
    assert (default_rule.message in output) == bool(exit_code)
