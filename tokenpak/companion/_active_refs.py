# SPDX-License-Identifier: Apache-2.0
"""What a session can load again after a compaction.

A client replaces the older part of a conversation with a summary. The text of a loaded
Pak is gone then, and often the summary does not have its ID. This module names the Paks
that the session loaded and counts its milestones and handoffs, so that the model can read
them again.

The client gives this text to the model as its own. So the text has only fixed words,
checked IDs, counts and one time, and never a text from the journal.
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
import time
from collections.abc import Mapping
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import quote

from tokenpak.companion.config import journal_write_dir
from tokenpak.status.binding import ENV, valid_session

__all__: list[str] = []

_PAK_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,199}")
#: ``load_pak`` reads the newest Pak for these names, and not the one of this session.
_ALIASES = frozenset({"active", "current", "latest"})
_OFF = frozenset({"0", "false", "no", "off"})
_MAX_PAKS = 8
#: An ID can need one token for two characters. With the fixed words, 600 characters of
#: IDs stay below 400 tokens and 1,200 bytes.
_MAX_ID_CHARACTERS = 600
#: A hook must be quick, also with a damaged or very large journal.
_LOCK_WAIT_S = 0.1
_READ_S = 0.5

_PAKS_SQL = (
    "SELECT CAST(metadata_json AS BLOB) FROM entries "
    "WHERE session_id = ? AND entry_type = 'companion_savings' "
    "AND length(metadata_json) < 10000 ORDER BY timestamp DESC, rowid DESC LIMIT 1000"
)
_NOTES_SQL = (
    "SELECT SUM(entry_type = 'milestone'), SUM(entry_type = 'handoff'), "
    "MAX(CASE WHEN typeof(timestamp) IN ('real', 'integer') THEN timestamp END) FROM entries "
    "WHERE session_id = ? AND entry_type IN ('milestone', 'handoff')"
)


def hook_answer(payload: Mapping[str, Any]) -> dict[str, Any] | None:
    """The answer of a ``SessionStart`` hook after a compaction, or None for no answer.

    Only a session that TokenPak started gets one. Without its own folder, the MCP server
    of one session can record its work under the ID of another one. A subagent gets none,
    because its client names the main session.
    """
    if payload.get("hook_event_name") != "SessionStart" or payload.get("source") != "compact":
        return None
    session_id = payload.get("session_id")
    if not valid_session(session_id) or payload.get("agent_id") is not None:
        return None
    if not os.path.isdir(os.environ.get(ENV) or ""):
        return None
    if os.environ.get("TOKENPAK_COMPANION_ENABLED", "1").strip().lower() in _OFF:
        return None
    try:
        text = _references(journal_write_dir() / "journal.db", str(session_id))
    except (OSError, ValueError, sqlite3.Error):
        return None
    if not text:
        return None
    return {"hookSpecificOutput": {"hookEventName": "SessionStart", "additionalContext": text}}


def _references(journal: Path, session_id: str) -> str:
    """The text for the model. It reads the journal and never makes or changes one."""
    uri = f"file:{quote(os.fsencode(os.path.abspath(journal)), safe='')}?mode=ro"
    with closing(sqlite3.connect(uri, uri=True, timeout=_LOCK_WAIT_S)) as connection:
        connection.execute("PRAGMA query_only = ON")
        end = time.monotonic() + _READ_S
        connection.set_progress_handler(lambda: time.monotonic() > end, 10_000)
        paks = _pak_ids(connection, session_id)
        milestones, handoffs, latest = connection.execute(_NOTES_SQL, (session_id,)).fetchone()

    lines, tools = [], []
    if paks:
        shown = paks[:_MAX_PAKS]
        while sum(map(len, shown)) > _MAX_ID_CHARACTERS:
            shown.pop()
        more = len(paks) - len(shown)
        lines.append(f"paks: {', '.join(shown)}" + (f" ({more} more)" if more else ""))
        tools.append("The tool load_pak reads a pak by its ID.")
    if milestones or handoffs:
        counts = [_count(milestones, "milestone"), _count(handoffs, "handoff")]
        lines.append(f"journal: {', '.join(filter(None, counts))}{_at(latest)}")
        # Without its type, the tool reads the newest entries, and most of them are automatic.
        types = " or ".join(
            word for word, number in (("milestone", milestones), ("handoff", handoffs)) if number
        )
        tools.append(f"The tool journal_read reads them with the entry_type {types}.")
    if not lines:
        return ""
    title = "TokenPak references that this session recorded before the compaction:"
    return "\n".join([title, *lines, " ".join(tools)])


def _pak_ids(connection: sqlite3.Connection, session_id: str) -> list[str]:
    """The Paks that the session loaded, each one time. The journal keeps the first load."""
    found: dict[str, None] = {}
    for (raw,) in connection.execute(_PAKS_SQL, (session_id,)):
        try:
            data = json.loads(raw)
        except (ValueError, RecursionError):
            continue
        pak = data.get("capsule_session") if isinstance(data, dict) else None
        if isinstance(pak, str) and _PAK_ID.fullmatch(pak) and pak.lower() not in _ALIASES:
            found.setdefault(pak)
    return list(found)


def _count(number: int, word: str) -> str:
    return f"{number} {word}{'' if number == 1 else 's'}" if number else ""


def _at(timestamp: float | None) -> str:
    try:
        moment = datetime.fromtimestamp(timestamp or 0, timezone.utc)
    except (OSError, OverflowError, ValueError):
        return ""
    return f" (latest {moment:%Y-%m-%dT%H:%MZ})" if timestamp else ""
