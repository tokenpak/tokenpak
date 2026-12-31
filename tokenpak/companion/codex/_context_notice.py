# SPDX-License-Identifier: Apache-2.0
"""Say once for each step that a Codex conversation is nearly full.

Both numbers are Codex's own: the usage of the last answer, and the window that this
session can use. They stand in the ``token_count`` record of its session file (seen in
Codex 0.180.0). The limits in the price list play no part.

The reader of the session file keeps the numbers with ``counted`` and drops them with
``follow`` when the conversation is no longer the one that Codex counted. The prompt
hook shows ``message``. A missing fact, or one that does not match, gives no text.

This stops nothing and sends nothing, and no limit reads it.
"""

from __future__ import annotations

import json
import os
from collections.abc import Mapping
from pathlib import Path
from typing import TYPE_CHECKING, Any

from tokenpak.status.binding import ENV, valid_session

if TYPE_CHECKING:
    from tokenpak.companion.codex.usage import SessionUsage

__all__: list[str] = []

#: Percent of the window, the highest first.
_STEPS = (90, 80)
#: The records that ``follow`` needs, besides those that name a turn or its end.
EVENTS = frozenset(
    {
        "thread_settings_applied",
        "turn_aborted",
        "thread_rolled_back",
        "context_compacted",
        "error",
        "stream_error",
    }
)


# -- While the session file is read --------------------------------------------


def counted(
    state: Mapping[str, Any], last: Mapping[str, int], window: object
) -> dict[str, Any] | None:
    """What a new answer of this session says about the window, or ``None``.

    *last* is the usage of the answer. *state* is the state of the reader before it
    stores this count.
    """
    used = last["total_tokens"]
    turn, model = state["current"].get("turn_id"), state["current"].get("model")
    provider = state["provider"]
    if type(window) is not int or not 0 < used <= window:
        return None
    # An estimate of Codex itself has no input. Two sources that differ are no evidence.
    if not last["input_tokens"] or used != last["input_tokens"] + last["output_tokens"]:
        return None
    if state["record"] not in (None, last) or state["record_model"] not in ("", model):
        return None
    if not all(isinstance(fact, str) and fact for fact in (turn, model, provider)):
        return None
    return {
        "tokens": used,
        "window": window,
        "model": model,
        "provider": provider,
        "turn": turn,
        "next": "",  # The turn that began after this one, if any.
        "compacted": state["compacted"],
    }


def follow(state: dict[str, Any], name: object, payload: Mapping[str, Any]) -> None:
    """Drop the numbers when a record changes the conversation, the model or the route."""
    seen, gone = state["context"], False
    if name == "thread_settings_applied":
        settings = payload.get("thread_settings")
        settings = settings if isinstance(settings, dict) else {}
        state["provider"] = settings.get("model_provider_id")
        now = (settings.get("model"), state["provider"])
        gone = bool(seen) and now != (seen["model"], seen["provider"])
    elif not seen:
        return
    elif name == "turn_context":
        gone = payload.get("model") != seen["model"]
    elif name == "task_started":
        turn = payload.get("turn_id")
        if turn != seen["turn"]:
            window = payload.get("model_context_window", seen["window"])
            gone = window != seen["window"] or seen["next"] not in ("", turn)
            seen["next"] = turn
    elif name == "task_complete":
        gone = bool(payload.get("error"))
    else:
        gone = isinstance(name, str) and name in EVENTS
    if gone:
        state["context"] = None


def compacted(state: dict[str, Any]) -> None:
    """A compaction replaces the conversation. Its place in the file tells one from the next."""
    state["context"], state["compacted"] = None, state["offset"]


# -- In the hooks ---------------------------------------------------------------


def turn_ended(payload: Mapping[str, Any], usage: SessionUsage | None) -> None:
    """Note the turn that ended in this launch.

    Only its answer counts at the next prompt. So the profile and the route are those of
    this launch, and a turn that another client added to the session does not count.
    """
    path, turn = _path(payload, usage), payload.get("turn_id")
    if path is not None and valid_session(turn):
        _write(path, {**_read(path), "turn": turn})


def message(payload: Mapping[str, Any], usage: SessionUsage | None) -> str:
    """The text for the user before the next request, or an empty text."""
    path, seen = _path(payload, usage), usage.context if usage else None
    if path is None or not seen:
        return ""
    note = _read(path)
    if (
        note.get("turn") != seen["turn"]
        or payload.get("model") != seen["model"]
        or seen["next"] not in ("", payload.get("turn_id"))
    ):
        return ""
    used, window = seen["tokens"], seen["window"]
    step = next((step for step in _STEPS if used * 100 >= step * window), 0)
    told = note.get("step", 0) if note.get("compacted") == seen["compacted"] else 0
    if step <= told or not _write(path, {**note, "compacted": seen["compacted"], "step": step}):
        return ""  # Without the note, the text would come with each prompt.
    return (
        f"this conversation is nearly full. After the last answer, Codex counted {used:,} of "
        f"{window:,} tokens. Codex shortens the conversation itself when it must. You can also "
        "type /compact, or start a new one with /new. This notice stops nothing, and nothing "
        "moves to a new session without your yes."
    )


def _path(payload: Mapping[str, Any], usage: SessionUsage | None) -> Path | None:
    """The note of this session in the folder of this launch.

    The hooks of a subagent name the main session, but the file has its own.
    """
    session, folder = payload.get("session_id"), (os.environ.get(ENV) or "").strip()
    if usage is None or usage.session_id != session or payload.get("agent_id") is not None:
        return None
    if not valid_session(session) or not os.path.isdir(folder):
        return None
    return Path(folder) / f"context_notice_{session}.json"


def _read(path: Path) -> dict[str, Any]:
    from tokenpak.status._footer_state import _read_json_dict

    note = _read_json_dict(path) or {}
    # Some disks do not tell upper from lower case in a file name.
    if note.get("file") != path.name or type(note.get("step", 0)) is not int:
        return {}
    return note


def _write(path: Path, note: dict[str, Any]) -> bool:
    from tokenpak.status._footer_config import replace_text

    try:
        replace_text(path, json.dumps({**note, "file": path.name}), wait=0.2)
    except OSError:
        return False
    return True
