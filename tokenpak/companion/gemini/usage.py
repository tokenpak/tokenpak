# SPDX-License-Identifier: Apache-2.0
"""The token counts in the session files of Gemini CLI and Antigravity.

- Gemini CLI writes a message again when it changes, for example when a tool has
  run, so the first record with counts is enough. The counts are those of
  Google's API: the prompt includes the cached part, but thoughts and tool
  prompts are separate. Subagents have files in a folder with the name of the
  session.
- Antigravity writes one record for each step of a conversation. Its prompt
  count does not include the cached part. A ``CHECKPOINT`` is a request that
  replaces a long conversation with a summary.
"""

from __future__ import annotations

from functools import partial
from pathlib import Path
from typing import Any

from tokenpak.companion import _session_file
from tokenpak.companion.budget.answers import (
    Answer,
    Cache,
    Format,
    count,
    record_answers,
)
from tokenpak.companion.budget.answers import (
    Conversation as Conversation,
)
from tokenpak.companion.budget.answers import (
    estimate_next as estimate_next,
)
from tokenpak.status.binding import valid_session

__all__: list[str] = []

# Google keeps the start of a conversation without a promise. In most sessions
# it was still there after an hour. Writing it costs no more than other input.
_GOOGLE = Cache(3600, 1.0)


def _gemini_answer(record: dict[str, Any]) -> Answer | None:
    tokens, identity, model = (record.get(name) for name in ("tokens", "id", "model"))
    if record.get("type") != "gemini" or not isinstance(tokens, dict):
        return None
    if not isinstance(identity, str) or not identity:
        raise ValueError("the record has no identity")
    return Answer(
        identity=identity,
        time=_session_file.time_of(record.get("timestamp")),
        model=model if isinstance(model, str) else "",
        prompt=count(tokens, "input") + count(tokens, "tool"),
        output=count(tokens, "output") + count(tokens, "thoughts"),
        cached=count(tokens, "cached"),
    )


def _antigravity_answer(conversation: str, record: dict[str, Any]) -> Answer | None:
    if "input_tokens" not in record:
        return None
    model, cached = record.get("model"), count(record, "cache_read_tokens")
    stamp = record.get("created_at")
    return Answer(
        identity=f"{conversation} {record.get('step_index')} {stamp}",
        time=_session_file.time_of(stamp),
        model=model if isinstance(model, str) else "",
        prompt=count(record, "input_tokens") + cached,
        output=count(record, "output_tokens"),
        cached=cached,
    )


def _antigravity_replaced(record: dict[str, Any], state: dict[str, Any]) -> int | None:
    """The session then holds its summary and what it began with."""
    summary = count(record, "output_tokens") if record.get("type") == "CHECKPOINT" else 0
    return state["first"] + summary if summary else None


def _gemini_replaced(record: dict[str, Any], state: dict[str, Any]) -> int | None:
    """Zero when messages were removed: the file does not tell the size of the others.

    ``/compress`` removes the oldest answer. Other records with ``removeIds``
    remove a prompt that was stopped, or a notice, and leave the conversation.
    ``/rewind`` and a prompt that was stopped can write the same ``$rewindTo``.
    """
    patch = record.get("$patch")
    removed = patch.get("removeIds") if isinstance(patch, dict) else None
    if isinstance(removed, list) and state.get("oldest") in removed:
        return 0
    return 0 if record.get("$rewindTo") else None


def record_usage(
    client: str, transcript: str, session_id: str, *, lock_wait_ms: int = 1000
) -> Conversation | None:
    """Store the cost of each new answer of a session and its subagents."""
    main = Path(transcript)
    session_id = session_id or transcript  # All Antigravity files have the same name.
    subagents: list[tuple[str, Path]] = []
    if client == "antigravity":
        answer = partial(_antigravity_answer, session_id)
        form = Format(client, _GOOGLE, (b'"input_tokens"',), answer, _antigravity_replaced)
    else:
        words = (b'"tokens"', b'"$rewindTo"', b'"removeIds"')
        form = Format(client, _GOOGLE, words, _gemini_answer, _gemini_replaced)
        if valid_session(session_id):  # It is a part of the path.
            files = sorted((main.parent / session_id).glob("*.jsonl"))
            subagents = [(path.name, path) for path in files]
    return record_answers(form, main, subagents, session_id, lock_wait_ms=lock_wait_ms)
