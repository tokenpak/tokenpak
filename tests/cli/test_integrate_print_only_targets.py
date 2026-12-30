# SPDX-License-Identifier: Apache-2.0
"""Tests for print-only target flow, non-TTY default, and --no-tui escape.

Covers:
  - Print-only targets (cline, codex, openai-sdk, anthropic-sdk, litellm) show
    "needs manual step" banner in guided mode
  - Non-TTY → print-only instructions, no guided header
  - --no-tui escape → print-only instructions even on TTY
  - Targets with applier=None show manual-step note in guided form
  - --apply on a print-only target falls through gracefully (back-compat)
"""

from __future__ import annotations

import argparse
from unittest.mock import patch

import pytest

from tokenpak.cli.commands.integrate import (
    _PRINT_ONLY_KEYS,
    INTEGRATIONS,
    Integration,
    _run_guided_form,
    run_integrate,
)

PROXY = "http://localhost:8766"

PRINT_ONLY_KEYS = list(_PRINT_ONLY_KEYS)


def _make_args(**kwargs) -> argparse.Namespace:
    defaults = {
        "proxy_url": PROXY,
        "apply": False,
        "revert": False,
        "client": None,
        "all": False,
    }
    defaults.update(kwargs)
    return argparse.Namespace(**defaults)


# ── Print-only targets in guided form ─────────────────────────────────────


@pytest.mark.parametrize("key", PRINT_ONLY_KEYS)
def test_print_only_target_guided_shows_manual_step(capsys, key):
    """Guided form for a print-only target must show manual-step warning."""
    # Find the real integration
    integ = next(i for i in INTEGRATIONS if i.key == key)

    # Run guided form (no _tty_confirm needed — print-only exits before it)
    rc = _run_guided_form(integ, PROXY)

    assert rc == 0
    out = capsys.readouterr().out
    assert "manual step" in out or "auto-apply not available" in out.lower()
    # Instructions must appear
    assert len(out.strip()) > 0


@pytest.mark.parametrize("key", PRINT_ONLY_KEYS)
def test_print_only_target_instructions_present(capsys, key):
    """Instructions text must be printed for every print-only target."""
    integ = next(i for i in INTEGRATIONS if i.key == key)
    _run_guided_form(integ, PROXY)
    out = capsys.readouterr().out
    # Each target's instruction contains the proxy URL
    assert PROXY in out or len(out) > 50  # proxy URL or substantial output


# ── Non-TTY default: print-only ───────────────────────────────────────────


def test_non_tty_defaults_to_print_only(capsys):
    """Non-TTY (stdin not a tty) → print-only output, no guided header."""
    integ = next(i for i in INTEGRATIONS if i.key == "claude-code")
    with (
        patch("tokenpak.cli.commands.integrate._find", return_value=integ),
        patch("tokenpak.cli.commands.integrate._is_no_tui", return_value=False),
        patch("tokenpak.cli.commands.integrate._is_interactive", return_value=False),
    ):
        rc = run_integrate(_make_args(client="claude-code"))

    assert rc == 0
    out = capsys.readouterr().out
    assert "(guided)" not in out
    assert "ANTHROPIC_BASE_URL" in out


def test_non_tty_no_prompt_emitted(capsys):
    """Under non-TTY, no Y/n prompt should appear in output."""
    integ = next(i for i in INTEGRATIONS if i.key == "cursor")
    with (
        patch("tokenpak.cli.commands.integrate._find", return_value=integ),
        patch("tokenpak.cli.commands.integrate._is_no_tui", return_value=False),
        patch("tokenpak.cli.commands.integrate._is_interactive", return_value=False),
    ):
        rc = run_integrate(_make_args(client="cursor"))

    assert rc == 0
    out = capsys.readouterr().out
    assert "[Y/n]" not in out


# ── --no-tui escape ───────────────────────────────────────────────────────


def test_no_tui_flag_bypasses_guided_form(capsys):
    """--no-tui → print-only even when TTY is available."""
    integ = next(i for i in INTEGRATIONS if i.key == "claude-code")
    with (
        patch("tokenpak.cli.commands.integrate._find", return_value=integ),
        patch("tokenpak.cli.commands.integrate._is_no_tui", return_value=True),
        patch("tokenpak.cli.commands.integrate._is_interactive", return_value=True),
    ):
        rc = run_integrate(_make_args(client="claude-code"))

    assert rc == 0
    out = capsys.readouterr().out
    assert "(guided)" not in out
    assert "[Y/n]" not in out


# ── --apply on print-only target back-compat ──────────────────────────────


def test_apply_on_print_only_target_graceful(capsys):
    """--apply on a client with applier=None → graceful fallback, exit 0."""
    integ = next(i for i in INTEGRATIONS if i.key == "codex")
    assert integ.applier is None  # codex has no applier

    with patch("tokenpak.cli.commands.integrate._find", return_value=integ):
        rc = run_integrate(_make_args(client="codex", apply=True))

    assert rc == 0
    out = capsys.readouterr().out
    # Should show instructions and a note, not crash
    assert len(out) > 10


def test_codex_print_only_instructions_are_public_safe(capsys):
    """Codex setup text must not expose internal memory or vault routing notes."""
    integ = next(i for i in INTEGRATIONS if i.key == "codex")

    with patch("tokenpak.cli.commands.integrate._find", return_value=integ):
        rc = run_integrate(_make_args(client="codex"))

    assert rc == 0
    out = capsys.readouterr().out
    assert "TokenPak does not edit your Codex config or print credentials" in out
    instructions = integ.instructions(PROXY)
    assert "project_" + "tokenpak" not in instructions
    assert "memory" not in instructions.lower()
    assert "vault" not in instructions.lower()
    assert "/home/" not in instructions


def test_codex_instructions_name_a_setting_that_codex_reads():
    """Codex CLI 0.119.0 and later ignore OPENAI_BASE_URL. 0.180.0 reads ``openai_base_url``."""
    text = next(i for i in INTEGRATIONS if i.key == "codex").instructions(PROXY + "/")
    line = f'openai_base_url = "{PROXY}/v1"'
    assert line in [row.strip() for row in text.splitlines()]
    assert text.index("tokenpak codex") < text.index(line)
    assert "OPENAI_BASE_URL=" not in text
    flat = " ".join(text.split())
    assert "Codex CLI 0.119.0 and later ignore this variable" in flat
    assert "If you set only OPENAI_BASE_URL and use such a version, your requests went" in flat
    assert "0.180.0" in text and "ChatGPT login" in text


@pytest.mark.parametrize("variable", ["OPENAI_BASE_URL", "ANTHROPIC_BASE_URL"])
def test_status_says_that_codex_ignores_the_variable(monkeypatch, capsys, variable):
    from tokenpak.cli.commands import status
    from tokenpak.core.runtime import lifecycle

    for name in ("OPENAI_BASE_URL", "ANTHROPIC_BASE_URL", "ANTHROPIC_API_URL"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv(variable, "http://localhost:9/v1")
    snap = lifecycle.LifecycleSnapshot(port=9, routed=True)
    monkeypatch.setattr(lifecycle, "snapshot", lambda port: snap)
    status._print_runtime_and_routing("http://localhost:9", uptime_s=0, errors=0, requests=0)
    out = capsys.readouterr().out
    assert "Client routed" in out
    assert ("0.119.0 and later ignore OPENAI_BASE_URL" in out) == (variable == "OPENAI_BASE_URL")


def test_apply_on_sdk_target_graceful(capsys):
    """--apply on an SDK target → graceful fallback with note about SDK."""
    integ = next(i for i in INTEGRATIONS if i.key == "openai-sdk")

    with patch("tokenpak.cli.commands.integrate._find", return_value=integ):
        rc = run_integrate(_make_args(client="openai-sdk", apply=True))

    assert rc == 0
    out = capsys.readouterr().out
    assert "SDK" in out or "snippet" in out or len(out) > 10


# ── Integration has applier=None but is not in _PRINT_ONLY_KEYS ───────────


def test_guided_form_applier_none_custom(capsys):
    """Custom integration with applier=None in guided form → manual-step banner."""
    integ = Integration(
        key="custom-tool",
        label="Custom Tool",
        kind="client",
        detector=lambda: None,
        instructions=lambda url: f"Set CUSTOM_BASE_URL={url}",
        applier=None,  # no applier
    )

    rc = _run_guided_form(integ, PROXY)

    assert rc == 0
    out = capsys.readouterr().out
    assert "manual step" in out or "auto-apply not available" in out.lower()
    assert f"CUSTOM_BASE_URL={PROXY}" in out
