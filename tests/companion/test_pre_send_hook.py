# SPDX-License-Identifier: Apache-2.0
"""The hint about prior work, and the line of a prompt in the journal."""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path

from tokenpak.companion import _sqlite
from tokenpak.companion.journal.store import JournalStore

HOOK = Path(__file__).parents[2] / "tokenpak" / "companion" / "hooks" / "pre_send.py"
HINT = "Prior work may be relevant; retrieve only facts the current context lacks."


def _run_hook(tmp_path: Path, prompt: str, *, store_state: str) -> subprocess.CompletedProcess[str]:
    """Run the hook against a journal dir in one of four real store states.

    ``absent``            — no journal.db at all
    ``initialized_empty`` — real schema created, zero entries
    ``with_entry``        — real schema plus one journal entry
    ``capsules_only``     — no journal.db, one Pak file under capsules/
    """
    journal_dir = tmp_path / "companion"
    journal_dir.mkdir()
    if store_state in {"initialized_empty", "with_entry"}:
        store = JournalStore(journal_dir / "journal.db")
        store.start_session("session-a", project_dir=str(tmp_path), model="fixture-model")
        if store_state == "with_entry":
            store.add_entry("session-a", "decision", "recorded a real journal entry")
    elif store_state == "capsules_only":
        capsules = journal_dir / "capsules"
        capsules.mkdir()
        (capsules / "session-a.md").write_text("# Pak\nprior work content\n")
    transcript = tmp_path / "transcript.jsonl"
    transcript.write_text("{}")
    payload = {
        "transcript_path": str(transcript),
        "session_id": "session-a",
        "model": "fixture-model",
        "prompt": prompt,
    }
    env = {
        **os.environ,
        "TOKENPAK_COMPANION_JOURNAL_DIR": str(journal_dir),
        "TOKENPAK_COMPANION_SHOW_COST": "0",
        "TOKENPAK_COMPANION_BUDGET": "0",
        "TOKENPAK_COMPANION_ASYNC_FLUSH": "0",
    }
    return subprocess.run(
        [sys.executable, str(HOOK)],
        input=json.dumps(payload),
        text=True,
        capture_output=True,
        env=env,
        check=False,
    )


def _hint(result: subprocess.CompletedProcess[str]) -> str:
    answer = json.loads(result.stdout)
    assert list(answer) == ["hookSpecificOutput"]
    specific = answer["hookSpecificOutput"]
    assert specific.pop("hookEventName") == "UserPromptSubmit"
    assert list(specific) == ["additionalContext"]
    return specific["additionalContext"]


def test_prior_work_reference_with_entry_emits_one_short_hint(tmp_path):
    result = _run_hook(
        tmp_path, "What did we decide in the previous session?", store_state="with_entry"
    )
    assert result.returncode == 0
    assert _hint(result) == HINT
    assert len(HINT.split()) <= 25


def test_multiline_prior_work_reference_with_entry_emits_hint(tmp_path):
    result = _run_hook(
        tmp_path, "Use the notes below.\nSee the previous session.", store_state="with_entry"
    )
    assert result.returncode == 0
    assert _hint(result) == HINT


def test_initialized_empty_journal_is_silent(tmp_path):
    """Schema initialization alone is an empty store — the hint must not fire."""
    result = _run_hook(
        tmp_path, "What did we decide in the previous session?", store_state="initialized_empty"
    )
    assert result.returncode == 0
    assert result.stdout == ""


def test_prior_work_reference_without_store_is_silent(tmp_path):
    result = _run_hook(tmp_path, "Use the prior decision", store_state="absent")
    assert result.returncode == 0
    assert result.stdout == ""


def test_capsules_only_store_emits_hint(tmp_path):
    result = _run_hook(tmp_path, "Continue the prior migration", store_state="capsules_only")
    assert result.returncode == 0
    assert _hint(result) == HINT


def test_unrelated_prompt_with_entry_is_silent(tmp_path):
    result = _run_hook(tmp_path, "Explain this function", store_state="with_entry")
    assert result.returncode == 0
    assert result.stdout == ""


def test_generic_decision_word_with_entry_is_silent(tmp_path):
    result = _run_hook(tmp_path, "Explain decision trees", store_state="with_entry")
    assert result.returncode == 0
    assert result.stdout == ""


def test_first_entry_writes_nonempty_marker(tmp_path):
    db_path = tmp_path / "journal.db"
    store = JournalStore(db_path)
    marker = tmp_path / "journal.db.nonempty"
    assert not marker.exists(), "schema init alone must not create the marker"
    store.add_entry("session-a", "decision", "first real entry")
    assert marker.exists(), "first entry must create the marker"


def test_reopening_populated_store_backfills_marker(tmp_path):
    """A store populated before the marker existed (upgrade state) backfills
    it on the next open, so pre-upgrade journals are not treated as empty."""
    db_path = tmp_path / "journal.db"
    store = JournalStore(db_path)
    store.add_entry("session-a", "decision", "pre-upgrade entry")
    marker = tmp_path / "journal.db.nonempty"
    marker.unlink()
    JournalStore(db_path)
    assert marker.exists(), "re-opening a populated store must backfill the marker"


def test_reopening_empty_store_does_not_create_marker(tmp_path):
    db_path = tmp_path / "journal.db"
    JournalStore(db_path)
    JournalStore(db_path)
    assert not (tmp_path / "journal.db.nonempty").exists()


def test_a_prompt_gets_one_line_and_its_text_stays_out(tmp_path):
    directory = tmp_path / "companion"
    result = _run_hook(tmp_path, "private prompt body", store_state="with_entry")
    assert (result.returncode, result.stdout, result.stderr) == (0, "", "")
    store = JournalStore(directory / "journal.db")  # Takes the waiting lines.
    with closing(sqlite3.connect(directory / "journal.db")) as connection:
        rows = connection.execute(
            "SELECT content, metadata_json FROM entries WHERE entry_type = 'auto'"
        ).fetchall()
    assert len(rows) == 1
    assert "private" not in repr(rows)
    assert _sqlite.flush_pre_send_events(directory) == 0
    # The data of the session stay as another part of TokenPak wrote them.
    (session,) = store.recent_sessions()
    assert (session.project_dir, session.model) == (str(tmp_path), "fixture-model")
    assert (session.total_requests, session.total_cost_usd) == (0, 0)
