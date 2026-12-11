"""Pin operational health responses and their consumers against real listeners.

Keep each reader a separate case: a changed HTTP code must report every affected
consumer, rather than stopping at the first failed route assertion.
"""

from __future__ import annotations

import errno
import json
import os
import re
import shlex
import shutil
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from http.client import HTTPConnection
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
import yaml

pytestmark = pytest.mark.slow
ROOT = Path(__file__).resolve().parents[2]
HEALTH_RULE = (
    "Before you change the status code or body that the health route answers, "
    "search tokenpak/, scripts/ and docs/ for /health and update every reader "
    "(lifecycle, status, update and migrate checks, the watchdog script, the Docker "
    "and Kubernetes probes) in the same pull request."
)


@dataclass(frozen=True)
class HealthState:
    code: int | None
    body_status: str | None
    answered: bool
    accepts_session: bool
    restart: bool
    alert: bool


# HTTP contract and reader expectations are deliberately independent columns.
STATES = {
    "ok": HealthState(200, "ok", True, True, False, False),
    "degraded": HealthState(200, "degraded", True, True, False, False),
    "shutting_down": HealthState(200, "shutting_down", True, False, False, False),
    "not_listening": HealthState(None, None, False, False, True, True),
}


def _read(port):
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=2) as response:
            return response.status, response.read()
    except urllib.error.HTTPError as error:
        with error:
            return error.code, error.read()
    except urllib.error.URLError as error:
        assert isinstance(error.reason, ConnectionRefusedError), error
        assert error.reason.errno == errno.ECONNREFUSED
        return None, b""


@pytest.fixture(scope="module", params=["threaded", "async"])
def backend(request):
    return request.param


@pytest.fixture(scope="module", params=STATES)
def health_route(request, backend, tmp_path_factory):
    """Use real state transitions, never substitute the health builder or route."""
    from tokenpak.proxy import degradation
    from tokenpak.proxy.server import ProxyServer

    state = STATES[request.param]
    home = tmp_path_factory.mktemp("health-home")
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("TOKENPAK_HOME", str(home))
        patch.setenv("TOKENPAK_MEMORY_GUARD", "0")
        patch.setenv("NO_PROXY", "127.0.0.1,localhost")
        patch.setenv("no_proxy", "127.0.0.1,localhost")
        tracker = degradation.DegradationTracker()
        patch.setattr(degradation, "_tracker", tracker)
        with socket.socket() as reserved:
            reserved.bind(("127.0.0.1", 0))
            port = reserved.getsockname()[1]
            if not state.answered:
                # Keep the port reserved, without listen(), throughout all readers.
                yield port, state
                return

        proxy = ProxyServer(host="127.0.0.1", port=port, shutdown_timeout=1)
        uvicorn_server = None
        worker = None
        try:
            if backend == "threaded":
                proxy.start(blocking=False)
            else:
                import uvicorn

                from tokenpak.proxy import server_async

                # The app factory sets this module reference; restore other tests' state.
                patch.setattr(server_async, "_proxy_server_ref", server_async._proxy_server_ref)
                app = server_async.create_async_app(proxy)
                uvicorn_server = uvicorn.Server(
                    uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error")
                )
                worker = threading.Thread(target=uvicorn_server.run)
                worker.start()
            deadline = time.monotonic() + 10
            while True:
                with socket.socket() as check:
                    if check.connect_ex(("127.0.0.1", port)) == 0:
                        break
                assert time.monotonic() < deadline, f"{backend} listener did not start"
                time.sleep(0.01)

            if request.param == "degraded":
                tracker.record_compression_failure(RuntimeError("health contract fixture"))
            elif request.param == "shutting_down":
                proxy.shutdown.begin()
            yield port, state
        finally:
            if uvicorn_server is not None:
                uvicorn_server.should_exit = True
            if worker is not None:
                worker.join(timeout=10)
                assert not worker.is_alive(), "async listener did not stop"
            proxy.stop()


@pytest.fixture
def reader_environment(health_route, monkeypatch, tmp_path):
    port, _ = health_route
    monkeypatch.setenv("TOKENPAK_PORT", str(port))
    monkeypatch.setenv("TOKENPAK_PROXY_URL", f"http://127.0.0.1:{port}")
    monkeypatch.setenv("TOKENPAK_HOME", str(tmp_path))
    monkeypatch.setenv("TOKENPAK_COMPANION_JOURNAL_DIR", str(tmp_path / "journal"))
    monkeypatch.setenv("TOKENPAK_SPEND_GUARD_AUDIT_DB", str(tmp_path / "audit.db"))
    return f"http://127.0.0.1:{port}"


def test_route_status(health_route):
    port, state = health_route
    code, body = _read(port)
    assert code == state.code
    assert (json.loads(body)["status"] if body else None) == state.body_status


PYTHON_READERS = (
    "lifecycle",
    "status",
    "update_apply",
    "home_migrate",
    "watchdog",
    "health_is_live",
    "dashboard_tunnel",
    "codex_route",
    "proxy_down",
    "claude_launcher",
    "install",
    "registry",
    "doctor_claude_code",
    "update_pending",
)


@pytest.mark.parametrize("reader", PYTHON_READERS)
@pytest.mark.timeout(15)
def test_python_reader(health_route, reader_environment, reader, monkeypatch, tmp_path):
    port, state = health_route
    base = reader_environment
    if reader == "lifecycle":
        from tokenpak.core.runtime.lifecycle import probe_health

        answered, payload = probe_health(port)
        assert answered is state.answered
        assert (payload.get("status") if answered else None) == state.body_status
    elif reader == "status":
        from tokenpak.cli.commands.status import _fetch

        payload = _fetch(base + "/health")
        assert (payload is not None) is state.answered
        assert (payload["status"] if payload else None) == state.body_status
    elif reader in ("update_apply", "home_migrate"):
        from tokenpak.cli.commands import home_migrate, update_apply

        # Isolate unrelated kernel connections and filesystem activity; keep the
        # production sample, health probe and idle decision intact.
        monkeypatch.setattr(update_apply, "established_connections", lambda port: 0)
        monkeypatch.setattr(update_apply, "_watched_ports", lambda port: [port])
        if reader == "update_apply":
            assert update_apply.sample()["up"] is state.answered
        else:
            monkeypatch.setattr(home_migrate, "_open_by_others", lambda paths: [])
            reasons = home_migrate.busy_reasons(
                tmp_path / "legacy", tmp_path / "canonical", wait=False, read_only=True
            )
            assert not reasons
    elif reader == "watchdog":
        from tokenpak.proxy import proxy_watchdog

        if shutil.which("curl") is None:
            pytest.skip("proxy watchdog requires curl")
        monkeypatch.setattr(proxy_watchdog, "PROXY_PORT", port)
        watchdog = proxy_watchdog.ProxyWatchdog()
        assert watchdog.is_proxy_running() is state.answered
        restart = Mock(return_value=True)
        monkeypatch.setattr(watchdog, "restart_proxy", restart)
        for name in ("check_memory_usage", "check_error_rate", "clear_cooldowns", "log_stats"):
            monkeypatch.setattr(watchdog, name, lambda: None)

        def finish_iteration(seconds):
            raise KeyboardInterrupt

        monkeypatch.setattr(proxy_watchdog, "time", SimpleNamespace(sleep=finish_iteration))
        watchdog.run()
        assert restart.call_count == int(state.restart)
    elif reader in ("health_is_live", "dashboard_tunnel"):
        from tokenpak.cli.commands.dashboard_tunnel import (
            _health_response_ok,
            wait_for_dashboard_health,
        )
        from tokenpak.companion._proxy_endpoint import health_is_live

        _, body = _read(port)
        if reader == "health_is_live":
            assert health_is_live(json.loads(body) if body else None) is state.accepts_session
        else:
            assert _health_response_ok(body) is state.accepts_session
            assert wait_for_dashboard_health(port, timeout_seconds=0) is state.accepts_session
    elif reader == "codex_route":
        from tokenpak.companion.codex.launcher import _with_tokenpak_proxy_route

        args, routed = _with_tokenpak_proxy_route(["exec", "hi"])
        assert routed is state.accepts_session
        if routed:
            assert f'model_providers.tokenpak.base_url="{base}/v1"' in args
        else:
            assert args == ["exec", "hi"]
    elif reader == "proxy_down":
        from tokenpak.alerts import _get_default_rules, _get_proxy_health, evaluate_rule

        rule = next(rule for rule in _get_default_rules() if rule.name == "proxy_down")
        assert evaluate_rule(rule, {}, _get_proxy_health())[0] is state.alert
    elif reader == "claude_launcher":
        from tokenpak.companion.launcher import _proxy_healthy

        assert _proxy_healthy(base, timeout=2) is state.answered
    elif reader == "install":
        from tokenpak.cli.commands.install import run_smoke_test

        assert run_smoke_test(base) is state.answered
    elif reader == "registry":
        from tokenpak.core.registry.claude_code.config import ClaudeCodeConfig
        from tokenpak.core.registry.claude_code.health import check_proxy_health

        assert check_proxy_health(ClaudeCodeConfig(proxy_port=port))[0] is state.answered
    elif reader == "doctor_claude_code":
        from tokenpak.cli.commands import doctor_claude_code

        monkeypatch.setattr(doctor_claude_code, "_get_configured_proxy_url", lambda: (base, "test"))
        result = doctor_claude_code._check_proxy_reachable()
        assert result["status"] == ("pass" if state.answered else "fail")
    elif reader == "update_pending":
        from tokenpak import __version__
        from tokenpak.core.runtime.update_pending import _health_version

        assert _health_version(timeout=2) == (__version__ if state.answered else None)
    else:
        pytest.fail(f"No exercise for reader {reader}")


@pytest.mark.parametrize("native", ["codex", "claude"])
def test_windows_launchers(health_route, reader_environment, native, monkeypatch):
    from tokenpak.companion import launcher, windows_claude
    from tokenpak.companion.codex import windows_launcher

    port, state = health_route
    module = windows_launcher if native == "codex" else windows_claude
    calls = []

    def call(args, **kwargs):
        calls.append(args)
        return 0

    monkeypatch.setattr(sys, "argv", ["launcher"])
    monkeypatch.setattr(module.subprocess, "call", call)
    if native == "codex":
        monkeypatch.setattr(module, "codex_binary", lambda env: "codex.exe")
    else:
        monkeypatch.setattr(launcher, "main", lambda args: call(["claude.exe", *args]))
    assert module.main() == (0 if state.accepts_session else 1)
    assert len(calls) == 1
    if state.accepts_session:
        assert calls[0][0] == f"{native}.exe"
    else:
        assert calls[0][-5:] == ["-m", "tokenpak", "start", "--port", str(port)]


def test_shell_watchdog(health_route, tmp_path):
    port, state = health_route
    bash, curl = shutil.which("bash"), shutil.which("curl")
    if bash is None or curl is None:
        pytest.skip("shell watchdog requires bash and curl")
    (tmp_path / "tokenpak").mkdir()
    commands = {
        "curl": (
            'first="$1"\nshift\n'
            f'exec "$PROBE_CURL" "$first" --noproxy "*" --connect-to "::127.0.0.1:{port}" "$@"'
        ),
        "date": 'printf "%s\\n" "test time"',
        "systemctl": 'printf "%s\\n" "$*" >> "$HOME/restart.log"',
    }
    for name, command in commands.items():
        shim = tmp_path / name
        shim.write_text(f"#!/bin/sh\n{command}\n", encoding="utf-8")
        shim.chmod(0o700)
    result = subprocess.run(
        [bash, "--noprofile", "--norc", str(ROOT / "scripts/tokenpak-watchdog.sh")],
        env={
            "HOME": str(tmp_path),
            "CURL_HOME": str(tmp_path),
            "PATH": str(tmp_path),
            "PROBE_CURL": curl,
        },
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=10,
        check=True,
    )
    assert not result.stderr
    recorded = tmp_path / "restart.log"
    assert recorded.exists() is state.restart
    if state.restart:
        assert recorded.read_text().splitlines() == ["--user restart tokenpak-proxy"]


@pytest.mark.parametrize("kind", ["livenessProbe", "readinessProbe"])
def test_kubernetes_probe(health_route, kind):
    port, state = health_route
    section = (ROOT / "docs/DOCKER.md").read_text().split("### Kubernetes Liveness Probe\n", 1)[1]
    probes = yaml.safe_load(section.split("```yaml\n", 1)[1].split("```", 1)[0])
    probe = probes[kind]
    if kind == "livenessProbe":
        assert probe["tcpSocket"]["port"] == 8766
        try:
            with socket.create_connection(("127.0.0.1", port), probe["timeoutSeconds"]):
                passed = True
        except ConnectionRefusedError:
            passed = False
        assert passed is state.answered
    else:
        assert probe["httpGet"] == {"path": "/health", "port": 8766}
        connection = HTTPConnection("127.0.0.1", port, timeout=probe["timeoutSeconds"])
        try:
            connection.request("GET", probe["httpGet"]["path"])
            with connection.getresponse() as response:
                passed = 200 <= response.status < 400
        except ConnectionRefusedError:
            passed = False
        finally:
            connection.close()
        assert passed == (state.code is not None and 200 <= state.code < 400)


@pytest.mark.parametrize("source", ["Dockerfile", "docker-compose.yml"])
def test_container_probe(health_route, source):
    port, state = health_route
    if source == "Dockerfile":
        text = (ROOT / source).read_text()
        command = text.split("HEALTHCHECK ", 1)[1].split("\n\n", 1)[0]
        argv = shlex.split(command.split("CMD ", 1)[1])
        assert argv[:2] == ["python", "-c"]
        code = argv[2]
        assert "http://localhost:${TOKENPAK_PORT}/health" in code
        code = code.replace("${TOKENPAK_PORT}", str(port))
    else:
        compose = yaml.safe_load((ROOT / source).read_text())
        argv = compose["services"]["tokenpak"]["healthcheck"]["test"]
        assert argv[:3] == ["CMD", "python", "-c"]
        assert len(argv) == 4
        code = argv[3]
        assert "http://localhost:8766/health" in code
        code = code.replace("localhost:8766", f"localhost:{port}")
    result = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        timeout=10,
        env={**os.environ, "NO_PROXY": "localhost,127.0.0.1"},
    )
    assert (result.returncode == 0) is state.answered, result.stderr


def test_openapi_operational_and_authorization_responses():
    document = yaml.safe_load((ROOT / "docs/openapi.yaml").read_text())
    responses = document["paths"]["/health"]["get"]["responses"]
    refs = {
        code: value["content"]["application/json"]["schema"]["$ref"]
        for code, value in responses.items()
    }
    health_codes = {
        code for code, ref in refs.items() if ref == "#/components/schemas/HealthResponse"
    }
    assert health_codes == {str(state.code) for state in STATES.values() if state.code is not None}
    error_codes = {"401", "403"}
    assert {code: refs[code] for code in error_codes} == {
        code: "#/components/schemas/ErrorResponse" for code in error_codes
    }
    assert set(responses) == health_codes | error_codes
    enum = document["components"]["schemas"]["HealthResponse"]["properties"]["status"]["enum"]
    assert set(enum) == {state.body_status for state in STATES.values() if state.body_status}


def test_health_change_rule():
    assert re.search(
        r"^\d+\. " + re.escape(HEALTH_RULE) + r"$", (ROOT / "AGENTS.md").read_text(), re.M
    )


# Values name an exercised case, or explain why a display/test-only reader is
# outside the operational decisions above. Exact paths keep new readers visible.
READERS = {
    "scripts/quickstart-test.py": "Setup test waits for HTTP /health, not a runtime decision.",
    "scripts/quickstart-test.sh": "Setup test waits for HTTP /health, not a runtime decision.",
    "scripts/smoke-test.sh": "Smoke test waits for HTTP /health, not a runtime decision.",
    "scripts/tokenpak-watchdog.sh": "test_shell_watchdog",
    "tokenpak/_cli_core.py": "Body fields covered by tests/cli/test_health_consumers.py.",
    "tokenpak/alerts/__init__.py": "test_python_reader[proxy_down]",
    "tokenpak/cli/cli_diagnose.py": "Any JSON answer is OK; displays its status.",
    "tokenpak/cli/cli_doctor.py": "Any JSON answer is reachable; displays its status.",
    "tokenpak/cli/commands/dashboard.py": "Display only: ok/degraded become running, otherwise shows the status word.",
    "tokenpak/cli/commands/dashboard_tunnel.py": "test_python_reader[dashboard_tunnel]",
    "tokenpak/cli/commands/doctor.py": "Body fields covered by tests/cli/test_health_consumers.py.",
    "tokenpak/cli/commands/doctor_claude_code.py": "test_python_reader[doctor_claude_code]",
    "tokenpak/cli/commands/install.py": "test_python_reader[install]",
    "tokenpak/cli/commands/menu_status.py": "Any answer is running; refused is stopped; timeout is starting.",
    "tokenpak/cli/commands/status.py": "test_python_reader[status]",
    "tokenpak/cli/commands/test.py": "Diagnostic checks HTTP 200 alone, without interpreting body status.",
    "tokenpak/cli/commands/update_apply.py": "test_python_reader[update_apply]",
    "tokenpak/cli/daily_report.py": "Displays uptime and counters only.",
    "tokenpak/cli/fleet.py": "Displays the returned status in the multi-machine table.",
    "tokenpak/companion/codex/launcher.py": "test_python_reader[codex_route]",
    "tokenpak/companion/codex/windows_launcher.py": "test_windows_launchers[codex]",
    "tokenpak/companion/launcher.py": "test_python_reader[claude_launcher]",
    "tokenpak/companion/windows_claude.py": "test_windows_launchers[claude]",
    "tokenpak/core/registry/claude_code/health.py": "test_python_reader[registry]",
    "tokenpak/core/runtime/lifecycle.py": "test_python_reader[lifecycle]",
    "tokenpak/core/runtime/update_pending.py": "test_python_reader[update_pending]",
    "tokenpak/dashboard/index.html": "Dashboard displays body status and counters only.",
    "tokenpak/dashboard/metrics.js": "Dashboard displays health data only.",
    "tokenpak/licensing/daemon_probe.py": "Reads the daemon's /v1/health compatibility fields, not proxy body status.",
    "tokenpak/proxy/proxy_watchdog.py": "test_python_reader[watchdog]",
    "tokenpak/sdk/integrations/claude_code/plugin/skills/tokenpak-status/check.sh": "curl -sf treats any 2xx as ok; no body-status decision.",
    "tokenpak/status/worker.py": "Pending version through test_python_reader[update_pending].",
}

EXEMPT = {
    "scripts/release_check/tokenpak_literal_baseline.txt": "Baseline text, not a request.",
    "tokenpak/cli/commands/serve.py": "Help text.",
    "tokenpak/dashboard/README.md": "Dashboard documentation.",
    "tokenpak/dashboard/app.py": "Defines the dashboard's own health routes.",
    "tokenpak/orchestration/validation_framework.py": "Example URLs for a different service.",
    "tokenpak/proxy/admission.py": "Health body builder.",
    "tokenpak/proxy/api/routes.py": "Route implementation.",
    "tokenpak/proxy/app_endpoints.py": "Own /tpk/v1/health route.",
    "tokenpak/proxy/circuit_breaker.py": "Health body builder.",
    "tokenpak/proxy/connection_pool.py": "Health body builder.",
    "tokenpak/proxy/intelligence/auth.py": "Own service's bypass paths.",
    "tokenpak/proxy/intelligence/deep_health.py": "Own service's health builder.",
    "tokenpak/proxy/intelligence/server.py": "Own service's health route.",
    "tokenpak/proxy/request_pipeline.py": "Legacy health body builder.",
    "tokenpak/proxy/routes.py": "Legacy compatibility mixin, not the ProxyServer handler.",
    "tokenpak/proxy/server.py": "Threaded route exercised by test_route_status.",
    "tokenpak/proxy/server_async.py": "Async route exercised by test_route_status.",
    "tokenpak/proxy/startup.py": "Reports startup failures in the health body.",
    "tokenpak/sdk/integrations/claude_code/plugin/scripts/session-banner.sh": "Reads /healthz, not /health.",
    "tokenpak/services/optimization/policies.py": "Path list, not a health consumer.",
    "tokenpak/telemetry/_proxy_stats.py": "Health body builder.",
    "tokenpak/telemetry/api.py": "Own service's health route.",
    "tokenpak/telemetry/dashboard/static/js/accessibility.js": "Telemetry /v1/health display.",
    "tokenpak/telemetry/dashboard/static/js/integration.js": "Telemetry /v1/health display.",
    "tokenpak/telemetry/dashboard/templates/integration.html": "Link to telemetry /v1/health.",
    "tokenpak/telemetry/monitoring/health.py": "Health body builder.",
    "tokenpak/telemetry/operational/api.py": "Historical route comment.",
    "tokenpak/telemetry/query/api.py": "Own service's health route.",
    "tokenpak/telemetry/response_models.py": "Health body schema.",
    "tokenpak/telemetry/server.py": "Own service's health routes.",
    "tokenpak/vault/ingest/api.py": "Own service's health route.",
    "tokenpak/vault/semantic/README.md": "Documentation of another service's health.",
}

# Indirect consumers do not contain the path literal, so they cannot be keys in
# the searched inventory. They still have a runtime case in this module.
INDIRECT_READERS = {
    "tokenpak/cli/commands/home_migrate.py": "test_python_reader[home_migrate]",
    "tokenpak/companion/_proxy_endpoint.py": "test_python_reader[health_is_live]",
}


def _health_mentions(root):
    matches = set()
    for folder in ("tokenpak", "scripts"):
        for path in (root / folder).rglob("*"):
            relative = path.relative_to(root).as_posix()
            if (
                relative.startswith("tokenpak/tests/")
                or "__pycache__" in path.parts
                or path.suffix == ".pyc"
                or not path.is_file()
            ):
                continue
            if b"/health" in path.read_bytes():
                matches.add(relative)
    return matches


def _check_inventory(root, readers, exempt):
    matches = _health_mentions(root)
    classified = readers.keys() | exempt.keys()
    assert matches, "No /health files found; check the repository root"
    assert not readers.keys() & exempt.keys(), "A health file cannot be both reader and exempt"
    missing = matches - classified
    stale = classified - matches
    assert not missing and not stale, (
        f"Unclassified /health files: {sorted(missing)}; stale inventory keys: {sorted(stale)}. "
        f"AGENTS.md: {HEALTH_RULE}"
    )
    assert all(readers.values()) and all(exempt.values()), "Every entry needs a case or reason"


def test_reader_inventory():
    _check_inventory(ROOT, READERS, EXEMPT)
    for path, case in INDIRECT_READERS.items():
        assert (ROOT / path).is_file(), path
        assert case


@pytest.mark.parametrize("change", ["new_reader", "stale_key", "empty_tree", "both_tables"])
def test_inventory_rejects_unreviewed_changes(tmp_path, change):
    (tmp_path / "tokenpak").mkdir()
    known = tmp_path / "tokenpak/known.py"
    known.write_text('URL = "/health"\n')
    readers = {"tokenpak/known.py": "display only"}
    exempt = {}
    if change == "new_reader":
        (tmp_path / "tokenpak/new.py").write_text('URL = "/health"\n')
        message = "tokenpak/new.py"
    elif change == "stale_key":
        readers["tokenpak/removed.py"] = "display only"
        message = "tokenpak/removed.py"
    elif change == "empty_tree":
        known.unlink()
        readers.clear()
        message = "No /health files"
    else:
        exempt.update(readers)
        message = "both reader and exempt"
    with pytest.raises(AssertionError, match=re.escape(message)):
        _check_inventory(tmp_path, readers, exempt)
