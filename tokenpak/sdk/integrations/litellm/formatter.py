"""TokenPak → LiteLLM message formatter.

Converts a TokenPak (BlockRegistry or list of Block objects) into a
standard ``messages`` list suitable for ``litellm.completion()``.

The compiled pack is inserted as a ``system`` message containing the
TOKPAK wire format, followed by any existing user messages.
"""

from __future__ import annotations

import math
import sys
from collections.abc import Mapping
from fractions import Fraction
from numbers import Integral, Rational, Real
from typing import Any, Dict, List, Optional

# Lazy-import to avoid hard dependency on tokenpak internals at module load time.

# Compaction strategies that ``blocks_to_messages`` implements.
_COMPACTION_STRATEGIES = ("none", "balanced", "aggressive")

# The largest budget, and the largest total of block token counts, that a
# request may give. ``blocks_to_messages`` mixes these counts with fractional
# ones in float arithmetic, which raises OverflowError for an integer above
# the largest float.
_MAX_TOKEN_COUNT = sys.float_info.max
_TOKENS_SHAPE = "a non-negative number of tokens, or null to estimate it"
_TOKEN_TOTAL_SHAPE = (
    f"{_TOKENS_SHAPE}; the counts of all blocks must add up to at most {_MAX_TOKEN_COUNT!r}"
)


class _InvalidField(ValueError):
    """A request field has the wrong type or value.

    The message names the field and the expected shape. It never includes
    the value that was sent.
    """

    def __init__(self, field: str, expected: str) -> None:
        self.field = field
        self.expected = expected
        super().__init__(f"Invalid field '{field}': expected {expected}.")


class _InvalidRegistry(_InvalidField, TypeError):
    """A registry cannot be read as a pack."""


def _is_finite_number(value: Any) -> bool:
    """True for a real number that converts to a finite float.

    Booleans are not numbers here. Integers too large for a float are
    rejected because the formatter converts these values with ``float()``.
    """
    kind = type(value)
    # Plain int and float skip the slower abstract ``Real`` check.
    if kind is not int and kind is not float:
        if isinstance(value, bool) or not isinstance(value, Real):
            return False
    try:
        return math.isfinite(float(value))
    except OverflowError:
        return False


def _validate_pack_blocks(pack_dict: Dict[str, Any], field: str = "tokenpak") -> None:
    """Check the ``blocks`` of a raw wire-format pack before compiling it.

    Checks the fields that ``_dict_to_blocks`` and the wire format read:
    ``blocks`` must be a list of objects (it may be empty), ``content`` a
    UTF-8 string like the effective reference, type and optional slice ID.
    Tokens are non-negative finite reals, with missing, null or zero asking
    for an estimate. The exact sum of effective counts must fit the ceiling.
    Quality is a finite real number.

    Raises:
        _InvalidField: naming the first invalid field.
    """
    if "blocks" not in pack_dict:
        return
    blocks = pack_dict["blocks"]
    if not isinstance(blocks, (list, tuple)):
        raise _InvalidField(f"{field}.blocks", "a list of block objects")
    total = 0
    for index, block in enumerate(blocks):
        block_field = f"{field}.blocks[{index}]"
        if not isinstance(block, dict):
            raise _InvalidField(block_field, "an object with a 'content' string")
        content = block.get("content", "")
        ref_key = "ref" if "ref" in block else "path"
        _validate_text(f"{block_field}.content", content)
        _validate_text(f"{block_field}.{ref_key}", block.get(ref_key, "unknown"))
        _validate_text(f"{block_field}.type", block.get("type", "text"))
        _validate_text(f"{block_field}.slice_id", block.get("slice_id"), nullable=True)
        tokens = block.get("tokens")
        if tokens is not None and not (_is_finite_number(tokens) and tokens >= 0):
            raise _InvalidField(f"{block_field}.tokens", _TOKENS_SHAPE)
        count = _python_token_count(tokens) if tokens else _estimate_tokens(content)
        total = _add_token_count(total, count, f"{block_field}.tokens")
        if "quality" in block and not _is_finite_number(block["quality"]):
            raise _InvalidField(f"{block_field}.quality", "a finite number such as 0.9")


def _validate_text(field: str, value: Any, *, nullable: bool = False) -> None:
    if nullable and value is None:
        return
    if not isinstance(value, str):
        raise _InvalidField(field, "a string or null" if nullable else "a string")
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        raise _InvalidField(field, "a UTF-8 encodable string") from None


def _add_token_count(total: int | Fraction, count: Any, field: str) -> int | Fraction:
    # Python floats contribute their exact binary value to the cumulative limit.
    total += Fraction(count) if isinstance(count, float) else count
    if total > _MAX_TOKEN_COUNT:
        raise _InvalidField(field, _TOKEN_TOTAL_SHAPE)
    return total


def _python_token_count(value: Real) -> Real:
    """Keep scalar arithmetic in Python without rounding fractional counts."""
    if type(value) in (int, float, Fraction):
        return value
    if isinstance(value, Integral):
        return int(value)
    ratio = getattr(value, "as_integer_ratio", None)
    if callable(ratio):
        return Fraction(*ratio())
    return Fraction(value) if isinstance(value, Rational) else float(value)


def _estimate_tokens(text: str) -> int:
    """Rough token estimate: ~4 chars per token."""
    return max(1, len(text) // 4)


def _whole_tokens(tokens: Any) -> int:
    """Round a remaining token budget down to a whole number of tokens.

    Block token counts may be fractional, so the budget left after earlier
    blocks may be too. Slices and engine targets need an integer, and
    rounding down keeps the truncated block inside the budget. A whole
    count is returned unchanged.
    """
    return math.floor(tokens)


def _read_object_blocks(blocks: List[Any], *, raw_pack: bool = False) -> List[Dict[str, Any]]:
    """Read every block before compaction can skip any of them.

    Legacy block-like objects may expose content instead of compressed_content.
    Missing, null or zero compressed_tokens asks for a token estimate.
    Object blocks accept UTF-8 text, finite real quality scores, and finite
    non-negative real token counts whose total fits in a float. The file type
    is free-form text. A missing, null or empty slice ID requests generation.
    Raw packs retain their separate wire-format validation and fallback rules.
    """
    result = []
    total = 0
    for index, block in enumerate(blocks):
        field = f"tokenpak[{index}]"
        if not (hasattr(block, "compressed_content") or hasattr(block, "content")):
            raise _InvalidField(field, "a Block object with compressed_content or content")
        compressed = getattr(block, "compressed_content", None)
        if compressed is None:
            compressed = ""
        content = getattr(block, "content", "")
        ref = getattr(block, "path", "unknown")
        file_type = getattr(block, "file_type", "text")
        slice_id = getattr(block, "slice_id", None)
        if slice_id is None:
            slice_id = ""

        if not raw_pack:
            for name, value in (
                ("compressed_content", compressed),
                ("content", content),
                ("path", ref),
                ("file_type", file_type),
                ("slice_id", slice_id),
            ):
                _validate_text(f"{field}.{name}", value, nullable=name == "compressed_content")
        raw = compressed or content

        tokens = getattr(block, "compressed_tokens", None)
        if not raw_pack and tokens is not None and not (_is_finite_number(tokens) and tokens >= 0):
            raise _InvalidField(f"{field}.compressed_tokens", _TOKENS_SHAPE)
        tokens = tokens or _estimate_tokens(raw)
        if isinstance(tokens, Real):
            tokens = _python_token_count(tokens)

        quality = getattr(block, "quality_score", 1.0)
        if not raw_pack:
            total = _add_token_count(total, tokens, f"{field}.compressed_tokens")
            if not _is_finite_number(quality):
                raise _InvalidField(f"{field}.quality_score", "a finite number such as 0.9")

        result.append(
            {
                "ref": ref,
                "type": file_type,
                "quality": quality,
                "tokens": tokens,
                "content": raw,
                "slice_id": slice_id,
                "priority": getattr(block, "priority", "medium"),
            }
        )
    return result


def blocks_to_messages(
    blocks: List[Any],
    budget: int = 8000,
    compaction: str = "balanced",
    existing_messages: Optional[List[Dict]] = None,
    *,
    strict: bool = False,
) -> List[Dict[str, str]]:
    """Convert a list of ``Block`` objects into LiteLLM ``messages``.

    Args:
        blocks: List of ``tokenpak.core.registry.Block`` objects.
        budget: Maximum token budget for the compiled pack.
        compaction: Compaction strategy — ``"none"``, ``"balanced"``, or
            ``"aggressive"``.
        existing_messages: Existing turns. Legacy mode replaces system messages.
        strict: Preserve system instructions and fit whole blocks to the rendered
            message text limit. Provider framing and tool schemas are separate.

    Returns:
        A ``messages`` list with the compiled TokenPak as the first
        ``system`` message, followed by ``existing_messages``.
    """
    return _wire_to_messages(
        _read_object_blocks(blocks), budget, compaction, existing_messages, strict=strict
    )


def _strict_messages(
    blocks: List[Dict[str, Any]],
    budget: int,
    compaction: str,
    existing: Optional[List[Dict]],
) -> List[Dict[str, str]]:
    """Fit complete source files without cutting code or dropping the current turn."""
    from tokenpak.compression.wire import pack as wire_pack
    from tokenpak.core.tokens import count_tokens

    from .parser import _exact_budget

    limit = _exact_budget(budget, "budget")
    if compaction not in _COMPACTION_STRATEGIES:
        raise _InvalidField("compaction", "none, balanced or aggressive")
    instructions: list[str] = []
    turns: List[Dict[str, str]] = []
    for i, msg in enumerate(existing or []):
        if not isinstance(msg, dict):
            raise _InvalidField(f"messages[{i}]", "a message object")
        _validate_text(f"messages[{i}].role", msg.get("role"))
        _validate_text(f"messages[{i}].content", msg.get("content"))
        if msg["role"] == "system":
            instructions.append(msg["content"])
        else:
            turns.append(msg)
    limit -= sum(count_tokens(m["content"]) for m in turns)

    # Keep instructions first, followed by the declared priority tiers.
    tiers: dict[str, list[dict[str, Any]]] = {
        name: [] for name in ("critical", "high", "medium", "low", "internal")
    }
    for i, block in enumerate(blocks):
        tier = block["priority"]
        if not isinstance(tier, str) or tier not in tiers:
            raise _InvalidField(f"blocks[{i}].priority", "a supported priority")
        if block["type"].lower() in ("instructions", "system"):
            tier = "critical"
        tiers[tier].append({**block, "tokens": count_tokens(block["content"])})
    ordered = [block for group in tiers.values() for block in group]
    required = len(ordered) if compaction == "none" else len(tiers["critical"])

    def render(n: int) -> str:
        wire = wire_pack(ordered[:n], budget, preserve_whitespace=True)
        return "\n\n".join([*instructions, wire])

    # Verify the protected prefix, then search complete block boundaries.
    # The size of the actual rendered header changes with the selected count.
    system = render(required)
    if count_tokens(system) > limit:
        raise _InvalidField("budget", "enough space for required text, turns and wire headers")
    lo, hi = required, len(ordered)
    while lo < hi:
        mid = (lo + hi + 1) // 2
        candidate = render(mid)
        if count_tokens(candidate) <= limit:
            lo, system = mid, candidate
        else:
            hi = mid - 1
    return [{"role": "system", "content": system}, *turns]


def _wire_to_messages(
    blocks: List[Dict[str, Any]],
    budget: int,
    compaction: str,
    existing_messages: Optional[List[Dict]],
    *,
    strict: bool = False,
) -> List[Dict[str, str]]:
    if not isinstance(strict, bool):
        raise _InvalidField("strict", "a boolean")
    if strict:
        return _strict_messages(blocks, budget, compaction, existing_messages)

    from tokenpak.compression.wire import pack as wire_pack

    # Apply compaction if requested and content exceeds budget
    wire_blocks = []
    total_tokens = 0

    for block in blocks:
        if compaction != "none" and total_tokens >= budget:
            break
        raw = block["content"]
        tokens = block["tokens"]

        if compaction != "none" and total_tokens + tokens > budget:
            if compaction == "aggressive":
                # Hard-truncate to fit budget
                remaining = max(0, budget - total_tokens)
                if remaining < 50:
                    break
                approx_chars = _whole_tokens(remaining) * 4
                raw = (raw or "")[:approx_chars] + "\n…[truncated]"
                tokens = _estimate_tokens(raw)
            elif compaction == "balanced":
                # Try engine compaction first
                try:
                    from tokenpak.compression.engines import get_engine
                    from tokenpak.compression.engines.base import CompactionHints

                    engine = get_engine("heuristic")
                    remaining = max(50, budget - total_tokens)
                    hints = CompactionHints(
                        target_tokens=_whole_tokens(remaining), aggressive=False
                    )
                    raw = engine.compact(raw, hints)
                    tokens = _estimate_tokens(raw)
                except Exception:
                    # Fallback: plain truncate
                    remaining = max(0, budget - total_tokens)
                    if remaining < 50:
                        break
                    raw = (raw or "")[: _whole_tokens(remaining) * 4] + "\n…"
                    tokens = _estimate_tokens(raw)

        wire_blocks.append({**block, "tokens": tokens, "content": raw})
        total_tokens += tokens

    system_content = wire_pack(wire_blocks, budget)

    messages: List[Dict[str, str]] = [{"role": "system", "content": system_content}]
    if existing_messages:
        # Skip any existing system message — we've replaced it
        for msg in existing_messages:
            if msg.get("role") != "system":
                messages.append(msg)

    return messages


def compile_pack(
    pack: Any,
    budget: int = 8000,
    compaction: str = "balanced",
    existing_messages: Optional[List[Dict]] = None,
    *,
    strict: bool = False,
) -> List[Dict[str, str]]:
    """Compile a TokenPak (BlockRegistry, list of Blocks, or dict) → messages.

    Accepts:
    - ``tokenpak.core.registry.BlockRegistry`` instance, or another object
      with an ``all_blocks()`` or ``list_blocks()`` method. ``all_blocks()``
      is read when it is callable, otherwise ``list_blocks()``. The reader
      returns an iterable of block objects, which may be empty. An object
      with neither method compiles as an empty pack.
    - ``list`` of ``tokenpak.core.registry.Block`` objects
    - Raw ``dict`` in the form ``{"version": "1.0", "blocks": [...]}``

    With strict=True the cap applies to rendered text, including the wire
    envelope and existing text turns. Keep instructions and critical blocks
    intact, or fail before sending. Both reduction modes retain whole blocks
    by priority. With compaction="none", all blocks must fit.
    """
    return _wire_to_messages(_read_pack(pack), budget, compaction, existing_messages, strict=strict)


def _read_pack(pack: Any) -> List[Dict[str, Any]]:
    """Normalize an in-memory or registry pack exactly once per call."""
    if isinstance(pack, dict):
        _validate_pack_blocks(pack)
        return _read_object_blocks(_dict_to_blocks(pack), raw_pack=True)
    return _read_object_blocks(_snapshot_blocks(pack))


def _snapshot_blocks(pack: Any) -> List[Any]:
    """Read each registry once even when both compilation and reporting need it."""
    if isinstance(pack, list):
        return pack
    try:
        reader = _registry_reader(pack)
        entries = reader() if reader is not None else []
        if isinstance(entries, (str, bytes, bytearray, Mapping)):
            raise TypeError("Expected a collection of block objects")
        return list(entries)
    except Exception as exc:
        raise _InvalidRegistry(
            "tokenpak",
            "a registry whose all_blocks() or list_blocks() returns iterable blocks "
            "(Cannot compile TokenPak from this registry)",
        ) from exc


def _registry_reader(pack: Any) -> Any:
    """Return the method that lists a registry's blocks, or ``None``.

    ``all_blocks()`` is preferred. ``tokenpak.core.registry.BlockRegistry``
    has ``list_blocks()`` instead. An ``all_blocks`` that is not callable is
    returned when there is no callable ``list_blocks``, so calling it raises
    ``TypeError`` as it did before.
    """
    if callable(getattr(pack, "all_blocks", None)):
        return pack.all_blocks
    if callable(getattr(pack, "list_blocks", None)):
        return pack.list_blocks
    if hasattr(pack, "all_blocks"):
        return pack.all_blocks
    return None


def _dict_to_blocks(pack_dict: Dict) -> List[Any]:
    """Convert a raw dict (e.g. from JSON) to pseudo-Block objects."""
    from types import SimpleNamespace

    raw_blocks = pack_dict.get("blocks", [])
    result = []
    for b in raw_blocks:
        content = b.get("content", "")
        ns = SimpleNamespace(
            path=b.get("ref", b.get("path", "unknown")),
            compressed_content=content,
            content=content,
            file_type=b.get("type", "text"),
            quality_score=float(b.get("quality", 1.0)),
            compressed_tokens=b.get("tokens") or _estimate_tokens(content),
            slice_id=b.get("slice_id", ""),
            priority=b.get("priority", "medium"),
        )
        result.append(ns)
    return result
