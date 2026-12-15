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
        ns = build_parser().parse_args(["--db", "x", "gemini", "--budget", "2.5", "hello"])
        with (
            patch("tokenpak.companion.gemini.launcher.main", return_value=0) as launch,
            pytest.raises(SystemExit) as exc,
        ):
            cmd_gemini(ns)
        assert exc.value.code == 0
        launch.assert_called_once_with(args=["hello"], client=None, install_only=False)
        assert os.environ["TOKENPAK_COMPANION_BUDGET"] == "2.5"

        ns = build_parser().parse_args(["--db", "x", "gemini", "doctor"])
        with (
            patch("tokenpak.companion.gemini.doctor.main", return_value=0) as doc,
            pytest.raises(SystemExit) as exc,
        ):
            cmd_gemini(ns)
        assert exc.value.code == 0
        doc.assert_called_once_with([], client=None)

    def test_budget_with_doctor_is_refused(self, monkeypatch, capsys):
        """``doctor`` launches nothing, so a budget given with it is a mistake."""
        from tokenpak._cli_core import build_parser

        ns = build_parser().parse_args(["--db", "x", "gemini", "--budget", "2.5", "doctor"])
        with (
            patch("tokenpak.companion.gemini.doctor.main", return_value=0) as doc,
            pytest.raises(SystemExit) as exc,
        ):
            cmd_gemini(ns)
        assert exc.value.code == 2
        doc.assert_not_called()
        assert "TOKENPAK_COMPANION_BUDGET" not in os.environ
        assert "--budget only applies when launching a client" in capsys.readouterr().err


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
            ["--install-only", "--client", "gemini"],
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

    @pytest.mark.parametrize(
        "tail",
        [
            ["hello", "--budget", "5"],
            ["hello", "--budget=5"],
            ["--budget", "1", "hello", "--budget", "4"],
            ["hello", "--client", "gemini"],
            ["--client", "gemini", "hello", "--client=antigravity"],
            ["--install-only", "--client", "gemini"],
            ["hello", "--", "--budget", "5", "--client", "agy"],
        ],
    )
    def test_same_call_after_an_abbreviated_option(self, monkeypatch, tail):
        """``--d x`` still goes through argparse and ``cmd_gemini``'s own reading."""
        direct = _dispatch_gemini(monkeypatch, ["gemini", *tail])
        monkeypatch.delenv("TOKENPAK_COMPANION_BUDGET", raising=False)
        routed = _dispatch_gemini(monkeypatch, ["--d", "x", "gemini", *tail])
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

    @pytest.mark.parametrize(
        "tail",
        [
            ["-p", "hi"],
            ["--model", "m", "-p", "hi"],
            ["--cl", "agy", "hi"],
            ["--inst", "hi"],
            ["--b", "3", "hi"],
            ["--client", "gemini", "-p", "hi"],
            ["--budget", "2", "--model", "m"],
        ],
    )
    @pytest.mark.parametrize("glob", [["--db", "x"], ["--db=x"], ["--db", "x", "--db", "y"]])
    def test_client_flags_first_are_read_as_on_the_direct_route(self, monkeypatch, tail, glob):
        direct = _dispatch_gemini(monkeypatch, ["gemini", *tail])
        monkeypatch.delenv("TOKENPAK_COMPANION_BUDGET", raising=False)
        routed = _dispatch_gemini(monkeypatch, [*glob, "gemini", *tail])
        assert routed == direct
        assert direct[0] == 0

    def test_argparse_never_abbreviates_a_tokenpak_flag(self, monkeypatch, capsys):
        """An abbreviated global option still goes through argparse; it refuses ``--cl``."""
        code, calls, _ = _dispatch_gemini(monkeypatch, ["--d", "x", "gemini", "--cl", "agy", "hi"])
        assert code == 2
        assert calls == []

    def test_a_db_value_that_looks_like_an_option_goes_to_argparse(self, monkeypatch):
        """``--db -x`` is refused by argparse as before; it is not read as a db path."""
        code, calls, _ = _dispatch_gemini(monkeypatch, ["--db", "-x", "gemini", "hi"])
        assert code == 2
        assert calls == []

    @pytest.mark.parametrize("word", ["claude", "gemini"])
    @pytest.mark.parametrize("glob", [["--db", "reg.db"], ["--db=reg.db"]])
    def test_the_global_db_still_reaches_the_command(self, monkeypatch, word, glob):
        from tokenpak import _cli_core

        seen = []
        monkeypatch.setattr(sys, "argv", ["tokenpak", *glob, word, "hi"])
        monkeypatch.setattr(_cli_core, "_is_first_run", lambda: False)
        monkeypatch.setattr(_cli_core, "_maybe_prompt_for_update", lambda *a, **k: None)
        monkeypatch.setattr(_cli_core, f"cmd_{word}", lambda args: seen.append(args.db) or 0)
        _cli_core.main()
        assert seen == ["reg.db"]

    def test_wrapper_help_on_the_argparse_route(self, monkeypatch, capsys):
        code, calls, _ = _dispatch_gemini(monkeypatch, ["--db", "x", "gemini", "--help"])
        assert code == 0
        assert calls == []
        assert "tokenpak gemini" in capsys.readouterr().out


class TestGlobalOptionsBeforeTheCommand:
    """Help, ``--db`` and launch flags read the same way wherever they appear."""

    @pytest.mark.parametrize(
        "argv",
        [
            ["-h", "gemini"],
            ["--help", "gemini", "--client", "gemini"],
            ["--db", "x", "-h", "gemini", "-p", "hi"],
            ["-h", "--db=x", "gemini", "--budget", "5"],
            ["-h", "gemini", "--", "--client", "agy"],
            ["--he", "gemini", "--client", "gemini"],
            # Words argparse would refuse after the command: help still wins.
            ["-h", "gemini", "-p", "hi"],
            ["--help", "gemini", "--client"],
        ],
    )
    def test_help_before_gemini_launches_nothing(self, monkeypatch, capsys, argv):
        code, calls, seen = _dispatch_gemini(monkeypatch, argv)
        assert code == 0
        assert calls == []
        out = capsys.readouterr().out
        # The wrapper's own help, not the general help system's page.
        assert "tokenpak gemini" in out and "TokenPak flags:" in out
        assert os.environ.get("TOKENPAK_COMPANION_BUDGET") is None

    @pytest.mark.parametrize(
        "argv",
        [
            ["-h", "codex"],
            ["--db", "x", "--help", "codex", "exec", "y"],
            ["--he", "codex"],
            ["-h", "codex", "--receipt-out"],
        ],
    )
    def test_help_before_codex_runs_nothing(self, monkeypatch, capsys, argv):
        from tokenpak import _cli_core

        ran = []
        monkeypatch.setattr(sys, "argv", ["tokenpak", *argv])
        monkeypatch.setattr(_cli_core, "_is_first_run", lambda: False)
        monkeypatch.setattr(_cli_core, "_maybe_prompt_for_update", lambda *a, **k: None)
        monkeypatch.setattr(_cli_core, "cmd_codex", lambda args: ran.append(args))
        with pytest.raises(SystemExit) as stopped:
            _cli_core.main()
        assert stopped.value.code == 0
        assert ran == []
        out = capsys.readouterr().out
        assert "tokenpak codex" in out and "TokenPak flags:" in out

    @pytest.mark.parametrize("glob", [["--db", "x"], ["--db=x"], ["--db", "-1"]])
    def test_codex_after_db_still_reaches_codex(self, monkeypatch, glob):
        """Only help is read before ``codex``; ``--db`` leaves it to argparse as before."""
        from tokenpak import _cli_core

        ran = []
        monkeypatch.setattr(sys, "argv", ["tokenpak", *glob, "codex", "exec", "y"])
        monkeypatch.setattr(_cli_core, "_is_first_run", lambda: False)
        monkeypatch.setattr(_cli_core, "_maybe_prompt_for_update", lambda *a, **k: None)
        monkeypatch.setattr(
            _cli_core, "cmd_codex", lambda args: ran.append((args.command, args.db, args.args))
        )
        _cli_core.main()
        assert ran == [("codex", glob[-1].removeprefix("--db="), ["exec", "y"])]

    @pytest.mark.parametrize("argv", [["-h", "status"], ["--db", "x", "--help", "status"]])
    def test_help_before_another_command_runs_nothing(self, monkeypatch, capsys, argv):
        from tokenpak import _cli_core

        ran, asked = [], []
        monkeypatch.setattr(sys, "argv", ["tokenpak", *argv])
        monkeypatch.setattr(_cli_core, "_is_first_run", lambda: False)
        monkeypatch.setattr(_cli_core, "_maybe_prompt_for_update", lambda *a, **k: None)
        monkeypatch.setattr(_cli_core, "cmd_status", lambda args: ran.append(args))
        monkeypatch.setattr(_cli_core, "cmd_help", lambda args: asked.append(args.cmd_name))
        with pytest.raises(SystemExit) as stopped:
            _cli_core.main()
        assert stopped.value.code == 0
        assert ran == []
        assert asked == ["status"]

    def test_help_with_only_global_options_prints_quick_help(self, monkeypatch, capsys):
        from tokenpak import _cli_core

        shown = []
        monkeypatch.setattr(sys, "argv", ["tokenpak", "--db", "x", "-h"])
        monkeypatch.setattr(_cli_core, "_is_first_run", lambda: False)
        monkeypatch.setattr(_cli_core, "_maybe_prompt_for_update", lambda *a, **k: None)
        monkeypatch.setattr(_cli_core, "_print_quick_help", lambda: shown.append(True))
        with pytest.raises(SystemExit) as stopped:
            _cli_core.main()
        assert stopped.value.code == 0
        assert shown == [True]

    @pytest.mark.parametrize("word", ["claude", "gemini"])
    @pytest.mark.parametrize(
        "glob",
        [
            ["--db", "-1"],
            ["--db", "-"],
            ["--db", "-1.5"],
            ["--db", "-.5"],
            ["--db", "-x y"],
            ["--db", "claude"],
            ["--db", "gemini"],
            ["--db", "codex"],
            ["--db", "a", "--db", "-2"],
        ],
    )
    def test_a_db_value_argparse_accepts_takes_the_direct_route(self, monkeypatch, word, glob):
        """Every ``--db`` value argparse accepts reaches the command, read as on the direct route."""
        from tokenpak import _cli_core

        seen = []
        monkeypatch.setattr(sys, "argv", ["tokenpak", *glob, word, "-p", "hi", "--budget", "3"])
        monkeypatch.setattr(_cli_core, "_is_first_run", lambda: False)
        monkeypatch.setattr(_cli_core, "_maybe_prompt_for_update", lambda *a, **k: None)
        monkeypatch.setattr(
            _cli_core,
            f"cmd_{word}",
            lambda args: seen.append((args.db, args.budget, list(args.args))),
        )
        _cli_core.main()
        assert seen == [(glob[-1], 3.0, ["-p", "hi"])]

    @pytest.mark.parametrize("argv", [["--db", "x", "--", "gemini", "hi"], ["--", "gemini", "hi"]])
    def test_a_separator_before_the_command_is_left_to_argparse(self, monkeypatch, argv):
        """Argparse's own reading applies (Python 3.10 refuses it, 3.13 accepts it)."""
        from tokenpak import _cli_core

        seen = []
        monkeypatch.setattr(sys, "argv", ["tokenpak", *argv])
        monkeypatch.setattr(_cli_core, "_is_first_run", lambda: False)
        monkeypatch.setattr(_cli_core, "_maybe_prompt_for_update", lambda *a, **k: None)
        monkeypatch.setattr(
            _cli_core, "cmd_gemini", lambda args: seen.append(getattr(args, "native_args", None))
        )
        try:
            _cli_core.main()
        except SystemExit as stopped:
            assert stopped.code == 2
            assert seen == []
        else:
            # The argparse namespace, not the direct route's.
            assert seen == [None]

    @pytest.mark.parametrize("value", ["-x", "-1e5", "-h", "--client"])
    def test_a_db_value_argparse_refuses_is_still_refused(self, monkeypatch, value):
        code, calls, _ = _dispatch_gemini(monkeypatch, ["--db", value, "gemini", "hi"])
        assert code == 2
        assert calls == []

    @pytest.mark.parametrize(
        "argv",
        [
            ["gemini", "doctor", "--budget", "5"],
            ["gemini", "doctor", "--budget=5"],
            ["gemini", "--budget", "2", "doctor"],
            ["gemini", "uninstall", "--install-only"],
            ["gemini", "--install-only", "uninstall", "--client", "gemini"],
            ["gemini", "doctor", "--install-only", "--budget", "1"],
            ["--db", "x", "gemini", "doctor", "--budget", "5"],
            ["--d", "x", "gemini", "--budget", "5", "uninstall"],
            ["--d", "x", "gemini", "--install-only", "doctor"],
            ["--d", "x", "gemini", "doctor", "--install-only"],
        ],
    )
    def test_doctor_and_uninstall_refuse_launch_flags(self, monkeypatch, capsys, argv):
        code, calls, _ = _dispatch_gemini(monkeypatch, argv)
        assert code == 2
        assert calls == []
        assert "only applies when launching a client" in capsys.readouterr().err
        assert os.environ.get("TOKENPAK_COMPANION_BUDGET") is None

    @pytest.mark.parametrize(
        ("argv", "target", "sub_args"),
        [
            (["gemini", "doctor", "--", "--budget", "5"], "doctor", ["--", "--budget", "5"]),
            (["gemini", "uninstall", "--client", "gemini"], "uninstall", []),
            (["gemini", "hello", "--budget", "5", "doctor"], "launcher", None),
        ],
    )
    def test_launch_flags_elsewhere_are_unchanged(self, monkeypatch, argv, target, sub_args):
        code, calls, _ = _dispatch_gemini(monkeypatch, argv)
        assert code == 0
        assert [name for name, _a, _k in calls] == [target]
        if sub_args is not None:
            assert list(calls[0][1][0]) == sub_args


class TestInstallOnlyTakesNoClientArguments:
    @pytest.mark.parametrize(
        "argv",
        [
            ["gemini", "--install-only", "-p", "hello", "--model", "m"],
            ["gemini", "hello", "--install-only"],
            ["gemini", "--install-only", "--", "-p", "x"],
            ["--db", "x", "gemini", "--install-only", "hi"],
            ["--d", "x", "gemini", "--install-only", "hi"],
            ["--d", "x", "gemini", "hi", "--install-only"],
        ],
    )
    def test_client_arguments_are_refused(self, monkeypatch, capsys, argv):
        code, calls, _ = _dispatch_gemini(monkeypatch, argv)
        assert code == 2
        assert calls == []
        assert "--install-only" in capsys.readouterr().err

    @pytest.mark.parametrize(
        ("argv", "client"),
        [
            (["gemini", "--install-only"], None),
            (["gemini", "--install-only", "--client", "agy"], "agy"),
            (["--db", "x", "gemini", "--client=gemini", "--install-only"], "gemini"),
            (["--d", "x", "gemini", "--install-only"], None),
        ],
    )
    def test_install_only_alone_still_sets_up(self, monkeypatch, argv, client):
        code, calls, _ = _dispatch_gemini(monkeypatch, argv)
        assert code == 0
        assert calls == [("launcher", (), {"args": [], "client": client, "install_only": True})]


class TestNoTuiAndTheSeparator:
    @pytest.fixture(autouse=True)
    def _restore_no_tui(self, monkeypatch):
        from tokenpak import _interactive

        monkeypatch.setattr(_interactive, "_NO_TUI_FLAG", _interactive._NO_TUI_FLAG)

    @pytest.mark.parametrize(
        ("tail", "launched"),
        [
            (["--", "--no-tui", "-p", "x"], ["--no-tui", "-p", "x"]),
            (["-p", "x", "--", "--no-tui"], ["-p", "x", "--no-tui"]),
        ],
    )
    def test_no_tui_after_separator_reaches_the_client(self, monkeypatch, tail, launched):
        from tokenpak import _interactive

        code, calls, _ = _dispatch_gemini(monkeypatch, ["gemini", "--client", "gemini", *tail])
        assert code == 0
        assert [c[2]["args"] for c in calls] == [launched]
        assert _interactive._no_tui() is False

    def test_no_tui_before_separator_is_still_tokenpaks(self, monkeypatch):
        from tokenpak import _interactive

        code, calls, _ = _dispatch_gemini(
            monkeypatch, ["--no-tui", "gemini", "--client", "gemini", "-p", "x", "--", "y"]
        )
        assert code == 0
        assert [c[2]["args"] for c in calls] == [["-p", "x", "y"]]
        assert _interactive._no_tui() is True


class TestDoctorAndUninstallArguments:
    """``doctor`` and ``uninstall`` take only ``--client``; anything else stops them."""

    @pytest.mark.parametrize("word", ["doctor", "uninstall"])
    @pytest.mark.parametrize("extra", [["--help"], ["-h"], ["--client", "gemini", "--help"]])
    def test_help_prints_usage_and_does_nothing(self, monkeypatch, capsys, word, extra):
        module = __import__(f"tokenpak.companion.gemini.{word}", fromlist=["run"])
        with patch.object(module, "run", return_value=0) as run:
            assert module.main(extra) == 0
        run.assert_not_called()
        assert f"usage: tokenpak gemini {word}" in capsys.readouterr().out

    @pytest.mark.parametrize("word", ["doctor", "uninstall"])
    @pytest.mark.parametrize(
        "extra",
        [["--dry-run"], ["extra"], ["--client"], ["--", "x"], ["--cliet", "gemini"], ["\udcff"]],
    )
    def test_unknown_argument_exits_2_and_does_nothing(self, monkeypatch, capsys, word, extra):
        module = __import__(f"tokenpak.companion.gemini.{word}", fromlist=["run"])
        with patch.object(module, "run", return_value=0) as run:
            assert module.main(extra) == 2
        run.assert_not_called()
        err = capsys.readouterr().err
        assert f"usage: tokenpak gemini {word}" in err
        assert "Traceback" not in err

    @pytest.mark.parametrize("word", ["doctor", "uninstall"])
    @pytest.mark.parametrize(
        ("extra", "client"),
        [
            ([], None),
            (["--client", "gemini"], "gemini"),
            (["--client=agy"], "agy"),
            # The first --client wins, as it did before arguments were checked.
            (["--client", "gemini", "--client", "agy"], "gemini"),
            (["--client=agy", "--client", "gemini"], "agy"),
        ],
    )
    def test_client_still_selects(self, word, extra, client):
        module = __import__(f"tokenpak.companion.gemini.{word}", fromlist=["run"])
        with patch.object(module, "run", return_value=0) as run:
            assert module.main(extra) == 0
        run.assert_called_once_with(client=client)

    @pytest.mark.parametrize("word", ["doctor", "uninstall"])
    def test_native_words_after_a_subcommand_are_refused(self, monkeypatch, word):
        from tokenpak import _cli_core

        module = __import__(f"tokenpak.companion.gemini.{word}", fromlist=["run"])
        monkeypatch.setattr(sys, "argv", ["tokenpak", "gemini", word, "--", "x"])
        monkeypatch.setattr(_cli_core, "_is_first_run", lambda: False)
        with patch.object(module, "run", return_value=0) as run:
            with pytest.raises(SystemExit) as stopped:
                _cli_core.main()
        assert stopped.value.code == 2
        run.assert_not_called()

    def test_uninstall_help_end_to_end_keeps_the_setup(self, tmp_path):
        client = _fake_native_client(tmp_path, "gemini")
        env = _subprocess_env(tmp_path, TOKENPAK_GEMINI_BINARY=str(client))
        settings = tmp_path / "home" / ".gemini" / "settings.json"
        settings.parent.mkdir(parents=True)
        settings.write_text('{"theme": "x"}', encoding="utf-8")

        def run(*argv):
            return subprocess.run(
                [sys.executable, "-m", "tokenpak.cli", "gemini", *argv],
                capture_output=True,
                text=True,
                cwd=str(REPO_ROOT),
                env=env,
                timeout=120,
            )

        assert run("--client", "gemini", "--install-only").returncode == 0
        installed = settings.read_bytes()
        assert b"tokenpak-companion" in installed
        res = run("uninstall", "--help")
        assert res.returncode == 0, res.stderr
        assert "usage: tokenpak gemini uninstall" in res.stdout
        assert settings.read_bytes() == installed
        res = run("uninstall", "--dry-run")
        assert res.returncode == 2
        assert settings.read_bytes() == installed

    def test_help_first_and_doctor_budget_end_to_end_change_nothing(self, tmp_path):
        client = _fake_native_client(tmp_path, "gemini")
        env = _subprocess_env(tmp_path, TOKENPAK_GEMINI_BINARY=str(client))
        home = tmp_path / "home"
        home.mkdir(exist_ok=True)

        def run(*argv):
            return subprocess.run(
                [sys.executable, "-m", "tokenpak.cli", *argv],
                capture_output=True,
                text=True,
                cwd=str(REPO_ROOT),
                env=env,
                timeout=120,
            )

        before = sorted(str(q) for q in tmp_path.rglob("*"))
        for argv in (
            ["-h", "gemini", "--client", "gemini"],
            ["--db", "x", "--help", "gemini", "--client", "gemini", "-p", "hi"],
        ):
            res = run(*argv)
            assert res.returncode == 0, res.stderr
            assert "tokenpak gemini" in res.stdout
        # Help prints before anything else runs: not even the first-run note.
        assert sorted(str(q) for q in tmp_path.rglob("*")) == before
        res = run("gemini", "--client", "gemini", "doctor", "--budget", "5")
        assert res.returncode == 2
        assert "only applies when launching a client" in res.stderr
        assert list(home.iterdir()) == []
        assert not (tmp_path / "journal").exists()
        assert not (tmp_path / "argv.jsonl").exists()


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
