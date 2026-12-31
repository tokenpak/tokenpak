#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""All Claude Code hooks of the companion that count cost or hold the budget.

Claude Code starts one process for each event, with the event as JSON on stdin.

- ``UserPromptSubmit``: count the answers so far, refuse the prompt when the
  daily budget is used up, and write a line for the journal.
- ``PreToolUse`` (only with a budget): one turn can make hundreds of requests,
  so the budget also counts before each tool call.
- ``Stop`` and ``SessionEnd``: count the answers of the turn that ends. A turn
  that the user stops has no ``Stop``.

Rules:

- Exit code 2 stops the prompt or the tool call, and Claude Code shows stderr
  as the reason. Only the daily budget does this. All other problems give exit
  code 0, because a hook must not break a user's turn.
- Stdout of a prompt goes to the model as context, so only an answer for Claude
  Code goes there. ``systemMessage`` is a text for the user.
- The cost comes from the token counts that Claude Code records (``usage.py``).
  The size of the session file counts only before the first answer.
- A prompt never waits long for a database: the count gives up after a second,
  and the line for the journal goes into a file that another process reads.
"""

from __future__ import annotations

__all__ = ("main",)

import sys
from pathlib import Path

# A command can name this file by its path. Use the installation that it belongs
# to, also when the current directory holds another tokenpak.
if __name__ == "__main__" and not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

import json
import os
import time
from typing import TYPE_CHECKING, Any

from tokenpak.companion import _sqlite as _db
from tokenpak.companion import config as _companion_config
from tokenpak.companion.budget import gate
from tokenpak.status.binding import ENV as _SESSION_DIR_ENV
from tokenpak.status.binding import valid_session

if TYPE_CHECKING:
    from tokenpak.companion.hooks.usage import Conversation

_OFF = {"0", "false", "no", "off"}
_RECALL_WORDS = ("previous", "prior", "decided", "last session", "adr-")
_RECALL_HINT = "Prior work may be relevant; retrieve only facts the current context lacks."


def main() -> int:
    """Hook entry point. Returns 0 (allow) or 2 (block)."""
    try:
        payload = json.loads(sys.stdin.buffer.read())
    except (ValueError, RecursionError):
        payload = None
    if not isinstance(payload, dict):
        return 0
    if os.environ.get("TOKENPAK_COMPANION_ENABLED", "1").strip().lower() in _OFF:
        return 0
    actions = {"PreToolUse": _pre_tool_use, "Stop": _stop, "SessionEnd": _stop}
    action = actions.get(_text(payload, "hook_event_name"), _prompt)
    try:
        return action(payload)
    except Exception as exc:
        print(f"tokenpak: hook failed ({type(exc).__name__}: {exc})", file=sys.stderr)
        return 0


def _text(payload: dict[str, Any], key: str) -> str:
    value = payload.get(key)
    if not isinstance(value, str):
        return ""
    return value.encode("utf-8", errors="replace").decode("utf-8").strip()


def _session_dir() -> Path | None:
    raw = (os.environ.get(_SESSION_DIR_ENV) or "").strip()
    return Path(raw) if raw else None


def _usage(payload: dict[str, Any]) -> tuple[Conversation | None, str]:
    """Store the cost of all answers so far; return what the session holds, and a problem."""
    transcript = _text(payload, "transcript_path")
    if not transcript or not os.path.isfile(transcript):
        return None, ""
    from tokenpak.companion.hooks.usage import record_usage

    try:
        wait = gate.lock_wait_ms()
        return record_usage(transcript, _text(payload, "session_id"), lock_wait_ms=wait), ""
    except Exception as exc:  # What is stored still counts against the budget.
        path = _companion_config.journal_write_dir() / "budget.db"
        _db.note_deferred_write(path, "claude_usage", exc)
        return None, f"the cost of this session could not be read ({type(exc).__name__})"


def _spent(budget: float) -> float:
    """The cost of today, also for the status line."""
    spent = gate.spent_today()
    if directory := _session_dir():
        from tokenpak.companion import _footer

        _footer.record_budget_snapshot(directory, daily_usd=spent, budget_usd=budget)
    return spent


def _refuse(event: str, message: str) -> int:
    answer: dict[str, Any] = {"hookEventName": event}
    if event == "PreToolUse":
        answer.update(permissionDecision="deny", permissionDecisionReason=message)
    else:
        answer.update(decision="block", reason=message)
    print(json.dumps({"hookSpecificOutput": answer}))
    print(message, file=sys.stderr)
    return 2


def _pre_tool_use(payload: dict[str, Any]) -> int:
    budget, _ = gate.daily_budget()
    if not budget:
        return 0
    _usage(payload)
    spent = _spent(budget)
    if spent < budget:
        return 0
    tool = _text(payload, "tool_name") or "a tool"
    return _refuse("PreToolUse", f"{gate.exceeded(spent, budget)}, blocking {tool}")


def _stop(payload: dict[str, Any]) -> int:
    _usage(payload)
    budget, _ = gate.daily_budget()
    if budget:
        _spent(budget)
    return 0


def _prompt(payload: dict[str, Any]) -> int:
    from tokenpak.companion.hooks.usage import estimate_next

    session_id, prompt = _text(payload, "session_id"), _text(payload, "prompt")
    if valid_session(session_id):
        # The MCP server of the companion is another process. It finds the
        # session through this marker.
        _write_session_marker(session_id)
    else:
        session_id = ""

    conversation, problem = _usage(payload)
    # The size of the file is a good guess only before the first answer.
    transcript = "" if problem else _text(payload, "transcript_path")
    tokens, cost = estimate_next(conversation, transcript, prompt)
    model = conversation.model if conversation else _text(payload, "model")
    budget, wrong = gate.daily_budget()
    share = ""
    if budget:
        spent = _spent(budget)
        if spent + cost > budget:
            # The request was not sent, so `tokenpak status` can show its tokens
            # as avoided.
            _journal_savings(
                session_id or f"budget-block-{os.getpid()}-{int(time.time())}",
                tool="budget_gate",
                tokens_avoided=tokens,
                cost_avoided_usd=cost,
            )
            return _refuse("UserPromptSubmit", gate.exceeded(spent, budget))
        if spent / budget > 0.5:
            share = f"  budget {spent / budget:.0%}"
        wrong = problem and f"{problem}, so more than the budget can be used"

    # Queue the line for the journal and the estimate as one step. Some builds
    # send no session ID with --print; the line still says that a prompt ran.
    _queue_pre_send(
        session_id or f"anon-{os.getpid()}-{int(time.time())}", tokens, cost, model=model
    )
    if tokens and os.environ.get("TOKENPAK_COMPANION_SHOW_COST", "1").strip().lower() not in _OFF:
        print(f"tokenpak: ~{tokens:,} tokens  est ${cost:.4f}{share}", file=sys.stderr)
    _answer(_title(session_id, prompt), _recall_hint(prompt), wrong)
    if session_id and prompt and _text(payload, "hook_event_name") in ("", "UserPromptSubmit"):
        from tokenpak.status._footer_state import record_last_sent

        record_last_sent(session_id)
    return 0


def _answer(title: str, hint: str, warning: str) -> None:
    """Print what Claude Code must show or give to the model, if anything."""
    specific = {"hookEventName": "UserPromptSubmit"}
    if title:
        specific["sessionTitle"] = title
    if hint:
        specific["additionalContext"] = hint
    answer: dict[str, Any] = {"hookSpecificOutput": specific} if len(specific) > 1 else {}
    if warning:
        answer["systemMessage"] = f"tokenpak: {warning}"
    if answer:
        print(json.dumps(answer))


def _title(session_id: str, prompt: str) -> str:
    """Name the session after its first prompt, in a companion launch or on request."""
    if not session_id or not prompt:
        return ""
    from tokenpak.companion import _titles

    directory = _session_dir()
    wanted = os.environ.get(_titles.DYNAMIC_TITLE_ENV_VAR, "").strip().lower()
    launched = directory is not None and (directory / "session_title.json").is_file()
    if not launched and wanted not in {"1", "true", "yes"}:
        return ""
    title = _titles.record_first_prompt_title(
        session_id,
        prompt,
        journal_dir=_companion_config.journal_write_dir(),
        session_dir=directory,
    )
    if not title:
        return ""
    return _titles.format_prefixed_title(title, fallback=_titles.DEFAULT_CLAUDE_TITLE)


def _recall_hint(prompt: str) -> str:
    """One short line when the prompt names earlier work and there is some to find."""
    text = prompt.lower()
    if not any(word in text for word in _RECALL_WORDS):
        return ""
    directory = _companion_config.journal_write_dir()
    # The journal makes this marker with its first entry. An empty journal has none.
    if (directory / "journal.db.nonempty").is_file() or any((directory / "capsules").glob("*.md")):
        return _RECALL_HINT
    return ""


def _write_session_marker(session_id: str) -> None:
    """Persist the live session id to the run-dir marker so the companion MCP
    server (a separate process) can bind ``state.session_id`` to it. Atomic
    write via tmp+replace. Best-effort; never fails the hook."""
    try:
        from tokenpak.status.binding import write_session

        write_session(session_id.strip())
    except Exception:
        pass  # never fail the hook


def _journal_savings(
    session_id: str, tool: str, tokens_avoided: int, cost_avoided_usd: float
) -> None:
    """Record a prompt-side savings entry matching the status attribution contract.

    Writes entry_type='companion_savings' with metadata {tool, tokens_avoided,
    cost_avoided_usd} so ``tokenpak status`` Prompt-side plane reports it.
    Uses the canonical journal schema from companion._sqlite (shared with
    JournalStore) — the hook must never carry a divergent DDL copy.
    """
    base_dir = _companion_config.journal_write_dir()
    db_path = base_dir / "journal.db"
    try:
        import datetime

        timestamp = time.time()
        meta = {
            "tool": tool,
            "tokens_avoided": int(max(0, tokens_avoided)),
            "cost_avoided_usd": float(max(0.0, cost_avoided_usd)),
        }
        content = f"{tool}: -{meta['tokens_avoided']:,} tokens (~${meta['cost_avoided_usd']:.4f})"
        _db.queue_pre_send_event(
            base_dir,
            session_id=session_id,
            timestamp=timestamp,
            date=datetime.date.fromtimestamp(timestamp).isoformat(),
            entry_type="companion_savings",
            content=content,
            metadata_json=json.dumps(meta),
            tokens_est=None,
            cost_est=None,
        )
        _db.request_async_pre_send_flush(base_dir)
    except Exception as exc:
        _db.note_dropped_write(db_path, "journal_savings", exc)  # never fails the hook


def _queue_pre_send(
    session_id: str,
    tokens_est: int,
    cost_est: float,
    *,
    model: str = "",
) -> None:
    """Queue one replayable journal + cost intent; never fail the hook.

    SQLite is intentionally absent from this function.  The atomic intent is
    the durable handoff to the worker; journal content-hash dedupe and the
    timestamp-ordered estimate upsert make replay safe if either database
    commit is interrupted.
    """
    import datetime

    base_dir = _companion_config.journal_write_dir()
    db_path = base_dir / "journal.db"
    try:
        timestamp = time.time()
        content = f"pre-send: ~{tokens_est:,} tokens, est ${cost_est:.4f}"
        metadata_json = json.dumps({"tokens_est": tokens_est, "cost_est": cost_est})
        _db.queue_pre_send_event(
            base_dir,
            session_id=session_id,
            timestamp=timestamp,
            date=datetime.date.fromtimestamp(timestamp).isoformat(),
            entry_type="auto",
            content=content,
            metadata_json=metadata_json,
            tokens_est=tokens_est,
            cost_est=cost_est,
            model=model,
        )
        _db.request_async_pre_send_flush(base_dir)
    except Exception as exc:
        _db.note_dropped_write(db_path, "pre_send_intent", exc)  # never fails the hook


if __name__ == "__main__":
    sys.exit(main())
