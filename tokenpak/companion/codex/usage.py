# SPDX-License-Identifier: Apache-2.0
"""Cost of a Codex session, from the token counts that Codex itself records.

Codex writes the provider's token counts of each answer into its session file.
This module reads the new part of that file, prices each answer with the same
function as the proxy ledger, and stores the totals in ``budget.db``.

The session in the file owns the totals. A subagent has its own file, but its
hooks give the ID of the main session. A session can have more than one file.
"""

from __future__ import annotations

import os
import sqlite3
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from tokenpak.companion import _session_file, _sqlite
from tokenpak.companion.codex.journal_hook import read_transcript
from tokenpak.companion.config import journal_write_dir
from tokenpak.models import estimate_cost

__all__: list[str] = []

_USUAL_WINDOW = 272_000


@dataclass(frozen=True)
class SessionUsage:
    """What the next request of a session carries, as the last answer reports it."""

    session_id: str
    context_tokens: int
    cached_tokens: int
    #: How full Codex says the window is, see ``_context_notice.py``. None: not certain.
    context: dict[str, Any] | None = None


def _add(totals: dict[str, dict[str, Any]], answer: dict[str, Any]) -> str:
    """Add one answer to the totals of its day and model; return their key."""
    day = datetime.fromtimestamp(answer["timestamp"]).date().isoformat()
    model = answer["model"] if isinstance(answer["model"], str) else ""
    key = f"{day} {model}"
    row = totals.setdefault(
        key, {"input": 0, "cached": 0, "output": 0, "cost": 0.0, "timestamp": 0.0}
    )
    row["input"] += answer["input_tokens"]
    row["cached"] += answer["cached_input_tokens"]
    row["output"] += answer["output_tokens"]
    row["cost"] += estimate_cost(
        model,
        answer["input_tokens"],
        answer["output_tokens"],
        answer["cached_input_tokens"],
        answer["cache_write_input_tokens"],
    )
    row["timestamp"] = max(row["timestamp"], answer["timestamp"])
    return key


def record_usage(transcript: str, *, lock_wait_ms: int = 1000) -> SessionUsage | None:
    """Store the cost of each new answer in *transcript*.

    Return ``None`` when the file has no token counts yet. A failure raises;
    the next call then reads the same part again.
    """
    directory = journal_write_dir()
    directory.mkdir(parents=True, exist_ok=True)
    connection = _sqlite.connect(directory / "budget.db", wait_ms=lock_wait_ms)
    try:
        previous = _sqlite.transcript_state(connection, transcript)
        _, answers, state = read_transcript(Path(transcript), previous)
        if state != previous:
            # A file that Codex wrote anew has a new state, without totals.
            totals = state.setdefault("costs", {})
            changed = {_add(totals, answer) for answer in answers}
            # After a revert, the session goes on in a new file. The requests
            # in the old one were made too.
            source = f"codex:{Path(transcript).name}"
            with _sqlite._write_transaction(connection):
                _sqlite.ensure_costs_schema(connection)
                if _sqlite.save_transcript_state(connection, transcript, state, previous=previous):
                    _store(connection, state["session"], source, totals, changed)
    finally:
        connection.close()
    last = state["last"]
    if last is None:
        return None
    # After a compaction, only the total says what the session holds.
    tokens = max(last["total_tokens"], last["input_tokens"] + last["output_tokens"])
    context = state["context"]
    if context and not _is_read_whole(transcript, state["offset"]):
        context = None  # The rest can say that the conversation is another one now.
    return SessionUsage(state["session"], tokens, last["cached_input_tokens"], context)


def _is_read_whole(transcript: str, offset: int) -> bool:
    """Whether the file ends here. Codex may be writing its last line at this moment."""
    try:
        with _session_file.open_file(Path(transcript)) as handle:
            return os.fstat(handle.fileno()).st_size == offset
    except (OSError, ValueError):
        return False


def _store(
    connection: sqlite3.Connection,
    session_id: str,
    source: str,
    totals: dict[str, dict[str, Any]],
    changed: set[str],
) -> None:
    for key in sorted(changed):
        day, _, model = key.partition(" ")
        row = totals[key]
        connection.execute(
            _sqlite.COSTS_USAGE_UPSERT_SQL,
            (
                row["timestamp"],
                day,
                session_id,
                model,
                row["input"],
                row["cached"],
                row["output"],
                row["cost"],
                source,
            ),
        )


def estimate_next(
    usage: SessionUsage | None, transcript: str, prompt: str, model: str
) -> tuple[int, float]:
    """Tokens and cost of the next request, before its answer.

    The last answer says how much the session holds and how much of it came
    from the cache. Without one, the size of the file must do, up to the size
    of a usual context window: a long file holds much more than one request.
    """
    tokens = len(prompt) // 4
    cached = 0
    if usage is not None:
        tokens += usage.context_tokens
        cached = usage.cached_tokens
    elif transcript:
        try:
            tokens += Path(transcript).stat().st_size // 4
        except (OSError, ValueError):
            pass  # A new session has no file yet.
        tokens = min(tokens, _USUAL_WINDOW)
    return tokens, estimate_cost(model, tokens, 0, min(cached, tokens))
