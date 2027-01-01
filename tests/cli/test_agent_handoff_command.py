# SPDX-License-Identifier: Apache-2.0
"""``tokenpak agent handoff`` through the real parser: each option arrives."""

from __future__ import annotations

import argparse
import re

import pytest

from tests.proxy.test_note_credentials import KEY
from tokenpak._cli_core import build_parser
from tokenpak.cli.commands.handoff import handoff_cmd
from tokenpak.orchestration import handoff


@pytest.fixture
def run(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(handoff, "DEFAULT_HANDOFF_DIR", tmp_path / "handoffs")
    monkeypatch.setattr(handoff, "REGISTERED_AGENTS", frozenset())
    monkeypatch.chdir(tmp_path)

    def command(*words: str) -> str:
        args = build_parser().parse_args(["agent", "handoff", *words])
        args.func(args)
        return capsys.readouterr().out

    return command


def test_each_option_of_create_is_stored_and_shown(run, tmp_path) -> None:
    (tmp_path / "notes.md").write_text("x", encoding="utf-8")
    run(
        *("create", "--from", "planner", "--to", "writer", "--ttl", "2"),
        *("--ref", "file:notes.md:the notes", "--ref", "note:n1"),
        *("--done", "Read the plan", "--next", "Write the summary"),
        *("--file", "a.py", "--file", "b.py"),
    )
    (made,) = handoff.HandoffManager().list_handoffs()
    assert (made.from_agent, made.to_agent) == ("planner", "writer")
    assert (made.what_was_done, made.whats_next) == ("Read the plan", "Write the summary")
    assert made.relevant_files == ["a.py", "b.py"]
    refs = [(ref.type, ref.path, ref.description) for ref in made.context_refs]
    assert refs == [("file", "notes.md", "the notes"), ("note", "n1", "")]
    assert made.expires_at - made.created_at == pytest.approx(2 * 3600)
    for words in (("show", made.id), ("receive", made.id), ("apply", made.id)):
        assert "Next:    Write the summary" in run(*words)


def test_receive_names_each_missing_reference(run, tmp_path) -> None:
    (tmp_path / "here.md").write_text("x", encoding="utf-8")
    names = [word for name in ("here", "gone", "lost") for word in ("--ref", f"file:{name}.md")]
    run("create", "--from", "planner", "--to", "writer", *names)
    (made,) = handoff.HandoffManager().list_handoffs()
    first = run("receive", made.id).split("Handoff:")[0]
    assert "2 missing ref(s)" in first
    assert re.findall(r"\[file\] (\w+)\.md", first) == ["gone", "lost"]


def test_create_works_without_the_optional_texts(run) -> None:
    run("create", "--from", "planner", "--to", "writer")
    (made,) = handoff.HandoffManager().list_handoffs()
    assert (made.what_was_done, made.whats_next, made.relevant_files) == ("", "", [])


def test_the_options_of_list_select(run) -> None:
    run("create", "--from", "planner", "--to", "writer", "--done", "first")
    run("create", "--from", "writer", "--to", "planner", "--done", "second")
    assert "first" in run("list", "--to", "writer") and "second" not in run(
        "list", "--to", "writer"
    )
    assert "second" in run("list", "--from", "writer") and "first" not in run(
        "list", "--from", "writer"
    )
    assert "first" in run("list", "--status", "pending")
    assert "no handoffs found" in run("list", "--status", "applied")


@pytest.mark.parametrize(
    "given, path, description",
    [
        ("url:https://example.com/a?b=c:d", "https://example.com/a?b=c:d", ""),
        ("url:http://localhost:8080/x", "http://localhost:8080/x", ""),
        (r"file:C:\notes\a.md", r"C:\notes\a.md", ""),
        (r"file:C:\notes\a.md:the notes", r"C:\notes\a.md", "the notes"),
        ("file:c:/notes/a.md:the notes: all", "c:/notes/a.md", "the notes: all"),
        ("file:a.md:the notes: all", "a.md", "the notes: all"),
        ("block:src/a.py#12", "src/a.py#12", ""),
        ("file:a:b", "a", "b"),
    ],
)
def test_the_type_of_a_reference_ends_at_the_first_colon(run, given, path, description) -> None:
    run("create", "--from", "planner", "--to", "writer", "--ref", given)
    ((ref,),) = [made.context_refs for made in handoff.HandoffManager().list_handoffs()]
    assert (ref.type, ref.path, ref.description) == (given.partition(":")[0], path, description)


@pytest.mark.parametrize(
    "words",
    [
        ("create", "--from", "a", "--to", "b", "--ref", KEY),
        ("list", "--status", KEY),
        ("show", KEY),
        ("receive", KEY),
        ("apply", KEY),
    ],
    ids=["reference", "status", "show", "receive", "apply"],
)
def test_a_refusal_does_not_repeat_what_was_typed(run, capsys, words) -> None:
    with pytest.raises(SystemExit) as wrong:
        run(*words)
    shown = capsys.readouterr()
    assert (wrong.value.code, shown.out, KEY in shown.err) == (1, "", False)
    assert len(shown.err.splitlines()) == 1


def test_a_caller_without_the_optional_names_still_works(run) -> None:
    handoff_cmd(argparse.Namespace(handoff_cmd="create", handoff_from="a", handoff_to="b"))
    assert handoff.HandoffManager().list_handoffs()[0].whats_next == ""
