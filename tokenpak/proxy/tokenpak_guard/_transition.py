# SPDX-License-Identifier: Apache-2.0
"""Authoritative internal state-transition contract for TokenPakGuard.

Consolidates the canonical turn-boundary, hold-ownership, surviving-restriction,
and historical-prefix cleanup primitives shared across all five guard decision
paths (``prepare_inbound``, ``_evaluator_bodies``, ``resolve_cross_model_hold``,
``evaluate``, and ``_admit_final``) so every entry point computes identical
identities and enforces the same eight invariants without introducing a
separate store or schema.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, replace
from typing import Any, Optional

from .approvals import ContextApprovals, scope_key
from .contracts import PendingRequest, TIPDirective
from .intent import approval_fingerprint, approval_turn


@dataclass(frozen=True)
class BoundHoldTarget:
    """Hold identity bound at ingress before hooks/transforms can race or switch models."""

    hold_id: str = ""
    model: str = ""
    action: str = ""
    reply_at: int = 0
    expired: bool = False
    switched: bool = False


@dataclass(frozen=True)
class ResolvedAuthority:
    """Orthogonal separation between active approval authority and surviving restrictions."""

    approval: Optional[TIPDirective]
    surviving_restrictions: Optional[TIPDirective]
    stripped_body: bytes
    removed_slots: tuple[tuple[int, TIPDirective], ...]
    reply_at: int
    verified_reply_at: int


def is_non_background_block(blk: object) -> bool:
    """True for any user content block that is not background-only text."""
    if not isinstance(blk, dict):
        return False
    if blk.get("type", "text") in ("text", "input_text"):
        from .intent import _typed

        return bool(_typed(blk))
    return True


def latest_user_blocks(body: bytes) -> Optional[list[Any]]:
    """Return the content block list of the latest user turn (messages or input)."""
    try:
        from tokenpak.core import shared_json

        from ._gemini import guard_view

        parsed = guard_view(shared_json.read(body))
        if not isinstance(parsed, dict):
            return None
        for field_name in ("messages", "input"):
            history = parsed.get(field_name)
            if not isinstance(history, list):
                continue
            for item in reversed(history):
                if isinstance(item, dict) and item.get("role") == "user":
                    content = item.get("content")
                    return content if isinstance(content, list) else None
    except Exception:
        pass
    return None


def non_bg_reply_offset(body: bytes, raw_reply_at: int) -> int:
    """Count non-background user content blocks strictly before ``raw_reply_at``."""
    if raw_reply_at <= 0:
        return 0
    blocks = latest_user_blocks(body)
    if not blocks:
        return 0
    return sum(1 for blk in blocks[:raw_reply_at] if is_non_background_block(blk))


def raw_reply_index(body: bytes, human_offset: int) -> int:
    """Map a non-background block offset back to the raw block index in ``body``."""
    if human_offset <= 0:
        return 0
    blocks = latest_user_blocks(body)
    if not blocks:
        return 0
    seen = 0
    for idx, blk in enumerate(blocks):
        if is_non_background_block(blk):
            if seen == human_offset:
                return idx
            seen += 1
    return 0


def media_lead_turn(body: bytes) -> str:
    """Digest ending at the first non-background block when it is non-text media."""
    from .usage_anchor import _prefixes, _shape

    try:
        _, _, history = _shape(body)
        last_u = max(
            (i for i, m in enumerate(history) if isinstance(m, dict) and m.get("role") == "user"),
            default=-1,
        )
        if last_u < 0:
            return ""
        content = history[last_u].get("content")
        if not isinstance(content, list):
            return ""
        first_idx = next(
            (i for i, b in enumerate(content) if is_non_background_block(b)),
            -1,
        )
        if first_idx < 0:
            return ""
        first = content[first_idx]
        if first.get("type", "text") in ("text", "input_text"):
            return ""
        truncated = [
            *history[:last_u],
            {**history[last_u], "content": content[: first_idx + 1]},
        ]
        prefs = _prefixes(truncated, set(), skip_background=True)
        count = max(prefs)
        return f"media:{prefs[count].digest.hex()}" if count else ""
    except Exception:
        return ""


def block_turn(body: bytes, block_idx: int) -> str:
    """Return ``approval_turn`` of ``body`` truncated at ``content[:block_idx + 1]``."""
    try:
        from tokenpak.core import shared_json

        from ._gemini import guard_view
        from .intent import _typed

        parsed = guard_view(shared_json.read(body))
        if not isinstance(parsed, dict):
            return approval_turn(body, 0)
        for field_name in ("messages", "input"):
            history = parsed.get(field_name)
            if not isinstance(history, list):
                continue
            users = [m for m in history if isinstance(m, dict) and m.get("role") == "user"]
            if not users:
                continue
            content = users[-1].get("content")
            if isinstance(content, list):
                users[-1] = {**users[-1], "content": content[: block_idx + 1]}
            contents = [u.get("content") for u in users]
            blocks = [b for c in contents for b in (c if isinstance(c, list) else [c])]
            texts = [t for t in map(_typed, blocks) if t]
            earlier = [parsed.get("previous_response_id"), parsed.get("conversation")]
            turn = json.dumps([earlier, texts])
            return hashlib.sha256(turn.encode()).hexdigest()
    except Exception:
        pass
    return approval_turn(body, 0)


def superseded_lead_key(body: bytes, raw_reply_at: int) -> Optional[tuple[str, int]]:
    """Return ``(lead_turn, non_bg_offset)`` for any merged reply (``raw_reply_at > 0``)."""
    if raw_reply_at <= 0:
        return None
    offset = non_bg_reply_offset(body, raw_reply_at)
    if offset <= 0:
        return None
    lead_turn = media_lead_turn(body) or approval_turn(body, 0)
    return (lead_turn, offset) if lead_turn else None


def resolve_saved_superseded_offset(
    approvals: ContextApprovals,
    session_id: str,
    headers: dict[str, str],
    identity_body: bytes,
    subagent: str,
) -> int:
    """Return the largest persisted non-background offset (> 0) that fits ``identity_body``."""
    if not session_id or subagent:
        return 0
    blocks = latest_user_blocks(identity_body)
    if not blocks or sum(1 for blk in blocks if is_non_background_block(blk)) <= 1:
        return 0
    media_lead = media_lead_turn(identity_body)
    lead_turn = media_lead or approval_turn(identity_body, 0)
    if not lead_turn:
        return 0
    if not media_lead and approval_turn(identity_body) == lead_turn:
        return 0
    offsets = approvals.superseded_reply_offsets(scope_key(session_id, "", headers), lead_turn)
    for offset in offsets:
        if raw_reply_index(identity_body, offset) > 0:
            return offset
    return 0


def non_approving_constraints(tip: Optional[TIPDirective]) -> Optional[TIPDirective]:
    """Extract non-approving constraints (estimate_only, ceilings) without approval rights."""
    if tip is None:
        return None
    if not (tip.estimate_only or tip.max_cost_usd is not None or tip.max_tokens is not None):
        return None
    return TIPDirective(
        raw=tip.raw,
        max_cost_usd=tip.max_cost_usd,
        max_tokens=tip.max_tokens,
        estimate_only=tip.estimate_only,
        limit_only=True,
        reason=tip.reason,
    )


def non_approving_ceilings(tip: Optional[TIPDirective]) -> Optional[TIPDirective]:
    """Extract only non-approving spending ceilings (max_cost_usd/max_tokens)."""
    if tip is None:
        return None
    if tip.max_cost_usd is None and tip.max_tokens is None:
        return None
    return TIPDirective(
        raw=tip.raw,
        max_cost_usd=tip.max_cost_usd,
        max_tokens=tip.max_tokens,
        limit_only=True,
        reason=tip.reason,
    )


def merge_constraints(
    base: Optional[TIPDirective], extra: Optional[TIPDirective]
) -> Optional[TIPDirective]:
    """Merge non-approving constraints from *extra* onto *base* without granting approval."""
    constraint = non_approving_constraints(extra)
    if constraint is None:
        return base
    if base is None:
        return constraint
    base_authorizes = not base.limit_only and bool(
        base.allow_scope
        or base.bypass
        or base.max_cost_usd is not None
        or base.max_tokens is not None
    )
    max_cost = (
        min(base.max_cost_usd, constraint.max_cost_usd)
        if base.max_cost_usd is not None and constraint.max_cost_usd is not None
        else (base.max_cost_usd if base.max_cost_usd is not None else constraint.max_cost_usd)
    )
    max_tok = (
        min(base.max_tokens, constraint.max_tokens)
        if base.max_tokens is not None and constraint.max_tokens is not None
        else (base.max_tokens if base.max_tokens is not None else constraint.max_tokens)
    )
    return replace(
        base,
        max_cost_usd=max_cost,
        max_tokens=max_tok,
        estimate_only=base.estimate_only or constraint.estimate_only,
        limit_only=base.limit_only or not base_authorizes,
    )


def void_approval(
    tip: Optional[TIPDirective],
    *,
    keep_ceilings: bool,
    surviving: Optional[TIPDirective] = None,
) -> Optional[TIPDirective]:
    """Void approval authority while preserving orthogonal surviving restrictions.

    When ``keep_ceilings`` is True (cancellation), unspent spending ceilings on
    ``tip`` survive alongside ``estimate_only`` and ``surviving``. When False
    (already-consumed approval), only ``estimate_only`` and unspent ``surviving``
    restrictions carry forward.
    """
    if keep_ceilings:
        kept = non_approving_constraints(tip)
    else:
        kept = (
            TIPDirective(
                raw=tip.raw,
                estimate_only=True,
                limit_only=True,
                reason=tip.reason,
            )
            if tip is not None and tip.estimate_only
            else None
        )
    return merge_constraints(kept, surviving)


def strip_superseded_lead(
    body: bytes, reply_at: int
) -> tuple[Optional[bytes], tuple[tuple[int, TIPDirective], ...]]:
    """Strip ONLY a leading directive strictly before ``reply_at`` (slot < reply_at)."""
    if reply_at <= 0 or not body:
        return None, ()
    try:
        from tokenpak.core import shared_json

        from ._gemini import guard_view
        from .directive import parse_directive
        from .intent import human_block

        parsed = shared_json.read(body, "replace")
        if not isinstance(parsed, dict):
            return None, ()
        view = guard_view(parsed)
        found = False
        for field_name in ("messages", "input"):
            history = view.get(field_name)
            if not isinstance(history, list):
                continue
            for item in reversed(history):
                if isinstance(item, dict) and item.get("role") == "user":
                    content = item.get("content")
                    if isinstance(content, list):
                        block = human_block(content, 0)
                        if block is not None:
                            block_idx = next(
                                (i for i, b in enumerate(content) if b is block), reply_at
                            )
                            if block_idx < reply_at:
                                lead_dir, _ = parse_directive(str(block.get("text") or ""))
                                if lead_dir is not None:
                                    found = True
                    break
            if found:
                break
        if not found:
            return None, ()
        own = json.loads(body.decode("utf-8", errors="replace"))
        own_view = guard_view(own)
        for field_name in ("messages", "input"):
            history = own_view.get(field_name)
            if not isinstance(history, list):
                continue
            for item in reversed(history):
                if isinstance(item, dict) and item.get("role") == "user":
                    content = item.get("content")
                    if isinstance(content, list):
                        block = human_block(content, 0)
                        if block is not None:
                            block_idx = next(
                                (i for i, b in enumerate(content) if b is block), reply_at
                            )
                            if block_idx < reply_at:
                                lead_dir, rest = parse_directive(str(block.get("text") or ""))
                                if lead_dir is not None:
                                    block["text"] = rest
                                    return (
                                        json.dumps(own).encode("utf-8"),
                                        ((block_idx, replace(lead_dir)),),
                                    )
                    break
    except Exception:
        pass
    return None, ()


def strip_superseded_history(
    body: bytes,
    raw_saved_at: int,
    *,
    start_idx: int = 0,
) -> tuple[Optional[bytes], tuple[tuple[int, TIPDirective], ...]]:
    """Strip all leading ``[TPK: ...]`` directives in historical blocks before the current tail.

    Scans ``start_idx <= idx < last_idx`` where ``last_idx`` is the current tail
    block at or after ``raw_saved_at`` (falling back to ``raw_saved_at`` when no
    tail exists). Used both for recovered superseded turns (``start_idx=0``) and
    for stripping interior acting controls behind a verified reply boundary
    (``start_idx=raw_reply_at``) so neither expired-hold reparsing nor appended
    replies can leak interior directives upstream.
    """
    if raw_saved_at <= 0 or not body:
        return None, ()
    try:
        from tokenpak.core import shared_json

        from ._gemini import guard_view
        from .directive import parse_directive
        from .intent import human_block

        parsed = shared_json.read(body, "replace")
        if not isinstance(parsed, dict):
            return None, ()
        view = guard_view(parsed)
        found = False
        for field_name in ("messages", "input"):
            history = view.get(field_name)
            if not isinstance(history, list):
                continue
            for item in reversed(history):
                if isinstance(item, dict) and item.get("role") == "user":
                    content = item.get("content")
                    if isinstance(content, list):
                        last = human_block(content, raw_saved_at)
                        limit = (
                            next((i for i, b in enumerate(content) if b is last), raw_saved_at)
                            if last is not None
                            else min(raw_saved_at, len(content))
                        )
                        for idx in range(start_idx, limit):
                            blk = content[idx]
                            if isinstance(blk, dict) and blk.get("type", "text") in (
                                "text",
                                "input_text",
                            ):
                                d, _ = parse_directive(str(blk.get("text") or ""))
                                if d is not None:
                                    found = True
                                    break
                    break
            if found:
                break
        if not found:
            return None, ()
        own = json.loads(body.decode("utf-8", errors="replace"))
        own_view = guard_view(own)
        for field_name in ("messages", "input"):
            history = own_view.get(field_name)
            if not isinstance(history, list):
                continue
            for item in reversed(history):
                if isinstance(item, dict) and item.get("role") == "user":
                    content = item.get("content")
                    if isinstance(content, list):
                        last = human_block(content, raw_saved_at)
                        limit = (
                            next((i for i, b in enumerate(content) if b is last), raw_saved_at)
                            if last is not None
                            else min(raw_saved_at, len(content))
                        )
                        removed: list[tuple[int, TIPDirective]] = []
                        for idx in range(start_idx, limit):
                            blk = content[idx]
                            if isinstance(blk, dict) and blk.get("type", "text") in (
                                "text",
                                "input_text",
                            ):
                                d, rest = parse_directive(str(blk.get("text") or ""))
                                if d is not None:
                                    blk["text"] = rest
                                    removed.append((idx, replace(d)))
                        if removed:
                            return json.dumps(own).encode("utf-8"), tuple(removed)
                    break
    except Exception:
        pass
    return None, ()


def extract_unspent_history_ceilings(
    approvals: ContextApprovals,
    approval_key: str,
    session_id: str,
    subagent: str,
    id_body: bytes,
    id_raw_saved_at: int,
) -> Optional[TIPDirective]:
    """Preserve all unspent spending ceilings from superseded historical blocks."""
    _, hist_removed = strip_superseded_history(id_body, id_raw_saved_at)
    if not hist_removed:
        return None
    merged: Optional[TIPDirective] = None
    for idx, directive in hist_removed:
        ceiling = non_approving_ceilings(directive)
        if ceiling is None:
            continue
        bturn = (
            (subagent + block_turn(id_body, idx))
            if session_id
            else (subagent + approval_fingerprint(id_body))
        )
        if approvals.reply_used(approval_key, bturn):
            continue
        merged = merge_constraints(merged, ceiling)
    return merged


def answered_other_hold(
    approvals: ContextApprovals,
    approval_key: str,
    session_scope_key: str,
    answer_pair: tuple[str, str],
) -> bool:
    """True if ``answer_pair`` already settled a different hold in model or session scope."""
    return approvals.answered_another(approval_key, answer_pair) or (
        bool(session_scope_key) and approvals.answered_another(session_scope_key, answer_pair)
    )


def hold_ownership_transferred(
    inbound_hold: Optional[PendingRequest],
    live_hold: Optional[PendingRequest],
    target_model: str,
) -> bool:
    """True when the ingress-bound hold no longer matches the live hold in scope.

    Enforces Invariant 1 unconditionally across both same-model and cross-model
    transitions: if a concurrent cancellation + replacement created a new hold
    (``live_hold.pending_id != inbound_hold.pending_id``), or if hooks switched
    models, or if ``inbound_hold`` is already settled, ownership cannot transfer
    to ``live_hold``.
    """
    if inbound_hold is None:
        return False
    if inbound_hold.model != target_model:
        return True
    if inbound_hold.status not in ("pending", "expired"):
        return True
    if live_hold is not None and live_hold.pending_id != inbound_hold.pending_id:
        return True
    return False
