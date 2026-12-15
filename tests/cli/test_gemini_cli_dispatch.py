# SPDX-License-Identifier: Apache-2.0
"""CLI dispatch, flag validation, and integrate tests for ``tokenpak gemini``."""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

from tokenpak._cli_core import _gemini_namespace_from_tail, cmd_gemini
from tokenpak.cli.commands.integrate import INTEGRATIONS, run_integrate

REPO_ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture(autouse=True)
def _restore_companion_budget(monkeypatch):
    """``cmd_gemini`` sets the budget in this process; undo it after each test.

    ``monkeypatch.delenv`` on an absent variable records nothing to undo, so
    setting it first is what makes the teardown remove a value set later.
    """
    monkeypatch.setenv("TOKENPAK_COMPANION_BUDGET", "")
    monkeypatch.delenv("TOKENPAK_COMPANION_BUDGET")


class TestGeminiNamespaceParsing:
    def test_extracts_client_budget_and_install_only_preserving_passthrough(self):
        ns = _gemini_namespace_from_tail(
            [
                "--client",
                "antigravity",
                "--budget",
                "5.5",
                "--install-only",
                "--model",
                "gemini-pro",
                "-p",
                "hi",
            ]
        )
        assert ns.command == "gemini"
        assert ns.client == "antigravity"
        assert ns.budget == 5.5
        assert ns.install_only is True
        assert ns.args == ["--model", "gemini-pro", "-p", "hi"]

    def test_supports_equals_syntax_and_double_dash_separator(self):
        ns = _gemini_namespace_from_tail(
            ["--client=gemini", "--budget=2.25", "--", "--client", "passthrough", "--budget", "99"]
        )
        assert ns.client == "gemini"
        assert ns.budget == 2.25
        # Native arguments after the separator are kept apart from TokenPak's.
        assert ns.args == []
        assert ns.native_args == ["--client", "passthrough", "--budget", "99"]

    @pytest.mark.parametrize(
        "tail",
        [
            ["--budget"],
            ["--budget", "abc"],
            ["--budget", "nan"],
            ["--budget", "inf"],
            ["--budget", "-1"],
            ["--budget=-0.5"],
            ["--client"],
        ],
    )
    def test_invalid_tokenpak_flags_exit_2(self, tail):
        with pytest.raises(SystemExit) as exc:
            _gemini_namespace_from_tail(tail)
        assert exc.value.code == 2

    def test_cmd_gemini_routes_doctor_and_uninstall_with_client_flag(self):
        ns_doc = _gemini_namespace_from_tail(["--client", "gemini", "doctor"])
        with patch("tokenpak.companion.gemini.doctor.main", return_value=0) as mock_doc:
            with pytest.raises(SystemExit) as exc:
                cmd_gemini(ns_doc)
        assert exc.value.code == 0
        mock_doc.assert_called_once_with([], client="gemini")

        ns_un = _gemini_namespace_from_tail(["uninstall", "--client", "antigravity"])
        with patch("tokenpak.companion.gemini.uninstall.main", return_value=0) as mock_un:
            with pytest.raises(SystemExit) as exc:
                cmd_gemini(ns_un)
        assert exc.value.code == 0
        mock_un.assert_called_once_with([], client="antigravity")


class TestGeminiCliSubprocess:
    def test_help_exits_zero_and_creates_no_files(self, tmp_path):
        home = tmp_path / "empty-home"
        home.mkdir()
        env = dict(os.environ)
        env["HOME"] = str(home)
        env["USERPROFILE"] = str(home)
        env.pop("TOKENPAK_HOME", None)

        res = subprocess.run(
            [sys.executable, "-m", "tokenpak.cli", "gemini", "--help"],
            capture_output=True,
            text=True,
            cwd=str(REPO_ROOT),
            env=env,
            timeout=60,
        )
        assert res.returncode == 0
        assert "tokenpak gemini" in res.stdout.lower()
        assert "--client" in res.stdout
        assert "doctor" in res.stdout
        assert "uninstall" in res.stdout
        assert list(home.iterdir()) == []


class TestIntegrateGeminiAndAntigravity:
    @pytest.mark.parametrize("key", ["antigravity", "gemini"])
    def test_registered_in_integrations_and_prints_instructions(self, key, capsys):
        assert any(i.key == key for i in INTEGRATIONS)
        args = argparse.Namespace(
            client=key,
            all=False,
            proxy_url="http://localhost:8766",
            apply=False,
            revert=False,
        )
        with patch("tokenpak.cli.commands.integrate._is_interactive", return_value=False):
            rc = run_integrate(args)
        assert rc == 0
        out = capsys.readouterr().out
        assert "tokenpak gemini" in out


def _fake_native_client(tmp_path: Path, name: str) -> Path:
    """Write a fake native client that records its argv as JSON and exits 0."""
    script = tmp_path / f"{name}_client.py"
    script.write_text(
        "import json, os, sys\n"
        "with open(os.environ['FAKE_CLIENT_LOG'], 'a', encoding='utf-8') as f:\n"
        "    f.write(json.dumps(sys.argv[1:]) + '\\n')\n",
        encoding="utf-8",
    )
    if os.name == "nt":
        launcher = tmp_path / f"{name}.cmd"
        launcher.write_text(f'@"{sys.executable}" "{script}" %*\r\n', encoding="utf-8")
    else:
        launcher = tmp_path / name
        launcher.write_text(
            f'#!/bin/sh\nexec "{sys.executable}" "{script}" "$@"\n', encoding="utf-8"
        )
        launcher.chmod(0o755)
    return launcher


def _subprocess_env(tmp_path: Path, **extra: str) -> dict[str, str]:
    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    env = {k: v for k, v in os.environ.items() if not k.startswith(("TOKENPAK_", "GOOGLE_"))}
    env.update(
        HOME=str(home),
        USERPROFILE=str(home),
        TOKENPAK_HOME=str(tmp_path / "tokenpak-home"),
        TOKENPAK_COMPANION_JOURNAL_DIR=str(tmp_path / "journal"),
        TOKENPAK_PROXY_URL="http://127.0.0.1:9",
        FAKE_CLIENT_LOG=str(tmp_path / "argv.jsonl"),
    )
    env.update(extra)
    return env


class TestGeminiNativeSeparatorEndToEnd:
    @pytest.mark.parametrize(
        "native",
        [["doctor"], ["uninstall", "--client", "antigravity"], ["--install-only", "-p", "a b"]],
        ids=["doctor", "uninstall", "install-only"],
    )
    def test_words_after_separator_reach_the_client(self, tmp_path, native):
        client = _fake_native_client(tmp_path, "gemini")
        env = _subprocess_env(tmp_path, TOKENPAK_GEMINI_BINARY=str(client))
        res = subprocess.run(
            [sys.executable, "-m", "tokenpak.cli", "gemini", "--client", "gemini", "--", *native],
            capture_output=True,
            text=True,
            cwd=str(REPO_ROOT),
            env=env,
            timeout=120,
        )
        assert res.returncode == 0, res.stderr
        import json

        lines = (tmp_path / "argv.jsonl").read_text(encoding="utf-8").splitlines()
        assert [json.loads(line) for line in lines] == [native]
        assert "tokenpak gemini doctor:" not in res.stdout
        assert "tokenpak gemini uninstall:" not in res.stdout


class TestGeminiThroughTheArgparseRoute:
    """A global flag before ``gemini`` sends the command through ``build_parser``."""

    @pytest.mark.parametrize("budget", ["inf", "nan", "-5", "1e400", "-0.5"])
    def test_budget_rule_is_the_same(self, budget, monkeypatch):
        from tokenpak._cli_core import build_parser

        monkeypatch.delenv("TOKENPAK_COMPANION_BUDGET", raising=False)
        ns = build_parser().parse_args(
            ["--db", "x", "gemini", "--budget", budget, "--install-only"]
        )
        with (
            patch("tokenpak.companion.gemini.launcher.main", return_value=0) as launch,
            pytest.raises(SystemExit) as exc,
        ):
            cmd_gemini(ns)
        assert exc.value.code == 2
        launch.assert_not_called()
        assert "TOKENPAK_COMPANION_BUDGET" not in os.environ

    @pytest.mark.parametrize("word", ["doctor", "uninstall"])
    def test_words_after_separator_reach_the_client(self, word):
        from tokenpak._cli_core import build_parser

        ns = build_parser().parse_args(["--db", "x", "gemini", "--client", "gemini", "--", word])
        with (
            patch("tokenpak.companion.gemini.launcher.main", return_value=0) as launch,
            patch(f"tokenpak.companion.gemini.{word}.main", return_value=0) as sub,
            pytest.raises(SystemExit),
        ):
            cmd_gemini(ns)
        sub.assert_not_called()
        launch.assert_called_once_with(args=[word], client="gemini", install_only=False)

    def test_valid_budget_and_subcommand_still_work(self, monkeypatch):
        from tokenpak._cli_core import build_parser

        monkeypatch.delenv("TOKENPAK_COMPANION_BUDGET", raising=False)
        ns = build_parser().parse_args(["--db", "x", "gemini", "--budget", "2.5", "doctor"])
        with (
            patch("tokenpak.companion.gemini.doctor.main", return_value=0) as doc,
            pytest.raises(SystemExit) as exc,
        ):
            cmd_gemini(ns)
        assert exc.value.code == 0
        doc.assert_called_once_with([], client=None)
        assert os.environ["TOKENPAK_COMPANION_BUDGET"] == "2.5"


def _dispatch_gemini(monkeypatch, argv):
    """Run the real ``main`` with stand-in launch, doctor and uninstall.

    Returns ``(exit code, [(target, args, kwargs)], budget at that call)``.
    """
    from tokenpak import _cli_core

    calls: list[tuple[str, tuple, dict]] = []
    seen: list[str | None] = []

    def recorder(name):
        def record(*args, **kwargs):
            calls.append((name, args, kwargs))
            seen.append(os.environ.get("TOKENPAK_COMPANION_BUDGET"))
            return 0

        return record

    monkeypatch.setattr(sys, "argv", ["tokenpak", *argv])
    monkeypatch.setattr(_cli_core, "_is_first_run", lambda: False)
    monkeypatch.setattr(_cli_core, "_maybe_prompt_for_update", lambda *a, **k: None)
    for name in ("launcher", "doctor", "uninstall"):
        monkeypatch.setattr(f"tokenpak.companion.gemini.{name}.main", recorder(name))
    with pytest.raises(SystemExit) as stopped:
        _cli_core.main()
    return stopped.value.code, calls, seen


class TestArgparseRouteMatchesDirectRoute:
    """TokenPak flags after a word and before ``--`` are read on both routes."""

    @pytest.mark.parametrize(
        "tail",
        [
            ["hello", "--budget", "5"],
            ["hello", "--budget=5"],
            ["doctor", "--client", "gemini"],
            ["uninstall", "--client=antigravity"],
            ["hello", "--install-only"],
            ["hello", "--", "--budget", "5", "doctor"],
            ["--budget", "1", "hello", "--budget", "4"],
            ["--client", "gemini", "hello", "--client", "antigravity"],
            ["--", "doctor"],
        ],
    )
    def test_same_call_and_budget(self, monkeypatch, tail):
        direct = _dispatch_gemini(monkeypatch, ["gemini", *tail])
        monkeypatch.delenv("TOKENPAK_COMPANION_BUDGET", raising=False)
        routed = _dispatch_gemini(monkeypatch, ["--db", "x", "gemini", *tail])
        assert routed == direct
        assert direct[0] == 0

    @pytest.mark.parametrize("value", ["inf", "nan", "-1", "1e400", "abc", ""])
    def test_budget_after_a_word_follows_the_rule(self, monkeypatch, capsys, value):
        code, calls, _ = _dispatch_gemini(
            monkeypatch, ["--db", "x", "gemini", "hello", "--budget", value]
        )
        assert code == 2
        assert calls == []
        assert "TOKENPAK_COMPANION_BUDGET" not in os.environ
        assert "Traceback" not in capsys.readouterr().err

    def test_budget_does_not_leak_out_of_a_test(self):
        assert "TOKENPAK_COMPANION_BUDGET" not in os.environ


@pytest.mark.skipif(os.name != "nt", reason="cmd.exe runs .cmd clients only on Windows")
class TestBatchFileClientEndToEnd:
    def test_cmd_special_characters_never_reach_cmd_exe(self, tmp_path):
        client = _fake_native_client(tmp_path, "gemini")
        assert client.suffix == ".cmd"
        env = _subprocess_env(tmp_path, TOKENPAK_GEMINI_BINARY=str(client), SECRETVAR="expanded")
        res = subprocess.run(
            [
                sys.executable,
                "-m",
                "tokenpak.cli",
                "gemini",
                "--client",
                "gemini",
                "--",
                "-p",
                "R&echo.pwned>INJECTED.txt",
                "-p",
                "100%SECRETVAR%",
            ],
            capture_output=True,
            text=True,
            cwd=str(tmp_path),
            env=env,
            timeout=120,
        )
        assert res.returncode == 2, res.stderr
        assert "cmd.exe" in res.stderr
        assert not (tmp_path / "INJECTED.txt").exists()
        assert not (tmp_path / "argv.jsonl").exists()

    def test_plain_arguments_still_reach_the_client(self, tmp_path):
        client = _fake_native_client(tmp_path, "gemini")
        env = _subprocess_env(tmp_path, TOKENPAK_GEMINI_BINARY=str(client))
        res = subprocess.run(
            [
                sys.executable,
                "-m",
                "tokenpak.cli",
                "gemini",
                "--client",
                "gemini",
                "--",
                "-p",
                "hello world",
                "--model",
                "m",
            ],
            capture_output=True,
            text=True,
            cwd=str(tmp_path),
            env=env,
            timeout=120,
        )
        assert res.returncode == 0, res.stderr
        import json

        lines = (tmp_path / "argv.jsonl").read_text(encoding="utf-8").splitlines()
        assert [json.loads(line) for line in lines] == [["-p", "hello world", "--model", "m"]]
