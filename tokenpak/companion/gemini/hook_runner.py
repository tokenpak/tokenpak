#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Cross-platform lifecycle hook runner for Antigravity and Gemini CLI.

Invoked by host hook configs as::

    python -X utf8 -P -m tokenpak.companion.gemini.hook_runner <client> <event>

Design invariants:
- **Zero extraneous stdout**: hosts parse stdout strictly as JSON
  (Antigravity uses strict camelCase protojson; Gemini CLI uses JSON).
- **Non-blocking persistence**: uses ``tokenpak.companion._sqlite``'s
  crash-replayable pre-send intent queue so hooks never wait on SQLite locks.
- **Real cost**: the token counts in the session file (``usage.py``) give the
  cost, so the budget holds for what the session used.
- **Permission neutrality**: never alters tool approval decisions; budget
  enforcement runs at turn/invocation boundaries (Antigravity ``PreInvocation``
  and Gemini CLI ``BeforeAgent``).
- **Fail-open on malformed payloads or storage errors**: never breaks a user's
  turn if a hook input is unexpected or unreadable.
"""

from __future__ import annotations

import datetime
import json
import os
import sys
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any

from tokenpak.companion import _footer, _titles
from tokenpak.companion import _sqlite as _db
from tokenpak.companion import config as _companion_config
from tokenpak.companion.budget import gate
from tokenpak.status._footer_state import record_last_sent
from tokenpak.status.binding import ENV as _SESSION_DIR_ENV

if TYPE_CHECKING:
    from tokenpak.companion.gemini.usage import Conversation

__all__ = [
    "dispatch",
    "handle_antigravity_event",
    "handle_gemini_event",
    "main",
]

MAX_STDIN_BYTES = 1024 * 1024

_RECALL_TRIGGERS: tuple[str, ...] = (
    "previous",
    "prior",
    "decided",
    "last session",
    "adr-",
)
_RECALL_HINT_TEXT = (
    "Prior work may be relevant; retrieve only facts the current context lacks "
    "(load_pak / journal_read)."
)


def _has_recall_store(journal_dir: Path) -> bool:
    """Fast filesystem-only check for non-empty local journal or Pak storage."""
    if (journal_dir / "journal.db.nonempty").is_file():
        return True
    resolved_marker = _companion_config.resolve_journal_file("journal.db.nonempty")
    if resolved_marker is not None and resolved_marker.is_file():
        return True
    capsules_dir = journal_dir / "capsules"
    try:
        if capsules_dir.is_dir():
            with os.scandir(capsules_dir) as entries:
                for entry in entries:
                    if entry.name.endswith(".md") and entry.is_file():
                        return True
    except OSError:
        return False
    return False


def _recall_hint(prompt_text: str) -> str | None:
    """Return a deterministic recall hint when prompt references prior work."""
    if not prompt_text:
        return None
    lowered = prompt_text.lower()
    if not any(trigger in lowered for trigger in _RECALL_TRIGGERS):
        return None
    if _has_recall_store(_companion_config.journal_write_dir()):
        return _RECALL_HINT_TEXT
    return None


def _companion_enabled() -> bool:
    return os.environ.get("TOKENPAK_COMPANION_ENABLED", "1").strip().lower() not in (
        "0",
        "false",
        "no",
        "off",
    )


def _bind_session(session_id: str) -> None:
    if not session_id:
        return
    try:
        from tokenpak.status.binding import valid_session, write_session

        cleaned = session_id.strip()
        if valid_session(cleaned):
            write_session(cleaned)
    except Exception:
        pass


def _safe_str(value: Any) -> str:
    if not isinstance(value, str):
        return ""
    # Strip lone surrogates so UTF-8 encoding / hashing never raises.
    return value.encode("utf-8", errors="replace").decode("utf-8")


def _usage(client: str, transcript: str, session_id: str) -> "tuple[Conversation | None, str]":
    """Store the cost of all answers so far; return what the session holds, and a problem."""
    if not transcript or not os.path.isfile(transcript):
        return None, ""
    from tokenpak.companion.gemini.usage import record_usage

    try:
        wait = gate.lock_wait_ms()
        return record_usage(client, transcript, session_id, lock_wait_ms=wait), ""
    except Exception as exc:  # What is stored still counts against the budget.
        path = _companion_config.journal_write_dir() / "budget.db"
        _db.note_deferred_write(path, f"{client}_usage", exc)
        return None, f"the cost of this session could not be read ({type(exc).__name__})"


def _queue_event(
    *,
    session_id: str,
    entry_type: str,
    content: str,
    metadata: dict[str, Any],
    tokens_est: int | None = None,
    cost_est: float | None = None,
    model: str = "",
) -> None:
    base_dir = _companion_config.journal_write_dir()
    db_path = base_dir / "journal.db"
    try:
        timestamp = time.time()
        _db.queue_pre_send_event(
            base_dir,
            session_id=session_id,
            timestamp=timestamp,
            date=datetime.date.fromtimestamp(timestamp).isoformat(),
            entry_type=entry_type,
            content=content,
            metadata_json=json.dumps(metadata, ensure_ascii=True),
            tokens_est=tokens_est,
            cost_est=cost_est,
            model=model,
        )
        _db.request_async_pre_send_flush(base_dir)
    except Exception as exc:
        _db.note_dropped_write(db_path, f"gemini_hook_{entry_type}", exc)


def _record_budget_block(
    session_id: str,
    tokens_avoided: int,
    cost_avoided: float,
    client: str,
) -> None:
    meta = {
        "tool": "budget_gate",
        "client": client,
        "tokens_avoided": int(max(0, tokens_avoided)),
        "cost_avoided_usd": float(max(0.0, cost_avoided)),
    }
    content = f"budget_gate: -{meta['tokens_avoided']:,} tokens (~${meta['cost_avoided_usd']:.4f})"
    _queue_event(
        session_id=session_id,
        entry_type="companion_savings",
        content=content,
        metadata=meta,
    )


def _check_budget_and_journal(
    *,
    client: str,
    session_id: str,
    transcript_path: str,
    prompt_text: str,
    model_name: str,
    record_prompt: bool,
) -> tuple[str, str]:
    """Check the budget and write the line for the journal.

    Return the message of a refusal and a warning for the user; each can be empty.
    """
    budget, wrong = gate.daily_budget()
    if not record_prompt and not budget:
        return "", ""  # The end of the turn stores the cost.
    from tokenpak.companion.gemini.usage import estimate_next

    conversation, problem = _usage(client, transcript_path, session_id)
    tokens, cost, share = 0, 0.0, ""
    if record_prompt:
        # The size of the file is a good guess only before the first answer.
        transcript = "" if problem else transcript_path
        tokens, cost = estimate_next(conversation, transcript, prompt_text, model=model_name)
    if budget:
        spent = gate.spent_today()
        raw_session_dir = (os.environ.get(_SESSION_DIR_ENV) or "").strip()
        _footer.record_budget_snapshot(
            Path(raw_session_dir) if raw_session_dir else None,
            daily_usd=spent,
            budget_usd=budget,
        )
        if spent + cost > budget:
            sid = session_id or f"budget-block-{os.getpid()}-{int(time.time())}"
            _record_budget_block(sid, tokens, cost, client)
            return gate.exceeded(spent, budget), ""
        if spent / budget > 0.5:
            share = f"  budget {spent / budget:.0%}"
        wrong = problem and f"{problem}, so more than the budget can be used"

    if record_prompt:
        model = conversation.model if conversation else model_name
        _queue_event(
            session_id=session_id or f"anon-{client}-{os.getpid()}-{int(time.time())}",
            entry_type="auto",
            content=f"pre-send ({client}): ~{tokens:,} tokens, est ${cost:.4f}",
            metadata={"client": client, "model": model, "tokens_est": tokens, "cost_est": cost},
            tokens_est=tokens,
            cost_est=cost,
            model=model,
        )
        if tokens and os.environ.get("TOKENPAK_COMPANION_SHOW_COST", "1") != "0":
            print(f"tokenpak: ~{tokens:,} tokens  est ${cost:.4f}{share}", file=sys.stderr)
    return "", f"tokenpak: {wrong}" if wrong else ""


def _store_turn(client: str, transcript: str, session_id: str) -> tuple[str, str]:
    """Store the cost of a turn at its end; return its model and the time of its last answer.

    The journal keeps equal lines of a session once, so the line of a turn needs a time.
    """
    conversation, _ = _usage(client, transcript, session_id)
    if conversation is None:
        return "", ""
    utc = datetime.timezone.utc
    stamp = datetime.datetime.fromtimestamp(conversation.answered_at, utc).isoformat()
    return conversation.model, stamp


def handle_antigravity_event(event: str, payload: dict[str, Any]) -> dict[str, Any]:
    """Process one Antigravity hook payload and return a strict protojson dict."""
    conv_id = _safe_str(payload.get("conversationId"))
    transcript = _safe_str(payload.get("transcriptPath"))
    prompt_text = _safe_str(payload.get("lastUserInput"))
    model_name = _safe_str(payload.get("modelName"))

    if conv_id:
        _bind_session(conv_id)

    if event == "SessionStart":
        sid = conv_id or f"anon-antigravity-{os.getpid()}-{int(time.time())}"
        _queue_event(
            session_id=sid,
            entry_type="auto",
            content="session started (client: antigravity)",
            metadata={"event": "antigravity_session_start", "client": "antigravity"},
        )
        return {}

    if event == "PreInvocation":
        raw_inv = payload.get("invocationNum", 0)
        is_first = isinstance(raw_inv, int) and not isinstance(raw_inv, bool) and raw_inv == 0
        block_msg, warning = _check_budget_and_journal(
            client="antigravity",
            session_id=conv_id,
            transcript_path=transcript,
            prompt_text=prompt_text,
            model_name=model_name,
            record_prompt=is_first,
        )
        if block_msg:
            print(block_msg, file=sys.stderr)
            return {
                "injectSteps": [{"errorMessage": {"userMessage": block_msg}}],
                "terminationBehavior": "terminate",
            }
        if warning:
            print(warning, file=sys.stderr)
        # AGY also reports model invocations after tool calls within a turn.
        if type(raw_inv) is int and raw_inv >= 0:
            record_last_sent(conv_id)
        if is_first:
            if conv_id and prompt_text:
                raw_sdir = (os.environ.get(_SESSION_DIR_ENV) or "").strip()
                _titles.record_first_prompt_title(
                    conv_id,
                    prompt_text,
                    journal_dir=_companion_config.journal_write_dir(),
                    session_dir=Path(raw_sdir) if raw_sdir else None,
                )
            hint = _recall_hint(prompt_text)
            if hint:
                return {"injectSteps": [{"systemMessage": {"systemMessage": hint}}]}
        return {}

    if event == "Stop":
        sid = conv_id or f"anon-antigravity-{os.getpid()}-{int(time.time())}"
        reason = _safe_str(payload.get("terminationReason")) or "completed"
        answered_model, answered_at = _store_turn("antigravity", transcript, conv_id)
        _queue_event(
            session_id=sid,
            entry_type="auto",
            content=f"turn completed (client: antigravity, reason: {reason})",
            metadata={
                "event": "antigravity_turn_complete",
                "client": "antigravity",
                "model": model_name or answered_model,
                "termination_reason": reason,
                "ended_at": answered_at,
            },
        )
        return {}

    return {}


def handle_gemini_event(event: str, payload: dict[str, Any]) -> dict[str, Any]:
    """Process one Gemini CLI hook payload and return a Gemini CLI JSON dict."""
    session_id = _safe_str(payload.get("session_id"))
    transcript = _safe_str(payload.get("transcript_path"))
    prompt_text = _safe_str(payload.get("prompt"))
    model_name = _safe_str(payload.get("model"))

    if session_id:
        _bind_session(session_id)

    if event == "SessionStart":
        sid = session_id or f"anon-gemini-{os.getpid()}-{int(time.time())}"
        _queue_event(
            session_id=sid,
            entry_type="auto",
            content="session started (client: gemini)",
            metadata={"event": "gemini_session_start", "client": "gemini"},
        )
        return {}

    if event == "BeforeAgent":
        block_msg, warning = _check_budget_and_journal(
            client="gemini",
            session_id=session_id,
            transcript_path=transcript,
            prompt_text=prompt_text,
            model_name=model_name,
            record_prompt=True,
        )
        if block_msg:
            print(block_msg, file=sys.stderr)
            return {"decision": "deny", "reason": block_msg}
        if prompt_text:
            record_last_sent(session_id)
        answer: dict[str, Any] = {"systemMessage": warning} if warning else {}
        hint = _recall_hint(prompt_text)
        if hint:
            answer["hookSpecificOutput"] = {
                "hookEventName": "BeforeAgent",
                "additionalContext": hint,
            }
        return answer

    if event in ("AfterAgent", "SessionEnd"):
        sid = session_id or f"anon-gemini-{os.getpid()}-{int(time.time())}"
        event_tag = "gemini_turn_complete" if event == "AfterAgent" else "gemini_session_end"
        answered_model, _ = _store_turn("gemini", transcript, session_id)
        model_name = model_name or answered_model
        _queue_event(
            session_id=sid,
            entry_type="auto",
            content=f"{event_tag} (model: {model_name or 'unknown'})",
            metadata={
                "event": event_tag,
                "client": "gemini",
                "model": model_name,
                "ended_at": _safe_str(payload.get("timestamp")),
            },
        )
        return {}

    return {}


def dispatch(client: str, event: str, payload: dict[str, Any]) -> dict[str, Any]:
    """Dispatch a decoded hook payload for *client* and *event*."""
    if not _companion_enabled():
        return {}
    if client == "antigravity":
        return handle_antigravity_event(event, payload)
    if client == "gemini":
        return handle_gemini_event(event, payload)
    return {}


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if len(args) < 2:
        print("{}")
        return 0
    client, event = args[0], args[1]

    try:
        raw = sys.stdin.read(MAX_STDIN_BYTES + 1)
        if len(raw) > MAX_STDIN_BYTES:
            print("{}", flush=True)
            return 0
        payload = json.loads(raw) if raw.strip() else {}
        if not isinstance(payload, dict):
            payload = {}
    except Exception:
        print("{}", flush=True)
        return 0

    try:
        response = dispatch(client, event, payload)
    except Exception as exc:
        print(f"tokenpak: hook failed ({type(exc).__name__})", file=sys.stderr)
        response = {}

    print(json.dumps(response, ensure_ascii=True), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
