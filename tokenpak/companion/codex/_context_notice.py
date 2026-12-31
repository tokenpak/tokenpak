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
import time
from collections.abc import Mapping
from pathlib import Path
from typing import Any, Protocol

from tokenpak.status.binding import ENV, valid_session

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
#: All that the session files of Codex 0.179.0 and 0.180.0 have. The others of them leave
#: the conversation as it is, or only add to it. Any other record can change it.
_KNOWN = frozenset(
    {
        "turn_context",
        "token_usage_record",
        "world_state",
        "inter_agent_communication_metadata",
        "event_msg/task_started",
        "event_msg/task_complete",
        "event_msg/token_count",
        "event_msg/item_completed",
        "event_msg/raw_response_completed",
        *(f"event_msg/{name}" for name in EVENTS),
        "response_item/additional_tools",
        "response_item/agent_message",
        "response_item/configuration_update",  # Only how long the model thinks.
        "response_item/custom_tool_call",
        "response_item/custom_tool_call_output",
        "response_item/function_call",
        "response_item/function_call_output",
        "response_item/message",
        "response_item/reasoning",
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
    used, window = last["total_tokens"], info.get("model_context_window")
    before = state["total"] or dict.fromkeys(last, 0)
    turn, model = state["current"].get("turn_id"), state["current"].get("model")
    provider = state["provider"]
    if type(window) is not int or not 0 < used <= window:
        return None
    counts = (info["last_token_usage"], info["total_token_usage"])
    if any(name not in each for each in counts for name in _NEEDED):
        return None
    # An estimate of Codex itself has no input.
    if not last["input_tokens"] or used != last["input_tokens"] + last["output_tokens"]:
        return None
    # A count names no session, turn or model. The usage record of the same request does.
    if state["record"] != last or state["record_of"] != [state["session"], turn, model]:
        return None
    # Another growth says that an answer is missing here.
    if any(total[name] - before[name] != last[name] for name in last):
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


def is_known(kind: str, name: str | None) -> bool:
    """Whether *kind* and *name* are of a record that this reader knows."""
    return (f"{kind}/{name}" if kind in ("event_msg", "response_item") else kind) in _KNOWN


def follow(state: dict[str, Any], kind: object, payload: Mapping[str, Any]) -> None:
    """Drop the numbers when a record changes the conversation, the model or the route."""
    seen, gone = state["context"], False
    name = payload.get("type") if kind in ("event_msg", "response_item") else kind
    if not isinstance(kind, str) or not isinstance(name, str):
        unread(state)
    elif not is_known(kind, name):
        state["context"] = None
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
    says so. The files of the steps that were shown stay.
    """
    folder = (os.environ.get(ENV) or "").strip()
    limit = time.monotonic() + 0.2  # For all notes together.
    for path in Path(folder).glob("context_notice_*.json") if folder else ():
        while not _is_removed(path) and time.monotonic() < limit:
            time.sleep(0.02)


def _is_removed(path: Path) -> bool:
    try:
        path.unlink(missing_ok=True)
    except OSError:
        try:
            os.truncate(path, 0)  # Windows does not delete a file that a reader has open.
        except OSError:
            return False
    return True


class _Usage(Protocol):
    """What this module reads of ``usage.SessionUsage``. An import of it would be a circle."""

    @property
    def session_id(self) -> str:
        """The session that the usage belongs to."""

    @property
    def context(self) -> dict[str, Any] | None:
        """How full Codex says the window is, or None if that is not certain."""


def turn_ended(payload: Mapping[str, Any], usage: _Usage | None) -> None:
    """Note the turn that ended in this launch.

    Only its answer counts at the next prompt. So the profile and the route are those of
    this launch, and a turn that another client added to the session does not count.
    """
    path, turn = _path(payload, usage), payload.get("turn_id")
    if path is not None and valid_session(turn):
        from tokenpak.status._footer_config import replace_text

        with contextlib.suppress(OSError):
            replace_text(path, json.dumps({"file": path.name, "turn": turn}), wait=0.2)


def message(payload: Mapping[str, Any], usage: _Usage | None) -> str:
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
    # An empty file says that a step was shown. It is not in the note, which can go.
    shown = {each: path.with_suffix(f".{seen['compacted']}.{each}") for each in _STEPS}
    try:
        if _ended_turn(path) != seen["turn"] or any(shown[s].exists() for s in _STEPS if s > step):
            return ""
        shown[step].open("x").close()  # Only one of two prompts at the same time can do this.
    except OSError:
        return ""  # Shown before. Or nobody can note it, and the text would come each time.
    return (
        f"this conversation is nearly full. After the last answer, Codex counted {used:,} of "
        f"{window:,} tokens. Codex shortens the conversation itself when it must. You can also "
        "type /compact, or start a new one with /new. This notice stops nothing, and nothing "
        "moves to a new session without your yes."
    )


def _path(payload: Mapping[str, Any], usage: _Usage | None) -> Path | None:
    """The note of this session in the folder of this launch.

    The hooks of a subagent name the main session, but the file has its own.
    """
    session, folder = payload.get("session_id"), (os.environ.get(ENV) or "").strip()
    if usage is None or usage.session_id != session or payload.get("agent_id") is not None:
        return None
    if not valid_session(session) or not os.path.isdir(folder):
        return None
    return Path(folder) / f"context_notice_{session}.json"


def _ended_turn(path: Path) -> object:
    from tokenpak.status._footer_state import _read_json_dict

    note = _read_json_dict(path) or {}
    # Some disks do not tell upper from lower case in a file name.
    return note.get("turn") if note.get("file") == path.name else None
