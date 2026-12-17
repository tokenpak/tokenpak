# SPDX-License-Identifier: Apache-2.0
"""``tokenpak claude``: TokenPak's ``--budget`` and the ``--`` separator.

TokenPak reads ``--budget`` only before the first ``--``. Everything else is
forwarded to Claude Code unchanged, and a budget must be a finite number of 0
or more on both routes into ``cmd_claude``: the direct route
(``tokenpak claude ...``) and the argparse route (a global flag before
``claude``).
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from tokenpak import _cli_core, companion

REPO_ROOT = Path(__file__).resolve().parents[2]
BUDGET_ENV = "TOKENPAK_COMPANION_BUDGET"


@pytest.fixture(autouse=True)
def _restore_companion_budget(monkeypatch):
    """``cmd_claude`` sets the budget in this process; undo it after each test."""
    monkeypatch.setenv(BUDGET_ENV, "")
    monkeypatch.delenv(BUDGET_ENV)


def _run_main(monkeypatch, argv):
    """Run the real ``main`` dispatcher with a stand-in launch.

    Returns ``(exit code, launches, budget seen at launch)``.
    """
    launches: list[list[str]] = []
    seen: list[str | None] = []

    def fake_launch(args):
        launches.append(list(args))
        seen.append(os.environ.get(BUDGET_ENV))
        return 0

    monkeypatch.setattr(sys, "argv", ["tokenpak", *argv])
    monkeypatch.setattr(_cli_core, "_require_companion_client", lambda name: None)
    monkeypatch.setattr(_cli_core, "_is_first_run", lambda: False)
    monkeypatch.setattr(_cli_core, "_maybe_prompt_for_update", lambda *a, **k: None)
    monkeypatch.setattr(companion, "launch", fake_launch)
    with pytest.raises(SystemExit) as stopped:
        _cli_core.main()
    return stopped.value.code, launches, seen


class TestSeparator:
    @pytest.mark.parametrize(
        ("tail", "forwarded"),
        [
            (["--", "--budget", "5"], ["--budget", "5"]),
            (["--", "--budget=5"], ["--budget=5"]),
            (["-p", "x", "--", "--budget", "3"], ["-p", "x", "--", "--budget", "3"]),
            (["--budget", "2", "--", "--budget", "inf"], ["--budget", "inf"]),
        ],
    )
    def test_budget_after_separator_goes_to_claude(self, monkeypatch, tail, forwarded):
        code, launches, seen = _run_main(monkeypatch, ["claude", *tail])
        assert code == 0
        assert launches == [forwarded]
        assert seen == ["2.0" if tail[0] == "--budget" else None]

    @pytest.mark.parametrize(
        ("tail", "forwarded"),
        [
            (["--", "--version"], ["--version"]),
            (["--version", "--", "-x"], ["--version", "--", "-x"]),
            (["--", "--", "-p"], ["--", "-p"]),
            (["-p", "hello world", "--model", "m"], ["-p", "hello world", "--model", "m"]),
            ([], []),
        ],
    )
    def test_other_arguments_are_forwarded_as_before(self, monkeypatch, tail, forwarded):
        code, launches, seen = _run_main(monkeypatch, ["claude", *tail])
        assert code == 0
        assert launches == [forwarded]
        assert seen == [None]


class TestDirectRouteBudget:
    @pytest.mark.parametrize(
        ("tail", "budget", "forwarded"),
        [
            (["--budget", "2.5", "-p", "x"], "2.5", ["-p", "x"]),
            (["-p", "x", "--budget", "3"], "3.0", ["-p", "x"]),
            (["--budget", "0"], "0.0", []),
            (["--budget", "-0"], "-0.0", []),
            (["--budget", " 5 "], "5.0", []),
            (["--budget", "1", "--budget", "4"], "4.0", []),
            (["--budget=5", "-p", "x"], "5.0", ["-p", "x"]),
            (["--budget", "1e308"], "1e+308", []),
        ],
    )
    def test_valid_budget_is_set(self, monkeypatch, tail, budget, forwarded):
        code, launches, seen = _run_main(monkeypatch, ["claude", *tail])
        assert code == 0
        assert launches == [forwarded]
        assert seen == [budget]

    @pytest.mark.parametrize(
        "tail",
        [
            ["--budget", "inf"],
            ["--budget", "-inf"],
            ["--budget", "nan"],
            ["--budget", "1e400"],
            ["--budget", "-5"],
            ["--budget", "-0.5"],
            ["--budget", "abc"],
            ["--budget", ""],
            ["--budget", "true"],
            ["--budget", "\udcff"],
            ["--budget", "--model"],
            ["--budget=inf"],
            ["--budget="],
            ["--budget"],
            ["-p", "x", "--budget"],
        ],
    )
    def test_invalid_budget_exits_2_before_launch(self, monkeypatch, capsys, tail):
        code, launches, seen = _run_main(monkeypatch, ["claude", *tail])
        assert code == 2
        assert launches == []
        assert BUDGET_ENV not in os.environ
        err = capsys.readouterr().err
        assert "tokenpak claude: --budget" in err
        assert "Traceback" not in err

    def test_help_is_still_the_wrappers(self, monkeypatch, capsys):
        code, launches, _ = _run_main(monkeypatch, ["claude", "--help"])
        assert code == 0
        assert launches == []
        assert "tokenpak claude" in capsys.readouterr().out

    @pytest.mark.parametrize(
        "argv",
        [
            ["-h", "claude"],
            ["--help", "claude", "--budget", "5"],
            ["--db", "x", "-h", "claude", "-p", "hi"],
            ["-h", "--db=x", "claude", "--", "--budget", "inf"],
            ["--he", "claude", "doctor"],
            # Words argparse would refuse after the command: help still wins.
            ["-h", "claude", "-p", "hi"],
            ["--help", "claude", "--budget"],
        ],
    )
    def test_help_before_claude_launches_nothing(self, monkeypatch, capsys, argv):
        code, launches, seen = _run_main(monkeypatch, argv)
        assert code == 0
        assert launches == []
        out = capsys.readouterr().out
        assert "tokenpak claude" in out and "TokenPak flags:" in out
        assert BUDGET_ENV not in os.environ


class TestArgparseRoute:
    """A global flag before ``claude`` sends the command through ``build_parser``."""

    # ``-inf`` is not listed: argparse refuses it as an option before TokenPak reads it.
    @pytest.mark.parametrize("value", ["inf", "nan", "1e400", "-5", "-0.5"])
    def test_budget_rule_is_the_same(self, monkeypatch, capsys, value):
        code, launches, _ = _run_main(monkeypatch, ["--db", "x", "claude", "--budget", value])
        assert code == 2
        assert launches == []
        assert BUDGET_ENV not in os.environ
        assert "tokenpak claude: --budget" in capsys.readouterr().err

    @pytest.mark.parametrize(
        ("tail", "budget", "forwarded"),
        [
            (["--budget", "2.5", "--", "-p", "x"], "2.5", ["-p", "x"]),
            (["--budget=0"], "0.0", []),
            (["--", "--budget", "5"], None, ["--budget", "5"]),
            (["doctor", "--budget", "5"], "5.0", ["doctor"]),
            (["doctor", "--", "--budget", "5"], None, ["doctor", "--", "--budget", "5"]),
            (["--budget", "1", "doctor", "--budget", "4"], "4.0", ["doctor"]),
        ],
    )
    def test_same_result_as_the_direct_route(self, monkeypatch, tail, budget, forwarded):
        code, launches, seen = _run_main(monkeypatch, ["--db", "x", "claude", *tail])
        assert code == 0
        assert launches == [forwarded]
        assert seen == [budget]
        monkeypatch.delenv(BUDGET_ENV, raising=False)
        direct = _run_main(monkeypatch, ["claude", *tail])
        assert direct == (0, [forwarded], [budget])

    @pytest.mark.parametrize(
        ("tail", "budget", "forwarded"),
        [
            (["-p", "x"], None, ["-p", "x"]),
            (["--bud", "5"], None, ["--bud", "5"]),
            (["-p", "x", "--", "--budget", "3"], None, ["-p", "x", "--", "--budget", "3"]),
            (["--model", "m", "--budget", "2"], "2.0", ["--model", "m"]),
        ],
    )
    @pytest.mark.parametrize("glob", [["--db", "x"], ["--db=x"]])
    def test_client_flags_first_are_read_as_on_the_direct_route(
        self, monkeypatch, tail, budget, forwarded, glob
    ):
        code, launches, seen = _run_main(monkeypatch, [*glob, "claude", *tail])
        assert (code, launches, seen) == (0, [forwarded], [budget])

    def test_no_tui_after_separator_reaches_claude(self, monkeypatch):
        from tokenpak import _interactive

        monkeypatch.setattr(_interactive, "_NO_TUI_FLAG", _interactive._NO_TUI_FLAG)
        code, launches, _ = _run_main(monkeypatch, ["claude", "--", "--no-tui", "-p", "x"])
        assert (code, launches) == (0, [["--no-tui", "-p", "x"]])

    def test_budget_after_a_word_still_follows_the_rule(self, monkeypatch, capsys):
        code, launches, _ = _run_main(
            monkeypatch, ["--db", "x", "claude", "doctor", "--budget", "inf"]
        )
        assert code == 2
        assert launches == []
        assert BUDGET_ENV not in os.environ


class TestAbbreviatedGlobalOption:
    """``--d x`` before ``claude`` still goes through argparse and ``cmd_claude``'s own reading."""

    @pytest.mark.parametrize(
        "tail",
        [
            ["hello", "--budget", "5"],
            ["hello", "--budget=5"],
            ["--budget", "1", "hello", "--budget", "4"],
            ["--budget", "2.5", "hello"],
            ["hello", "--", "--budget", "5"],
            ["--budget", "3", "--", "--budget", "inf"],
            ["hello", "world"],
        ],
    )
    def test_same_result_as_the_direct_route(self, monkeypatch, tail):
        direct = _run_main(monkeypatch, ["claude", *tail])
        monkeypatch.delenv(BUDGET_ENV, raising=False)
        routed = _run_main(monkeypatch, ["--d", "x", "claude", *tail])
        assert routed == direct
        assert direct[0] == 0

    @pytest.mark.parametrize(
        "tail",
        [
            ["--budget", "inf"],
            ["--budget", "-1"],
            ["hello", "--budget", "nan"],
            ["hello", "--budget"],
        ],
    )
    def test_invalid_budget_exits_2_before_launch(self, monkeypatch, capsys, tail):
        code, launches, _ = _run_main(monkeypatch, ["--d", "x", "claude", *tail])
        assert code == 2
        assert launches == []
        assert BUDGET_ENV not in os.environ
        assert "tokenpak claude: --budget" in capsys.readouterr().err


def _fake_claude(tmp_path: Path) -> Path:
    """A stand-in Claude Code that records its argv and budget as JSON."""
    script = tmp_path / "claude_client.py"
    script.write_text(
        "import json, os, sys\n"
        "with open(os.environ['FAKE_CLIENT_LOG'], 'a', encoding='utf-8') as f:\n"
        "    f.write(json.dumps([sys.argv[1:], os.environ.get('TOKENPAK_COMPANION_BUDGET')]) + '\\n')\n",
        encoding="utf-8",
    )
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    if os.name == "nt":
        launcher = bin_dir / "claude.cmd"
        launcher.write_text(f'@"{sys.executable}" "{script}" %*\r\n', encoding="utf-8")
    else:
        launcher = bin_dir / "claude"
        launcher.write_text(
            f'#!/bin/sh\nexec "{sys.executable}" "{script}" "$@"\n', encoding="utf-8"
        )
        launcher.chmod(0o755)
    return launcher


# Windows: the launcher starts ``claude.exe`` by name, so the stand-in is a
# ``.cmd`` that ``shutil.which`` returns for that name. POSIX: the real
# ``os.execvpe`` finds the stand-in on PATH.
_DRIVER = """
import os, shutil, sys
if os.name == "nt":
    _real_which = shutil.which
    def _which(name, *a, **k):
        return os.environ["FAKE_CLAUDE"] if name == "claude.exe" else _real_which(name, *a, **k)
    shutil.which = _which
from tokenpak._cli_core import main
sys.argv = ["tokenpak", *sys.argv[1:]]
main()
"""


def _isolated_env(tmp_path: Path, fake: Path) -> dict[str, str]:
    home = tmp_path / "home"
    home.mkdir()
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith(("TOKENPAK_", "ANTHROPIC_", "CLAUDE_"))
    }
    env.update(
        HOME=str(home),
        USERPROFILE=str(home),
        TOKENPAK_HOME=str(tmp_path / "tokenpak-home"),
        TOKENPAK_COMPANION_JOURNAL_DIR=str(tmp_path / "journal"),
        TOKENPAK_PROXY_URL="http://127.0.0.1:9",
        TOKENPAK_ALLOW_DIRECT="1",
        FAKE_CLIENT_LOG=str(tmp_path / "argv.jsonl"),
        FAKE_CLAUDE=str(fake),
        PATH=str(fake.parent) + os.pathsep + os.environ.get("PATH", ""),
    )
    return env


#: Flags the Claude launcher adds itself, each followed by one value.
_LAUNCHER_FLAGS = {"--mcp-config", "--append-system-prompt-file", "--settings", "--name"}


def _assert_forwarded(got: list[str], forwarded: list[str]) -> None:
    """*forwarded* reaches Claude in one piece; only launcher flag pairs surround it."""
    n = len(forwarded)
    starts = [i for i in range(len(got) - n + 1) if got[i : i + n] == forwarded]
    assert starts, got
    rest = got[: starts[0]] + got[starts[0] + n :]
    assert len(rest) % 2 == 0, got
    assert set(rest[0::2]) <= _LAUNCHER_FLAGS, got


class TestEndToEnd:
    @pytest.mark.parametrize(
        ("argv", "budget", "forwarded"),
        [
            (
                ["claude", "--budget", "2.5", "-p", "hello world", "--", "--budget", "9", "doctor"],
                "2.5",
                ["-p", "hello world", "--", "--budget", "9", "doctor"],
            ),
            (["claude", "--", "--budget", "inf"], None, ["--budget", "inf"]),
            (["--db", "x", "claude", "doctor", "--budget", "4"], "4.0", ["doctor"]),
        ],
        ids=["direct", "separator-first", "argparse"],
    )
    def test_claude_receives_its_arguments_and_the_budget(self, tmp_path, argv, budget, forwarded):
        fake = _fake_claude(tmp_path)
        res = subprocess.run(
            [sys.executable, "-c", _DRIVER, *argv],
            capture_output=True,
            text=True,
            cwd=str(REPO_ROOT),
            env=_isolated_env(tmp_path, fake),
            timeout=120,
        )
        assert res.returncode == 0, res.stderr
        lines = (tmp_path / "argv.jsonl").read_text(encoding="utf-8").splitlines()
        assert len(lines) == 1
        got_args, got_budget = json.loads(lines[0])
        _assert_forwarded(got_args, forwarded)
        assert got_budget == budget

    @pytest.mark.parametrize(
        "argv",
        [["claude", "--budget", "inf"], ["--db", "x", "claude", "--budget", "nan"]],
        ids=["direct", "argparse"],
    )
    def test_invalid_budget_never_starts_claude(self, tmp_path, argv):
        fake = _fake_claude(tmp_path)
        res = subprocess.run(
            [sys.executable, "-c", _DRIVER, *argv],
            capture_output=True,
            text=True,
            cwd=str(REPO_ROOT),
            env=_isolated_env(tmp_path, fake),
            timeout=120,
        )
        assert res.returncode == 2, res.stderr
        assert "tokenpak claude: --budget" in res.stderr
        assert not (tmp_path / "argv.jsonl").exists()
        assert not (tmp_path / "journal").exists()

    @pytest.mark.parametrize(
        "argv",
        [["-h", "claude"], ["--db", "x", "--help", "claude", "-p", "hi"]],
        ids=["help-first", "help-after-db"],
    )
    def test_help_before_claude_starts_and_writes_nothing(self, tmp_path, argv):
        fake = _fake_claude(tmp_path)
        res = subprocess.run(
            [sys.executable, "-c", _DRIVER, *argv],
            capture_output=True,
            text=True,
            cwd=str(REPO_ROOT),
            env=_isolated_env(tmp_path, fake),
            timeout=120,
        )
        assert res.returncode == 0, res.stderr
        assert "tokenpak claude" in res.stdout
        assert not (tmp_path / "argv.jsonl").exists()
        assert not (tmp_path / "journal").exists()
        assert not (tmp_path / "tokenpak-home").exists()
        assert list((tmp_path / "home").iterdir()) == []
