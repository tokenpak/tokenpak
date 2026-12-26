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


def _user_parts_from_parsed(
    parsed: dict[str, Any], history: list[Any]
) -> Optional[tuple[list[Any], list[object], list[tuple[int, Optional[int], object]], list[int]]]:
    """Decompose already-parsed ``(parsed, history)`` into trailing-user canonical parts."""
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
        return _user_parts_from_parsed(parsed, history)
    except Exception:
        return None


def has_non_text_user_parts(body: bytes) -> bool:
    """True when ``body`` contains any non-text / structured multimodal user content part."""
    decomp = _user_parts_decomposition(body)
    if decomp is None:
        return False
    _, earlier_parts, trailing_parts, _ = decomp
    return any(
        not (isinstance(part, list) and part and part[0] == "text")
        for part in (*earlier_parts, *(p for _, _, p in trailing_parts))
    )


def _is_bare_sha256_hex(value: str) -> bool:
    """True for an untagged lowercase 64-character SHA-256 hex digest."""
    return len(value) == 64 and all(ch in "0123456789abcdef" for ch in value)


class _BytesHashBuffer:
    """Minimal ``update(bytes)`` sink that captures exact ``usage_anchor._add`` bytes once."""

    __slots__ = ("_chunks",)

    def __init__(self) -> None:
        self._chunks: list[bytes] = []

    def update(self, data: bytes) -> None:
        self._chunks.append(data)

    def to_bytes(self) -> bytes:
        return b"".join(self._chunks)


def _normalize_lead_part(part: object) -> Optional[object]:
    """Normalize a canonical user part for supersession lead identity.

    Matches ``usage_anchor._parts`` by stripping leading ``[TPK: ...]``
    control directives and trailing newlines from text parts and dropping
    text parts that become empty (such as directive-only blocks
    ``[[TPK: reason=original], A]``), while leaving non-text parts untouched
    by identity so large attachments are never copied or re-hashed.
    """
    if isinstance(part, list) and len(part) == 2 and part[0] == "text":
        from .directive import parse_directive

        _, rest = parse_directive(str(part[1]))
        normalized = rest.removesuffix("\n")
        if not normalized:
            return None
        if normalized != part[1]:
            return ["text", normalized]
    return part


def _part_digest(part: object) -> bytes:
    """32-byte canonical digest of one user content part via ``usage_anchor._add``."""
    from .usage_anchor import _add

    digest = hashlib.sha256()
    _add(digest, part)
    return digest.digest()


def _streaming_prefix_digests(
    earlier_meta: list[Any],
    earlier_parts: list[object],
    trailing_parts: list[tuple[int, Optional[int], object]],
    wanted_counts: set[int],
    *,
    normalize_directives: bool = False,
) -> dict[int, str]:
    """Compute modality- and order-aware digests for all ``wanted_counts`` in ONE pass.

    Hashes each earlier attachment and trailing part at most once (O(total bytes)),
    avoiding O(N) re-hashing of large attachments across candidate offsets.
    """
    from .usage_anchor import _add

    if not wanted_counts:
        return {}
    max_k = max(wanted_counts)
    running = hashlib.sha256()
    _add(running, earlier_meta)
    for part in earlier_parts:
        effective = _normalize_lead_part(part) if normalize_directives else part
        if effective is not None:
            running.update(b"P")
            running.update(_part_digest(effective))
    out: dict[int, str] = {}
    if 0 in wanted_counts:
        out[0] = running.copy().hexdigest()
    for idx, (_, _, part) in enumerate(trailing_parts[:max_k], 1):
        effective = _normalize_lead_part(part) if normalize_directives else part
        if effective is not None:
            running.update(b"P")
            running.update(_part_digest(effective))
        if idx in wanted_counts:
            out[idx] = running.copy().hexdigest()
    return out


def _normalized_prefix_identity(
    earlier_meta: list[Any],
    earlier_parts: list[object],
    trailing_parts: list[tuple[int, Optional[int], object]],
    raw_prefix_count: int,
) -> tuple[str, int]:
    """Return ``(f"m2:{hex}", norm_count)`` for ``trailing_parts[:raw_prefix_count]``.

    Omits directive-only text parts from both the digest and the canonical part
    count (matching ``usage_anchor._parts``) so removing a directive-only block
    leaves persisted identity and offset invariant.
    """
    from .usage_anchor import _add

    running = hashlib.sha256()
    _add(running, earlier_meta)
    for part in earlier_parts:
        norm = _normalize_lead_part(part)
        if norm is not None:
            running.update(b"P")
            running.update(_part_digest(norm))
    norm_count = 0
    for _, _, part in trailing_parts[:raw_prefix_count]:
        norm = _normalize_lead_part(part)
        if norm is not None:
            running.update(b"P")
            running.update(_part_digest(norm))
            norm_count += 1
    if norm_count <= 0:
        return "", 0
    return f"m2:{running.hexdigest()}", norm_count


def _streaming_prefix_digests_dual(
    earlier_meta: list[Any],
    earlier_parts: list[object],
    trailing_parts: list[tuple[int, Optional[int], object]],
    wanted_norm_counts: set[int],
    wanted_raw_counts: set[int],
) -> tuple[dict[int, tuple[str, int]], dict[int, str]]:
    """Compute directive-normalized AND raw streaming digests in ONE O(N) attachment pass.

    - ``out_norm[norm_k] = (digest_hex, raw_end_idx)`` maps each surviving canonical
      normalized part count ``norm_k`` back to the first raw flat end index covering
      that part (including any leading dropped directive-only blocks while never
      swallowing a trailing directive-only tail).
    - ``out_raw[raw_k] = digest_hex`` preserves compatibility with pre-R28 raw
      ``m2:`` and ``182bd345`` streaming rows.
    - Non-text attachments and plain text parts share ONE ``_part_digest()`` call
      between both running hashes so large attachments are hashed at most once.
    """
    from .usage_anchor import _add

    if not wanted_norm_counts and not wanted_raw_counts:
        return {}, {}
    total = len(trailing_parts)
    max_norm = max(wanted_norm_counts, default=0)
    max_raw = max(wanted_raw_counts, default=0)
    running_norm = hashlib.sha256()
    _add(running_norm, earlier_meta)
    running_raw: Optional[hashlib._Hash] = None
    for part in earlier_parts:
        norm = _normalize_lead_part(part)
        if norm is part:
            pd = _part_digest(part)
            running_norm.update(b"P")
            running_norm.update(pd)
            if running_raw is not None:
                running_raw.update(b"P")
                running_raw.update(pd)
        else:
            if running_raw is None:
                running_raw = running_norm.copy()
            running_raw.update(b"P")
            running_raw.update(_part_digest(part))
            if norm is not None:
                running_norm.update(b"P")
                running_norm.update(_part_digest(norm))
    out_norm: dict[int, tuple[str, int]] = {}
    out_raw: dict[int, str] = {}
    norm_count = 0
    for raw_idx, (_, _, part) in enumerate(trailing_parts[:-1], 1):
        if raw_idx > max_raw and norm_count >= max_norm:
            break
        norm = _normalize_lead_part(part)
        norm_advanced = False
        if norm is part:
            pd = _part_digest(part)
            running_norm.update(b"P")
            running_norm.update(pd)
            if running_raw is not None:
                running_raw.update(b"P")
                running_raw.update(pd)
            norm_count += 1
            norm_advanced = True
        else:
            if running_raw is None:
                running_raw = running_norm.copy()
            running_raw.update(b"P")
            running_raw.update(_part_digest(part))
            if norm is not None:
                running_norm.update(b"P")
                running_norm.update(_part_digest(norm))
                norm_count += 1
                norm_advanced = True
        if norm_advanced and norm_count in wanted_norm_counts and raw_idx < total:
            out_norm[norm_count] = (running_norm.copy().hexdigest(), raw_idx)
        if raw_idx in wanted_raw_counts and raw_idx < total:
            out_raw[raw_idx] = (
                running_raw.copy().hexdigest()
                if running_raw is not None
                else running_norm.copy().hexdigest()
            )
    return out_norm, out_raw


def legacy_a893_modality_identity(body: bytes, *, up_to_trailing_part: Optional[int] = None) -> str:
    """Exact ``a893e533`` modality-aware turn digest for upgrade compatibility."""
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


def modality_turn_identity(
    body: bytes,
    *,
    up_to_trailing_part: Optional[int] = None,
    normalize_directives: bool = False,
) -> str:
    """Modality-, order-, and representation-aware user-turn digest via ``usage_anchor._add``.

    Reuses ``usage_anchor``'s iterative canonical content-tree hasher (stripping
    volatile ``cache_control`` keys while preserving exact non-text structures
    and part ordering). Equivalent merged and split consecutive user messages
    produce the exact same ``m2:<sha256>`` digest.
    """
    decomp = _user_parts_decomposition(body)
    if decomp is None:
        return f"m2:{hashlib.sha256(body).hexdigest()}"
    earlier_meta, earlier_parts, trailing_parts, _ = decomp
    target = (
        len(trailing_parts)
        if up_to_trailing_part is None
        else max(0, min(up_to_trailing_part, len(trailing_parts)))
    )
    digest_hex = _streaming_prefix_digests(
        earlier_meta,
        earlier_parts,
        trailing_parts,
        {target},
        normalize_directives=normalize_directives,
    )[target]
    return f"m2:{digest_hex}"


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


def _media_lead_at_message(history: list[Any], msg_idx: int) -> str:
    """Legacy ``media:<hex>`` digest ending at the first non-background block of ``history[msg_idx]``."""
    from .usage_anchor import _prefixes

    if msg_idx < 0 or msg_idx >= len(history):
        return ""
    item = history[msg_idx]
    if not isinstance(item, dict):
        return ""
    content = item.get("content")
    if not isinstance(content, list):
        return ""
    first_idx = next(
        (i for i, b in enumerate(content) if is_non_background_block(b)),
        -1,
    )
    if first_idx < 0:
        return ""
    first = content[first_idx]
    if not isinstance(first, dict) or first.get("type", "text") in ("text", "input_text"):
        return ""
    truncated = [
        *history[:msg_idx],
        {**item, "content": content[: first_idx + 1]},
    ]
    prefs = _prefixes(truncated, set(), skip_background=True)
    count = max(prefs)
    return f"media:{prefs[count].digest.hex()}" if count else ""


def media_lead_turn(body: bytes) -> str:
    """Digest ending at the first non-background block when it is non-text media.

    Inspects the first message of the contiguous trailing user run so equivalent
    merged (``[image, reply]``) and split (``[image] -> [reply]``) requests
    produce the exact same legacy ``media:<hex>`` identity.
    """
    from .usage_anchor import _shape

    try:
        _, _, history = _shape(body)
        trailing = trailing_user_indices(history)
        if not trailing:
            return ""
        return _media_lead_at_message(history, trailing[0])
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


def _flat_prefix_text_turn(body: bytes, up_to_flat_idx: int) -> str:
    """Return text ``approval_turn`` of ``body`` truncated through ``trailing_parts[up_to_flat_idx]``."""
    decomp = _user_parts_decomposition(body)
    if decomp is None:
        return approval_turn(body, 0)
    earlier_meta, earlier_parts, trailing_parts, _ = decomp
    texts = [
        part[1]
        for part in (*earlier_parts, *(p for _, _, p in trailing_parts[: up_to_flat_idx + 1]))
        if isinstance(part, list) and len(part) == 2 and part[0] == "text" and part[1]
    ]
    return hashlib.sha256(json.dumps([earlier_meta, texts]).encode()).hexdigest()


@dataclass(frozen=True)
class _IncomingHoldPrefixes:
    """Precomputed single-pass prefix digests of an incoming request body."""

    field: str
    new: list[Any]
    end_idx: int
    trailing: list[int]
    trailing_parts: list[tuple[int, Optional[int], object]]
    prefixes: dict[int, Any]


def prepare_incoming_hold_prefixes(body: bytes) -> Optional[_IncomingHoldPrefixes]:
    """Parse ``body`` and compute all ``usage_anchor`` prefix digests in ONE pass."""
    from .usage_anchor import _add, _parts, _Prefix, _shape

    try:
        parsed, field, new = _shape(body)
    except ValueError:
        return None
    end_idx = max(
        (
            i
            for i, item in enumerate(new)
            if isinstance(item, str) or (isinstance(item, dict) and item.get("role") == "user")
        ),
        default=-1,
    )
    if end_idx < 0:
        return None
    decomp = _user_parts_from_parsed(parsed, new)
    if decomp is None:
        return None
    _, _, trailing_parts, trailing = decomp
    if not trailing or not trailing_parts:
        return None
    digest = hashlib.sha256()
    prefixes: dict[int, Any] = {}
    for count, (part, item, block) in enumerate(
        _parts(new[: end_idx + 1], skip_background=True), 1
    ):
        _add(digest, part)
        prefixes[count] = _Prefix(digest.digest(), item, block)
    if not prefixes:
        return None
    return _IncomingHoldPrefixes(
        field=field,
        new=new,
        end_idx=end_idx,
        trailing=trailing,
        trailing_parts=trailing_parts,
        prefixes=prefixes,
    )


def hold_prefix_flat_offset(
    body: bytes,
    held_blob: bytes,
    *,
    allow_mid_earlier: bool = False,
    allow_empty_tail: bool = False,
    prepared: Optional[_IncomingHoldPrefixes] = None,
) -> int:
    """Return the flat trailing-user part offset (> 0) where ``held_blob`` prefixes ``body``.

    Unified across both intra-message merged continuations and consecutive
    trailing-user split continuations (using ``usage_anchor._prefixes`` so
    background text and stripped directives match identically). When
    ``allow_mid_earlier`` is True (expired/historical holds), prefixes ending
    mid-message inside an earlier trailing user message are also matched. When
    ``allow_empty_tail`` is True (post-Phase-1 cross-model stripping where a
    directive-only tail was already emptied), prefixes ending right before an
    emptied tail are also accepted.
    """
    from .usage_anchor import _prefixes, _shape

    try:
        _, field, old = _shape(held_blob)
    except ValueError:
        return 0
    end_old = max(
        (
            i
            for i, item in enumerate(old)
            if isinstance(item, str) or (isinstance(item, dict) and item.get("role") == "user")
        ),
        default=-1,
    )
    if end_old < 0:
        return 0
    if prepared is not None:
        if field != prepared.field:
            return 0
        new = prepared.new
        end_new = prepared.end_idx
        trailing = prepared.trailing
        trailing_parts = prepared.trailing_parts
        question = _prefixes(old[: end_old + 1], set(), skip_background=True)
        count = max(question)
        if not count:
            return 0
        found = prepared.prefixes.get(count)
    else:
        try:
            parsed_new, other, new = _shape(body)
        except ValueError:
            return 0
        if field != other:
            return 0
        end_new = max(
            (
                i
                for i, item in enumerate(new)
                if isinstance(item, str) or (isinstance(item, dict) and item.get("role") == "user")
            ),
            default=-1,
        )
        if end_new < 0:
            return 0
        decomp = _user_parts_from_parsed(parsed_new, new)
        if decomp is None:
            return 0
        _, _, trailing_parts, trailing = decomp
        if not trailing or not trailing_parts:
            return 0
        question = _prefixes(old[: end_old + 1], set(), skip_background=True)
        count = max(question)
        if not count:
            return 0
        found = _prefixes(new[: end_new + 1], {count}, skip_background=True).get(count)
    if found is None or found.digest != question[count].digest:
        return 0
    # Determine whether ``found`` stopped cleanly at a merged text reply boundary
    # inside ``end_new`` (matching ``reply_start``), cleanly at the end of an
    # earlier consecutive trailing user message (``found.block == 0``), or (for
    # expired/historical holds) mid-message inside an earlier trailing message.
    from .intent import human_block

    if found.item == end_new and found.block > 0:
        target = new[found.item]
        content = target.get("content") if isinstance(target, dict) else None
        if not isinstance(content, list):
            return 0
        if not human_block(content, found.block) and not (
            allow_empty_tail and len(content) > found.block
        ):
            return 0
        flat_offset = sum(
            1
            for msg_i, blk_i, _ in trailing_parts
            if msg_i < found.item
            or (msg_i == found.item and (blk_i is None or blk_i < found.block))
        )
    elif found.item in trailing and found.item > trailing[0] and found.block == 0:
        flat_offset = sum(1 for msg_i, _, _ in trailing_parts if msg_i < found.item)
    elif allow_mid_earlier and found.item in trailing[:-1] and found.block > 0:
        flat_offset = sum(
            1
            for msg_i, blk_i, _ in trailing_parts
            if msg_i < found.item
            or (msg_i == found.item and (blk_i is None or blk_i < found.block))
        )
    else:
        return 0
    if allow_empty_tail:
        return flat_offset if 0 < flat_offset <= len(trailing_parts) else 0
    return flat_offset if 0 < flat_offset < len(trailing_parts) else 0


def flat_offset_to_local_reply_at(body: bytes, flat_offset: int) -> tuple[int, bool]:
    """Map a flat trailing-user offset (> 0) to ``(local_reply_at, spans_earlier)``.

    - When ``flat_offset`` lands inside the last user message, ``local_reply_at``
      is the exact raw block index in ``trailing[-1]``.
    - When ``flat_offset`` ends strictly before ``trailing[-1]`` (split messages),
      all blocks in ``trailing[-1]`` lie behind the superseded prefix; if
      ``trailing[-1]`` is a multi-block list with 2+ text blocks (e.g.
      ``[detail, [TPK: allow=once] go]`` or ``[yes, [TPK: estimate=on]]``),
      ``local_reply_at`` points at its trailing text block index so directive
      parsing and intent extraction read the actual tail rather than block 0.
    """
    if flat_offset <= 0:
        return 0, False
    decomp = _user_parts_decomposition(body)
    if decomp is None:
        return raw_reply_index(body, flat_offset), False
    _, _, trailing_parts, trailing = decomp
    last_msg = trailing[-1]
    earlier_count = sum(1 for msg_i, _, _ in trailing_parts if msg_i != last_msg)
    spans_earlier = earlier_count > 0
    if flat_offset > earlier_count:
        return raw_reply_index(body, flat_offset - earlier_count), spans_earlier
    last_text_blks = [
        blk_i
        for msg_i, blk_i, part in trailing_parts
        if msg_i == last_msg
        and blk_i is not None
        and isinstance(part, list)
        and part
        and part[0] == "text"
    ]
    if len(last_text_blks) >= 2:
        return last_text_blks[-1], spans_earlier
    return 0, spans_earlier


def trailing_tail_directive(body: bytes) -> Optional[TIPDirective]:
    """Parse any leading ``[TPK: ...]`` directive on the very last trailing user text part."""
    from .directive import parse_directive

    decomp = _user_parts_decomposition(body)
    if decomp is None:
        return None
    _, _, trailing_parts, _ = decomp
    for _, _, part in reversed(trailing_parts):
        if isinstance(part, list) and len(part) == 2 and part[0] == "text":
            d, _ = parse_directive(str(part[1]))
            return d
    return None


def raw_reply_at_to_flat_offset(body: bytes, raw_reply_at: int) -> int:
    """Map an intra-message ``raw_reply_at`` index in the final user message to flat coordinates."""
    if raw_reply_at <= 0:
        return 0
    local_non_bg = non_bg_reply_offset(body, raw_reply_at)
    if local_non_bg <= 0:
        return 0
    decomp = _user_parts_decomposition(body)
    if decomp is None:
        return local_non_bg
    _, _, trailing_parts, trailing = decomp
    last_msg = trailing[-1]
    earlier_count = sum(1 for msg_i, _, _ in trailing_parts if msg_i != last_msg)
    return earlier_count + local_non_bg


def superseded_lead_key(
    body: bytes, raw_reply_at: int, *, flat_offset: int = 0
) -> Optional[tuple[str, int]]:
    """Return ``(modality_prefix_turn, canonical_norm_part_count)`` for any merged or split reply.

    When ``flat_offset > 0`` is known (the exact historical question boundary
    matched against the settled hold), it is used directly instead of reusing
    a local tail-block parsing offset as the question length. Directive-only
    text blocks are excluded from both the digest and the persisted offset
    (matching ``usage_anchor._parts()``).
    """
    decomp = _user_parts_decomposition(body)
    if flat_offset > 0:
        if decomp is None:
            return None
        earlier_meta, earlier_parts, trailing_parts, _ = decomp
        if flat_offset >= len(trailing_parts):
            return None
        lead_turn, norm_count = _normalized_prefix_identity(
            earlier_meta, earlier_parts, trailing_parts, flat_offset
        )
        return (lead_turn, norm_count) if (lead_turn and norm_count > 0) else None
    if raw_reply_at <= 0:
        if decomp is None:
            return None
        earlier_meta, earlier_parts, trailing_parts, trailing = decomp
        if len(trailing) < 2:
            return None
        last_msg = trailing[-1]
        prefix_count = sum(1 for msg_i, _, _ in trailing_parts if msg_i != last_msg)
        if prefix_count <= 0:
            return None
        lead_turn, norm_count = _normalized_prefix_identity(
            earlier_meta, earlier_parts, trailing_parts, prefix_count
        )
        return (lead_turn, norm_count) if (lead_turn and norm_count > 0) else None
    offset = non_bg_reply_offset(body, raw_reply_at)
    if offset <= 0:
        return None
    if decomp is None:
        lead_turn = media_lead_turn(body) or approval_turn(body, 0)
        return (lead_turn, offset) if lead_turn else None
    earlier_meta, earlier_parts, trailing_parts, trailing = decomp
    last_msg = trailing[-1]
    earlier_trailing_count = sum(1 for msg_i, _, _ in trailing_parts if msg_i != last_msg)
    prefix_count = earlier_trailing_count + offset
    lead_turn, norm_count = _normalized_prefix_identity(
        earlier_meta, earlier_parts, trailing_parts, prefix_count
    )
    return (lead_turn, norm_count) if (lead_turn and norm_count > 0) else None


def _parse_superseded_entries(entries: frozenset[str]) -> dict[int, set[str]]:
    """Index ``superseded_lead:<lead_turn>:<offset>`` rows by integer offset."""
    by_offset: dict[int, set[str]] = {}
    prefix = "superseded_lead:"
    for raw in entries:
        if not raw.startswith(prefix):
            continue
        rest = raw[len(prefix) :]
        sep = rest.rfind(":")
        if sep <= 0:
            continue
        lead_turn = rest[:sep]
        try:
            offset = int(rest[sep + 1 :])
        except ValueError:
            continue
        if offset > 0 and lead_turn:
            by_offset.setdefault(offset, set()).add(lead_turn)
    return by_offset


def resolve_superseded_flat_offset(
    approvals: ContextApprovals,
    session_id: str,
    headers: dict[str, str],
    identity_body: bytes,
    subagent: str,
    *,
    store: Any = None,
    exclude_pending_id: str = "",
) -> int:
    """Return the largest persisted flat trailing-user offset (> 0) matching ``identity_body``.

    Filters candidate offsets against persisted rows BEFORE computing any hash,
    evaluates all modern/legacy passes in strictly O(N) linear time with
    single-pass attachment hashing, and falls back to retained settled hold
    blobs for pre-R28 raw ``m2:`` rows when directives were omitted on retry.
    """
    if not session_id or subagent:
        return 0
    entries = approvals.superseded_lead_entries(scope_key(session_id, "", headers))
    if not entries:
        return 0
    from .usage_anchor import _add, _parts, _shape

    try:
        parsed, _, history = _shape(identity_body)
    except ValueError:
        return 0
    decomp = _user_parts_from_parsed(parsed, history)
    if decomp is None:
        return 0
    earlier_meta, earlier_parts, trailing_parts, trailing = decomp
    total = len(trailing_parts)
    if total <= 1:
        return 0
    by_offset = _parse_superseded_entries(entries)
    if not by_offset:
        return 0

    stream_offsets: set[int] = set()
    media_leads_to_offsets: dict[str, list[int]] = {}
    hex_leads_to_offsets: dict[str, list[int]] = {}
    has_m2_entries = False
    for offset, leads in by_offset.items():
        for lead in leads:
            if lead.startswith("m2:"):
                has_m2_entries = True
                if 0 < offset < total:
                    stream_offsets.add(offset)
            elif lead.startswith("media:"):
                media_leads_to_offsets.setdefault(lead, []).append(offset)
            elif _is_bare_sha256_hex(lead):
                if 0 < offset < total:
                    stream_offsets.add(offset)
                hex_leads_to_offsets.setdefault(lead, []).append(offset)

    best_k = 0

    # 1) Modern directive-normalized ``m2:``, pre-R28 raw ``m2:``, and
    #    ``182bd345`` streaming rows (strictly O(N), skipped if no stream rows).
    if stream_offsets:
        norm_matches, raw_matches = _streaming_prefix_digests_dual(
            earlier_meta, earlier_parts, trailing_parts, stream_offsets, stream_offsets
        )
        for k, (h_norm, raw_end) in norm_matches.items():
            if raw_end > best_k:
                leads = by_offset[k]
                if f"m2:{h_norm}" in leads or h_norm in leads:
                    best_k = raw_end
        for k, h_raw in raw_matches.items():
            if k > best_k:
                leads = by_offset[k]
                if f"m2:{h_raw}" in leads or h_raw in leads:
                    best_k = k
        if best_k >= total - 1:
            return best_k

    # 1b) Upgrade recovery for pre-R28 raw ``m2:`` rows whose leading directive
    #     was omitted on retry: match retained settled/discarded hold blobs
    #     (read-only, zero DB writes).
    if has_m2_entries and store is not None and best_k < total - 1:
        hist = store.find_historical_hold_reply(
            session_id,
            headers,
            identity_body,
            statuses=("discarded", "consumed"),
            exclude_pending_id=exclude_pending_id,
        )
        if hist > best_k:
            best_k = hist
            if best_k >= total - 1:
                return best_k

    # 2) Representation-independent legacy ``d49e1636`` ``media:<hex>`` rows:
    #    ONE single-pass streaming walk of ``usage_anchor._parts`` so every
    #    attachment is hashed at most once regardless of message count or
    #    preface regrouping (matches [Preface]->[A]->[yes] and [Preface, A]->[yes]).
    if media_leads_to_offsets and best_k < total - 1:
        end_to_flat: dict[tuple[int, int], int] = {}
        for flat_idx, (msg_i, blk_i, part) in enumerate(trailing_parts):
            if isinstance(part, list) and part and part[0] == "text":
                continue
            if blk_i is None:
                done = (msg_i + 1, 0)
            else:
                content = history[msg_i].get("content")
                clen = len(content) if isinstance(content, list) else 0
                done = (msg_i, blk_i + 1) if blk_i + 1 < clen else (msg_i + 1, 0)
            end_to_flat[done] = flat_idx
        if end_to_flat:
            media_digest = hashlib.sha256()
            for part, done_item, done_block in _parts(
                history[: trailing[-1] + 1], skip_background=True
            ):
                _add(media_digest, part)
                flat_idx = end_to_flat.get((done_item, done_block))
                if flat_idx is not None:
                    offsets = media_leads_to_offsets.get(f"media:{media_digest.copy().hexdigest()}")
                    if offsets:
                        for local_k in offsets:
                            flat_k = flat_idx + local_k
                            if best_k < flat_k < total:
                                best_k = flat_k
            if best_k >= total - 1:
                return best_k

    # 3) Representation-independent legacy ``d49e1636`` text-only rows:
    #    ONE incremental SHA-256 pass matching ``json.dumps([earlier_meta, texts])``
    #    byte-for-byte with zero attachment hashing and zero O(N^2) serialization.
    if not hex_leads_to_offsets:
        return best_k
    running_txt = hashlib.sha256()
    running_txt.update(b"[" + json.dumps(earlier_meta).encode() + b", [")
    has_any_text = False
    for part in earlier_parts:
        if isinstance(part, list) and len(part) == 2 and part[0] == "text" and part[1]:
            if has_any_text:
                running_txt.update(b", ")
            running_txt.update(json.dumps(part[1]).encode())
            has_any_text = True
    for flat_idx, (_, _, part) in enumerate(trailing_parts[:-1]):
        if isinstance(part, list) and len(part) == 2 and part[0] == "text" and part[1]:
            if has_any_text:
                running_txt.update(b", ")
            running_txt.update(json.dumps(part[1]).encode())
            has_any_text = True
            snap = running_txt.copy()
            snap.update(b"]]")
            offsets = hex_leads_to_offsets.get(snap.hexdigest())
            if offsets:
                for local_k in offsets:
                    flat_k = flat_idx + local_k
                    if best_k < flat_k < total:
                        best_k = flat_k
    if best_k >= total - 1:
        return best_k

    # 4) Legacy ``a893e533`` bare modality rows strictly above ``best_k``:
    #    serialize each part via ``usage_anchor._add`` once and check offsets
    #    lazily in descending order, stopping on the first (largest) match.
    hex_higher = sorted(
        (
            k
            for k in stream_offsets
            if k > best_k and any(_is_bare_sha256_hex(lead) for lead in by_offset[k])
        ),
        reverse=True,
    )
    if not hex_higher:
        return best_k
    max_k = hex_higher[0]
    meta_buf = _BytesHashBuffer()
    _add(meta_buf, earlier_meta)
    meta_bytes = meta_buf.to_bytes()
    earlier_buf = _BytesHashBuffer()
    for part in earlier_parts:
        _add(earlier_buf, part)
    earlier_bytes = earlier_buf.to_bytes()
    trailing_blobs: list[bytes] = []
    for _, _, part in trailing_parts[:max_k]:
        pbuf = _BytesHashBuffer()
        _add(pbuf, part)
        trailing_blobs.append(pbuf.to_bytes())
    earlier_len = len(earlier_parts)
    for k in hex_higher:
        digest = hashlib.sha256()
        digest.update(b"l2:")
        digest.update(meta_bytes)
        digest.update(f"l{earlier_len + k}:".encode())
        digest.update(earlier_bytes)
        for blob in trailing_blobs[:k]:
            digest.update(blob)
        if digest.hexdigest() in by_offset[k]:
            return k
    return best_k


def resolve_saved_superseded_offset(
    approvals: ContextApprovals,
    session_id: str,
    headers: dict[str, str],
    identity_body: bytes,
    subagent: str,
) -> int:
    """Return the largest persisted intra-message non-background offset (> 0) that fits ``identity_body``."""
    flat = resolve_superseded_flat_offset(approvals, session_id, headers, identity_body, subagent)
    if flat <= 0:
        return 0
    decomp = _user_parts_decomposition(identity_body)
    if decomp is None:
        return 0
    _, _, trailing_parts, trailing = decomp
    last_msg = trailing[-1]
    earlier_count = sum(1 for msg_i, _, _ in trailing_parts if msg_i != last_msg)
    if flat > earlier_count:
        offset = flat - earlier_count
        return offset if raw_reply_index(identity_body, offset) > 0 else 0
    return 0


def resolve_split_superseded(
    approvals: ContextApprovals,
    session_id: str,
    headers: dict[str, str],
    identity_body: bytes,
    subagent: str,
) -> int:
    """Return the count of superseded earlier consecutive trailing user messages (> 0), else 0."""
    flat = resolve_superseded_flat_offset(approvals, session_id, headers, identity_body, subagent)
    if flat <= 0:
        return 0
    decomp = _user_parts_decomposition(identity_body)
    if decomp is None:
        return 0
    _, _, _, trailing = decomp
    return len(trailing) - 1 if len(trailing) >= 2 else 0


def _has_emptied_tail(history: list[Any], trailing: list[int]) -> bool:
    """True when the trailing user message has an emptied text block at the tail
    or has an emptied text block with no remaining human text (e.g. Phase-1
    stripped a bare ``[TPK: estimate=on]`` before or after a sibling media block).
    """
    from .intent import human_text

    if not trailing:
        return False
    content = history[trailing[-1]].get("content")
    if isinstance(content, str):
        return not human_text(content)
    if isinstance(content, list) and content:
        last_text_human: Optional[bool] = None
        has_empty_text = False
        has_nonempty_text = False
        for blk in content:
            if isinstance(blk, str):
                raw_text = blk
            elif (
                isinstance(blk, dict)
                and blk.get("type", "text") in ("text", "input_text", "output_text")
                and not (blk.keys() - {"type", "text", "cache_control"})
            ):
                raw_text = str(blk.get("text") or "")
            else:
                continue
            if not raw_text.strip():
                has_empty_text = True
                last_text_human = False
            elif human_text(raw_text):
                has_nonempty_text = True
                last_text_human = True
            # Non-empty background-only blocks (e.g. <system-reminder>) are ignored.
        return has_empty_text and (last_text_human is False or not has_nonempty_text)
    return False


def _strip_trailing_history_with_flat(
    body: bytes,
    flat_offset: int,
    *,
    tail_flat_idx: Optional[int] = None,
    allow_empty_tail: bool = False,
) -> tuple[Optional[bytes], tuple[tuple[int, int, TIPDirective], ...]]:
    """Strip leading ``[TPK: ...]`` directives from all trailing user parts strictly before the tail.

    Returns ``(modified_body_or_none, tuple_of_(flat_idx, slot_key, directive))``.
    Operates uniformly across all consecutive trailing user messages (both earlier
    user messages and earlier blocks of the final user message).
    """
    if flat_offset <= 0 or not body:
        return None, ()
    try:
        from ._gemini import guard_view
        from .directive import parse_directive
        from .usage_anchor import _shape

        parsed_view, _, orig_history = _shape(body)
        decomp = _user_parts_from_parsed(parsed_view, orig_history)
        if decomp is None:
            return None, ()
        _, _, trailing_parts, trailing = decomp
        if flat_offset > len(trailing_parts) or (
            not allow_empty_tail and flat_offset >= len(trailing_parts)
        ):
            return None, ()
        if tail_flat_idx is not None:
            limit = min(tail_flat_idx, len(trailing_parts))
        elif flat_offset == len(trailing_parts) or (
            allow_empty_tail and _has_emptied_tail(orig_history, trailing)
        ):
            limit = len(trailing_parts)
        else:
            last_text = max(
                (
                    i
                    for i in range(flat_offset, len(trailing_parts))
                    if isinstance(trailing_parts[i][2], list)
                    and trailing_parts[i][2]
                    and trailing_parts[i][2][0] == "text"
                ),
                default=-1,
            )
            limit = last_text if last_text >= flat_offset else flat_offset
        if limit <= 0:
            return None, ()
        last_msg = trailing[-1]
        targets: list[tuple[int, int, Optional[int]]] = []
        for flat_idx in range(limit):
            msg_i, blk_i, part = trailing_parts[flat_idx]
            if isinstance(part, list) and len(part) == 2 and part[0] == "text":
                d, _ = parse_directive(str(part[1]))
                if d is not None:
                    targets.append((flat_idx, msg_i, blk_i))
        if not targets:
            return None, ()

        own = json.loads(body.decode("utf-8", errors="replace"))
        own_view = guard_view(own)
        history: Optional[list[Any]] = None
        for field_name in ("messages", "input"):
            cand = own_view.get(field_name)
            if isinstance(cand, list):
                history = cand
                break
        if history is None:
            return None, ()
        removed: list[tuple[int, int, TIPDirective]] = []
        for flat_idx, msg_i, blk_i in targets:
            msg = history[msg_i]
            if blk_i is None:
                d, rest = parse_directive(str(msg.get("content") or ""))
                if d is not None:
                    msg["content"] = rest
                    slot_key = 0 if msg_i == last_msg else -(10 + flat_idx)
                    removed.append((flat_idx, slot_key, replace(d)))
            else:
                blk = msg["content"][blk_i]
                d, rest = parse_directive(str(blk.get("text") or ""))
                if d is not None:
                    blk["text"] = rest
                    slot_key = blk_i if msg_i == last_msg else -(10 + flat_idx)
                    removed.append((flat_idx, slot_key, replace(d)))
        if removed:
            return json.dumps(own).encode("utf-8"), tuple(removed)
    except Exception:
        pass
    return None, ()


def strip_trailing_history(
    body: bytes,
    flat_offset: int,
    *,
    tail_flat_idx: Optional[int] = None,
    allow_empty_tail: bool = False,
) -> tuple[Optional[bytes], tuple[tuple[int, TIPDirective], ...]]:
    """Strip all historical ``[TPK: ...]`` directives before the tail across consecutive user turns."""
    cleaned, entries = _strip_trailing_history_with_flat(
        body, flat_offset, tail_flat_idx=tail_flat_idx, allow_empty_tail=allow_empty_tail
    )
    return cleaned, tuple((slot_key, directive) for _, slot_key, directive in entries)


def extract_trailing_unspent_ceilings(
    approvals: ContextApprovals,
    approval_key: str,
    session_id: str,
    subagent: str,
    id_body: bytes,
    flat_offset: int,
) -> Optional[TIPDirective]:
    """Preserve all unspent spending ceilings (and lead estimate-only intent) from historical parts."""
    _, entries = _strip_trailing_history_with_flat(id_body, flat_offset)
    if not entries:
        return None
    merged: Optional[TIPDirective] = None
    for flat_idx, _, directive in entries:
        constraint = (
            non_approving_constraints(directive)
            if (flat_idx < flat_offset and directive.estimate_only and not directive.cancel)
            else non_approving_ceilings(directive)
        )
        if constraint is None:
            continue
        bturn = (
            (subagent + _flat_prefix_text_turn(id_body, flat_idx))
            if session_id
            else (subagent + approval_fingerprint(id_body))
        )
        if approvals.reply_used(approval_key, bturn):
            continue
        merged = merge_constraints(merged, constraint)
    return merged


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
    *,
    legacy_answer_pair: Optional[tuple[str, str]] = None,
    legacy_pairs_fn: Any = None,
) -> bool:
    """True if ``answer_pair`` (or any pre-m2 legacy ownership pair) settled another hold."""
    if approvals.answered_another(approval_key, answer_pair) or (
        bool(session_scope_key) and approvals.answered_another(session_scope_key, answer_pair)
    ):
        return True
    if legacy_answer_pair is not None and legacy_answer_pair != answer_pair:
        if approvals.answered_another(approval_key, legacy_answer_pair) or (
            bool(session_scope_key)
            and approvals.answered_another(session_scope_key, legacy_answer_pair)
        ):
            return True
    if legacy_pairs_fn is not None and approvals.has_legacy_reply(approval_key, session_scope_key):
        for pair in legacy_pairs_fn():
            if pair == answer_pair:
                continue
            if approvals.answered_another(approval_key, pair) or (
                bool(session_scope_key) and approvals.answered_another(session_scope_key, pair)
            ):
                return True
    return False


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
