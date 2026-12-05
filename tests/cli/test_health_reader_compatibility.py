"""Legacy status and menu consumers use synthetic responses only."""

import io
import json
import urllib.error
from argparse import Namespace
from unittest.mock import Mock

import pytest

from tokenpak import _cli_core
from tokenpak.cli.commands import doctor, menu_status, status


@pytest.fixture
def response(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("TOKENPAK_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("TOKENPAK_PORT", "8766")
    monkeypatch.setattr("subprocess.run", Mock(side_effect=AssertionError("no service actions")))
    monkeypatch.setattr("subprocess.Popen", Mock(side_effect=AssertionError("no service actions")))
    monkeypatch.setattr(
        "tokenpak.telemetry.query_dsl.get_savings_report", Mock(side_effect=OSError("synthetic"))
    )
    monkeypatch.setattr(
        "tokenpak.telemetry.budget.BudgetTracker", Mock(side_effect=OSError("synthetic"))
    )
    errors = []

    def install(code=200, payload=None, raw=None, failure=None):
        if payload is None:
            payload = {"status": "unhealthy" if code == 503 else "ok", "version": "1.0.0"}

        def urlopen(url, **kwargs):
            if failure:
                raise failure
            body = raw if raw is not None else json.dumps(payload).encode()
            stream = io.BytesIO(body)
            stream.status = code
            if code != 200:
                error = urllib.error.HTTPError(url, code, "synthetic", {}, stream)
                errors.append(error)  # Hold it alive so closure cannot depend on GC.
                raise error
            return stream

        monkeypatch.setattr("urllib.request.urlopen", urlopen)

    yield install, errors


@pytest.mark.parametrize(
    "state", ["ok", "degraded", "shutting_down", "unknown", "pressure", "absent", "timeout"]
)
@pytest.mark.parametrize("mode", ["raw", "fallback"])
def test_legacy_dispatch_keeps_health_responder_live(response, monkeypatch, capsys, state, mode):
    install, errors = response
    payload = {
        "status": "unhealthy" if state == "pressure" else state,
        "version": "1.0.0",
        "in_flight_requests": 2,
    }
    install(
        503 if state == "pressure" else 200,
        payload,
        failure=urllib.error.URLError("refused")
        if state == "absent"
        else TimeoutError()
        if state == "timeout"
        else None,
    )
    monkeypatch.setattr(status, "run", Mock(side_effect=RuntimeError("synthetic fallback")))
    _cli_core.cmd_status(
        Namespace(raw=mode == "raw", output="raw" if mode == "raw" else "normal", minimal=False)
    )
    output = capsys.readouterr().out
    if mode == "raw":
        proxy = json.loads(output)["proxy"]
        if state in ("absent", "timeout"):
            assert proxy is None
        else:
            assert proxy == (dict(payload, is_degraded=True) if state == "pressure" else payload)
    else:
        assert ("Proxy: not reachable" in output) is (state in ("absent", "timeout"))
        assert ("Proxy: running" in output) is (state not in ("absent", "timeout"))
    assert all(error.closed for error in errors)


@pytest.mark.parametrize(
    "raw",
    [
        b"",
        b"\xef\xbb\xbf",
        b"{",
        b"\xff",
        b"null",
        b"[]",
        b"true",
        b"0",
        b"NaN",
        b"Infinity",
        b'"unknown"',
        b"{}",
    ],
)
@pytest.mark.parametrize("code", [200, 503])
def test_legacy_body_shapes(response, capsys, raw, code):
    install, errors = response
    install(code, raw=raw)
    _cli_core.cmd_status(Namespace(raw=True, output="raw"))
    payload = json.loads(capsys.readouterr().out)["proxy"]
    assert payload == (
        {"status": "unhealthy", "is_degraded": True}
        if code == 503
        else {}
        if raw == b"{}"
        else None
    )
    assert all(error.closed for error in errors)


@pytest.mark.parametrize(
    "value",
    [
        None,
        [],
        {},
        True,
        False,
        0,
        -1,
        1.5,
        float("nan"),
        float("inf"),
        10**400,
        "0",
        "unknown",
        "\ud800",
    ],
)
def test_legacy_pressure_fields_through_rendered_raw_response(response, capsys, value):
    install, _ = response
    install(503, {"status": value, "is_degraded": value})
    _cli_core.cmd_status(Namespace(raw=True, output="raw"))
    rendered = capsys.readouterr().out
    rendered.encode("utf-8")
    assert json.loads(rendered)["proxy"] == {"status": "unhealthy", "is_degraded": True}


@pytest.mark.parametrize("code", [400, 401, 404, 429, 500, 502, 503])
@pytest.mark.parametrize("path", ["/health", "/stats", "/cache-stats", "/healthier"])
def test_legacy_http_boundary(response, code, path):
    install, errors = response
    install(code)
    payload = _cli_core._proxy_get(path)
    assert (payload is not None) is (code == 503 and path == "/health")
    if code == 503 and path == "/health":
        assert all(error.closed for error in errors)


def test_legacy_body_reset_retains_live_response(monkeypatch, capsys):
    class BrokenBody(io.BytesIO):
        def read(self, *args):
            raise OSError("synthetic body reset")

    errors = []

    def urlopen(url, **kwargs):
        error = urllib.error.HTTPError(url, 503, "synthetic", {}, BrokenBody())
        errors.append(error)
        raise error

    monkeypatch.setattr("urllib.request.urlopen", urlopen)
    _cli_core.cmd_status(Namespace(raw=True, output="raw"))
    assert json.loads(capsys.readouterr().out)["proxy"] == {
        "status": "unhealthy",
        "is_degraded": True,
    }
    assert all(error.closed for error in errors)


@pytest.mark.parametrize(
    "state,expected",
    [
        ("ok", "running"),
        ("degraded", "running"),
        ("shutting_down", "running"),
        ("unknown", "running"),
        ("pressure", "unknown"),
        ("absent", "stopped"),
        ("timeout", "starting"),
    ],
)
def test_menu_and_doctor_preserve_state_without_absence_inference(
    response, monkeypatch, state, expected
):
    install, _ = response
    install(
        503 if state == "pressure" else 200,
        {"status": state, "in_flight_requests": 2},
        failure=urllib.error.URLError("refused")
        if state == "absent"
        else TimeoutError()
        if state == "timeout"
        else None,
    )
    cache = menu_status.StatusCache()
    monkeypatch.setattr(menu_status, "_CACHE", cache)
    assert cache.snapshot().state == expected
    assert doctor._proxy_state() == expected
