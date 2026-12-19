# SPDX-License-Identifier: Apache-2.0
"""Cost of a session, from the token counts of each answer in its own files.

A client writes the provider's token counts into the record of each answer. This
module reads the new records, prices each answer with the same function as the
proxy ledger, and adds it to ``budget.db``. A :class:`Format` describes the
records of one client.

One answer can have more than one record, and a fork or a branch copies the
records of its parent. So ``counted_answers`` keeps the identity of each answer
that has been counted.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field, replace
from datetime import datetime
from pathlib import Path
from typing import Any

from tokenpak.companion import _session_file, _sqlite
from tokenpak.companion.config import journal_write_dir
from tokenpak.models import estimate_cost

__all__ = ["Answer", "Cache", "Conversation", "Format", "count", "estimate_next", "record_answers"]

_USUAL_WINDOW = 200_000
# A client stops a hook after ten seconds, and then all its work is lost.
_HOOK_SECONDS = 4


@dataclass(frozen=True)
class Cache:
    """How a provider keeps the conversation between two requests."""

    seconds: int
    write_multiple: float  # Price of a cache write, as a multiple of the input price.


@dataclass(frozen=True)
class Answer:
    """One answer of the provider. *prompt* includes cached and written tokens."""

    identity: str
    time: float
    model: str
    prompt: int
    output: int
    cached: int
    written: int = 0
    write_multiple: float = 1.0
    cache: Cache | None = None  # Only when the answer says which one it uses.


@dataclass(frozen=True)
class Format:
    """The session file of one client."""

    source: str
    cache: Cache
    words: tuple[bytes, ...]  # A line without any of these words has nothing for us.
    answer: Callable[[dict[str, Any]], Answer | None]
    # The size of the conversation after a record that replaced it, or None. The
    # state has the prompt of the "first" answer and the identity of the "oldest"
    # answer that the conversation still holds.
    replaced: Callable[[dict[str, Any], dict[str, Any]], int | None]


@dataclass(frozen=True)
class Conversation:
    """What the next request of a session carries, as the last answer reports it."""

    model: str
    tokens: int
    cached_tokens: int
    cache_write_multiple: float
    answered_at: float = field(default=0.0, compare=False)


def count(usage: dict[str, Any], name: str) -> int:
    number = usage.get(name) or 0
    if type(number) is not int or not 0 <= number < 2**53:
        raise ValueError(f"{name} is not a number of tokens")
    return number


def _read(
    form: Format, path: Path, known: object, most: int, answers: list[Answer]
) -> dict[str, Any]:
    """Add the new answers in *path* to *answers*; return the state for the next read."""
    known = known if isinstance(known, dict) else {}
    if known.get("offset") == path.stat().st_size:
        return known  # Nothing new, as in most files of finished subagents.

    def unwanted(line: bytes) -> bool:
        return not any(word in line for word in form.words)

    with _session_file.open_file(path) as handle:
        place, goes_on = _session_file.start(handle, known)
        state = {**known, **place} if goes_on else place
        for line in _session_file.new_lines(handle, state, unwanted, most=most):
            try:
                record = json.loads(line)
                if not isinstance(record, dict):
                    continue
                if answer := form.answer(record):
                    if not answer.model and "last" in state:
                        answer = replace(answer, model=state["last"]["model"])
                    answer.model.encode()  # SQLite refuses half of a surrogate pair.
                    _remember(state, form, answer)
                    answers.append(answer)
                if "last" in state and (size := form.replaced(record, state)) is not None:
                    state["last"].update(tokens=size, cached=0)
                    state.pop("oldest", None)
            except (ValueError, TypeError, RecursionError):
                continue  # One record in an unknown form hides no other.
    return state


def _remember(state: dict[str, Any], form: Format, answer: Answer) -> None:
    state.setdefault("first", answer.prompt)
    state.setdefault("oldest", answer.identity)
    cache = answer.cache
    if cache is None:
        cache = Cache(*state["last"]["cache"]) if "last" in state else form.cache
    state["last"] = {
        "model": answer.model,
        "tokens": answer.prompt + answer.output,
        "cached": answer.prompt,
        "time": answer.time,
        "cache": [cache.seconds, cache.write_multiple],
    }


def record_answers(
    form: Format,
    main: Path,
    subagents: Iterable[tuple[str, Path]],
    session_id: str,
    *,
    lock_wait_ms: int = 1000,
) -> Conversation | None:
    """Store the cost of each new answer of a session and its *subagents*.

    Return ``None`` when the session has no answer yet. A failure raises; the
    next call then reads the same part again.
    """
    transcript = str(main)
    directory = journal_write_dir()
    directory.mkdir(parents=True, exist_ok=True)
    connection = _sqlite.connect(directory / "budget.db", wait_ms=lock_wait_ms)
    try:
        previous = _sqlite.transcript_state(connection, transcript)
        known = (previous or {}).get("files")
        files: dict[str, Any] = dict(known) if isinstance(known, dict) else {}
        answers: list[Answer] = []
        left = _session_file.HOOK_READ_BYTES
        stop = time.monotonic() + _HOOK_SECONDS
        # New files come first, so that each hook gets further.
        for name, path in [("", main), *sorted(subagents, key=lambda item: item[0] in files)]:
            if name and time.monotonic() > stop:
                break  # The next hook goes on here.
            try:
                state = _read(form, path, files.get(name), left, answers)
            except (OSError, ValueError):
                if not name:
                    raise
                continue
            left -= max(0, state.get("offset", 0) - (files.get(name) or {}).get("offset", 0))
            files[name] = state
        state = {"files": files}
        if state != previous:
            with _sqlite._write_transaction(connection):
                _sqlite.ensure_costs_schema(connection)
                if _sqlite.save_transcript_state(connection, transcript, state, previous=previous):
                    _store(connection, form.source, session_id, answers)
                    if previous is None:  # A new session is a good and rare moment.
                        _sqlite.forget_old_answers(connection)
    finally:
        connection.close()
    last = files[""].get("last")
    if not last:
        return None
    cache = Cache(*last["cache"])
    return Conversation(
        model=last["model"],
        tokens=last["tokens"],
        cached_tokens=last["cached"] if time.time() - last["time"] < cache.seconds else 0,
        cache_write_multiple=cache.write_multiple,
        answered_at=last["time"],
    )


def _store(
    connection: sqlite3.Connection, source: str, session_id: str, answers: list[Answer]
) -> None:
    rows: dict[tuple[str, str], list[float]] = {}
    for answer in answers:
        identity = hashlib.sha256(answer.identity.encode("utf-8", "replace")).digest()[:16]
        if not _sqlite.count_answer(connection, identity, answer.time):
            continue
        day = datetime.fromtimestamp(answer.time).date().isoformat()
        row = rows.setdefault((day, answer.model), [0.0, 0, 0, 0, 0.0])
        cost = estimate_cost(
            answer.model,
            answer.prompt,
            answer.output,
            answer.cached,
            answer.written,
            answer.write_multiple,
        )
        row[0] = max(row[0], answer.time)
        for place, value in enumerate((answer.prompt, answer.cached, answer.output, cost)):
            row[place + 1] += value
    for (day, model), (stamp, prompt, cached, output, cost) in rows.items():
        connection.execute(
            _sqlite.COSTS_USAGE_ADD_SQL,
            (stamp, day, session_id, model, prompt, cached, output, cost, source),
        )


def estimate_next(
    conversation: Conversation | None, transcript: str, prompt: str, *, model: str = ""
) -> tuple[int, float]:
    """Tokens and cost of the next request, before its answer.

    What the cache does not hold any more is written again. Without an answer
    so far, the size of the file must do, up to a usual context window, and
    *model* names the price.
    """
    tokens = len(prompt) // 4
    if conversation is None:
        try:
            tokens += Path(transcript).stat().st_size // 4 if transcript else 0
        except (OSError, ValueError):
            pass  # A new session has no file yet.
        tokens = min(tokens, _USUAL_WINDOW)
        return tokens, estimate_cost(model, tokens, 0)
    tokens += conversation.tokens
    cached = min(conversation.cached_tokens, tokens)
    return tokens, estimate_cost(
        conversation.model, tokens, 0, cached, tokens - cached, conversation.cache_write_multiple
    )
