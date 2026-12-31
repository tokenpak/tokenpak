# SPDX-License-Identifier: Apache-2.0
"""Say once for each step that a Codex conversation is nearly full.

Both numbers are Codex's own: the usage of the last answer, and the window that this
session can use. They stand in the ``token_count`` record of its session file (seen in
Codex 0.180.0). The limits in the price list play no part.

The reader of the session file keeps the numbers with ``counted`` and drops them with
``follow`` when the conversation is no longer the one that Codex counted. The prompt
hook shows ``message``. Evidence that is missing, not finished or in conflict gives no
text, until the next answer brings all of it.

This stops nothing and sends nothing, and no limit reads it.
"""

from __future__ import annotations

import contextlib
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
#: A reader fills a missing count with 0. These counts must be there.
_NEEDED = ("input_tokens", "output_tokens", "total_tokens")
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
    state: Mapping[str, Any],
    total: Mapping[str, int],
    last: Mapping[str, int],
    info: Mapping[str, Any],
) -> dict[str, Any] | None:
    """What a new answer of this session says about the window, or ``None``.

    *last* is the usage of the answer, *total* the one of the session, and *info* is the
    record with both. *state* is the state of the reader before it stores this count.
    """
    used, window, before = last["total_tokens"], info.get("model_context_window"), state["total"]
    turn, model = state["current"].get("turn_id"), state["current"].get("model")
    provider = state["provider"]
    if type(window) is not int or not 0 < used <= window:
        return None
    if any(name not in info["last_token_usage"] for name in _NEEDED):
        return None
    # An estimate of Codex itself has no input.
    if not last["input_tokens"] or used != last["input_tokens"] + last["output_tokens"]:
        return None
    # A count names no session, turn or model. The usage record of the same request does.
    if state["record"] != last or state["record_of"] != [state["session"], turn, model]:
        return None
    # Another growth says that an answer is missing here.
    if before and any(total[name] - before[name] != last[name] for name in last):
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
    if not isinstance(name, str):
        unread(state)
    elif name == "context_compacted":  # Of an older Codex, without a record of its own.
        compacted(state)
    elif name == "thread_settings_applied":
        settings = payload.get("thread_settings")
        if payload.get("thread_id") != state["session"] or not isinstance(settings, dict):
            settings = {}
        state["provider"] = settings.get("model_provider_id")
        now = (settings.get("model"), state["provider"])
        gone = bool(seen) and now != (seen["model"], seen["provider"])
    elif not seen:
        return
    elif name in ("task_started", "turn_context"):
        turn = payload.get("turn_id")
        gone = payload.get("model_context_window", seen["window"]) != seen["window"]
        if name == "turn_context":
            gone = gone or payload.get("model") != seen["model"]
        if turn != seen["turn"]:
            gone = gone or seen["next"] not in ("", turn)
            seen["next"] = turn
    elif name == "task_complete":
        gone = payload.get("error") is not None
    else:
        gone = name in EVENTS
    if gone:
        state["context"] = None


def unread(state: dict[str, Any]) -> None:
    """Nobody knows what a record changed, so the route is not certain either."""
    state["context"] = state["provider"] = None


def compacted(state: dict[str, Any]) -> None:
    """A compaction replaces the conversation. Its place in the file tells one from the next."""
    state["context"], state["compacted"] = None, state["offset"]


# -- In the hooks ---------------------------------------------------------------


def session_started() -> None:
    """End the validity of each count in this launch.

    A resumed session can have another history, profile or route. Only its own next answer
    says so. The steps that were shown stay noted.
    """
    folder = (os.environ.get(ENV) or "").strip()
    for path in Path(folder).glob("context_notice_*.json") if folder else ():
        try:
            with _locked(path, 1.0):
                note = _read(path)
                note.pop("turn", None)
                _write(path, note)
        except OSError:
            with contextlib.suppress(OSError):
                path.unlink()


def turn_ended(payload: Mapping[str, Any], usage: SessionUsage | None) -> None:
    """Note the turn that ended in this launch.

    Only its answer counts at the next prompt. So the profile and the route are those of
    this launch, and a turn that another client added to the session does not count.
    """
    path, turn = _path(payload, usage), payload.get("turn_id")
    if path is not None and valid_session(turn):
        with contextlib.suppress(OSError), _locked(path):
            _write(path, {**_read(path), "turn": turn})


def message(payload: Mapping[str, Any], usage: SessionUsage | None) -> str:
    """The text for the user before the next request, or an empty text."""
    path, seen = _path(payload, usage), usage.context if usage else None
    if path is None or not seen:
        return ""
    used, window = seen["tokens"], seen["window"]
    step = next((step for step in _STEPS if used * 100 >= step * window), 0)
    if (
        not step
        or payload.get("model") != seen["model"]
        or seen["next"] not in ("", payload.get("turn_id"))
    ):
        return ""
    try:
        with _locked(path):  # Two prompts at the same time do not show the same step.
            note = _read(path)
            told = note.get("step", 0) if note.get("compacted") == seen["compacted"] else 0
            if note.get("turn") != seen["turn"] or step <= told:
                return ""
            _write(path, {**note, "compacted": seen["compacted"], "step": step})
    except OSError:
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


def _locked(path: Path, seconds: float = 0.2) -> contextlib.AbstractContextManager[Path]:
    from tokenpak.core.atomic_config_io import locked

    return locked(path, timeout=seconds, state_dir=path.parent)


def _read(path: Path) -> dict[str, Any]:
    from tokenpak.status._footer_state import _read_json_dict

    note = _read_json_dict(path) or {}
    # Some disks do not tell upper from lower case in a file name.
    if note.get("file") != path.name or type(note.get("step", 0)) is not int:
        return {}
    return note


def _write(path: Path, note: dict[str, Any]) -> None:
    from tokenpak.status._footer_config import replace_text

    replace_text(path, json.dumps({**note, "file": path.name}), wait=0.2)
