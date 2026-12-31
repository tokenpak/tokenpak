# SPDX-License-Identifier: Apache-2.0
"""``tokenpak agent handoff`` through the real parser: each option arrives."""

from __future__ import annotations

import pytest

from tokenpak._cli_core import build_parser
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
