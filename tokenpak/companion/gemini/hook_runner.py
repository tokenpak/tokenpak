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
- **Permission neutrality**: never alters tool approval decisions; budget
  enforcement runs at turn/invocation boundaries (Antigravity ``PreInvocation``
  and Gemini CLI ``BeforeAgent``).
- **Fail-open on malformed payloads or storage errors**: never breaks a user's
  turn if a hook input is unexpected or unreadable.
"""

from __future__ import annotations

import datetime
import json
import math
import os
import sys
import time
from pathlib import Path
from typing import Any

from tokenpak.companion import _footer, _titles
from tokenpak.companion import _sqlite as _db
from tokenpak.companion import config as _companion_config
from tokenpak.status.binding import ENV as _SESSION_DIR_ENV

__all__ = [
    "dispatch",
    "handle_antigravity_event",
    "handle_gemini_event",
    "main",
]

MAX_STDIN_BYTES = 1024 * 1024

# Simplified per-1M input token cost table for Gemini models (USD).
# Proxy telemetry remains the source of truth for actual billed usage.
_GEMINI_INPUT_RATES: tuple[tuple[str, float], ...] = (
    ("flash-lite", 0.10),
    ("flash", 0.30),
    ("pro", 1.25),
    ("ultra", 5.00),
    ("neon", 1.25),
)
_DEFAULT_GEMINI_INPUT_RATE = 1.25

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


def _estimate_input_rate(model_name: str) -> float:
    lowered = (model_name or "").lower()
    for needle, rate in _GEMINI_INPUT_RATES:
        if needle in lowered:
            return rate
    return _DEFAULT_GEMINI_INPUT_RATE


def _parse_budget_env() -> float:
    raw = (os.environ.get("TOKENPAK_COMPANION_BUDGET") or "").strip()
    if not raw:
        return 0.0
    try:
        value = float(raw)
    except ValueError:
        return 0.0
    if not math.isfinite(value) or value <= 0.0:
        return 0.0
    return value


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


def _get_daily_total() -> float:
    write_dir = _companion_config.journal_write_dir()
    db_path = _companion_config.resolve_journal_file("budget.db") or (write_dir / "budget.db")
    try:
        return _db.daily_spend_with_pending(
            db_path,
            pending_base_dir=write_dir,
            date=datetime.date.today().isoformat(),
        )
    except Exception:
        return 0.0


def _safe_str(value: Any) -> str:
    if not isinstance(value, str):
        return ""
    # Strip lone surrogates so UTF-8 encoding / hashing never raises.
    return value.encode("utf-8", errors="replace").decode("utf-8")


def _estimate_tokens(transcript_path: str, prompt_text: str) -> int:
    tokens = 0
    if transcript_path:
        try:
            size = os.path.getsize(transcript_path)
            if size > 0:
                tokens += size // 4
        except (OSError, ValueError):
            # A path with a NUL byte raises ValueError; like an unreadable
            # file it adds nothing, and the budget check still runs.
            pass
    if prompt_text:
        tokens += len(prompt_text) // 4
    return tokens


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
) -> str | None:
    """Evaluate budget gate and enqueue pre-send metadata.

    Returns a non-empty block message if the daily budget is exceeded, else None.
    """
    tokens_est = _estimate_tokens(transcript_path, prompt_text) if record_prompt else 0
    rate = _estimate_input_rate(model_name)
    cost_est = tokens_est * rate / 1_000_000

    budget = _parse_budget_env()
    daily_total = 0.0
    raw_session_dir = (os.environ.get(_SESSION_DIR_ENV) or "").strip()
    session_dir = Path(raw_session_dir) if raw_session_dir else None
    if budget > 0.0:
        daily_total = _get_daily_total()
        _footer.record_budget_snapshot(
            session_dir,
            daily_usd=daily_total,
            budget_usd=budget,
        )
        if daily_total + cost_est > budget:
            sid = session_id or f"budget-block-{os.getpid()}-{int(time.time())}"
            _record_budget_block(sid, tokens_est, cost_est, client)
            return f"tokenpak: budget exceeded (${daily_total:.2f} / ${budget:.2f} daily)"

    if record_prompt:
        sid = session_id or f"anon-{client}-{os.getpid()}-{int(time.time())}"
        _queue_event(
            session_id=sid,
            entry_type="auto",
            content=f"pre-send ({client}): ~{tokens_est:,} tokens, est ${cost_est:.4f}",
            metadata={
                "client": client,
                "model": model_name,
                "tokens_est": tokens_est,
                "cost_est": cost_est,
            },
            tokens_est=tokens_est,
            cost_est=cost_est,
            model=model_name,
        )
        if tokens_est > 0 and os.environ.get("TOKENPAK_COMPANION_SHOW_COST", "1") != "0":
            parts = [f"tokenpak: ~{tokens_est:,} tokens", f"est ${cost_est:.4f}"]
            if budget > 0.0:
                pct = daily_total / budget * 100.0
                if pct > 50.0:
                    parts.append(f"budget {pct:.0f}%")
            print("  ".join(parts), file=sys.stderr)
    return None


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
        block_msg = _check_budget_and_journal(
            client="antigravity",
            session_id=conv_id,
            transcript_path=transcript,
            prompt_text=prompt_text,
            model_name=model_name,
            record_prompt=is_first,
        )
        if block_msg is not None:
            print(block_msg, file=sys.stderr)
            return {
                "injectSteps": [{"errorMessage": {"userMessage": block_msg}}],
                "terminationBehavior": "terminate",
            }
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
        _queue_event(
            session_id=sid,
            entry_type="auto",
            content=f"turn completed (client: antigravity, reason: {reason})",
            metadata={
                "event": "antigravity_turn_complete",
                "client": "antigravity",
                "model": model_name,
                "termination_reason": reason,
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
        block_msg = _check_budget_and_journal(
            client="gemini",
            session_id=session_id,
            transcript_path=transcript,
            prompt_text=prompt_text,
            model_name=model_name,
            record_prompt=True,
        )
        if block_msg is not None:
            print(block_msg, file=sys.stderr)
            return {"decision": "deny", "reason": block_msg}
        hint = _recall_hint(prompt_text)
        if hint:
            return {
                "hookSpecificOutput": {
                    "hookEventName": "BeforeAgent",
                    "additionalContext": hint,
                }
            }
        return {}

    if event in ("AfterAgent", "SessionEnd"):
        sid = session_id or f"anon-gemini-{os.getpid()}-{int(time.time())}"
        event_tag = "gemini_turn_complete" if event == "AfterAgent" else "gemini_session_end"
        _queue_event(
            session_id=sid,
            entry_type="auto",
            content=f"{event_tag} (model: {model_name or 'unknown'})",
            metadata={"event": event_tag, "client": "gemini", "model": model_name},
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
