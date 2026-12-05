"""Exercise real watchdog decisions with synthetic curl and service actions."""

import json
import subprocess
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from tokenpak.proxy import proxy_watchdog as module


@pytest.fixture
def watchdog(monkeypatch):
    watchdog = module.ProxyWatchdog()
    # No process, network, cooldown file, or sleep may escape these tests.
    monkeypatch.setattr(module.subprocess, "Popen", Mock())
    monkeypatch.setattr(
        module.subprocess, "run", Mock(side_effect=AssertionError("unexpected command"))
    )
    for name in ("check_memory_usage", "check_error_rate", "clear_cooldowns", "log_stats"):
        monkeypatch.setattr(watchdog, name, Mock())
    return watchdog


CASES = [
    ({"status": "ok"}, True),
    ({"status": "degraded"}, True),
    ({"status": "unhealthy"}, True),
    ({"status": "unhealthy", "in_flight_requests": 3}, True),
    ({"status": "shutting_down"}, False),
    ({}, False),
    *[
        ({"status": value}, False)
        for value in (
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
        )
    ],
    *[(value, False) for value in (None, [], True, 0, "ok")],
]


@pytest.mark.parametrize("payload,running", CASES)
def test_reader_and_loop_preserve_restart_decision(watchdog, monkeypatch, payload, running):
    def curl(command, **kwargs):
        assert command == [
            "curl",
            "-s",
            "--max-time",
            "2",
            f"http://localhost:{module.PROXY_PORT}/health",
        ]
        assert kwargs == {"capture_output": True, "timeout": 3}
        # curl without --fail returns 0 for the canonical unhealthy HTTP 503.
        return SimpleNamespace(returncode=0, stdout=json.dumps(payload).encode())

    monkeypatch.setattr(module.subprocess, "run", curl)
    monkeypatch.setattr(module.time, "sleep", Mock(side_effect=KeyboardInterrupt))
    monkeypatch.setattr(watchdog, "restart_proxy", Mock())
    assert watchdog.is_proxy_running() is running
    watchdog.run()
    assert watchdog.restart_proxy.call_count == int(not running)
    watchdog.check_memory_usage.assert_called_once()
    watchdog.clear_cooldowns.assert_called_once()
    module.subprocess.Popen.assert_not_called()


@pytest.mark.parametrize(
    "failure",
    ["empty", "invalid", "invalid_utf8", "refused", "timeout", "gone", "curl_timeout", "no_answer"],
)
def test_absence_and_unrecognized_responses_still_restart(watchdog, monkeypatch, failure):
    def curl(command, **kwargs):
        assert command[0] == "curl"
        if failure == "timeout":
            raise subprocess.TimeoutExpired(command, 3)
        if failure == "gone":
            raise ProcessLookupError("process gone")
        return SimpleNamespace(
            returncode={"refused": 7, "curl_timeout": 28, "no_answer": 52}.get(failure, 0),
            stdout={"empty": b"", "invalid": b"{", "invalid_utf8": b"\xff"}.get(
                failure, b'{"status":"ok"}'
            ),
        )

    monkeypatch.setattr(module.subprocess, "run", curl)
    monkeypatch.setattr(module.time, "sleep", Mock(side_effect=KeyboardInterrupt))
    monkeypatch.setattr(watchdog, "restart_proxy", Mock())
    assert watchdog.is_proxy_running() is False
    watchdog.run()
    watchdog.restart_proxy.assert_called_once_with()
    module.subprocess.Popen.assert_not_called()


@pytest.mark.parametrize(
    "state,success",
    [
        ("ok", True),
        ("degraded", True),
        ("unhealthy", True),
        ("shutting_down", False),
        ("unknown", False),
    ],
)
def test_restart_verification_uses_same_reader(watchdog, monkeypatch, state, success):
    commands = []

    def command(argv, **kwargs):
        commands.append(argv)
        assert argv[0] in ("pkill", "curl")
        return SimpleNamespace(returncode=0, stdout=json.dumps({"status": state}).encode())

    monkeypatch.setattr(module.subprocess, "run", command)
    monkeypatch.setattr(module.time, "sleep", Mock())
    assert watchdog.restart_proxy() is success
    assert commands[:2] == [["pkill", "-f", "tokenpak.proxy"], ["pkill", "-f", "tokenpak/proxy"]]
    assert len(commands) == (3 if success else 12)
    module.subprocess.Popen.assert_called_once()
    assert watchdog.restart_count == (0 if success else 1)
