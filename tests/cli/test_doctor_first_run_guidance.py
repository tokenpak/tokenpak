# SPDX-License-Identifier: Apache-2.0
"""Focused doctor copy contracts for first-run guidance."""

from __future__ import annotations

import json
import re
import sys
from collections import namedtuple
from contextlib import suppress
from io import StringIO
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

from tokenpak.cli import cli_doctor
from tokenpak.cli.commands import doctor
from tokenpak.security import dlp


class _ClosedSocket:
    def settimeout(self, _timeout: float) -> None:
        return None

    def connect_ex(self, _addr: tuple[str, int]) -> int:
        return 111

    def close(self) -> None:
        return None


def _prepare_doctor(monkeypatch, tmp_path) -> None:
    fake_home = tmp_path / "home"
    tokenpak_home = fake_home / ".tpk"
    tokenpak_home.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setenv("TOKENPAK_HOME", str(tokenpak_home))
    monkeypatch.setattr(doctor, "_route_state", lambda: ("not routed", None))
    monkeypatch.setattr(doctor, "_update_state", lambda: ("unknown", None))
    monkeypatch.setattr(doctor, "_proxy_state", lambda: "stopped")
    monkeypatch.setattr(doctor, "_proxy_get", lambda *_a, **_k: None)
    monkeypatch.setattr(doctor.socket, "socket", lambda *_a, **_k: _ClosedSocket())
    monkeypatch.setattr("tokenpak.creds.doctor.run", lambda *a, **k: [])


def _doctor_json(monkeypatch, tmp_path) -> dict:
    _prepare_doctor(monkeypatch, tmp_path)
    captured = StringIO()
    with patch("sys.stdout", captured):
        doctor.run_doctor(output_json=True)
    text = captured.getvalue()
    start = text.rfind("\n{")
    return json.loads(text[start + 1 :] if start != -1 else text)


def _doctor_human(monkeypatch, tmp_path) -> str:
    _prepare_doctor(monkeypatch, tmp_path)
    captured = StringIO()
    with patch("sys.stdout", captured):
        doctor.run_doctor()
    return captured.getvalue()


def _find_check(payload: dict, name: str) -> dict:
    for check in payload["checks"]:
        if check["check"] == name:
            return check
    raise AssertionError(f"{name} check missing")


@pytest.mark.parametrize(
    ("mode", "enabled", "shown"),
    [
        (None, "1", "block-keys — refuses complete provider keys and private keys"),
        ("block", "1", "Secret scan         block"),
        (None, "0", "off (TOKENPAK_DLP_ENABLED=0)"),
    ],
)
def test_doctor_names_what_the_secret_scan_refuses(monkeypatch, tmp_path, mode, enabled, shown):
    monkeypatch.delenv("TOKENPAK_DLP_MODE", raising=False)
    if mode:
        monkeypatch.setenv("TOKENPAK_DLP_MODE", mode)
    monkeypatch.setenv("TOKENPAK_DLP_ENABLED", enabled)
    summary = json.dumps(
        _find_check(_doctor_json(monkeypatch, tmp_path), "secret_scan"), ensure_ascii=False
    )
    assert shown in summary
    assert ("only give a warning" in summary) == ("block-keys" in shown)
    assert ("sign-in of an MCP server" in summary) == ("block-keys" in shown)
    assert ('"warn"' in summary) == (enabled == "0")  # As for a guard that is off.


@pytest.mark.parametrize("value", ["", "silent"])
def test_doctor_names_a_wrong_mode_of_the_file(monkeypatch, tmp_path, value):
    config = tmp_path / "wrong.yaml"
    config.write_text(f"security:\n  dlp_mode: {value}\n")
    monkeypatch.delenv("TOKENPAK_DLP_MODE", raising=False)
    monkeypatch.setenv("TOKENPAK_DLP_ENABLED", "1")
    prepare = _prepare_doctor

    def prepared(*args):
        prepare(*args)
        monkeypatch.setenv("TOKENPAK_CONFIG", str(config))

    monkeypatch.setitem(globals(), "_prepare_doctor", prepared)
    check = json.dumps(_find_check(_doctor_json(monkeypatch, tmp_path), "secret_scan"))
    assert '"fail"' in check and "security.dlp_mode" in check
    assert "refuses each request" in check


def test_doctor_names_the_mode_while_the_settings_file_is_damaged(monkeypatch, tmp_path):
    config = tmp_path / "damaged.yaml"
    config.write_text("security:\n  dlp_mode: redact\nreroute: [private-note\n")
    monkeypatch.delenv("TOKENPAK_DLP_MODE", raising=False)
    monkeypatch.setenv("TOKENPAK_DLP_ENABLED", "1")
    monkeypatch.setenv("TOKENPAK_CONFIG", str(config))
    monkeypatch.setattr(dlp, "_file_mode", getattr(dlp, "_FileMode", tuple)(), raising=False)
    payload = _doctor_json(monkeypatch, tmp_path)
    check = _find_check(payload, "secret_scan")
    assert check["status"] == "warn"
    assert "Secret scan         block — the settings file cannot be read" in check["message"]
    assert f"{config} (ConfigFileError)" in check["message"]
    assert _find_check(payload, "config_file")["status"] == "fail"
    assert "private-note" not in json.dumps(payload)


def _parser_verbs() -> set[str]:
    """Every subcommand the shipped parser exposes."""
    from tokenpak._cli_core import build_parser

    names: set[str] = set()
    for action in build_parser()._actions:
        if getattr(action, "choices", None):
            names |= set(action.choices)
    return names


def test_lifecycle_summary_hints_name_commands_the_parser_exposes():
    """Every hint must be a runnable command, and the right one.

    This asserted the literal "Run: tokenpak restart". The guarantee it was
    protecting is that the hint names a verb that actually exists — the bug
    was hints like `tokenpak proxy restart`, which the parser has never had.
    Pinning the exact string also pinned the wrong advice: a proxy in the
    `stopped` state has never been started, so `restart` was the wrong verb
    to suggest. Derive the check from the live parser instead.
    """
    out = doctor.build_lifecycle_summary(
        version="1.0.0",
        setup_present=True,
        route_state="active",
        proxy_state="stopped",
        update_state="current",
        update_latest=None,
    )

    verbs = _parser_verbs()
    hinted = re.findall(r"Run: tokenpak ([a-z-]+)", out)
    assert hinted, f"stopped proxy should carry a next-step hint:\n{out}"
    for verb in hinted:
        assert verb in verbs, f"hint names `tokenpak {verb}`, which the parser does not expose"

    # A stopped proxy is started, not restarted.
    assert "Run: tokenpak start" in out, out
    assert "tokenpak proxy " + "restart" not in out


def test_api_key_setup_detail_includes_windows_and_posix_examples():
    detail = doctor._api_key_setup_detail()
    assert "no direct API key" in detail
    assert "export ANTHROPIC_API_KEY=sk-..." in detail
    assert 'setx ANTHROPIC_API_KEY "sk-..."' in detail
    assert "set ANTHROPIC_API_KEY=sk-..." in detail


def test_doctor_treats_missing_api_keys_as_optional_for_oauth(monkeypatch, tmp_path):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.delenv("GOOGLE_API_KEY", raising=False)

    check = _find_check(_doctor_json(monkeypatch, tmp_path), "api_keys")

    assert check["status"] == "pass"
    assert "optional" in check["message"]
    assert "OAuth/session auth" in check["message"]
    assert "direct provider key" in check["detail"]


def test_doctor_json_exposes_partial_custom_provider_registration(monkeypatch, tmp_path):
    monkeypatch.setattr(doctor, "_custom_provider_counts", lambda: (2, 1, ""))

    payload = _doctor_json(monkeypatch, tmp_path)
    check = _find_check(payload, "custom_providers")

    assert payload["custom_providers"] == {
        "configured": 2,
        "registered": 1,
        "error": None,
    }
    assert check["status"] == "warn"
    assert "1/2 registered" in check["message"]
    assert "1 configured provider(s) were skipped" in check["detail"]


def test_doctor_human_exposes_custom_provider_counts(monkeypatch, tmp_path):
    monkeypatch.setattr(doctor, "_custom_provider_counts", lambda: (2, 1, ""))

    output = _doctor_human(monkeypatch, tmp_path)

    assert "Custom providers    1/2 registered" in output


def test_disk_usage_probe_stops_at_entry_limit(tmp_path):
    root = tmp_path / "state"
    root.mkdir()
    for i in range(5):
        (root / f"file-{i}.txt").write_text("x")

    result = doctor._measure_disk_usage(root, max_entries=3, timeout_s=60.0)

    assert result.truncated is True
    assert result.reason == "entry limit 3"
    assert result.entries == 3


def test_doctor_reports_bounded_disk_usage_as_warning(monkeypatch, tmp_path):
    monkeypatch.setattr(
        doctor,
        "_measure_disk_usage",
        lambda *_a, **_k: doctor._DiskUsageResult(
            total_bytes=2048,
            files=2,
            entries=7,
            truncated=True,
            reason="timeout 0.25s",
        ),
    )

    check = _find_check(_doctor_json(monkeypatch, tmp_path), "disk_usage")

    assert check["status"] == "warn"
    assert "bounded after 7 entries" in check["message"]
    assert "timeout 0.25s" in check["message"]
    assert "tokenpak cleanup" in check["message"]


def test_proxy_health_hint_names_a_real_command(monkeypatch, tmp_path):
    """Same guarantee as the lifecycle panel, on the proxy_health check."""
    check = _find_check(_doctor_json(monkeypatch, tmp_path), "proxy_health")
    message = check["message"]

    hinted = re.findall(r"tokenpak ([a-z-]+)", message)
    assert hinted, f"proxy_health should name a next step: {message!r}"
    verbs = _parser_verbs()
    for verb in hinted:
        assert verb in verbs, f"hint names `tokenpak {verb}`, not a parser command"

    # A proxy that is not running is started, not restarted.
    assert "tokenpak start" in message, message
    assert "tokenpak proxy " + "restart" not in message


@pytest.mark.parametrize(
    ("variable", "saved", "issue"),
    [
        ("9000", None, None),
        ("9000", 9000, None),
        (" 9000 ", 9000, None),
        ("8766", None, None),
        ("", 9000, None),
        ("8766", 9000, "TOKENPAK_PORT=8766 is used, not the saved port 9000"),
        ("9000", 9100, "TOKENPAK_PORT=9000 is used, not the saved port 9100"),
        ("70000", None, "TOKENPAK_PORT=70000 is not a port from 1 to 65535"),
        ("nine", 9000, "TOKENPAK_PORT=nine is not a port from 1 to 65535"),
    ],
)
def test_doctor_names_a_port_that_is_not_the_saved_one(
    monkeypatch, tmp_path, variable, saved, issue
):
    for name in ("ANTHROPIC_API_KEY", "ANTHROPIC_OAUTH_TOKEN", "ANTHROPIC_BASE_URL"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("TOKENPAK_PORT", variable)
    if saved:
        home = tmp_path / "home" / ".tpk"
        home.mkdir(parents=True)
        (home / "config.yaml").write_text(f"proxy:\n  port: {saved}\n", encoding="utf-8")
    check = _find_check(_doctor_json(monkeypatch, tmp_path), "env_conflicts")
    assert check["status"] == ("warn" if issue else "pass")
    assert (check.get("detail") or None) == issue


def test_doctor_shows_the_token_limits_of_the_models_used_last(monkeypatch, tmp_path):
    from tokenpak.proxy.monitor import Monitor

    _prepare_doctor(monkeypatch, tmp_path)
    monkeypatch.setenv("TOKENPAK_GUARD_BLOCK_TOKENS", "300000")
    home = tmp_path / "home" / ".tpk"
    monitor = Monitor(db_path=str(home / "monitor.db"))
    try:
        for model in ("claude-sonnet-4-5", "gpt-6.3-astra"):
            monitor.log(
                model=model,
                input_tokens=10,
                output_tokens=1,
                cost=0.01,
                latency_ms=5,
                status_code=200,
                endpoint="local",
            )
        assert monitor.flush()
    finally:
        monitor.stop()
    monkeypatch.setattr("tokenpak._paths.monitor_db", lambda *a, **k: home / "monitor.db")
    payload = _doctor_json(monkeypatch, tmp_path)
    shown = [c for c in payload["checks"] if c["check"] == "spend_guard_model_limits"]
    assert [c["status"] for c in shown] == ["pass", "pass"]
    both, window = (c["message"] for c in shown)
    assert "gpt-6.3-astra" in both and "hold at 829,800 input tokens (90% of the window)" in both
    assert "hold at 300,000 input + output tokens (your fixed limit)" in both
    assert "claude-sonnet-4-5" in window and "your fixed limit" not in window
    assert all(c["detail"].endswith("source=configuration") for c in shown)


def _guard_checks(monkeypatch, tmp_path, summary):
    """The checks of the guard while a proxy runs that gives this ``summary``."""
    asked = []

    def get(path, port=None, timeout=3):
        asked.append(path)
        return summary if path.startswith("/v1/guard/summary") else {}

    _prepare_doctor(monkeypatch, tmp_path)
    monkeypatch.setattr(doctor, "_proxy_get", get)
    captured = StringIO()
    with patch("sys.stdout", captured):
        doctor.run_doctor(output_json=True)
    assert "/v1/guard/summary?hours=168" in asked
    text = captured.getvalue()
    checks = json.loads(text[text.rfind("\n{") + 1 :])["checks"]
    (guard,) = [c for c in checks if c["check"] == "spend_guard"]
    return guard, [c for c in checks if c["check"] == "spend_guard_model_limits"]


LIMITS = {"model": "gpt-x", "text": "hold at 7", "rules": ["window_percent"], "context_window": 7}


@pytest.mark.parametrize("answer", ["limits", "old proxy", "unknown shape"])
def test_doctor_shows_the_token_limits_that_the_running_proxy_uses(monkeypatch, tmp_path, answer):
    """Its settings can be older than the file, or from another environment."""
    summary = {
        "limits": {"model_limits": [LIMITS] * 7},
        "old proxy": {"config": {}},
        "unknown shape": {"model_limits": [{"model": "gpt-x"}]},
    }[answer]
    guard, shown = _guard_checks(monkeypatch, tmp_path, summary)
    assert guard["status"] == "pass"
    assert len(shown) == (5 if answer == "limits" else 0)
    for check in shown:
        assert "gpt-x — hold at 7" in check["message"]
        assert check["detail"] == "rules=window_percent window=7 source=running proxy"


@pytest.mark.parametrize("here", ["1", "0", "no value"])
def test_doctor_says_that_the_guard_of_the_running_proxy_is_off(monkeypatch, tmp_path, here):
    """Also when the settings of this terminal do not work."""
    monkeypatch.setenv("TOKENPAK_GUARD_ENABLED", here)
    summary = {"config": {"enabled": False}, "model_limits": [LIMITS]}
    guard, shown = _guard_checks(monkeypatch, tmp_path, summary)
    assert guard["status"] == "warn" and "disabled in the running proxy" in guard["message"]
    assert shown == []


@pytest.mark.parametrize("limits", ["served", "older proxy"])
def test_doctor_says_that_the_guard_of_the_running_proxy_is_on(monkeypatch, tmp_path, limits):
    monkeypatch.setenv("TOKENPAK_GUARD_ENABLED", "0")
    summary = {"config": {"enabled": True}}
    if limits == "served":
        summary["model_limits"] = [LIMITS]
    guard, (shown,) = _guard_checks(monkeypatch, tmp_path, summary)
    assert guard["status"] == "pass" and "enabled in the running proxy" in guard["message"]
    assert "disabled in the configuration or the environment of this terminal" in guard["detail"]
    if limits == "served":
        assert shown["status"] == "pass" and "gpt-x — hold at 7" in shown["message"]
    else:
        assert shown["status"] == "warn" and "older version" in shown["detail"]


@pytest.mark.parametrize("here", ["1", "0"])
def test_doctor_shows_no_local_limits_when_the_proxy_cannot_read_its_own(
    monkeypatch, tmp_path, here
):
    monkeypatch.setenv("TOKENPAK_GUARD_ENABLED", here)
    summary = {"config": {"enabled": True}, "model_limits": None}
    _, (shown,) = _guard_checks(monkeypatch, tmp_path, summary)
    assert shown["status"] == "warn" and "could not read the models" in shown["message"]
    assert "the running proxy could not read" in shown["detail"]


def test_doctor_prints_no_control_characters_of_the_proxy(monkeypatch, tmp_path):
    used = {**LIMITS, "model": "gpt-x\x1b[2J", "text": "hold\r at 7", "rules": ["a\x07"]}
    summary = {"config": {"enabled": True}, "model_limits": [used]}
    _, (shown,) = _guard_checks(monkeypatch, tmp_path, summary)
    assert "gpt-x?[2J — hold? at 7" in shown["message"] and "rules=a? " in shown["detail"]


def test_doctor_shows_the_fixed_limits_of_the_running_proxy(monkeypatch, tmp_path):
    monkeypatch.setenv("TOKENPAK_GUARD_BLOCK_TOKENS", "300000")
    config = {"enabled": True, "block_tokens": 400_000, "hard_block_cost_usd": 7.0}
    config["warn_tokens"] = "damaged"
    guard, _ = _guard_checks(monkeypatch, tmp_path, {"config": config, "model_limits": []})
    assert "block=$0/400K, hard=$7/1M" in guard["message"]


def test_doctor_says_when_a_hard_stop_is_below_the_hold(monkeypatch, tmp_path):
    monkeypatch.setenv("TOKENPAK_GUARD_BLOCK_COST_USD", "10")
    monkeypatch.setenv("TOKENPAK_GUARD_HARD_BLOCK_COST_USD", "5")
    check = _find_check(_doctor_json(monkeypatch, tmp_path), "spend_guard_low_hard_stop")
    assert check["status"] == "warn"
    assert "requests between the two are refused, not held" in check["message"]


def test_doctor_says_when_it_cannot_read_the_models_used_last(monkeypatch, tmp_path):
    path = tmp_path / "home" / ".tpk" / "monitor.db"
    path.parent.mkdir(parents=True)
    path.write_bytes(b"no database")
    monkeypatch.setattr("tokenpak._paths.monitor_db", lambda *a, **k: path)
    check = _find_check(_doctor_json(monkeypatch, tmp_path), "spend_guard_model_limits")
    assert check["status"] == "warn" and "could not read the models" in check["message"]


def test_doctor_hides_a_secret_in_the_name_of_a_model(monkeypatch, tmp_path):
    from tokenpak.proxy.monitor import Monitor

    secret = "AKIA" + "QZ7RTYLK3MNBV8WX"
    _prepare_doctor(monkeypatch, tmp_path)
    path = tmp_path / "home" / ".tpk" / "monitor.db"
    monitor = Monitor(db_path=str(path))
    try:
        monitor.log(
            model=f"claude-sonnet-4-5-{secret}",
            input_tokens=10,
            output_tokens=1,
            cost=0.01,
            latency_ms=5,
            status_code=200,
            endpoint="local",
        )
        assert monitor.flush()
    finally:
        monitor.stop()
    monkeypatch.setattr("tokenpak._paths.monitor_db", lambda *a, **k: path)
    payload = _doctor_json(monkeypatch, tmp_path)
    (check,) = [c for c in payload["checks"] if c["check"] == "spend_guard_model_limits"]
    assert (secret in json.dumps(check), "window=200000" in check["detail"]) == (False, True)


@pytest.mark.parametrize("version,ok", [((3, 10, 14), False), ((3, 11, 0), True)])
def test_doctor_requires_the_python_version_of_the_package(monkeypatch, tmp_path, version, ok):
    class _Sys:
        version_info = namedtuple("version_info", "major minor micro")(*version)

        def __getattr__(self, name):
            return getattr(sys, name)

    monkeypatch.setattr(doctor, "sys", _Sys())
    check = _find_check(_doctor_json(monkeypatch, tmp_path), "python_version")
    assert check["status"] == ("pass" if ok else "fail")
    assert ok or "requires ≥3.11" in json.dumps(check, ensure_ascii=False)

    monkeypatch.setattr(cli_doctor, "sys", _Sys())
    monkeypatch.setattr("urllib.request.urlopen", Mock(side_effect=OSError("no proxy")))
    captured = StringIO()
    with patch("sys.stdout", captured), suppress(SystemExit):
        cli_doctor.cmd_doctor(SimpleNamespace(fix=False))
    assert ("requires ≥3.11" in captured.getvalue()) is not ok
