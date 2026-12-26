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
    if isinstance(blk, str):
        from .intent import human_text

        return bool(human_text(blk))
    if not isinstance(blk, dict):
        return False
    if blk.get("type", "text") in ("text", "input_text", "output_text") and not (
        blk.keys() - {"type", "text", "cache_control"}
    ):
        from .intent import _typed

        return bool(_typed(blk))
    return True


def _canonical_user_part(block: object) -> object | None:
    """Canonical representation of one user content block, preserving modality and order.

    Reuses ``usage_anchor``'s normalization conventions (text vs non-text part,
    background-text removal, volatile ``cache_control`` exclusion via
    ``usage_anchor._add``) without decoding media bytes or adding inference.
    """
    from .intent import human_text

    if isinstance(block, str):
        text = human_text(block)
        return ["text", text] if text else None
    if not isinstance(block, dict):
        return None
    btype = block.get("type", "text")
    if btype in ("text", "input_text", "output_text") and not (
        block.keys() - {"type", "text", "cache_control"}
    ):
        text = human_text(str(block.get("text") or ""))
        return ["text", text] if text else None
    return ["part", block]


def trailing_user_indices(history: list[Any]) -> list[int]:
    """Return the contiguous trailing run of ``role == 'user'`` message indices.

    Stops at any intervening non-user message (e.g. ``assistant``), while
    ignoring trailing non-user messages behind the last user turn (such as
    system metadata messages).
    """
    last_u = max(
        (i for i, m in enumerate(history) if isinstance(m, dict) and m.get("role") == "user"),
        default=-1,
    )
    if last_u < 0:
        return []
    first_u = last_u
    while (
        first_u > 0
        and isinstance(history[first_u - 1], dict)
        and history[first_u - 1].get("role") == "user"
    ):
        first_u -= 1
    return list(range(first_u, last_u + 1))


def has_consecutive_user_prefix(body: bytes) -> bool:
    """True when the request ends with 2+ consecutive user messages (split reply)."""
    try:
        from .usage_anchor import _shape

        _, _, history = _shape(body)
        return len(trailing_user_indices(history)) >= 2
    except Exception:
        return False


def _user_parts_decomposition(
    body: bytes,
) -> Optional[tuple[list[Any], list[object], list[tuple[int, Optional[int], object]], list[int]]]:
    """Return ``(earlier_meta, earlier_parts, trailing_parts, trailing_indices)`` or None.

    Each entry in ``trailing_parts`` is ``(msg_idx, blk_idx_or_none, canonical_part)``
    in exact canonical order across all consecutive trailing user messages.
    """
    try:
        from .usage_anchor import _shape

        parsed, _, history = _shape(body)
        trailing = trailing_user_indices(history)
        if not trailing:
            return None
        earlier_meta = [parsed.get("previous_response_id"), parsed.get("conversation")]
        earlier_parts: list[object] = []
        for idx in range(trailing[0]):
            item = history[idx]
            if not (isinstance(item, dict) and item.get("role") == "user"):
                continue
            content = item.get("content")
            blocks = content if isinstance(content, list) else [content]
            for blk in blocks:
                part = _canonical_user_part(blk)
                if part is not None:
                    earlier_parts.append(part)
        trailing_parts: list[tuple[int, Optional[int], object]] = []
        for msg_idx in trailing:
            content = history[msg_idx].get("content")
            if isinstance(content, list):
                for blk_idx, blk in enumerate(content):
                    part = _canonical_user_part(blk)
                    if part is not None:
                        trailing_parts.append((msg_idx, blk_idx, part))
            else:
                part = _canonical_user_part(content)
                if part is not None:
                    trailing_parts.append((msg_idx, None, part))
        return earlier_meta, earlier_parts, trailing_parts, trailing
    except Exception:
        return None


def modality_turn_identity(body: bytes, *, up_to_trailing_part: Optional[int] = None) -> str:
    """Modality-, order-, and representation-aware user-turn digest via ``usage_anchor._add``.

    Reuses ``usage_anchor``'s iterative canonical content-tree hasher (stripping
    volatile ``cache_control`` keys while preserving exact non-text structures
    and part ordering). Equivalent merged and split consecutive user messages
    produce the exact same digest.
    """
    from .usage_anchor import _add

    decomp = _user_parts_decomposition(body)
    if decomp is None:
        return hashlib.sha256(body).hexdigest()
    earlier_meta, earlier_parts, trailing_parts, _ = decomp
    selected = (
        trailing_parts[:up_to_trailing_part] if up_to_trailing_part is not None else trailing_parts
    )
    digest = hashlib.sha256()
    _add(digest, [earlier_meta, [*earlier_parts, *(part for _, _, part in selected)]])
    return digest.hexdigest()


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


def tail_block_index(body: bytes, start: int) -> Optional[int]:
    """Return the index of ``human_block(content, start)`` in the original unstripped body."""
    if start < 0:
        return None
    blocks = latest_user_blocks(body)
    if not blocks:
        return None
    from .intent import human_block

    last = human_block(blocks, start)
    if last is None:
        return None
    return next((i for i, b in enumerate(blocks) if b is last), None)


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


def _split_prefix_text_turn(body: bytes, up_to_msg_idx: int) -> str:
    """Return text ``approval_turn`` of ``body`` truncated through user message ``up_to_msg_idx``."""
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
            users = [
                m
                for i, m in enumerate(history)
                if i <= up_to_msg_idx and isinstance(m, dict) and m.get("role") == "user"
            ]
            if not users:
                continue
            contents = [u.get("content") for u in users]
            blocks = [b for c in contents for b in (c if isinstance(c, list) else [c])]
            texts = [t for t in map(_typed, blocks) if t]
            earlier = [parsed.get("previous_response_id"), parsed.get("conversation")]
            return hashlib.sha256(json.dumps([earlier, texts]).encode()).hexdigest()
    except Exception:
        pass
    return approval_turn(body, 0)


def superseded_lead_key(body: bytes, raw_reply_at: int) -> Optional[tuple[str, int]]:
    """Return ``(modality_prefix_turn, prefix_part_count)`` for a merged or directed split reply."""
    decomp = _user_parts_decomposition(body)
    if raw_reply_at <= 0:
        if decomp is None:
            return None
        _, _, trailing_parts, trailing = decomp
        if len(trailing) < 2:
            return None
        split_n = len(trailing) - 1
        if strip_split_superseded_history(body, split_n)[0] is None:
            return None
        last_msg = trailing[-1]
        prefix_count = sum(1 for msg_i, _, _ in trailing_parts if msg_i != last_msg)
        if prefix_count <= 0:
            return None
        lead_turn = modality_turn_identity(body, up_to_trailing_part=prefix_count)
        return (lead_turn, prefix_count) if lead_turn else None
    offset = non_bg_reply_offset(body, raw_reply_at)
    if offset <= 0:
        return None
    if decomp is None:
        lead_turn = media_lead_turn(body) or approval_turn(body, 0)
        return (lead_turn, offset) if lead_turn else None
    _, _, trailing_parts, trailing = decomp
    last_msg = trailing[-1]
    earlier_trailing_count = sum(1 for msg_i, _, _ in trailing_parts if msg_i != last_msg)
    prefix_count = earlier_trailing_count + offset
    lead_turn = modality_turn_identity(body, up_to_trailing_part=prefix_count)
    return (lead_turn, prefix_count) if lead_turn else None


def resolve_saved_superseded_offset(
    approvals: ContextApprovals,
    session_id: str,
    headers: dict[str, str],
    identity_body: bytes,
    subagent: str,
) -> int:
    """Return the largest persisted intra-message non-background offset (> 0) that fits ``identity_body``."""
    if not session_id or subagent:
        return 0
    decomp = _user_parts_decomposition(identity_body)
    if decomp is None:
        return 0
    _, _, trailing_parts, trailing = decomp
    last_msg = trailing[-1]
    earlier_trailing_count = sum(1 for msg_i, _, _ in trailing_parts if msg_i != last_msg)
    last_count = len(trailing_parts) - earlier_trailing_count
    if last_count <= 1:
        return 0
    entries = approvals.superseded_lead_entries(scope_key(session_id, "", headers))
    if not entries:
        return 0
    for offset in range(last_count - 1, 0, -1):
        prefix_count = earlier_trailing_count + offset
        prefix_turn = modality_turn_identity(identity_body, up_to_trailing_part=prefix_count)
        if (
            f"superseded_lead:{prefix_turn}:{prefix_count}" in entries
            or f"superseded_lead:{prefix_turn}:{offset}" in entries
        ) and raw_reply_index(identity_body, offset) > 0:
            return offset
    return 0


def resolve_split_superseded(
    approvals: ContextApprovals,
    session_id: str,
    headers: dict[str, str],
    identity_body: bytes,
    subagent: str,
) -> int:
    """Return the count of superseded earlier consecutive trailing user messages (> 0), else 0."""
    if not session_id or subagent:
        return 0
    decomp = _user_parts_decomposition(identity_body)
    if decomp is None:
        return 0
    _, _, trailing_parts, trailing = decomp
    if len(trailing) < 2:
        return 0
    entries = approvals.superseded_lead_entries(scope_key(session_id, "", headers))
    if not entries:
        return 0
    # Check any prefix ending at an earlier trailing user message boundary.
    for msg_pos in range(len(trailing) - 1, 0, -1):
        boundary_msg = trailing[msg_pos]
        prefix_count = sum(1 for msg_i, _, _ in trailing_parts if msg_i < boundary_msg)
        if prefix_count <= 0:
            continue
        prefix_turn = modality_turn_identity(identity_body, up_to_trailing_part=prefix_count)
        if f"superseded_lead:{prefix_turn}:{prefix_count}" in entries:
            return len(trailing) - 1
    return 0


def strip_split_superseded_history(
    body: bytes, split_msg_count: int
) -> tuple[Optional[bytes], tuple[tuple[int, TIPDirective], ...]]:
    """Strip leading ``[TPK: ...]`` directives from earlier consecutive trailing user messages."""
    if split_msg_count <= 0 or not body:
        return None, ()
    try:
        from tokenpak.core import shared_json

        from ._gemini import guard_view
        from .directive import parse_directive

        parsed = shared_json.read(body, "replace")
        if not isinstance(parsed, dict):
            return None, ()
        view = guard_view(parsed)
        found = False
        for field_name in ("messages", "input"):
            history = view.get(field_name)
            if not isinstance(history, list):
                continue
            trailing = trailing_user_indices(history)
            if len(trailing) <= split_msg_count:
                continue
            for msg_idx in trailing[:split_msg_count]:
                content = history[msg_idx].get("content")
                if isinstance(content, str):
                    if parse_directive(content)[0] is not None:
                        found = True
                        break
                elif isinstance(content, list):
                    for blk in content:
                        if isinstance(blk, dict) and blk.get("type", "text") in (
                            "text",
                            "input_text",
                        ):
                            if parse_directive(str(blk.get("text") or ""))[0] is not None:
                                found = True
                                break
                    if found:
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
            trailing = trailing_user_indices(history)
            if len(trailing) <= split_msg_count:
                continue
            removed: list[tuple[int, TIPDirective]] = []
            slot_seq = 0
            for msg_idx in trailing[:split_msg_count]:
                msg = history[msg_idx]
                content = msg.get("content")
                if isinstance(content, str):
                    d, rest = parse_directive(content)
                    if d is not None:
                        msg["content"] = rest
                        removed.append((-(10 + slot_seq), replace(d)))
                        slot_seq += 1
                elif isinstance(content, list):
                    for blk in content:
                        if isinstance(blk, dict) and blk.get("type", "text") in (
                            "text",
                            "input_text",
                        ):
                            d, rest = parse_directive(str(blk.get("text") or ""))
                            if d is not None:
                                blk["text"] = rest
                                removed.append((-(10 + slot_seq), replace(d)))
                                slot_seq += 1
            if removed:
                return json.dumps(own).encode("utf-8"), tuple(removed)
    except Exception:
        pass
    return None, ()


def extract_split_unspent_ceilings(
    approvals: ContextApprovals,
    approval_key: str,
    session_id: str,
    subagent: str,
    id_body: bytes,
    split_msg_count: int,
) -> Optional[TIPDirective]:
    """Preserve unspent spending ceilings from superseded earlier consecutive user messages."""
    if split_msg_count <= 0 or not id_body:
        return None
    try:
        from tokenpak.core import shared_json

        from ._gemini import guard_view
        from .directive import parse_directive

        parsed = shared_json.read(id_body, "replace")
        if not isinstance(parsed, dict):
            return None
        view = guard_view(parsed)
        merged: Optional[TIPDirective] = None
        for field_name in ("messages", "input"):
            history = view.get(field_name)
            if not isinstance(history, list):
                continue
            trailing = trailing_user_indices(history)
            if len(trailing) <= split_msg_count:
                continue
            for msg_idx in trailing[:split_msg_count]:
                content = history[msg_idx].get("content")
                directives: list[TIPDirective] = []
                if isinstance(content, str):
                    d, _ = parse_directive(content)
                    if d is not None:
                        directives.append(d)
                elif isinstance(content, list):
                    for blk in content:
                        if isinstance(blk, dict) and blk.get("type", "text") in (
                            "text",
                            "input_text",
                        ):
                            d, _ = parse_directive(str(blk.get("text") or ""))
                            if d is not None:
                                directives.append(d)
                for d in directives:
                    ceiling = non_approving_ceilings(d)
                    if ceiling is None:
                        continue
                    mturn = (
                        (subagent + _split_prefix_text_turn(id_body, msg_idx))
                        if session_id
                        else (subagent + approval_fingerprint(id_body))
                    )
                    if approvals.reply_used(approval_key, mturn):
                        continue
                    merged = merge_constraints(merged, ceiling)
            break
        return merged
    except Exception:
        return None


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
    tail_idx: Optional[int] = None,
) -> tuple[Optional[bytes], tuple[tuple[int, TIPDirective], ...]]:
    """Strip all leading ``[TPK: ...]`` directives in historical blocks before the current tail.

    Scans ``start_idx <= idx < last_idx`` where ``last_idx`` is ``tail_idx`` when
    computed on the original unstripped body (preventing a directive-only tail
    from collapsing onto an interior block), otherwise ``human_block(content, raw_saved_at)``
    (falling back to ``raw_saved_at`` when no tail exists).
    """
    if raw_saved_at <= 0 or not body:
        return None, ()
    try:
        from tokenpak.core import shared_json

        from ._gemini import guard_view
        from .directive import parse_directive
        from .intent import human_block

        def _limit(content: list[Any]) -> int:
            if tail_idx is not None:
                return min(tail_idx, len(content))
            last = human_block(content, raw_saved_at)
            return (
                next((i for i, b in enumerate(content) if b is last), raw_saved_at)
                if last is not None
                else min(raw_saved_at, len(content))
            )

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
                        limit = _limit(content)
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
                        limit = _limit(content)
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
