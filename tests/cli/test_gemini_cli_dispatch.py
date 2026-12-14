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
        assert ns.args == ["--client", "passthrough", "--budget", "99"]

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
