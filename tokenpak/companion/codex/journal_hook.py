# SPDX-License-Identifier: Apache-2.0
"""Record native Codex lifecycle metadata without an external sqlite3 command.

Only turn identity/model/timestamps are retained. Native transcripts remain the
source of conversation text; this writer never fabricates token or cost facts.
"""

from __future__ import annotations

__all__ = (
    "MAX_LINE_BYTES",
    "MAX_TRANSCRIPT_BYTES",
    "journal_write_dir",
    "main",
    "record",
    "transcript_turns",
    "valid_session",
)

import copy
import json
import os
import re
import sqlite3
import sys
import time
from pathlib import Path
from typing import Any
from uuid import UUID

# Shell hooks execute this packaged file with the launcher's interpreter. Bind
# imports to the same installation even when the caller's cwd contains a repo.
if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

from tokenpak.companion import _session_file, _sqlite
from tokenpak.companion.codex import _context_notice
from tokenpak.companion.config import journal_write_dir
from tokenpak.status.binding import valid_session

MAX_TRANSCRIPT_BYTES = 1024 * 1024 * 1024
MAX_LINE_BYTES = _session_file.MAX_LINE_BYTES
HOOK_READ_BYTES = _session_file.HOOK_READ_BYTES
# Only these events carry a turn or its usage. All other records can be large
# (tool output, pictures, the text after a compaction) and stay unread.
_EVENTS = {b"task_started", b"task_complete", b"token_count"}
# These change what the next request holds. Only the notice of a full window needs them.
_CONTEXT_EVENTS = {name.encode() for name in _context_notice.EVENTS}
# Recognize only the native header shape; unknown shapes still go through the
# bounded JSON parser.
_CONTENT_RECORD = re.compile(
    rb'^\s*\{(?:\s*"(?:timestamp|ordinal)"\s*:\s*(?:"[^"\\]*"|[0-9]+)\s*,)*'
    rb'\s*"type"\s*:\s*"(?:(response_item|compacted|world_state)"'
    rb'(?:\s*,\s*"payload"\s*:\s*\{\s*"type"\s*:\s*"([^"\\]+)")?'
    rb'|event_msg"\s*,\s*"payload"\s*:\s*\{\s*"type"\s*:\s*"([^"\\]+)")'
)
# A turn starts and gets its context within a few records. A fork needs the
# IDs of its own last turns only.
_OWN_TURNS_KEPT = 32
# What each request adds to the totals of a session.
_REQUEST_COUNTS = ("input_tokens", "cached_input_tokens", "output_tokens")


def _starts_in_session(turn_id: str, native_start: object, session_start: float) -> bool:
    """Resolve coarse native start seconds using UUIDv7's millisecond time."""
    try:
        identity = UUID(turn_id)
        if identity.version == 7:
            return (identity.int >> 80) / 1000 >= session_start
    except ValueError:
        pass
    return (
        isinstance(native_start, (int, float))
        and not isinstance(native_start, bool)
        and native_start >= session_start
    )


def _usage(value: object) -> dict[str, int] | None:
    """Token counts of a native usage object, or ``None`` when it is not one."""
    if not isinstance(value, dict):
        return None
    counts = {}
    for name in (
        "input_tokens",
        "cached_input_tokens",
        "cache_write_input_tokens",
        "output_tokens",
        "total_tokens",
    ):
        count = value.get(name, 0)
        if type(count) is not int or not 0 <= count < 2**53:
            return None
        counts[name] = count
    return counts


def _new_state() -> dict[str, Any]:
    return {
        "head": "",  # hash of the first record, to notice another file
        "offset": 0,  # the first byte that was not read
        "partial": False,  # the file has more than one hook reads
        "session": "",  # the native ID in the first record of the file
        "started_at": None,
        "ancestors": [],
        "forked": False,
        "own_turns": [],
        "current": {},  # the turn at this place: ID, model, directory
        "own_from": 0,  # place of the first record that is not from a parent
        "continues": False,  # the history starts in another file
        "record": None,  # usage record whose count has not come yet
        "record_of": None,  # the session, the turn and the model that this record names
        "total": None,  # usage of the session, as the last answer reports it
        "last": None,  # usage of the last answer alone
        # How full the window is, see _context_notice.py.
        "provider": None,  # the model provider that Codex named last
        "compacted": 0,  # place of the last compaction
        "context": None,
        "followed": 0,  # the offset up to which these three are right
    }


def read_transcript(
    path: Path,
    state: dict[str, Any] | None = None,
    *,
    session_id: str | None = None,
    strict: bool = False,
) -> tuple[list[dict], list[dict], dict[str, Any]]:
    """Read one explicit native transcript from the place in *state*.

    Return the completed turns, the usage of each answer, and the state for
    the next read. Codex only adds to the file, so a later read starts where
    this one ends. *session_id* refuses the transcript of another session;
    without it, the first record names the session.

    A hook has only seconds. So it reads a part of a very large file, and its
    next call goes on there. It leaves out a record that it cannot read: Codex
    ends a half line after a crash and continues behind it. *strict* refuses
    both, for a user who recovers one file.
    """
    turns: list[dict] = []
    answers: list[dict] = []
    with _session_file.open_file(path) as handle:
        place, goes_on = _session_file.start(handle, state)
        known = copy.deepcopy(state) if state and goes_on else {}
        state = {**_new_state(), **known, **place}
        if session_id is not None and state["session"] not in ("", session_id):
            raise ValueError("Codex transcript session does not match hook session")
        if strict and os.fstat(handle.fileno()).st_size - state["offset"] > MAX_TRANSCRIPT_BYTES:
            raise ValueError("Codex transcript exceeds journal recovery read limit")

        if state["followed"] != state["offset"]:  # An older TokenPak moves the place alone.
            _context_notice.unread(state)

        def skip(line: bytes) -> bool:
            content = _CONTENT_RECORD.match(line)
            if content is not None and content[3] not in _EVENTS:
                kind, name = content[1] or b"event_msg", content[2] or content[3] or b""
                if kind == b"compacted":
                    _context_notice.compacted(state)
                elif not _context_notice.is_known(kind.decode(), name.decode(errors="replace")):
                    state["context"] = None
                # Without the notice, a record that cannot be read here is no error.
                if strict or not state["session"] or content[3] not in _CONTEXT_EVENTS:
                    return True
            if len(line) > MAX_LINE_BYTES:
                _context_notice.unread(state)
            return False

        for line in _session_file.new_lines(
            handle,
            state,
            skip,
            most=MAX_TRANSCRIPT_BYTES if strict else HOOK_READ_BYTES,
            longest=MAX_LINE_BYTES,
            strict=strict,
        ):
            try:
                _apply(json.loads(line), state, turns, answers, session_id)
            except (ValueError, TypeError, RecursionError):
                if strict or not state["session"]:
                    raise  # Without its first record, a file has no owner.
                _context_notice.unread(state)
        state["followed"] = state["offset"]
    if not state["session"]:
        raise ValueError("Codex transcript has no matching native session metadata")
    return turns, answers, state


def _apply(
    event: object,
    state: dict[str, Any],
    turns: list[dict],
    answers: list[dict],
    session_id: str | None,
) -> None:
    """Add one native record to *state*, and to *turns* or *answers*."""
    if not isinstance(event, dict):
        raise ValueError("Codex transcript record must be an object")
    payload = event.get("payload", {})
    if not isinstance(payload, dict):
        _context_notice.unread(state)
        return
    kind = event.get("type")
    if kind == "session_meta":
        native_id = payload.get("id")
        parent = payload.get("forked_from_id")
        if native_id != (state["session"] or session_id or native_id):
            if state["session"] and native_id in state["ancestors"]:
                if valid_session(parent) and parent not in state["ancestors"]:
                    state["ancestors"].append(parent)
                return  # A declared ancestor copied into a fork.
            raise ValueError("Codex transcript session does not match hook session")
        if not valid_session(native_id):
            raise ValueError("Codex transcript has no valid native session ID")
        state["session"] = native_id
        state["provider"], state["context"] = payload.get("model_provider"), None
        state["continues"] = payload.get("history_base") is not None
        own_from = payload.get("subagent_history_start_ordinal")
        state["own_from"] = own_from if type(own_from) is int else 0
        if valid_session(parent):
            state["forked"] = True
            if parent not in state["ancestors"]:
                state["ancestors"].append(parent)
        if payload.get("timestamp"):
            state["started_at"] = _session_file.time_of(payload.get("timestamp"))
        return
    if not state["session"]:
        return
    if kind == "compacted":  # In a form that the quick check does not know.
        _context_notice.compacted(state)
        return
    _context_notice.follow(state, kind, payload)
    if kind == "turn_context":
        if state["forked"] and payload.get("turn_id") not in state["own_turns"]:
            state["current"] = {}
            return
        state["current"] = {
            "turn_id": payload.get("turn_id", ""),
            "model": payload.get("model", ""),
            "cwd": payload.get("cwd", ""),
        }
        return
    if kind == "token_usage_record":
        # The better source: it also has the requests that made a compaction.
        # The count of the same request comes next.
        state["record"] = _usage(payload.get("usage"))
        state["record_of"] = [payload.get(name) for name in ("thread_id", "turn_id", "model")]
        state["context"] = None  # Until the count of this request comes.
        _add_answer(event, payload.get("usage"), payload.get("model"), state, answers)
        return
    if kind != "event_msg":
        return
    current = state["current"]
    event_type = payload.get("type")
    turn_id = payload.get("turn_id")
    if event_type == "task_started":
        # Forked logs rewrite envelope timestamps while preserving
        # native started_at. Only starts after this session's creation
        # belong to it; ambiguous/missing ancestry timing stays absent.
        if (
            valid_session(turn_id)
            and state["started_at"] is not None
            and _starts_in_session(turn_id, payload.get("started_at"), state["started_at"])
        ):
            state["own_turns"] = [*state["own_turns"], turn_id][-_OWN_TURNS_KEPT:]
    elif event_type == "task_complete":
        if valid_session(turn_id) and current.get("turn_id") == turn_id:
            turns.append({**current, "timestamp": _session_file.time_of(event.get("timestamp"))})
    elif event_type == "token_count":
        info = payload.get("info")
        total = _usage(info.get("total_token_usage")) if isinstance(info, dict) else None
        last = _usage(info.get("last_token_usage")) if isinstance(info, dict) else None
        if not isinstance(info, dict) or total is None or last is None:
            if info is not None or "info" not in payload:
                state["context"] = None  # A form that this reader does not know.
            return  # Only the rate limits, or such a form.
        # A count is an answer only when the total grew. Codex also counts anew
        # after a compaction, and repeats the last count of a session that goes
        # on in a new file.
        before = state["total"]
        if before is not None:
            new = any(total[name] > before[name] for name in _REQUEST_COUNTS)
        else:
            new = not state["continues"] and all(
                total[name] == last[name] for name in _REQUEST_COUNTS
            )
        window, seen = info.get("model_context_window"), state["context"]
        if new and not _inherited(event, state):
            state["context"] = _context_notice.counted(state, total, last, info)
        elif not seen or (total, last, window) != (before, state["last"], seen["window"]):
            state["context"] = None
        if new and last["total_tokens"] and state["record"] != last:
            _add_answer(event, info["last_token_usage"], None, state, answers)
        state["total"], state["last"], state["record"] = total, last, None


def _inherited(event: dict[str, Any], state: dict[str, Any]) -> bool:
    ordinal = event.get("ordinal")
    return (type(ordinal) is int and ordinal < state["own_from"]) or (
        state["forked"] and not state["current"]
    )


def _add_answer(
    event: dict, usage: object, model: object, state: dict[str, Any], answers: list[dict]
) -> None:
    """Add the usage of one request. Counts in an unknown form are not an error:
    the turns in the same file are still good."""
    counts = _usage(usage)
    if counts is None:
        return
    state["last"] = counts
    if _inherited(event, state):
        return  # The parent session made and recorded this request.
    try:
        stamp = _session_file.time_of(event.get("timestamp"))
    except ValueError:
        return
    model = model if isinstance(model, str) and model else state["current"].get("model", "")
    answers.append({**counts, "model": model, "timestamp": stamp})


def transcript_turns(path: Path, session_id: str) -> tuple[list[dict], dict]:
    """Read a whole native transcript, refusing cross-session imports."""
    turns, _, state = read_transcript(path, session_id=session_id, strict=True)
    return turns, _current(state)


def _current(state: dict[str, Any]) -> dict:
    current = dict(state["current"])
    if state["started_at"] is not None:
        current["started_at"] = state["started_at"]
    return current


def _saved_state(db_path: Path, transcript: str) -> dict[str, Any] | None:
    """Where the last Stop of this session ended in the transcript."""
    if not db_path.is_file():
        return None
    connection = _sqlite.connect(db_path)
    try:
        return _sqlite.transcript_state(connection, transcript)
    finally:
        connection.close()


def record(payload: dict, *, recover: bool = False) -> int:
    """Register a session and idempotently retain each observed completed turn."""
    if not isinstance(payload, dict):
        raise ValueError("Codex journal hook input must be an object")
    session_id = payload.get("session_id", "")
    if not valid_session(session_id):
        raise ValueError("Codex journal needs a valid native session_id")
    event = payload.get("hook_event_name", "")
    if not recover and event not in {"SessionStart", "Stop"}:
        raise ValueError("Codex journal needs a SessionStart or Stop event")
    turns: list[dict] = []
    current: dict = {}
    transcript = payload.get("transcript_path")
    directory = journal_write_dir()
    place = state = None
    if transcript and (recover or event == "Stop"):
        if not recover:
            place = _saved_state(directory / "journal.db", transcript)
        turns, _, state = read_transcript(
            Path(transcript), place, session_id=session_id, strict=recover
        )
        # The last turn that was read is not the last turn of a longer file.
        current = {} if state["partial"] else _current(state)
    if event == "Stop" and not recover:
        # Stop is an observed turn boundary, not the end of the whole session.
        # It can run before task_complete has been flushed to the native log.
        turn_id = payload.get("turn_id") or current.get("turn_id")
        if current.get("turn_id") and turn_id != current["turn_id"]:
            raise ValueError("Codex Stop turn does not match the native transcript")
        if not valid_session(turn_id):
            raise ValueError("Codex Stop has no native turn identity; turn was not recorded")
        if not any(turn["turn_id"] == turn_id for turn in turns):
            turns.append(
                {
                    **current,
                    "turn_id": turn_id,
                    "timestamp": time.time(),
                    "model": payload.get("model") or current.get("model", ""),
                }
            )
    directory.mkdir(parents=True, exist_ok=True)
    connection = _sqlite.connect(directory / "journal.db")
    added = 0
    try:
        with _sqlite._write_transaction(connection):
            _sqlite.ensure_journal_schema(connection)
            connection.execute(
                "INSERT OR IGNORE INTO sessions (session_id, started_at, project_dir, model) "
                "VALUES (?, ?, ?, ?)",
                (
                    session_id,
                    current.get("started_at")
                    or min((turn["timestamp"] for turn in turns), default=time.time()),
                    payload.get("cwd") or current.get("cwd", ""),
                    payload.get("model") or current.get("model", ""),
                ),
            )
            if current.get("started_at") is not None:
                connection.execute(
                    "UPDATE sessions SET started_at = MIN(started_at, ?) WHERE session_id = ?",
                    (current["started_at"], session_id),
                )
            if event == "SessionStart" and not recover:
                metadata = json.dumps(
                    {"event": "codex_session_start", "source": payload.get("source", "startup")}
                )
                content = f"session started (source: {payload.get('source', 'startup')})"
                connection.execute(
                    "INSERT OR IGNORE INTO entries "
                    "(session_id, timestamp, entry_type, content, metadata_json, content_hash) "
                    "VALUES (?, ?, 'auto', ?, ?, ?)",
                    (
                        session_id,
                        time.time(),
                        content,
                        metadata,
                        _sqlite.entry_content_hash("auto", content, metadata),
                    ),
                )
            for turn in turns:
                metadata = json.dumps(
                    {
                        "event": "codex_turn_complete",
                        "turn_id": turn["turn_id"],
                        "model": turn.get("model", ""),
                        "source": "native_codex",
                    }
                )
                cursor = connection.execute(
                    "INSERT OR IGNORE INTO entries "
                    "(session_id, timestamp, entry_type, content, metadata_json, content_hash) "
                    "VALUES (?, ?, 'auto', ?, ?, ?)",
                    (
                        session_id,
                        turn["timestamp"],
                        f"turn completed (model: {turn.get('model') or 'unknown'})",
                        metadata,
                        _sqlite.entry_content_hash("auto", turn["turn_id"], "codex_turn_complete"),
                    ),
                )
                added += cursor.rowcount
            # Preserve other journal writers' totals. Native turns have their
            # own marker; tool calls and repeated hook deliveries are not turns.
            connection.execute(
                "UPDATE sessions SET total_requests = MAX(total_requests, "
                "(SELECT COUNT(*) FROM entries WHERE session_id = ? "
                "AND json_extract(metadata_json, '$.event') = 'codex_turn_complete')) "
                "WHERE session_id = ?",
                (session_id, session_id),
            )
            models = {turn.get("model") for turn in turns if turn.get("model")}
            if models:
                previous = connection.execute(
                    "SELECT model FROM sessions WHERE session_id = ?",
                    (session_id,),
                ).fetchone()[0]
                if previous:
                    models.add(previous)
                connection.execute(
                    "UPDATE sessions SET model = ? WHERE session_id = ?",
                    (next(iter(models)) if len(models) == 1 else "mixed", session_id),
                )
            if state is not None and not recover:
                # Another reader can be further along. Its place then stays,
                # and the entries above are the same as its entries.
                _sqlite.save_transcript_state(connection, transcript, state, previous=place)
        if turns or event == "SessionStart":
            try:
                (directory / "journal.db.nonempty").touch(exist_ok=True)
            except OSError:
                pass  # Advisory recall marker; the journal commit already succeeded.
        return added
    finally:
        connection.close()


def main() -> int:
    if os.environ.get("TOKENPAK_COMPANION_ENABLED", "1") == "0":
        return 0
    try:
        payload = json.load(sys.stdin)
        recover = "--recover" in sys.argv[1:]
        added = record(payload, recover=recover)
        if recover:
            print(json.dumps({"session_id": payload["session_id"], "recorded_turns": added}))
        return 0
    except (OSError, ValueError, TypeError, KeyError, sqlite3.Error) as exc:
        print(f"tokenpak: Codex history was not updated: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
