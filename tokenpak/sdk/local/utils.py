"""
utils.py — Lightweight Block and TokenPak shims + helper utilities.

tokenpak-local uses its own minimal Block/TokenPak shims.
The tokenpak core package's Block is a registry object with a different
interface (file storage), so we always use these chat-focused shims.
"""

from __future__ import annotations

import json
import math
from copy import deepcopy
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Sequence

from tokenpak.core._limits import check_count as _check_count
from tokenpak.core._limits import check_fraction
from tokenpak.core._limits import check_text as _check_text


@dataclass
class Block:
    """Minimal TokenPak Block shim."""

    type: str = "evidence"
    content: str = ""
    quality: float = 1.0
    id: Optional[str] = None
    metadata: Dict[str, Any] = field(default_factory=dict)
    provenance: Dict[str, Any] = field(default_factory=dict)
    tokens: int = 0

    def __post_init__(self):
        _check_text(self.content, "content")
        _check_text(self.type, "type")
        _check_count(self.tokens, "tokens")
        if self.tokens == 0:
            self.tokens = max(1, (len(self.content) + 3) // 4)
        check_fraction(self.quality, "quality")
        if self.id is not None:
            _check_text(self.id, "id")

    def to_dict(self) -> Dict[str, Any]:
        return {
            "type": self.type,
            "content": self.content,
            "quality": self.quality,
            "id": self.id,
            "metadata": deepcopy(self.metadata),
            "provenance": deepcopy(self.provenance),
            "tokens": self.tokens,
        }


class TokenPak:
    """Minimal TokenPak shim that compiles to OpenAI-style messages."""

    def __init__(
        self,
        budget: Optional[int] = None,
        instructions: str = "",
    ):
        _check_text(instructions, "instructions")
        self._model_budget: Optional[int] = None
        self.budget = budget
        self.instructions = instructions
        self._blocks: List[Block] = []

    @property
    def budget(self) -> Optional[int]:
        """User limit, or the most recent model's automatic input allowance."""
        return self._budget if self._budget is not None else self._model_budget

    @budget.setter
    def budget(self, value: Optional[int]) -> None:
        if value is not None:
            _check_count(value, "budget")
        self._budget = value

    def add(self, block: Block) -> "TokenPak":
        self._blocks.append(block)
        return self

    def _select(self, limit: Optional[int]) -> List[Block]:
        """Fit whole blocks by quality and render survivors in their original order."""
        if limit is None:
            return self._blocks
        # Measure in character units so separators and block headings count too.
        # A caller-supplied higher token estimate wins over the local heuristic.
        remaining = 4 * limit - len(self.instructions)
        if not self.instructions:
            remaining += 2  # no leading separator before the first block
        costs = [len(b.type.upper()) + 5 + max(len(b.content), b.tokens * 4) for b in self._blocks]
        if sum(costs) <= remaining:
            return self._blocks
        keep = set()
        optional = []
        for i, block in enumerate(self._blocks):
            if block.type.lower() in ("instructions", "system"):
                remaining -= costs[i]
                keep.add(i)
            else:
                optional.append(i)
        if remaining < 0:
            raise ValueError("Required instructions exceed the available token budget.")
        for i in sorted(optional, key=lambda i: self._blocks[i].quality, reverse=True):
            if costs[i] <= remaining:
                keep.add(i)
                remaining -= costs[i]
        return [b for i, b in enumerate(self._blocks) if i in keep]

    def _render(self, limit: Optional[int]) -> List[Dict[str, str]]:
        parts = [self.instructions] if self.instructions else []
        parts.extend(f"[{b.type.upper()}]\n{b.content}" for b in self._select(limit))
        return [{"role": "system", "content": "\n\n".join(parts)}]

    def to_messages(self) -> List[Dict[str, str]]:
        """Render instructions and selected evidence as an OpenAI-style system message."""
        return self._render(self.budget)

    def compile(self) -> "TokenPak":
        """Return a budgeted view without dropping blocks from the source pack."""
        selected = self._select(self.budget)
        if selected is self._blocks:
            return self
        result = TokenPak(budget=self.budget, instructions=self.instructions)
        result._blocks = selected
        return result

    @property
    def total_tokens(self) -> int:
        return sum(b.tokens for b in self._blocks)


def _model_messages(
    pack: TokenPak,
    model_budget: int,
    messages: Optional[List[Dict[str, Any]]] = None,
    prompt: str = "",
    request: Optional[Dict[str, Any]] = None,
) -> List[Dict[str, Any]]:
    """Reserve space for the current turn before selecting optional evidence."""
    if not isinstance(pack, TokenPak):
        # Preserve the existing duck-typed adapter for custom pack objects.
        if getattr(pack, "budget", None) is None:
            pack.budget = model_budget
        compiled = pack.compile() if hasattr(pack, "compile") else pack
        return compiled.to_messages()

    size = len(prompt) + 2 if prompt else 0
    fields = {
        name: value
        for name, value in (request or {}).items()
        if name in ("tools", "functions", "response_format", "format", "system")
        and value is not None
    }
    for name, payload in (("messages", messages), ("prompt options", fields)):
        if payload:
            try:
                size += len(
                    json.dumps(payload, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
                )
            except (TypeError, ValueError, RecursionError) as exc:
                raise ValueError(f"{name} must be JSON serializable for local budgeting.") from exc
    available = model_budget - math.ceil(size / 4)
    if available < 0:
        raise ValueError("Additional messages exceed the model input budget.")
    if pack._budget is not None:
        available = min(pack._budget, available)
    result = pack._render(available)
    pack._model_budget = model_budget
    return result


# ---------------------------------------------------------------------------
# Helper utilities
# ---------------------------------------------------------------------------


def blocks_from_texts(
    texts: Sequence[str],
    block_type: str = "evidence",
    quality: float = 1.0,
    metadata_list: Optional[Sequence[Dict[str, Any]]] = None,
) -> List[Block]:
    """
    Convert a list of text strings to TokenPak Blocks.

    Args:
        texts:         Sequence of document texts.
        block_type:    Block type to assign (default "evidence").
        quality:       Quality score to assign (default 1.0).
        metadata_list: Optional per-text metadata dicts.

    Returns:
        List of Block objects.

    Example:
        docs = ["Context A...", "Context B..."]
        blocks = blocks_from_texts(docs, block_type="evidence")
    """
    result: List[Block] = []
    for i, text in enumerate(texts):
        meta = {}
        if metadata_list and i < len(metadata_list):
            meta = dict(metadata_list[i])
        block = Block(
            type=block_type,
            content=text,
            quality=quality,
            metadata=meta,
            provenance={
                "source_type": "text",
                "index": i,
                "retrieved_at": datetime.now(timezone.utc).isoformat(),
            },
        )
        result.append(block)
    return result


def pack_from_blocks(
    blocks: Sequence[Block],
    instructions: str = "",
    budget: Optional[int] = None,
) -> "TokenPak":
    """
    Build a TokenPak from a list of blocks.

    Args:
        blocks:       Blocks to include.
        instructions: System instructions / task description.
        budget:       Optional estimated token limit for instructions and evidence.

    Returns:
        A TokenPak instance ready for .to_messages() or .compile().
    """
    pack = TokenPak(budget=budget, instructions=instructions)
    for block in blocks:
        pack.add(block)
    return pack


__all__ = ["Block", "TokenPak", "blocks_from_texts", "pack_from_blocks"]
