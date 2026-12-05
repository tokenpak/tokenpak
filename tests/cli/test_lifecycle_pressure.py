"""Synthetic HTTP responses exercise lifecycle callers without service actions."""

from __future__ import annotations

import io
import json
import sys
import urllib.error
from argparse import Namespace
from types import SimpleNamespace

import pytest

from tokenpak.cli.commands import home_migrate, status, update_apply
from tokenpak.cli.exit_codes import EXIT_BUSY, EXIT_OK
from tokenpak.core.runtime import lifecycle, update_pending


@pytest.fixture
def responses(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.setenv("TOKENPAK_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("TOKENPAK_PORT", "8766")
    monkeypatch.setattr(lifecycle, "read_pid", lambda: (4242, "synthetic.pid"))
    monkeypatch.setattr(lifecycle, "pid_alive", lambda pid: True)
    monkeypatch.setattr(lifecycle, "port_in_use", lambda port: True)
    monkeypatch.setattr(lifecycle, "_client_routed", lambda port: True)
    monkeypatch.setattr(update_apply, "_watched_ports", lambda port: [port])
    monkeypatch.setattr(update_apply, "PROBE_INTERVAL_SECONDS", 0)
    monkeypatch.setattr(update_apply, "_units_loaded", lambda units: False)
    monkeypatch.setattr(update_pending, "_loaded_version", lambda: "1.0.0")
    monkeypatch.setattr(update_pending, "_disk_version", lambda: "2.0.0")
    monkeypatch.setattr(home_migrate, "_open_by_others", lambda roots: [])
    monkeypatch.setattr(home_migrate, "_locked_targets", lambda canonical, errors=None: [])
    monkeypatch.setattr(status, "_calculate_fleet_savings", lambda **kw: {"error": "db_not_found"})
    monkeypatch.setattr(status, "_query_tip_cache_attribution", lambda **kw: {})
    monkeypatch.setattr(status, "_session_economics_json", lambda base: None)
    monkeypatch.setattr(status, "_print_session_economics_line", lambda base: None)
    opened = []

    def install(code=200, payload=None, *, raw=None, clients=0, failure=None):
        if payload is None:
            payload = {
                "status": "unhealthy" if code == 503 else "ok",
                "is_degraded": code == 503,
                "pid": 4242,
                "version": "1.0.0",
                "requests_total": 7,
                "in_flight_requests": 0,
                "uptime_seconds": 10,
            }
        monkeypatch.setattr(update_apply, "established_connections", lambda port: clients)

        def urlopen(url, timeout=5):
            assert isinstance(url, str), "unexpected request outside synthetic health probes"
            if not url.endswith("/health") and "/health?" not in url:
                raise urllib.error.URLError("synthetic unavailable endpoint")
            if failure:
                raise failure
            stream = io.BytesIO(raw if raw is not None else json.dumps(payload).encode())
            opened.append(stream)
            if code != 200:
                raise urllib.error.HTTPError(url, code, "synthetic", {}, stream)
            return stream

        monkeypatch.setattr("urllib.request.urlopen", urlopen)
        return payload

    yield install
    assert all(stream.closed for stream in opened)


@pytest.mark.parametrize("state", ["ok", "degraded", "shutting_down", "pressure", "absent"])
@pytest.mark.parametrize("activity", ["idle", "client", "request"])
@pytest.mark.parametrize(
    "caller", ["busy_reason", "idle_gate", "migration", "migration_now", "update"]
)
def test_busy_gates_through_production_callers(responses, tmp_path, state, activity, caller):
    payload = {
        "status": "unhealthy" if state == "pressure" else state,
        "is_degraded": state in ("degraded", "pressure"),
        "pid": 4242,
        "version": "1.0.0",
        "requests_total": 7,
        "in_flight_requests": int(activity == "request"),
    }
    responses(
        503 if state == "pressure" else 200,
        payload,
        clients=int(activity == "client"),
        failure=urllib.error.URLError("refused") if state == "absent" else None,
    )
    expected_busy = state != "absent" and activity != "idle"
    # Both public busy probes, update's dry-run command, and migration's
    # production gate use the real lifecycle health reader.
    if caller == "busy_reason":
        assert bool(update_apply.busy_reason()) is expected_busy
        return
    if caller == "idle_gate":
        reason, observation = update_apply.idle_gate()
        assert bool(reason) is expected_busy
        assert observation["up"] is (state != "absent")
        return
    if caller.startswith("migration"):
        assert (
            bool(
                home_migrate.busy_reasons(
                    tmp_path / "old", tmp_path / "new", wait=caller == "migration"
                )
            )
            is expected_busy
        )
        return
    # Force an installed update even when transport absence prevents discovery.
    marker = update_pending.marker_path()
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.write_text(
        json.dumps({"schema": update_pending.MARKER_SCHEMA, "release": {"oss": "2.0.0"}})
    )
    assert update_apply.run(Namespace(apply_check=True)) == (
        EXIT_BUSY if expected_busy else EXIT_OK
    )


@pytest.mark.parametrize("code", [200, 503])
def test_snapshot_start_and_version_callers(responses, code):
    responses(code)
    snap = lifecycle.snapshot()
    assert snap.running and snap.health_ok and snap.owned
    assert snap.health_payload["status"] == ("unhealthy" if code == 503 else "ok")
    proc = SimpleNamespace(pid=4242, poll=lambda: None)
    started = lifecycle.await_start(proc, 8766, timeout=0.01)
    assert started.running and started.owned
    assert started.reasons == []
    assert update_pending.detect().running == "1.0.0"
    assert update_apply._wait_for_version("2.0.0") == "1.0.0"


@pytest.mark.parametrize("code", [200, 503])
@pytest.mark.parametrize("mode", ["default", "json", "full", "minimal", "raw"])
def test_status_modes_keep_responder_live(responses, capsys, code, mode):
    responses(code)
    if mode in ("default", "json"):
        status.run(as_json=mode == "json", no_meme=True)
    else:
        status.run_full(minimal=mode == "minimal", raw=mode == "raw")
    output = capsys.readouterr().out
    assert "unreachable" not in output.lower()
    assert "not running" not in output.lower()
    if mode == "json":
        proxy = json.loads(output)["proxy"]
        assert proxy["reachable"] is True
        assert proxy["health"]["status"] == ("unhealthy" if code == 503 else "ok")
    elif mode == "raw":
        assert json.loads(output)["health"]["status"] == ("unhealthy" if code == 503 else "ok")
    elif code == 503:
        assert "degraded" in output.lower()
        if mode == "full":
            assert "unhealthy (proxy is responding)" in output
            assert "Proxy running (degraded)" in output
            assert "— unhealthy" in output


@pytest.mark.parametrize(
    "raw",
    [
        b"",
        b"\xef\xbb\xbf",
        b"{",
        b"\xff",
        b"null",
        b"[]",
        b"1",
        b"true",
        b'"unknown"',
        b"NaN",
        b"Infinity",
        b"{}",
    ],
)
def test_503_body_cannot_erase_liveness(responses, raw):
    responses(503, raw=raw, clients=1)
    live, payload = lifecycle.probe_health(8766)
    assert live and payload == {"status": "unhealthy", "is_degraded": True}
    assert status._fetch("http://127.0.0.1:8766/health") == payload
    assert update_apply.busy_reason() == "1 client is connected to TokenPak"


@pytest.mark.parametrize(
    "value",
    [
        None,
        [],
        {},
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
def test_http_status_controls_degradation(responses, capsys, value):
    responses(503, {"status": value, "is_degraded": value})
    status.run_full(minimal=True)
    assert "DEGRADED" in capsys.readouterr().out
    live, payload = lifecycle.probe_health(8766)
    assert live and payload == {"status": "unhealthy", "is_degraded": True}


@pytest.mark.parametrize("code", [400, 401, 404, 429, 500, 502])
def test_other_http_failures_preserve_absence(responses, code):
    responses(code)
    assert lifecycle.probe_health(8766) == (False, {})
    assert status._fetch("http://127.0.0.1:8766/health") is None
    assert update_apply.busy_reason() is None


@pytest.mark.parametrize(
    "error", [urllib.error.URLError("refused"), TimeoutError(), OSError("reset")]
)
def test_transport_failures_preserve_absence(responses, capsys, error):
    responses(failure=error)
    assert lifecycle.probe_health(8766) == (False, {})
    assert not lifecycle.snapshot().running
    assert update_apply.busy_reason() is None
    with pytest.raises(SystemExit) as exited:
        status.run_full()
    assert exited.value.code == 1
    assert "unreachable" in capsys.readouterr().out


def test_non_health_503_is_still_unavailable(monkeypatch):
    streams = []

    def urlopen(url, timeout):
        stream = io.BytesIO(b'{"status":"unhealthy"}')
        streams.append(stream)
        raise urllib.error.HTTPError(url, 503, "busy", {}, stream)

    monkeypatch.setattr("urllib.request.urlopen", urlopen)
    for path in ("/stats", "/stats/session", "/healthier", "/v1/messages/session-economics"):
        assert status._fetch("http://127.0.0.1:8766" + path) is None
    assert all(stream.closed for stream in streams)


# Every health field read by run_full, including the optional nested snapshot.
# The HTTP transport remains synthetic; session/degradation endpoints are absent.
_MISSING_HEALTH = object()
_HEALTH_SHAPES = [
    ("missing", _MISSING_HEALTH),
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
    ("text-zero", "0"),
    ("text-minus-zero", "-0"),
    ("text-space-zero", " 0 "),
    ("unknown", "unknown"),
    ("empty-text", ""),
    ("surrogate", "\ud800"),
    ("foreign", object()),
]
_CONCURRENCY_HEALTH = {
    "enabled": True,
    "effective_cap": 2,
    "max_parallel_subagents": 2,
    "in_flight": 0,
    "queued": 0,
    "rejected_queue_full": 0,
    "rejected_wait_timeout": 0,
    "degraded_serial": False,
}


@pytest.mark.parametrize("mode", ["full", "minimal"])
@pytest.mark.parametrize(
    "field",
    ["status", "uptime_seconds", "is_degraded", "compression_ratio_avg", "agent_concurrency"],
)
@pytest.mark.parametrize("shape,value", _HEALTH_SHAPES, ids=[s for s, _ in _HEALTH_SHAPES])
def test_http200_health_shapes(responses, monkeypatch, capsys, mode, field, shape, value):
    payload = {"status": "ok", "uptime_seconds": 60, "is_degraded": False}
    if value is not _MISSING_HEALTH:
        payload[field] = value
    else:
        payload.pop(field, None)
    if shape == "foreign":
        # Non-JSON objects cannot arrive over HTTP, but test the parser boundary
        # as well without teaching the synthetic transport to serialize them.
        monkeypatch.setattr(
            status, "_fetch", lambda url: payload if url.endswith("/health") else None
        )
    else:
        responses(200, payload)
    monkeypatch.setattr(status, "_print_session_economics_block", lambda base: None)
    status.run_full(minimal=mode == "minimal")
    output = capsys.readouterr().out
    degraded = field == "is_degraded" and shape == "true"
    if mode == "minimal":
        mark = "⚠️ DEGRADED" if degraded else "? Health unknown" if field == "status" else "● Active"
        assert output == f"{mark} | unknown req | n/a\n"
        return
    proxy_line = next(line for line in output.splitlines() if "port 8766" in line)
    assert proxy_line == (
        f"{'⚠️  Proxy health':<28}port 8766 — unknown"
        if field == "status"
        else f"{'✅  Proxy running':<28}port 8766 — ok"
    )
    uptime = "1m"
    if field == "uptime_seconds":
        uptime = {
            "zero": "0m",
            "positive": "0m",
            "float-zero": "0m",
            "whole-float": "0m",
            "fraction": "0m",
            "huge": f"{10**400 // 3600}h {(10**400 % 3600) // 60}m",
        }.get(shape, "unknown")
    assert f"{'✅  Uptime':<28}{uptime}\n" in output
    ratio = {
        "zero": "  (ratio 0.000)",
        "positive": "  (ratio 1.000)",
        "float-zero": "  (ratio 0.000)",
        "whole-float": "  (ratio 1.000)",
    }.get(shape, "")
    assert (
        f"{'Avg Compression:':<28}unknown{ratio if field == 'compression_ratio_avg' else ''}\n"
        in output
    )
    assert "Agent concurrency" not in output
    assert ("Running degraded" in output) is degraded
    output.encode("utf-8")


@pytest.mark.parametrize("field", list(_CONCURRENCY_HEALTH))
@pytest.mark.parametrize("shape,value", _HEALTH_SHAPES, ids=[s for s, _ in _HEALTH_SHAPES])
def test_http200_concurrency_shapes(responses, monkeypatch, capsys, field, shape, value):
    concurrency = dict(_CONCURRENCY_HEALTH)
    if value is _MISSING_HEALTH:
        concurrency.pop(field)
    else:
        concurrency[field] = value
    payload = {"status": "ok", "agent_concurrency": concurrency}
    if shape == "foreign":
        monkeypatch.setattr(
            status, "_fetch", lambda url: payload if url.endswith("/health") else None
        )
    else:
        responses(200, payload)
    monkeypatch.setattr(status, "_print_session_economics_block", lambda base: None)
    status.run_full()
    output = capsys.readouterr().out
    if field == "enabled":
        accepted = shape == "true"
    elif field == "degraded_serial":
        accepted = shape in ("missing", "false", "true")
    elif field in ("effective_cap", "max_parallel_subagents"):
        accepted = shape in ("positive", "huge")
    else:
        accepted = shape in ("missing", "zero", "positive", "huge")
    lines = [line for line in output.splitlines() if "Agent concurrency" in line]
    if not accepted:
        assert lines == []
    else:
        cap = concurrency["effective_cap"]
        configured = concurrency["max_parallel_subagents"]
        cap_label = (
            str(cap) if cap == configured else f"{cap} (serial — degraded, configured {configured})"
        )
        busy = concurrency.get("rejected_queue_full", 0) + concurrency.get(
            "rejected_wait_timeout", 0
        )
        label = ("⚠️ " if concurrency.get("degraded_serial") else "✅ ") + " Agent concurrency"
        assert lines == [
            f"{label:<28}cap {cap_label} — {concurrency.get('in_flight', 0)} in flight, "
            f"{concurrency.get('queued', 0)} queued, {busy} busy/refused"
        ]
    output.encode("utf-8")


@pytest.mark.parametrize("health_status", ["ok", "degraded", "shutting_down", "unhealthy"])
@pytest.mark.parametrize("uptime", [0, -0.0, 59.9, 60, 3661.5, sys.float_info.max, 10**400])
def test_http200_valid_status_and_uptime(responses, monkeypatch, capsys, health_status, uptime):
    responses(200, {"status": health_status, "uptime_seconds": uptime})
    monkeypatch.setattr(status, "_print_session_economics_block", lambda base: None)
    status.run_full()
    output = capsys.readouterr().out
    seconds = int(uptime)
    hours, minutes = seconds // 3600, seconds % 3600 // 60
    expected = f"{hours}h {minutes}m" if hours else f"{minutes}m"
    assert f"{'✅  Uptime':<28}{expected}\n" in output
    assert f"— {health_status}\n" in output


@pytest.mark.parametrize("ratio", [0, -0.0, 0.5, 1, 1.5, sys.float_info.max])
@pytest.mark.parametrize("serial", [False, True])
def test_http200_ratio_boundaries_and_valid_concurrency(
    responses, monkeypatch, capsys, ratio, serial
):
    concurrency = dict(
        _CONCURRENCY_HEALTH,
        effective_cap=1 if serial else 2,
        degraded_serial=serial,
        in_flight=1,
        queued=3,
        rejected_queue_full=4,
        rejected_wait_timeout=5,
    )
    responses(
        200, {"status": "ok", "compression_ratio_avg": ratio, "agent_concurrency": concurrency}
    )
    monkeypatch.setattr(status, "_print_session_economics_block", lambda base: None)
    status.run_full()
    output = capsys.readouterr().out
    suffix = f"  (ratio {ratio:.3f})" if ratio <= 1 else ""
    assert f"{'Avg Compression:':<28}unknown{suffix}\n" in output
    cap = "1 (serial — degraded, configured 2)" if serial else "2"
    label = ("⚠️ " if serial else "✅ ") + " Agent concurrency"
    assert f"{label:<28}cap {cap} — 1 in flight, 3 queued, 9 busy/refused\n" in output


@pytest.mark.parametrize(
    "raw",
    [
        b"",
        b"\xef\xbb\xbf",
        b"{",
        b"\xff",
        b"null",
        b"[]",
        b"1",
        b"true",
        b'"unknown"',
        b"NaN",
        b"Infinity",
    ],
)
@pytest.mark.parametrize("mode", ["full", "minimal", "raw"])
def test_http200_malformed_body_fallback(responses, capsys, raw, mode):
    responses(200, raw=raw)
    with pytest.raises(SystemExit) as exited:
        status.run_full(minimal=mode == "minimal", raw=mode == "raw")
    assert exited.value.code == 1
    assert capsys.readouterr().out == (
        "⛔️  TokenPak proxy unreachable at http://127.0.0.1:8766\n"
        "    What happened:  The proxy is not running or crashed.\n"
        "    Why:            Connection refused on port 8766.\n"
        "    What to do:     Run `tokenpak serve` to start it, or\n"
        "                    `tokenpak doctor` to diagnose the issue.\n"
    )


@pytest.mark.parametrize(
    "payload",
    [
        {},
        {"status": "ok"},
        {"status": "ok", "agent_concurrency": {"enabled": False}},
        {
            "status": "ok",
            "agent_concurrency": {"enabled": True, "effective_cap": 1, "max_parallel_subagents": 2},
        },
    ],
)
def test_http200_legacy_defaults_and_raw(responses, monkeypatch, capsys, payload):
    responses(200, payload)
    monkeypatch.setattr(status, "_print_session_economics_block", lambda base: None)
    status.run_full(raw=True)
    assert json.loads(capsys.readouterr().out) == {
        "health": payload,
        "session": None,
        "degradation": None,
    }
    status.run_full()
    output = capsys.readouterr().out
    assert f"{'✅  Uptime':<28}unknown\n" in output
    if payload.get("agent_concurrency", {}).get("enabled"):
        assert (
            "cap 1 (serial — degraded, configured 2) — 0 in flight, 0 queued, 0 busy/refused"
            in output
        )
    else:
        assert "Agent concurrency" not in output


@pytest.mark.parametrize("code", [200, 503])
@pytest.mark.parametrize("command", ["start", "setup"])
def test_start_and_setup_do_not_spawn_existing_proxy(responses, monkeypatch, capsys, code, command):
    from tokenpak import _cli_core
    from tokenpak.core import config_loader
    from tokenpak.core.config_validator import ConfigValidator

    responses(code)
    monkeypatch.setattr(config_loader, "load_config", lambda: {})
    monkeypatch.setattr(config_loader, "config_load_error", lambda: None)
    monkeypatch.setattr(ConfigValidator, "validate", lambda self, config: [])

    def no_spawn(*args, **kwargs):
        pytest.fail("an already responding proxy must not be started again")

    monkeypatch.setattr("subprocess.Popen", no_spawn)
    if command == "start":
        assert _cli_core.cmd_start(Namespace(port=8766)) == EXIT_OK
    else:
        assert (
            _cli_core.cmd_setup(Namespace(profile="balanced", yes=True, port=8766, start=True))
            == EXIT_OK
        )
    assert "already running" in capsys.readouterr().out


@pytest.mark.parametrize("code", [200, 503])
def test_home_apply_refuses_connected_client(responses, monkeypatch, tmp_path, capsys, code):
    responses(code, clients=1)
    monkeypatch.delenv("TOKENPAK_HOME")
    legacy = tmp_path / ".tokenpak"
    legacy.mkdir()
    (legacy / "requests.jsonl").write_text('{"id":"preserved"}\n')
    assert home_migrate.run(Namespace(apply=True, as_json=True)) == EXIT_BUSY
    assert "client is connected" in capsys.readouterr().err
    assert (legacy / "requests.jsonl").read_text() == '{"id":"preserved"}\n'
    assert not (tmp_path / ".tpk").exists()


def test_503_read_failure_still_live_and_closed(monkeypatch):
    streams = []
    errors = []

    class BrokenBody(io.BytesIO):
        def read(self, *args):
            raise OSError("synthetic body reset after headers")

    def urlopen(url, timeout):
        stream = BrokenBody()
        streams.append(stream)
        error = urllib.error.HTTPError(url, 503, "unhealthy", {}, stream)
        errors.append(error)  # Keep it alive: closure must not depend on GC.
        raise error

    monkeypatch.setattr("urllib.request.urlopen", urlopen)
    assert lifecycle.probe_health(8766) == (True, {"status": "unhealthy", "is_degraded": True})
    assert status._fetch("http://127.0.0.1:8766/health?deep=true") == {
        "status": "unhealthy",
        "is_degraded": True,
    }
    assert all(stream.closed for stream in streams)
