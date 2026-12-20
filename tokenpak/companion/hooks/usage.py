# SPDX-License-Identifier: Apache-2.0
"""The token counts in the session files of Claude Code.

Claude Code writes one record for each block of an answer, each with the counts
of the whole answer. Each subagent has its own file in a folder next to the file
of the session.

The file has no record for the request that makes a compaction, nor for small
requests that Claude Code makes for itself, such as a title.
"""

from __future__ import annotations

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

__all__: list[str] = []

_SHORT, _LONG = Cache(300, 1.25), Cache(3600, 2.0)


def _answer(record: dict[str, Any]) -> Answer | None:
    message = record.get("message")
    if record.get("type") != "assistant" or not isinstance(message, dict):
        return None
    usage = message.get("usage")
    if not isinstance(usage, dict):
        return None
    written = count(usage, "cache_creation_input_tokens")
    cached = count(usage, "cache_read_input_tokens")
    prompt = count(usage, "input_tokens") + written + cached
    output = count(usage, "output_tokens")
    if not prompt and not output:
        return None  # A message that Claude Code made itself, such as an error.
    lifetimes = usage.get("cache_creation")
    long = count(lifetimes, "ephemeral_1h_input_tokens") if isinstance(lifetimes, dict) else 0
    share = long / written if written else 0.0
    identity = message.get("id")
    identity = f"{identity} {record.get('requestId')}" if identity else record.get("uuid")
    if not isinstance(identity, str):
        raise ValueError("the record has no identity")
    model = message.get("model")
    return Answer(
        identity=identity,
        time=_session_file.time_of(record.get("timestamp")),
        model=model if isinstance(model, str) else "",
        prompt=prompt,
        output=output,
        cached=cached,
        written=written,
        write_multiple=_SHORT.write_multiple
        + (_LONG.write_multiple - _SHORT.write_multiple) * share,
        cache=(_LONG if share else _SHORT) if written else None,
    )


def _replaced(record: dict[str, Any], state: dict[str, Any]) -> int | None:
    """The session then holds its summary and what it began with."""
    facts = record.get("compactMetadata")
    summary = count(facts, "postTokens") if isinstance(facts, dict) else 0
    return state["first"] + summary if summary else None


_CLAUDE = Format("claude", _SHORT, (b'"usage"', b'"compactMetadata"'), _answer, _replaced)


def record_usage(
    transcript: str, session_id: str, *, lock_wait_ms: int = 1000
) -> Conversation | None:
    """Store the cost of each new answer of a session and its subagents."""
    main = Path(transcript)
    folder = main.with_suffix("") / "subagents"
    return record_answers(
        _CLAUDE,
        main,
        ((path.relative_to(folder).as_posix(), path) for path in sorted(folder.rglob("*.jsonl"))),
        session_id or main.stem,
        lock_wait_ms=lock_wait_ms,
    )
