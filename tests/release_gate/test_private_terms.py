"""Tests for the private term list and the hashed register (placeholder words only)."""

from __future__ import annotations

import json
import os
import runpy
import shutil
import subprocess
import sys
from functools import lru_cache
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPT = REPO_ROOT / "scripts" / "release_gate" / "private_terms.py"

sys.path.insert(0, str(SCRIPT.parent))
import private_terms as pt  # noqa: E402


def _register(name_word: str, handle_word: str) -> dict[str, frozenset[str]]:
    return {
        "name": frozenset({pt.term_hash(name_word)}),
        "handle": frozenset({pt.term_hash(handle_word)}),
    }


def test_term_hash_is_case_insensitive_and_salted():
    assert pt.term_hash("Example") == pt.term_hash("eXAMPLE")
    assert len(pt.term_hash("example")) == 8
    assert pt.term_hash("example") != pt.term_hash("example2")


def test_find_private_terms_whole_words_only():
    reg = _register("zorblax", "zorblax99")
    assert [h.kind for h in pt.find_private_terms("hi Zorblax!", reg)] == ["name"]
    assert [h.kind for h in pt.find_private_terms("host zorblax99 here", reg)] == ["handle"]
    assert pt.find_private_terms("zorblaxes and my_zorblax_x", reg) == []
    assert pt.find_private_terms("nothing to see", reg) == []


LIST = """
# invented terms
name: Zorblax
agent: Zorbot
host: zorbhost
ticket: ZRB
text: zorb release
"""


@pytest.mark.parametrize(
    ("line", "kind"),
    [
        ("asked ZORBLAX today", "name"),
        ("reviewed by Zorbot", "agent"),
        ("logs in /home" + "/zorbot/run", "agent"),
        ("ssh me@my-ZorbHost2", "host"),
        ("see ZRB-7", "ticket"),
        ("the zorb release notes", "text"),
    ],
)
def test_private_list_finds_each_kind(line, kind):
    hits = pt.find_private_terms(line, {}, pt.parse_private_list(LIST))
    assert [h.kind for h in hits] == [kind]


@pytest.mark.parametrize("line", ["zorbotics", "zorbot in lower case", "ZRB alone", "zorblaxes"])
def test_private_list_has_no_partial_hits(line):
    assert pt.find_private_terms(line, {}, pt.parse_private_list(LIST)) == []


def test_branch_names_match_delimited_terms_in_any_case():
    private = pt.parse_private_list(LIST)
    for name in ("feat/foo-ZORBOT-2026", "zorblax/bar", "fix_zorbhost"):
        assert pt.branch_has_private_term(name, private), name
    for name in ("feat/zorbotics", "release/v1.18.2", ""):
        assert not pt.branch_has_private_term(name, private), name


@pytest.mark.parametrize("text", ["Zorblax", "name:", "person: Zorblax"])
def test_wrong_list_line_is_an_error_that_does_not_show_the_line(monkeypatch, text):
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    with pytest.raises(ValueError, match="line 2 is not") as error:
        pt.parse_private_list("name: Zorbot\n" + text)
    assert "Zorb" not in str(error.value)
    # The log of a workflow is public. It gets no place in the list.
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    with pytest.raises(ValueError, match="a line is not") as error:
        pt.parse_private_list("name: Zorbot\n" + text)
    assert "Zorb" not in str(error.value) and "2" not in str(error.value)


def test_docstring_example_is_a_valid_list():
    example = pt.__doc__.split("are ignored::")[1].split("* The hashed register")[0]
    assert pt.parse_private_list(example).count == 5
    assert pt.find_private_terms("see ZRB-7", private=pt.parse_private_list(example))


def test_explanation_behind_a_value_is_an_error(monkeypatch):
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    with pytest.raises(ValueError, match="line 1 "):
        pt.parse_private_list("name: Zorblax       a whole word")


def test_show_findings_prints_only_file_line_and_category(capsys):
    private = pt.parse_private_list(LIST)
    found = ("docs/zorbhost/by_Zorbot.md", 3, "Internal address.")
    pt.show_findings([found, found], private)
    assert capsys.readouterr().out.splitlines() == [
        "  docs/********/by_******.md:3: Internal address.",
        "::error file=docs/********/by_******.md,line=3::Internal address.",
    ]
    pt.show_findings([("a.md", 1, "x")], private, "none")
    assert capsys.readouterr().out == "  a.md:1: x\n"


def _cli(monkeypatch, tmp_path, *args, terms="", file="absent"):
    monkeypatch.setenv("PRIVATE_TERMS", terms)
    monkeypatch.setenv("PRIVATE_TERMS_FILE", str(tmp_path / file))
    return subprocess.run(
        [sys.executable, str(SCRIPT), *map(str, args)], capture_output=True, text=True
    )


@pytest.mark.parametrize("sign", ["\n", "\r", "\x1b", "\u2028", "\udcff"])
def test_show_findings_keeps_each_name_on_one_line(capsys, sign):
    private = pt.parse_private_list("host: zorbnode")
    pt.show_findings([(f"a{sign}::error::zorbnode.md", 1, f"b{sign}::error::c")], private)
    place, annotation, *rest = capsys.readouterr().out.split("\n")
    assert place == "  a?::error::********.md:1: b?::error::c"
    assert annotation == "::error file=a?::error::********.md,line=1::b?::error::c"
    assert rest == [""]


@pytest.mark.parametrize("option", ["--hash", "--show", "--status", "--mask", "--branch"])
def test_cli_reads_a_name_behind_two_dashes_as_a_file(monkeypatch, tmp_path, option):
    monkeypatch.setenv("PRIVATE_TERMS", "host: zorbnode\n")
    found = tmp_path / "notes.md"
    found.write_text("on zorbnode\n", encoding="utf-8")
    assert pt.main(["--", f"{option}=x.md", option, str(found)]) == 1
    with pytest.raises(SystemExit) as stopped:  # No short form of an option.
        pt.main([option[:-1], str(found)])
    assert stopped.value.code == 2


def test_pytest_does_not_load_a_local_list(tmp_path):
    script = tmp_path / "scripts" / "release_gate" / "private_terms.py"
    script.parent.mkdir(parents=True)
    shutil.copy(SCRIPT, script)
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    (tmp_path / ".git" / "info").mkdir(exist_ok=True)
    (tmp_path / ".git" / "info" / "private-terms").write_text(LIST, encoding="utf-8")
    assert runpy.run_path(str(script))["load_private_list"]().count == 0

    # The list is valid: the scanner finds it when it runs outside this test process.
    env = {k: v for k, v in os.environ.items() if not k.startswith("PRIVATE_TERMS")}
    res = subprocess.run([sys.executable, str(script), "--status"], env=env, capture_output=True)
    assert res.returncode == 0
    assert b"term(s) in use" in res.stdout


def test_cli_reads_the_list_from_the_environment_or_the_file(monkeypatch, tmp_path):
    target = tmp_path / "notes.md"
    target.write_text("clean\nreviewed by Zorbot\n", encoding="utf-8")
    (tmp_path / "terms").write_text(LIST, encoding="utf-8")
    for source in ({"terms": LIST}, {"file": "terms"}):
        res = _cli(monkeypatch, tmp_path, target, **source)
        assert res.returncode == 1
        assert "notes.md:2: private agent" in res.stdout
        assert "Zorbot" not in res.stdout
        assert "NOT COMPLETE" not in res.stdout


def test_cli_says_when_the_list_is_not_available(monkeypatch, tmp_path):
    target = tmp_path / "notes.md"
    target.write_text("reviewed by Zorbot\n", encoding="utf-8")
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    res = _cli(monkeypatch, tmp_path, target)
    assert res.returncode == 0
    assert res.stdout.startswith("::warning::NOT COMPLETE: the private term list is not available")
    assert _cli(monkeypatch, tmp_path, "--status").returncode == 1
    assert _cli(monkeypatch, tmp_path, "--status", terms=LIST).returncode == 0


def test_cli_only_uses_one_kind(monkeypatch, tmp_path):
    target = tmp_path / "notes.md"
    target.write_text("reviewed by Zorbot\n", encoding="utf-8")
    assert _cli(monkeypatch, tmp_path, "--only", "host", target, terms=LIST).returncode == 0
    target.write_bytes(b"\xe9t\xe9 on zorbhost\n")  # also in a file that is not UTF-8
    assert _cli(monkeypatch, tmp_path, "--only", "host", target, terms=LIST).returncode == 1


def test_cli_only_still_masks_every_kind(monkeypatch, tmp_path):
    target = tmp_path / "by-Zorbot.md"
    target.write_text("on zorbhost\n", encoding="utf-8")
    res = _cli(monkeypatch, tmp_path, "--only", "host", target, terms=LIST)
    assert res.returncode == 1
    assert "by-******.md:1: private host" in res.stdout
    assert "Zorbot" not in res.stdout


def test_cli_counts_the_files_that_it_cannot_read(monkeypatch, tmp_path):
    readable = tmp_path / "notes.md"
    readable.write_text("clean\n", encoding="utf-8")
    missing = (tmp_path / "Zorbot-1.md", tmp_path / "Zorbot-2.md")
    for args in ((), ("--show", "Internal address.", "--pattern", "zz")):
        res = _cli(monkeypatch, tmp_path, *args, readable, *missing, terms=LIST)
        assert res.returncode == 0
        assert "NOT COMPLETE: 2 file(s) could not be read" in res.stdout
        assert "Zorbot" not in res.stdout
        res = _cli(monkeypatch, tmp_path, *args, readable, terms=LIST)
        assert "NOT COMPLETE" not in res.stdout


def test_cli_mask_copies_text_without_private_terms(monkeypatch, tmp_path):
    # In a workflow, the message does not say which line of the list is wrong.
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    monkeypatch.setenv("PRIVATE_TERMS", LIST)
    text = "docs/by-Zorbot.md\r\n \u2705 on zorbhost\n".encode() + b"\xff last"
    res = subprocess.run([sys.executable, str(SCRIPT), "--mask"], input=text, capture_output=True)
    assert res.returncode == 0
    assert res.stdout == text.replace(b"Zorbot", b"******").replace(b"zorbhost", b"********")

    monkeypatch.setenv("PRIVATE_TERMS", "Zorbot")
    res = subprocess.run([sys.executable, str(SCRIPT), "--mask"], input=text, capture_output=True)
    assert (res.returncode, res.stdout) == (2, b"")
    assert b"line 1 is not" in res.stderr


def test_grep_output_is_split_at_line_ends_only():
    # A found line can hold another separator, for example a form feed.
    assert list(pt._grep_places("a.md:3:one\ftwo\nb.md:4:x\n")) == [("a.md", 3), ("b.md", 4)]


def test_grep_output_can_have_a_colon_in_a_file_name(monkeypatch):
    monkeypatch.setattr(pt.os.path, "lexists", {"a:7:b.md", "c.md"}.__contains__)
    rows = ["a:7:b.md:2:x:3:y", "c.md:4:c.md:5:z", "gone.md:6:x:7:y", "no place"]
    assert list(pt._grep_places("\n".join(rows))) == [
        ("a:7:b.md", 2),
        ("c.md", 4),
        ("gone.md", 6),
        ("(unknown file)", 0),
    ]


def test_cli_mask_json_reads_escaped_text(monkeypatch, tmp_path):
    monkeypatch.setenv("PRIVATE_TERMS", "name: Zorb\u00e9a\nname: Zorblax\n")
    value = {"a\nZorblax": ["Zorb\u00e9a", 1, None], "a\nZORBLAX": {"x": 'say "Zorblax"'}}
    text = json.dumps(value)
    assert "\\u00e9" in text and "\\n" in text
    command = [sys.executable, "-S", str(SCRIPT), "--mask-json"]
    res = subprocess.run(command, input=text.encode(), capture_output=True)
    assert (res.returncode, res.stderr) == (0, b"")
    # Two names that are equal after the mask stay two entries.
    hidden = "a\n*******"
    assert json.loads(res.stdout) == {
        hidden: ["******", 1, None],
        f"{hidden}*": {"x": 'say "*******"'},
    }
    res = subprocess.run(command, input=b'{"Zorblax', capture_output=True)
    assert (res.returncode, res.stdout) == (2, b"")
    assert b"::error::The input is not JSON." in res.stderr and b"Zorb" not in res.stderr


def test_a_list_without_a_term_of_the_kind_is_not_called_missing(monkeypatch, tmp_path):
    res = _cli(monkeypatch, tmp_path, "--only", "host", "--status", terms="name: Zorblax")
    assert res.returncode == 1
    assert "NOT COMPLETE: the private term list has no term for this check." in res.stdout
    assert "not available" not in res.stdout


def test_cli_wrong_list_stops_the_check(monkeypatch, tmp_path):
    res = _cli(monkeypatch, tmp_path, tmp_path / "x", terms="Zorblax\n")
    assert res.returncode == 2
    assert "Zorblax" not in res.stdout + res.stderr


def test_shipped_register_holds_only_hex_hashes():
    for hashes in pt.PRIVATE_TERMS.values():
        assert hashes
        for h in hashes:
            assert len(h) == 8 and int(h, 16) >= 0


def test_cli_hash_mode():
    out = subprocess.run(
        [sys.executable, str(SCRIPT), "--hash", "example"],
        capture_output=True,
        text=True,
        check=True,
    )
    assert out.stdout.strip() == pt.term_hash("example")


def test_cli_scan_mode_clean_file(tmp_path):
    f = tmp_path / "clean.md"
    f.write_text("nothing private here\n", encoding="utf-8")
    res = subprocess.run([sys.executable, str(SCRIPT), str(f)], capture_output=True, text=True)
    assert res.returncode == 0


@pytest.mark.timeout(120)  # Reads each file: more than 30 seconds on a busy computer.
def test_tracked_files_carry_no_private_terms(monkeypatch):
    try:
        out = subprocess.run(
            ["git", "-C", str(REPO_ROOT), "ls-files", "-z"],
            capture_output=True,
            check=True,
        ).stdout.decode("utf-8", "replace")
    except (OSError, subprocess.CalledProcessError):
        pytest.skip("not a git checkout")
    # Each word once: the same words come again and again.
    monkeypatch.setattr(pt, "classify_term", lru_cache(maxsize=None)(pt.classify_term))
    hits = []
    for rel in filter(None, out.split("\0")):
        path = REPO_ROOT / rel
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        for i, line in enumerate(text.split("\n"), 1):
            for hit in pt.find_private_terms(line):
                hits.append(f"{rel}:{i}: {hit.kind}")
    assert not hits, "private terms in tracked files:\n" + "\n".join(hits[:20])
