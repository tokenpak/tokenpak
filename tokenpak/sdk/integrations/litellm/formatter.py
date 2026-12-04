"""TokenPak → LiteLLM message formatter.

Converts a TokenPak (BlockRegistry or list of Block objects) into a
standard ``messages`` list suitable for ``litellm.completion()``.

The compiled pack is inserted as a ``system`` message containing the
TOKPAK wire format, followed by any existing user messages.
"""

from __future__ import annotations

import math
import sys
from numbers import Real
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
    string, ``tokens`` a non-negative number (missing, null or 0 means
    "estimate it") and ``quality`` a finite number. The ``tokens`` of all
    blocks must add up to at most ``_MAX_TOKEN_COUNT``; the block whose count
    passes it is reported. Other block keys are passed through as before.

    Raises:
        _InvalidField: naming the first invalid field.
    """
    if "blocks" not in pack_dict:
        return
    blocks = pack_dict["blocks"]
    if not isinstance(blocks, (list, tuple)):
        raise _InvalidField(f"{field}.blocks", "a list of block objects")
    # The total stays at or below _MAX_TOKEN_COUNT, and each count converts
    # to a finite float, so adding the next count never raises.
    total: Any = 0
    for index, block in enumerate(blocks):
        if not isinstance(block, dict):
            raise _InvalidField(f"{field}.blocks[{index}]", "an object with a 'content' string")
        if "content" in block and not isinstance(block["content"], str):
            raise _InvalidField(f"{field}.blocks[{index}].content", "a string")
        tokens = block.get("tokens")
        if tokens is not None and not (_is_finite_number(tokens) and tokens >= 0):
            raise _InvalidField(f"{field}.blocks[{index}].tokens", _TOKENS_SHAPE)
        if tokens:
            total += tokens
            if total > _MAX_TOKEN_COUNT:
                raise _InvalidField(f"{field}.blocks[{index}].tokens", _TOKEN_TOTAL_SHAPE)
        if "quality" in block and not _is_finite_number(block["quality"]):
            raise _InvalidField(f"{field}.blocks[{index}].quality", "a finite number such as 0.9")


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


def blocks_to_messages(
    blocks: List[Any],
    budget: int = 8000,
    compaction: str = "balanced",
    existing_messages: Optional[List[Dict]] = None,
) -> List[Dict[str, str]]:
    """Convert a list of ``Block`` objects into LiteLLM ``messages``.

    Args:
        blocks: List of ``tokenpak.registry.Block`` objects.
        budget: Maximum token budget for the compiled pack.
        compaction: Compaction strategy — ``"none"``, ``"balanced"``, or
            ``"aggressive"``.
        existing_messages: Existing messages list to prepend system block to.

    Returns:
        A ``messages`` list with the compiled TokenPak as the first
        ``system`` message, followed by ``existing_messages``.
    """
    from tokenpak.compression.wire import pack as wire_pack

    # Apply compaction if requested and content exceeds budget
    wire_blocks = []
    total_tokens = 0

    for block in blocks:
        raw = getattr(block, "compressed_content", None) or getattr(block, "content", "")
        tokens = getattr(block, "compressed_tokens", None) or _estimate_tokens(raw)  # type: ignore[arg-type]  # raw may be Any | None from the getattr fallback above; _estimate_tokens expects str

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
                    raw = engine.compact(raw, hints)  # type: ignore[arg-type]  # raw may be Any | None from the getattr fallback above; compact() expects str
                    tokens = _estimate_tokens(raw)
                except Exception:
                    # Fallback: plain truncate
                    remaining = max(0, budget - total_tokens)
                    if remaining < 50:
                        break
                    raw = (raw or "")[: _whole_tokens(remaining) * 4] + "\n…"
                    tokens = _estimate_tokens(raw)

        wire_blocks.append(
            {
                "ref": getattr(block, "path", "unknown"),
                "type": getattr(block, "file_type", "text"),
                "quality": getattr(block, "quality_score", 1.0),
                "tokens": tokens,
                "content": raw,
                "slice_id": getattr(block, "slice_id", ""),
            }
        )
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
) -> List[Dict[str, str]]:
    """Compile a TokenPak (BlockRegistry, list of Blocks, or dict) → messages.

    Accepts:
    - ``tokenpak.core.registry.BlockRegistry`` instance, or another object
      with an ``all_blocks()`` or ``list_blocks()`` method. ``all_blocks()``
      is read when it is callable, otherwise ``list_blocks()``. An object
      with neither compiles as an empty pack.
    - ``list`` of ``tokenpak.registry.Block`` objects
    - Raw ``dict`` in the form ``{"version": "1.0", "blocks": [...]}``

    Returns:
        Standard LiteLLM ``messages`` list.
    """
    if isinstance(pack, list):
        blocks = pack
    elif isinstance(pack, dict):
        # Raw wire-format dict — reconstruct minimal block objects
        blocks = _dict_to_blocks(pack)
    else:
        # Assume BlockRegistry — iterate its blocks
        try:
            read_blocks = _registry_reader(pack)
            blocks = list(read_blocks()) if read_blocks is not None else []
        except Exception as exc:
            raise TypeError(f"Cannot compile TokenPak from {type(pack).__name__}: {exc}") from exc

    return blocks_to_messages(
        blocks,
        budget=budget,
        compaction=compaction,
        existing_messages=existing_messages,
    )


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
            raw_tokens=b.get("raw_tokens") or _estimate_tokens(content),
            slice_id=b.get("slice_id", ""),
        )
        result.append(ns)
    return result
