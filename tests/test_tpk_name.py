# SPDX-License-Identifier: Apache-2.0
"""The short name of the TokenPak Protocol is TPK. The earlier name TIP is only input.

These places keep "tip" in lower case or inside a longer name, and this check does not look
at them: the field, label and reason names in stored data and answers, the schema URLs, the
module ``tokenpak.tip`` and the public Python and TypeScript names.
"""

from __future__ import annotations

import argparse
import json
import re
from pathlib import Path

import pytest

from tokenpak import _cli_core
from tokenpak.cli.commands import help as help_command

ROOT = Path(__file__).resolve().parents[1]
EARLIER = re.compile(r"\bTIP\b")
TEXT = {
    *(".py", ".pyi", ".md", ".txt", ".json", ".yaml", ".yml", ".toml", ".html", ".css", ".js"),
    *(".ts", ".sh", ".ps1", ".svg"),
}
FOLDERS = ("tokenpak", "docs", "examples", "packages", "sdk/src", "sdk/dist")
FILES = ("README.md", "CONTRIBUTING.md", "mkdocs.yml", "pyproject.toml", "sdk/README.md")
HISTORY = ROOT / "docs" / "release-log"  # It stays as it was written, as the changelog does.

# A pattern that reads the earlier prefix beside the present one.
READS_BOTH = "(?:TPK|TIP)"

# path: each other line with the name. A new or changed line needs a reason here.
ALLOWED = {
    # It says that the proxy still reads the earlier prefix.
    "docs/tokenpak-guard.md": [
        "HTTP status: **402 Payment Required**. Your client must surface the prompt to the "
        "operator (or pre-declare via `[TPK: ...]` if running headless; the proxy accepts "
        "both `[TPK: ...]` and the earlier prefix `TIP:`, which messages before 1.40 show) "
        "and **must not auto-retry** the same request body. The proxy enforces anti-loop "
        "dedup on the request hash for 30 seconds.",
    ],
    # The helper writes the form that each proxy reads.
    "sdk/dist/ControlClient.d.ts": [
        "* Under both names it writes the earlier form ``[TIP: ...]``. Each proxy version reads it,",
    ],
    # The helper writes the form that each proxy reads.
    "sdk/dist/ControlClient.js": [
        "* Under both names it writes the earlier form ``[TIP: ...]``. Each proxy version reads it,",
        "return `[TIP: ${parts.join(' ')}]`;",
    ],
    # The helper writes the form that each proxy reads.
    "sdk/src/ControlClient.ts": [
        "* Under both names it writes the earlier form ``[TIP: ...]``. Each proxy version reads it,",
        "return `[TIP: ${parts.join(' ')}]`;",
    ],
    # The helper writes the form that each proxy reads.
    "tokenpak/sdk/client.py": [
        "Under both names it writes the earlier form ``[TIP: ...]``. Each proxy version reads it,",
        "'[TIP: allow=once max=$5.00 reroute=skip]'",
        'return "[TIP: " + " ".join(parts) + "]"',
    ],
    # The earlier header is still read.
    "tokenpak/protocol/control_plane_contract.py": [
        'LEGACY_TIP_VERSION_HEADER: str = "X-TokenPak-TIP-Version"',
    ],
    # The earlier prefix is still read.
    "tokenpak/proxy/tokenpak_guard/directive.py": [
        '"""``[TPK: ...]`` (and legacy TIP-prefixed) inline directive parser and registry.',
        "Legacy TIP-prefixed headers are accepted with identical semantics for full",
        "# Match `[TPK: ...]` or legacy TIP-prefixed headers at the very beginning of a user-text",
    ],
    # The version file can have the earlier value.
    "tokenpak/release_metadata.py": [
        '_TIP_RE = re.compile("TIP" + _PROTOCOL_RE, re.ASCII)',
    ],
    # TokenPak Pro 0.7.4 refuses a file without this value.
    "tokenpak/version.json": [
        '"asserted_tip_version": "TIP-1.0",',
    ],
}


def _texts() -> list[Path]:
    found = [ROOT / name for name in FILES]
    for folder in FOLDERS:
        found += [
            path
            for path in (ROOT / folder).rglob("*")
            if path.suffix in TEXT
            and not {"tests", "node_modules", "__pycache__"} & set(path.relative_to(ROOT).parts)
            and HISTORY not in path.parents
        ]
    return found


def test_no_text_has_the_earlier_name():
    texts = _texts()
    assert len(texts) > 500
    found: dict[str, list[str]] = {}
    for path in texts:
        for line in path.read_text(encoding="utf-8").splitlines():
            if EARLIER.search(line.replace(READS_BOTH, "")):
                found.setdefault(path.relative_to(ROOT).as_posix(), []).append(line.strip())
    assert found == ALLOWED


def _parsers(parser: argparse.ArgumentParser, name: str = "tokenpak"):
    yield name, parser
    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            for word, child in action.choices.items():
                yield from _parsers(child, f"{name} {word}")


# The name as a command, in a list of commands, as an option or as a field of the parser. The
# labels, such as ``tip.compression.v1``, are values, and "the tip of the branch" is prose.
SHOWN = re.compile(
    r"\bTIP\b|--tip|\btip_|\btokenpak tip\b|[{(,'\"]\s*tip['\"]?\s*[,)}]|^\s*tip(?:\s{2}|$)", re.M
)


def test_the_check_finds_the_name_and_not_the_word():
    for text in (
        "TIP Protocol",
        "usage: tokenpak tip [-h]",
        "(choose from 'status', 'tip', 'version')",
        "(choose from status, tip, version)",
        "{status,tip,version}",
        "protocol (tip)   Inspect a label",
        "    tip          Inspect a label",
        "could match --tpk-cache, --tip-cache",
        "argument tip_action: invalid choice",
    ):
        assert SHOWN.search(text), text
    for text in ("the tip of the branch", "at the\n  tip of a branch", "Tip: use", "tip.pak.v1"):
        assert not SHOWN.search(text), text


def test_no_help_shows_the_earlier_name(capsys):
    parser = _cli_core.build_parser()
    _cli_core._hide_earlier_names(parser)
    shown = {name: each.format_help() for name, each in _parsers(parser)}
    assert len(shown) > 100 and "tokenpak tip validate" in shown
    assert {name: SHOWN.findall(text) for name, text in shown.items() if SHOWN.search(text)} == {}
    for word in ("protocol", "tip"):
        help_command.print_command_help(word)
        text = capsys.readouterr().out
        assert text.startswith("tokenpak protocol") and not SHOWN.search(text)


def _run(monkeypatch, capsys, *words: str) -> tuple[object, str]:
    monkeypatch.setattr("sys.argv", ["tokenpak", *words])
    code: object = 0
    try:
        _cli_core.main()
    except SystemExit as stop:
        code = stop.code or 0
    return code, "".join(capsys.readouterr())


@pytest.mark.parametrize(
    "words",
    [
        ["--no-such-option"],
        ["version", "--no-such-option"],
        ["--db", "unused.db", "no-such-command"],
        ["protocol", "no-such-command"],
        ["tip", "--no-such-option"],
        ["tip", "no-such-command"],
    ],
    ids=" ".join,
)
def test_no_list_after_a_wrong_word_shows_the_earlier_name(words, monkeypatch, capsys):
    code, text = _run(monkeypatch, capsys, *words)
    assert code == 2 and "protocol" in text and not SHOWN.search(text)


def test_the_json_list_of_commands_does_not_show_the_earlier_name(monkeypatch, capsys):
    code, text = _run(monkeypatch, capsys, "--json")
    commands = json.loads(text)["commands"]
    assert code == 0 and "protocol" in commands and "tip" not in commands


@pytest.mark.parametrize("word", ["protocol", "tip"])
def test_both_names_of_the_command_work(word, monkeypatch, capsys):
    assert word in _cli_core.registered_command_names()
    for before in ([], ["--db", "unused.db"]):
        words = [*before, word, "validate", "tip.compression.v1"]
        code, text = _run(monkeypatch, capsys, *words)
        assert code == 0 and "valid TokenPak Protocol capability label" in text


def test_no_parser_has_an_option_with_the_earlier_name():
    """argparse shows the options that fit a shortened one, also a hidden one."""
    parsers = list(_parsers(_cli_core.build_parser()))
    options = {word for _, each in parsers for a in each._actions for word in a.option_strings}
    assert "--tpk-cache" in options and [word for word in options if SHOWN.search(word)] == []


@pytest.mark.parametrize(
    ("words", "expected"),
    [
        *((["status", word], True) for word in ("--tpk-cache", "--tip-cache", "--tip", "--ti")),
        (["status", "--t"], True),
        (["--db", "unused.db", "status", "--full", "--tip-cache"], True),
        (["--db=unused.db", "status", "--tip-cache"], True),
        (["status"], False),
        (["status", "--full"], False),
    ],
    ids=str,
)
def test_status_reads_both_names_of_the_option(words, expected, monkeypatch, capsys):
    seen = []
    monkeypatch.setattr(_cli_core, "cmd_status", lambda args: seen.append(args.tip_cache))
    assert _run(monkeypatch, capsys, *words)[0] == 0 and seen == [expected]


def test_another_command_keeps_a_word_that_looks_like_the_earlier_option():
    search = ["search", "status", "--tip"]
    for words in (search, ["search", "--", "--tip-cache"], [], ["--db"], ["--db", "status"]):
        assert _cli_core._current_words(words) == words
    for before in (["--db", "a"], ["--d", "status"], ["--db=a"], ["-h", "--db", "a"]):
        assert _cli_core._current_words([*before, *search]) == [*before, *search]


@pytest.mark.parametrize("option", ["--tpk-cache", "--tip-cache"])
def test_the_click_command_reads_both_names_of_the_option(option, monkeypatch):
    testing = pytest.importorskip("click.testing")
    from tokenpak.cli.commands import status

    seen = {}
    monkeypatch.setattr(status, "run", lambda **options: seen.update(options))
    runner = testing.CliRunner()
    assert runner.invoke(status.status_cmd, [option]).exit_code == 0
    assert seen["tip_cache"] is True
    for word in ("--help", "--tpk-cach", "--tip-cach"):  # click names the options that are near.
        text = runner.invoke(status.status_cmd, [word]).output
        assert "--tpk-cache" in text and "--tip-cache" not in text
