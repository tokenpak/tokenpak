#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""All Codex hooks of the companion, on every platform.

Codex starts one process for each event, with the event as JSON on stdin::

    python -X utf8 -P -m tokenpak.companion.codex.hook_runner <event>

On Linux and macOS the command in ``hooks.json`` names a small shell script
that starts this file. Codex trusts a hook by the text of its command, so the
command stays the same and the user does not have to approve it again.

Rules:

- Exit code 2 stops the prompt or the tool call, and Codex shows stderr as the
  reason. Only the daily budget does this. All other problems give exit code 0
  and a line on stderr, because a hook must not break a user's turn.
- Codex reads stdout as JSON, or gives it to the model as context. Only an
  answer for Codex goes there. Codex does not show stderr after exit code 0.
- The cost comes from the token counts that Codex records (``usage.py``). The
  size of the session file counts only before the first answer.
"""

from __future__ import annotations

import sys
from pathlib import Path

# The shell scripts start this file by its path. Use the installation that it
# belongs to, also when the current directory holds another tokenpak.
if __name__ == "__main__" and not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

import datetime
import json
import math
import os
import sqlite3
import time
from typing import TYPE_CHECKING, Any

from tokenpak.companion import _sqlite
from tokenpak.companion.codex import journal_hook
from tokenpak.companion.config import journal_write_dir
from tokenpak.status.binding import ENV, current_session, valid_session, write_session

if TYPE_CHECKING:
    from tokenpak.companion.codex.usage import SessionUsage

__all__ = ["handle", "main"]

_OFF = {"0", "false", "no", "off"}


def _setting(name: str, default: str) -> str:
    return (os.environ.get(name) or default).strip().lower()


def _text(payload: dict[str, Any], key: str) -> str:
    value = payload.get(key)
    if not isinstance(value, str):
        return ""
    return value.encode("utf-8", errors="replace").decode("utf-8")


def _say(message: str) -> None:
    print(message, file=sys.stderr)


def _budget() -> tuple[float, str]:
    """The daily budget in USD, 0 for no limit, and what is wrong with the setting."""
    raw = os.environ.get("TOKENPAK_COMPANION_BUDGET", "").strip()
    try:
        value = float(raw or 0)
    except ValueError:
        value = math.nan
    if not math.isfinite(value) or value < 0:
        return 0.0, f"TOKENPAK_COMPANION_BUDGET is not an amount, so there is no limit: {raw!r}"
    return value, ""


def _lock_wait_ms() -> int:
    """How long a hook waits for another writer. Codex stops a slow hook."""
    raw = os.environ.get("TOKENPAK_COMPANION_SQLITE_BUSY_MS", "")
    return min(int(raw), 4000) if raw.isascii() and raw.isdecimal() else 1000


def _spent_today() -> float:
    directory = journal_write_dir()
    return _sqlite.daily_spend_with_pending(
        directory / "budget.db", directory, datetime.date.today().isoformat()
    )


def _usage(payload: dict[str, Any]) -> tuple[SessionUsage | None, str]:
    """Store the cost of all answers so far; return what the session holds, and a problem.

    ``None`` says that there is no answer yet, or that the count failed.
    """
    transcript = _text(payload, "transcript_path")
    if not transcript:
        return None, "Codex named no file for this session"
    if not os.path.isfile(transcript):
        return None, ""
    from tokenpak.companion.codex.usage import record_usage

    try:
        return record_usage(transcript, lock_wait_ms=_lock_wait_ms()), ""
    except Exception as exc:  # What is stored still counts against the budget.
        _sqlite.note_deferred_write(journal_write_dir() / "budget.db", "codex_usage", exc)
        return None, f"the cost of this session could not be read ({type(exc).__name__})"


def _record_lifecycle(payload: dict[str, Any], event: str) -> None:
    try:
        journal_hook.record({**payload, "hook_event_name": event})
    except (OSError, ValueError, TypeError, KeyError, sqlite3.Error) as exc:
        _say(f"tokenpak: Codex history was not updated: {exc}")


def _refuse(event: str, message: str) -> int:
    answer: dict[str, Any] = {"hookEventName": event}
    if event == "PreToolUse":
        answer.update(permissionDecision="deny", permissionDecisionReason=message)
    else:
        answer.update(decision="block", reason=message)
    print(json.dumps({"hookSpecificOutput": answer}))
    _say(message)
    return 2


def _session_start(payload: dict[str, Any]) -> int:
    session_id, source = _text(payload, "session_id"), _text(payload, "source") or "startup"
    if os.path.isdir(os.environ.get(ENV) or ""):
        write_session(session_id)
    _record_lifecycle(payload, "SessionStart")
    if source == "clear":
        return 0  # Output here can disturb the screen that Codex draws again.
    if _setting("TOKENPAK_COMPANION_SHOW_BANNER", "1") not in _OFF:
        model = _text(payload, "model")
        _say(f"tokenpak: session {session_id[:8]} ({source})" + (f" - {model}" if model else ""))
    capsule = _last_capsule(_text(payload, "cwd"))
    if capsule:
        message = f"tokenpak: prior capsule available at {capsule}"
        print(json.dumps({"systemMessage": message, "continue": True}))
    return 0


def _last_capsule(directory: str) -> str:
    path = journal_write_dir() / "journal.db"
    if not directory or not path.is_file():
        return ""
    try:
        connection = _sqlite.connect(path)
        try:
            row = connection.execute(
                "SELECT capsule_path FROM sessions WHERE project_dir = ? "
                "AND capsule_path IS NOT NULL AND capsule_path != '' "
                "ORDER BY started_at DESC LIMIT 1",
                (directory,),
            ).fetchone()
        finally:
            connection.close()
    except sqlite3.Error:
        return ""
    return str(row[0]) if row else ""


def _user_prompt_submit(payload: dict[str, Any]) -> int:
    from tokenpak.companion.codex.usage import estimate_next

    session_id, model = _text(payload, "session_id"), _text(payload, "model")
    prompt, transcript = _text(payload, "prompt"), _text(payload, "transcript_path")
    # The MCP server of the companion is another process. It finds the session
    # through this marker.
    if valid_session(session_id) and current_session() != session_id:
        try:
            write_session(session_id)
        except OSError:
            pass
    usage, problem = _usage(payload)
    tokens, cost = estimate_next(usage, transcript, prompt, model)
    (budget, wrong), share = _budget(), ""
    if budget:
        spent = _spent_today()
        if spent + cost > budget:
            return _refuse(
                "UserPromptSubmit",
                f"tokenpak: budget exceeded (${spent:.2f} / ${budget:.2f} daily)",
            )
        if spent / budget > 0.5:
            share = f"  budget {spent / budget:.0%}"
        wrong = problem and f"{problem}, so more than the budget can be used"
    if wrong:
        # Codex shows this text. It does not show stderr when a hook ends with 0.
        print(json.dumps({"systemMessage": f"tokenpak: {wrong}"}))
    if _setting("TOKENPAK_COMPANION_SHOW_COST", "1") not in _OFF:
        _say(
            f"tokenpak: ~{tokens:,} tokens  est ${cost:.4f}"
            + (f" ({model})" if model else "")
            + share
        )
    if session_id:
        # The estimate counts until the session has a first answer today. The
        # hooks of a subagent name the main session, which has its own.
        own = usage is None or usage.session_id == session_id
        _queue_prompt(session_id, tokens, cost, model, count=own)
    _title(session_id, prompt)
    return 0


def _queue_prompt(session_id: str, tokens: int, cost: float, model: str, *, count: bool) -> None:
    directory = journal_write_dir()
    now = time.time()
    try:
        _sqlite.queue_pre_send_event(
            directory,
            session_id=session_id,
            timestamp=now,
            date=datetime.date.fromtimestamp(now).isoformat(),
            entry_type="auto",
            content=(
                f"prompt submitted (~{tokens:,} tokens, est ${cost:.4f}, "
                f"model: {model or 'unknown'})"
            ),
            metadata_json="{}",
            tokens_est=tokens if count else None,
            cost_est=cost if count else None,
            model=model,
        )
        _sqlite.request_async_pre_send_flush(directory)
    except (OSError, ValueError) as exc:
        _sqlite.note_dropped_write(directory / "journal.db", "codex_prompt", exc)


def _title(session_id: str, prompt: str) -> None:
    """Name the terminal window after the first prompt of a managed launch."""
    if os.environ.get("TOKENPAK_CODEX_TITLE_MANAGED") != "1" or not prompt:
        return
    from tokenpak.companion import _titles

    title = _titles.record_first_prompt_title(session_id, prompt, journal_dir=journal_write_dir())
    if title and os.name != "nt":
        try:
            # Codex takes stdout and stderr, so write to the terminal itself.
            with open("/dev/tty", "w", encoding="utf-8") as terminal:
                _titles.write_osc_title(
                    _titles.format_prefixed_title(title, fallback=title), stream=terminal
                )
        except OSError:
            pass


def _pre_tool_use(payload: dict[str, Any]) -> int:
    budget, _ = _budget()
    if not budget:
        return 0
    # One turn can make hundreds of requests. Count those so far.
    _usage(payload)
    spent = _spent_today()
    if spent < budget:
        return 0
    tool = _text(payload, "tool_name") or "a tool"
    return _refuse(
        "PreToolUse",
        f"tokenpak: budget exceeded (${spent:.2f} / ${budget:.2f} daily), blocking {tool}",
    )


def _post_tool_use(payload: dict[str, Any]) -> int:
    limit = _setting("TOKENPAK_COMPANION_RESPONSE_HARDCAP_TOKENS", "0")
    if not (limit.isascii() and limit.isdecimal() and int(limit)):
        return 0
    response = payload.get("tool_response") or ""
    tokens = len(json.dumps(response, ensure_ascii=False, separators=(",", ":"))) // 4
    if tokens > int(limit):
        # The tool has run, so this is a note for the model and not a refusal.
        tool = _text(payload, "tool_name") or "tool"
        note = f"tokenpak: {tool} response ~{tokens} tokens exceeds hard cap {limit}"
        answer = {"hookEventName": "PostToolUse", "additionalContext": note}
        print(json.dumps({"hookSpecificOutput": answer}))
    return 0


def _stop(payload: dict[str, Any]) -> int:
    if not _text(payload, "session_id"):
        return 0
    _record_lifecycle(payload, "Stop")
    usage, _ = _usage(payload)
    if _setting("TOKENPAK_COMPANION_SHOW_COST", "1") not in _OFF:
        tokens = usage.context_tokens if usage else 0
        _say(f"tokenpak: session closeout (~{tokens:,} tokens)")
    return 0


_EVENTS = {
    "SessionStart": _session_start,
    "UserPromptSubmit": _user_prompt_submit,
    "PreToolUse": _pre_tool_use,
    "PostToolUse": _post_tool_use,
    "Stop": _stop,
}


def handle(event: str, payload: dict[str, Any]) -> int:
    """Handle one event and return the exit code of the hook."""
    if _setting("TOKENPAK_COMPANION_ENABLED", "1") in _OFF:
        return 0
    action = _EVENTS.get(event)
    return action(payload) if action else 0


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    event = args[0] if args else ""
    try:
        payload = json.loads(sys.stdin.buffer.read())
    except (ValueError, RecursionError):
        payload = None
    if not isinstance(payload, dict):
        payload = {}  # The budget still counts.
    try:
        return handle(event, payload)
    except Exception as exc:
        _say(f"tokenpak: {event} hook failed ({type(exc).__name__}: {exc})")
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
