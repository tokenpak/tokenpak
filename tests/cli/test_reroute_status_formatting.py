# SPDX-License-Identifier: Apache-2.0
"""Behavioral coverage for reroute status text and command formatting."""

from __future__ import annotations

import copy
import json
import shlex

import pytest

from tokenpak._cli_core import build_parser
from tokenpak.proxy import reroute

TEXT_CASES = [
    pytest.param("plain-id_01", "plain-id_01", id="plain"),
    pytest.param("-case", "-case", id="leading-dash"),
    pytest.param("--help", "--help", id="option-name"),
    pytest.param("--", "--", id="end-options"),
    pytest.param("-a b'c", "-a b'c", id="quoted-leading-dash"),
    pytest.param("a\u202eb", "ab", id="format"),
    pytest.param("a\u2028b", "ab", id="line-separator"),
    pytest.param("a\u2029b", "ab", id="paragraph-separator"),
    pytest.param("a\ud800b", "ab", id="unpaired-surrogate"),
    pytest.param("left;right", "left;right", id="semicolon"),
    pytest.param("left$(", "left$(", id="dollar-parenthesis"),
    pytest.param("left`right", "left`right", id="backtick"),
    pytest.param("left right", "left right", id="space"),
    pytest.param("left\nright", "leftright", id="newline"),
    pytest.param("left\x1b[31mright", "left[31mright", id="escape"),
    pytest.param("left'right", "left'right", id="apostrophe"),
    pytest.param("'left'right'", "'left'right'", id="apostrophes"),
    pytest.param("left\x7fright", "leftright", id="del"),
    pytest.param("left\x85right", "leftright", id="c1"),
    pytest.param("a;$(b` c\nd\x1b[0m'e\x7f\x85", "a;$(b` cd[0m'e", id="combined"),
    pytest.param("session-" + "x" * 90 + " tail", "session-" + "x" * 90 + " tail", id="long"),
    pytest.param("café-会話", "café-会話", id="unicode"),
    pytest.param("", "", id="empty"),
    pytest.param("\x00\n\x1b\x7f\x9f", "", id="controls-only"),
    pytest.param("\x1b" * 30 + "a" * 30, "a" * 30, id="clean-before-truncation"),
    *[
        pytest.param("a" + chr(code) + "b", "ab", id=f"control-{code:02x}")
        for code in [*range(32), *range(127, 160)]
    ],
]


@pytest.fixture
def status_scan(monkeypatch, tmp_path):
    scan = {
        "sessions_scanned": 1,
        "reroute_candidates": 1,
        "estimated_saveable_usd": 0.25,
        "sessions": [],
    }
    monkeypatch.setenv("NO_COLOR", "1")
    monkeypatch.setattr(
        reroute, "load_reroute_config", lambda: reroute.RerouteConfig(handoff_dir=str(tmp_path))
    )
    monkeypatch.setattr(reroute, "scan_recent_reroute_opportunities", lambda *a, **kw: scan)
    return scan


@pytest.fixture(scope="module")
def cli_parser():
    return build_parser()


def _row(session_id, model):
    return {
        "session_id": session_id,
        "model": model,
        "cache_state": "warm",
        "action": "reroute",
        "latest_input_tokens": 1000,
        "savings_usd": 0.25,
    }


def _status(cli_parser, capsys, tmp_path, *, implicit=False, json_output=False):
    argv = ["reroute"] + ([] if implicit else ["status"])
    argv += ["--db", str(tmp_path / "unused.db")]
    if json_output:
        argv.append("--json")
    args = cli_parser.parse_args(argv)
    assert args.func(args) == 0
    captured = capsys.readouterr()
    assert captured.err == ""
    return captured.out


@pytest.mark.parametrize("raw,cleaned", TEXT_CASES)
@pytest.mark.parametrize("implicit", [False, True], ids=["status", "default"])
def test_status_formats_session_and_model(
    raw, cleaned, implicit, status_scan, cli_parser, capsys, tmp_path
):
    status_scan["sessions"] = [_row(raw, raw)]
    original = copy.deepcopy(status_scan)
    output = _status(cli_parser, capsys, tmp_path, implicit=implicit)
    prefix = "tokenpak reroute check --session"
    if raw != cleaned or raw == "--":
        assert prefix not in output
        assert "tokenpak reroute status --json" in output
    else:
        command_line = next(line for line in output.split("\n") if prefix in line)
        command = command_line.strip().rsplit("  ", 2)[0].rstrip()
        assert command == prefix + ("=" if raw.startswith("-") else " ") + shlex.quote(raw)
        parser = shlex.shlex(command, posix=True, punctuation_chars=True)
        parser.whitespace_split = True
        assert cli_parser.parse_args(list(parser)[1:]).session == raw
    assert all(ord(c) >= 32 and not 127 <= ord(c) <= 159 for c in output.replace("\n", ""))
    lines = output.split("\n")
    header = next(i for i, line in enumerate(lines) if "In Tokens" in line)
    displayed_id = cleaned if len(cleaned) <= 18 else cleaned[:15] + "..."
    displayed_model = (cleaned if raw else "default")[:22]
    assert lines[header + 2] == (
        "  "
        + displayed_id.ljust(max(7, len(displayed_id)))
        + "  "
        + displayed_model.ljust(max(5, len(displayed_model)))
        + "      1,000  warm   reroute      $0.25"
    )
    assert lines[header + 3] == ""
    assert status_scan == original
    assert json.loads(_status(cli_parser, capsys, tmp_path, json_output=True))["scan"] == original


def test_status_empty_scan_keeps_guidance(status_scan, cli_parser, capsys, tmp_path):
    output = _status(cli_parser, capsys, tmp_path)
    assert "No recent sessions recorded yet. Try:" in output
    assert "tokenpak reroute simulate --history-tokens 80000 --cache expired" in output
    assert "tokenpak reroute check --session" not in output


@pytest.mark.parametrize("raw,cleaned", TEXT_CASES)
def test_status_json_keeps_original_text(raw, cleaned, status_scan, cli_parser, capsys, tmp_path):
    status_scan["sessions"] = [_row(raw, raw)]
    original = copy.deepcopy(status_scan)
    assert json.loads(_status(cli_parser, capsys, tmp_path, json_output=True))["scan"] == original
    assert status_scan == original
