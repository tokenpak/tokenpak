# SPDX-License-Identifier: Apache-2.0
"""Codex MCP launch failures in a disposable home. Never invoke a real client."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from tokenpak.cli.commands import uninstall as cli
from tokenpak.companion.codex import mcp_config, uninstall

PRIVATE = "fixture-command-data"
PROFILE = "fixture-profile-value"


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setattr(Path, "home", staticmethod(lambda: tmp_path))
    monkeypatch.setenv("TOKENPAK_HOME", str(tmp_path / "store"))
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex"))
    monkeypatch.setenv("TOKENPAK_CODEX_SESSION_MODE", "shared")
    monkeypatch.setattr(cli, "_stop_proxy", lambda: ("noop", "fixture"))
    monkeypatch.setattr(uninstall, "uninstall_skills", lambda: [])
    return tmp_path


def _stub(monkeypatch, step, failure, *, absent_message: str | None = None):
    calls = []

    def run(cmd, **kwargs):
        assert Path(cmd[0]).stem.lower() == "codex" and cmd[1] == "mcp"
        calls.append(cmd[2])
        if cmd[2] == step:
            if failure is subprocess.TimeoutExpired:
                raise failure(cmd + [PRIVATE], kwargs["timeout"])
            if failure is not None:
                raise failure(PRIVATE)
            stderr = absent_message if absent_message is not None else PRIVATE
            return subprocess.CompletedProcess(cmd, 1, "", stderr)
        if step == "add" and cmd[2] == "get":
            return subprocess.CompletedProcess(
                cmd, 1, "", f"No MCP server named '{mcp_config.SERVER_NAME}' found"
            )
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(mcp_config, "_codex_executable", lambda: "codex")
    monkeypatch.setattr(
        mcp_config,
        "subprocess",
        SimpleNamespace(run=run, TimeoutExpired=subprocess.TimeoutExpired),
    )
    return calls


def _safe(captured):
    output = captured.out + captured.err
    assert PRIVATE not in output and PROFILE not in output
    return output.lower()


@pytest.mark.parametrize("step", ["get", "add"])
@pytest.mark.parametrize("failure", [PermissionError, OSError, subprocess.TimeoutExpired])
def test_registration_cannot_confirm_the_step(home, monkeypatch, capsys, step, failure):
    calls = _stub(monkeypatch, step, failure)
    assert mcp_config.register({"TOKENPAK_COMPANION_PROFILE": PROFILE}) is False
    assert calls == (["get"] if step == "get" else ["get", "add"])
    assert "not checked" in _safe(capsys.readouterr())


def test_add_rejection_does_not_echo_codex_output(home, monkeypatch, capsys):
    _stub(monkeypatch, "add", None)
    assert mcp_config.register({"TOKENPAK_COMPANION_PROFILE": PROFILE}) is False
    assert "failed" in _safe(capsys.readouterr())


@pytest.mark.parametrize("operation", ["is_registered", "unregister"])
def test_public_boolean_does_not_claim_an_unchecked_result(home, monkeypatch, capsys, operation):
    calls = _stub(monkeypatch, "get", PermissionError)
    assert getattr(mcp_config, operation)() is False
    assert calls == ["get"]
    assert "not checked" in _safe(capsys.readouterr())


@pytest.mark.parametrize("step", ["get", "remove"])
@pytest.mark.parametrize("failure", [PermissionError, OSError, subprocess.TimeoutExpired])
@pytest.mark.parametrize("surface", ["codex", "text", "json"])
def test_uninstall_continues_and_reports_unchecked_mcp(
    home, monkeypatch, capsys, step, failure, surface
):
    calls = _stub(monkeypatch, step, failure)
    cleaned = []
    monkeypatch.setattr(
        uninstall, "clean_rates_snapshot", lambda: (cleaned.append("rates") or True, "removed")
    )
    if surface == "codex":
        rc = uninstall.run()
    else:
        rc = cli.run_uninstall(soft=True, output_json=surface == "json")
    captured = capsys.readouterr()
    output = _safe(captured)
    assert calls == (["get"] if step == "get" else ["get", "remove"])
    assert cleaned == ["rates"]
    # Standalone codex uninstall preserves non-zero incomplete exit status (B9);
    # top-level uninstall records MCP as skipped/not-checked and continues.
    assert rc == (1 if surface == "codex" else 0)
    assert "warning" in output and "mcp" in output and "not checked" in output
    assert "[ok] mcp registration" not in output
    assert "codex companion install reversed" not in output
    if surface == "json":
        receipt = json.loads(captured.out)
        assert receipt["errors"] == 0
        codex = next(row for row in receipt["operations"] if "Codex" in row["op"])
        assert codex["outcome"] == "skip"
        assert "not checked" in codex["detail"] and "MCP" in codex["detail"]


def test_confirmed_missing_registration_stays_a_quiet_noop(home, monkeypatch, capsys):
    calls = _stub(
        monkeypatch,
        "get",
        None,
        absent_message=f"No MCP server named '{mcp_config.SERVER_NAME}' found",
    )
    assert mcp_config.is_registered() is False
    assert mcp_config.unregister() is True
    assert cli.run_uninstall(soft=True, output_json=True) == 0
    captured = capsys.readouterr()
    assert calls == ["get"] * 3
    assert "not checked" not in _safe(captured)
    receipt = json.loads(captured.out)
    codex = next(row for row in receipt["operations"] if "Codex" in row["op"])
    assert codex["outcome"] == "done"


def test_unrecognized_exit_1_from_get_reports_unavailable(home, monkeypatch, capsys):
    calls = []

    def run(cmd, **kwargs):
        assert Path(cmd[0]).stem.lower() == "codex" and cmd[1] == "mcp"
        calls.append(cmd[2])
        return subprocess.CompletedProcess(cmd, 1, "", PRIVATE)

    monkeypatch.setattr(mcp_config, "_codex_executable", lambda: "codex")
    monkeypatch.setattr(
        mcp_config,
        "subprocess",
        SimpleNamespace(run=run, TimeoutExpired=subprocess.TimeoutExpired),
    )
    assert mcp_config.is_registered() is False
    assert mcp_config.unregister() is False
    assert uninstall.run() == 1
    captured = capsys.readouterr()
    assert calls == ["get", "list"] * 3
    assert "not checked" in _safe(captured)


def test_missing_codex_binary_reports_unavailable_verification(home, monkeypatch, capsys):
    calls = _stub(monkeypatch, "get", FileNotFoundError)
    assert mcp_config.is_registered() is False
    assert mcp_config.unregister() is False
    assert uninstall.run() == 1
    capsys.readouterr()
    assert cli.run_uninstall(soft=True, output_json=True) == 0
    captured = capsys.readouterr()
    assert calls == ["get"] * 4
    assert "not checked" in _safe(captured)
    receipt = json.loads(captured.out)
    codex = next(row for row in receipt["operations"] if "Codex" in row["op"])
    assert codex["outcome"] == "skip" and "not checked" in codex["detail"]


def test_completed_removal_is_still_reported(home, monkeypatch, capsys):
    calls = _stub(monkeypatch, "", None)
    assert cli.run_uninstall(soft=True, output_json=True) == 0
    captured = capsys.readouterr()
    assert calls == ["get", "remove"]
    assert "not checked" not in _safe(captured)
    receipt = json.loads(captured.out)
    codex = next(row for row in receipt["operations"] if "Codex" in row["op"])
    assert codex["outcome"] == "done"


@pytest.mark.parametrize("failure", [FileNotFoundError, None])
def test_failed_remove_after_successful_lookup_is_not_a_clean_uninstall(
    home, monkeypatch, capsys, failure
):
    calls = _stub(monkeypatch, "remove", failure)
    expected_rc = 0 if failure is FileNotFoundError else 1
    assert cli.run_uninstall(soft=True, output_json=True) == expected_rc
    captured = capsys.readouterr()
    _safe(captured)
    assert calls == ["get", "remove"]
    receipt = json.loads(captured.out)
    codex = next(row for row in receipt["operations"] if "Codex" in row["op"])
    if failure is FileNotFoundError:
        assert codex["outcome"] == "skip" and "not checked" in codex["detail"]
    else:
        assert codex["outcome"] == "fail" and receipt["errors"] == 1


def test_unchecked_mcp_does_not_stop_hard_cleanup(home, monkeypatch, capsys):
    _stub(monkeypatch, "get", PermissionError)
    monkeypatch.setattr(cli._installation, "removal_command", lambda: None)
    monkeypatch.setattr(cli, "_check_no_proxy", lambda: ("noop", "fixture"))
    config = home / "store" / "config.yaml"
    config.parent.mkdir()
    config.write_text("{}", encoding="utf-8")
    assert cli.run_uninstall(hard=True, yes=True, output_json=True) == 0
    captured = capsys.readouterr()
    _safe(captured)
    assert not config.exists()
    receipt = json.loads(captured.out)
    codex = next(row for row in receipt["operations"] if "Codex" in row["op"])
    assert codex["outcome"] == "skip" and "not checked" in codex["detail"]


def test_unchecked_mcp_does_not_hide_other_cleanup_errors(home, monkeypatch, capsys):
    _stub(monkeypatch, "get", PermissionError)

    def fail():
        raise OSError("fixture rates cleanup failed")

    monkeypatch.setattr(uninstall, "clean_rates_snapshot", fail)
    assert cli.run_uninstall(soft=True, output_json=True) == 1
    captured = capsys.readouterr()
    assert "not checked" in _safe(captured)
    assert json.loads(captured.out)["errors"] == 1


_NAME = mcp_config.SERVER_NAME


def _codex_config(home, text: str) -> Path:
    file = home / "codex" / "config.toml"
    file.parent.mkdir()
    file.write_bytes(text.encode("utf-8"))
    return file


@pytest.mark.parametrize(
    "config",
    [
        f'[mcp_servers.{_NAME}]\ncommand = "x"\n',
        f'[mcp_servers.{_NAME}]\ncommand = "x"\nbroken = [\n',
        f'\ufeff[mcp_servers."{_NAME}"]\r\ncommand = "x"\r\n',
        f'[mcp_servers]\n{_NAME} = {{ command = "x" }}\n',
        f"\ufeff[mcp_servers.{_NAME}.env]\nbroken = [\n",
        f'[mcp_servers."{_NAME}".env]\nbroken = [\n',
    ],
    ids=[
        "as Codex writes it",
        "not valid",
        "with a mark and quotes",
        "in one line",
        "with a mark, not valid",
        "with quotes, not valid",
    ],
)
@pytest.mark.parametrize("codex", ["missing", "no answer"])
def test_a_registration_that_stays_is_an_error_of_the_uninstall(
    home, monkeypatch, capsys, codex, config
):
    """Codex cannot be asked, but its file still has the entry. This is no success."""
    _stub(monkeypatch, "get", subprocess.TimeoutExpired)
    if codex == "missing":
        monkeypatch.setattr(mcp_config, "_codex_executable", lambda: None)
    file = _codex_config(home, config)
    before = file.read_bytes()
    assert cli.run_uninstall(soft=True) == 1
    output = capsys.readouterr().out
    assert f"[!!] MCP registration: not checked. Remove {_NAME} from {file} by hand" in output
    assert "codex companion install reversed" not in output
    assert file.read_bytes() == before


def test_a_configuration_that_cannot_be_opened_is_an_error_too(home, monkeypatch, capsys):
    monkeypatch.setattr(mcp_config, "_codex_executable", lambda: None)
    (home / "codex" / "config.toml").mkdir(parents=True)
    assert cli.run_uninstall(soft=True) == 1
    assert "[!!] MCP registration: not checked" in capsys.readouterr().out


@pytest.mark.parametrize(
    "config",
    [
        None,
        'model = "mine"\n',
        "broken = [\n",
        f'[mcp_servers.{_NAME}-mine]\ncommand = "x"\n',
        f'\ufeff[mcp_servers.{_NAME}-mine]\ncommand = "x"\n',
        f"[mcp_servers.{_NAME}-mine]\nbroken = [\n",
        f'[mcp_servers."{_NAME}.local"]\nbroken = [\n',
        f"# [mcp_servers.{_NAME}]\nbroken = [\n",
        f'notes = """\n[mcp_servers.{_NAME}]\n"""\n',
    ],
    ids=[
        "no file",
        "no servers",
        "not valid",
        "a similar name",
        "a similar name and a mark",
        "a similar name, not valid",
        "a similar name with a dot, not valid",
        "a comment, not valid",
        "only in a text",
    ],
)
def test_no_registration_and_no_codex_is_no_error(home, monkeypatch, capsys, config):
    monkeypatch.setattr(mcp_config, "_codex_executable", lambda: None)
    if config is not None:
        _codex_config(home, config)
    assert cli.run_uninstall(soft=True) == 0
    assert "[?] MCP registration: not checked" in capsys.readouterr().out
