# SPDX-License-Identifier: Apache-2.0
"""High-level ContextPack API with compile reports.

Provides the developer-facing compile() API with full transparency:

    from tokenpak.compression.pack import ContextPack, PackBlock

    pack = ContextPack(budget=8000)
    pack.add(PackBlock(id="system_prompt", type="instructions", content="...", priority="critical"))
    pack.add(PackBlock(id="api_docs",      type="knowledge",     content="...", priority="high",   max_tokens=1000))
    pack.add(PackBlock(id="search_003",    type="evidence",      content="...", priority="medium", quality=0.3))
    pack.add(PackBlock(id="history",       type="conversation",  content="...", priority="low",    max_tokens=650))

    compiled = pack.compile()
    print(compiled.report)              # human-readable terminal report
    print(compiled.text)                # final wire-format text
    print(compiled.report.to_json())    # Langfuse-ready dict

Blocks are evaluated in priority order with stable ties. A quality threshold
and per-block caps apply first. Critical and high priority blocks can use a
partial remaining budget. Lower priorities must fit in full. The combined
budget includes separators and any truncation markers.
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Tuple

from tokenpak.core.tokens import _count_chars, _encode_text, _Encoder, _get_encoder
from tokenpak.core.tokens import count_tokens_uncached as _count_tokens

from .report import Action, CompileReport, Decision


def _clip_chars(text: str, room: int) -> str:
    """Fit the marker inside the remaining character estimate."""
    if room <= 0:
        return ""
    if len(text) <= room:
        return text
    return text[: room - 3] + "..." if room > 3 else text[:room]


def _clip_encoded(text: str, budget: int, prefix: str = "", cap: int | None = None) -> str:
    """Keep a Unicode prefix within both limits, including any marker."""
    if budget <= 0 or (cap is not None and cap <= 0):
        return ""

    def fits(piece: str) -> bool:
        return (cap is None or _count_tokens(piece) <= cap) and _count_tokens(
            prefix + piece
        ) <= budget

    # The caller already checked the entire text. Slice characters rather
    # than decoding a partial UTF-8 sequence from the tokenizer.
    marker = "..." if fits(text[:1] + "...") else ""
    low, high = 0, len(text) - 1
    while low < high:
        mid = (low + high + 1) // 2
        if fits(text[:mid] + marker):
            low = mid
        else:
            high = mid - 1
    return text[:low] + marker if low else ""


def _prepare_encoded(encoder: _Encoder, text: str, cap: int | None) -> tuple[int, str, int]:
    """Count once and reuse the token IDs when applying a block limit."""
    ids = _encode_text(encoder, text)
    raw = len(ids)
    if cap is None or raw <= cap:
        return raw, text, raw
    if cap <= 0:
        return raw, "", 0
    decode = getattr(encoder, "decode", None)
    if decode is not None:
        # A token can end inside a UTF-8 character. Ignore the incomplete
        # suffix, then check the actual text including the truncation marker.
        marker = "..." if cap > 1 else ""
        prefix = decode(ids[: cap - 1 if marker else cap], errors="ignore")
        if prefix and text.startswith(prefix):
            piece = prefix + marker
            size = _count_tokens(piece)
            if size <= cap:
                return raw, piece, size
    piece = _clip_encoded(text, cap)
    return raw, piece, _count_tokens(piece)


def _fit_encoded(
    encoder: _Encoder,
    candidates: list[tuple[PackBlock, Decision, str]],
    separator: str,
    budget: int,
) -> tuple[str, int, list[str], int]:
    """Fit the tokenized prompt, including the boundaries between blocks."""
    joined = separator.join(item[2] for item in candidates)
    ids = _encode_text(encoder, joined)
    if len(ids) <= budget:
        return joined, len(ids), [block.id for block, _, _ in candidates], len(ids)

    # Find the run of complete blocks inside the token prefix. A boundary can
    # tokenize differently on its own, so verify it before accepting the run.
    decode = getattr(encoder, "decode", None)
    sample = decode(ids[:budget], errors="ignore") if decode else ""
    order: list[str] = []
    end = 0
    if joined.startswith(sample):
        for block, _, piece in candidates:
            boundary = end + (len(separator) if order else 0) + len(piece)
            if boundary > len(sample):
                break
            order.append(block.id)
            end = boundary
    text = joined[:end]
    used = _count_tokens(text)
    if used > budget:
        order.clear()
        text, used = "", 0

    # After an overflow, reserve the separator and consider whole blocks
    # that fit the remaining allocation, plus blocks eligible for clipping.
    # Verify each proposed join in case it changes a token boundary.
    prefix = text + separator if order else ""
    available = budget - max(used, _count_tokens(prefix))
    for block, decision, piece in candidates[len(order) :]:
        can_clip = _priority_rank(block.priority) <= 1
        if available > 0 and (can_clip or decision.tokens_after <= available):
            candidate = prefix + piece
            total = _count_tokens(candidate)
            if total > budget and can_clip:
                piece = _clip_encoded(block.content, budget, prefix, block.max_tokens)
                if piece:
                    candidate = prefix + piece
                    total = _count_tokens(candidate)
                    decision.action = Action.TRUNCATED
                    decision.reason = "conversation budget exceeded"
                    decision.tokens_after = _count_tokens(piece)
                    decision.method = None
            if total <= budget:
                text, used = candidate, total
                order.append(block.id)
                prefix = text + separator
                available = budget - max(used, _count_tokens(prefix))
                continue
        decision.action = Action.REMOVED
        decision.reason = "over total budget"
        decision.tokens_after = 0
        decision.method = None
    return text, used, order, len(ids)


def _char_limit(tokens: int) -> int:
    # Inverse of the core estimator, which rounds down and counts at least
    # one token for any nonempty string.
    return 4 * tokens + 3 if tokens > 0 else 0


# ── Priority ordering ─────────────────────────────────────────────────────

_PRIORITY_RANK: dict[str, int] = {
    "critical": 0,
    "high": 1,
    "medium": 2,
    "low": 3,
}


def _priority_rank(p: str) -> int:
    return _PRIORITY_RANK.get(p.lower(), 99)


# ── PackBlock — input descriptor ─────────────────────────────────────────


@dataclass
class PackBlock:
    """A single content block to be evaluated during compile().

    Args:
        id:         Identifier shown in the report and final_order.
        type:       Block type label (instructions, knowledge, evidence,
                    conversation, context, …).
        content:    Raw text content.
        priority:   'critical' | 'high' | 'medium' | 'low'
        quality:    0–1 float. Blocks below quality_threshold are REMOVED.
        max_tokens: Per-block token cap. If set and block exceeds it,
                    the block is COMPACTED to fit.
    """

    id: str
    type: str
    content: str
    priority: str = "medium"
    quality: Optional[float] = None
    max_tokens: Optional[int] = None


# ── CompiledResult — output of compile() ─────────────────────────────────


@dataclass
class CompiledResult:
    """Return value of ContextPack.compile().

    Stack-neutral output methods allow the compiled result to be used
    with any LLM provider without requiring the TokenPak gateway.
    """

    text: str
    report: CompileReport

    def __str__(self) -> str:  # pragma: no cover
        return self.text

    # ── Stack-neutral protocol outputs ────────────────────────────────

    def to_prompt(self) -> str:
        """Return compiled context as plain text.

        Works anywhere: OpenAI, Anthropic, LiteLLM, Ollama, or as a
        standalone string. Zero dependencies.

        Example::

            print(compiled.to_prompt())
        """
        return self.text

    def to_messages(self) -> List[Dict[str, Any]]:
        """Return compiled context as OpenAI-format messages list.

        Compatible with OpenAI, LiteLLM, Ollama, and any provider that
        accepts the ``messages`` parameter.

        Example::

            from openai import OpenAI
            client = OpenAI()
            response = client.chat.completions.create(
                model="gpt-4o",
                messages=compiled.to_messages(),
            )
        """
        if not self.text:
            return []
        return [{"role": "user", "content": self.text}]

    def to_messages_with_system(
        self,
        system: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        """Return compiled context with an optional separate system message.

        Useful when you want to split instructions from content.

        Args:
            system: Optional system prompt text. If None, returns a single
                    user message containing the full compiled context.

        Example::

            messages = compiled.to_messages_with_system("You are a helpful assistant.")
        """
        msgs: List[Dict[str, Any]] = []
        if system:
            msgs.append({"role": "system", "content": system})
        if self.text:
            msgs.append({"role": "user", "content": self.text})
        return msgs

    def to_anthropic(self) -> Tuple[str, List[Dict[str, Any]]]:
        """Return ``(system_prompt, messages)`` in Anthropic SDK format.

        Example::

            from anthropic import Anthropic
            system, messages = compiled.to_anthropic()
            Anthropic().messages.create(
                model="claude-3-5-sonnet-latest",
                max_tokens=1024,
                system=system,
                messages=messages,
            )
        """
        return (self.text, [])

    def to_json(self) -> Dict[str, Any]:
        """Return the full compiled result as a JSON-serializable dict.

        Includes the compiled text and the full compile report for
        storage, transfer, or observability pipelines.

        Example::

            import json
            payload = json.dumps(compiled.to_json())
        """
        return {
            "text": self.text,
            "report": self.report.to_json(),
        }


# ── Convenience helpers — incremental adoption ────────────────────────────


def pack_prompt(
    system: Optional[str] = None,
    docs: Optional[str] = None,
    history: Optional[str] = None,
    budget: int = 8000,
) -> str:
    """Level 2 convenience helper — pack a prompt in one call.

    No configuration required. Builds a ContextPack, adds your content as
    priority-ranked blocks, compiles, and returns the plain-text result.

    Args:
        system:  System/instruction text (critical priority, considered first).
        docs:    Knowledge/document text (high priority).
        history: Conversation history (low priority — first to be trimmed).
        budget:  Total token budget (default 8000).

    Returns:
        Compiled plain-text prompt ready for any LLM.

    Example::

        from tokenpak import pack_prompt
        prompt = pack_prompt(system="You are helpful.", docs=my_docs, budget=4096)
    """
    pack = ContextPack(budget=budget)
    if system:
        pack.add(PackBlock(id="system", type="instructions", content=system, priority="critical"))
    if docs:
        pack.add(PackBlock(id="docs", type="knowledge", content=docs, priority="high"))
    if history:
        pack.add(PackBlock(id="history", type="conversation", content=history, priority="low"))
    return pack.compile().to_prompt()


# ── ContextPack — main class ──────────────────────────────────────────────


class ContextPack:
    """Budget-aware context compiler with full transparency reports.

    Args:
        budget:            Total token budget for the compiled output.
        quality_threshold: Blocks with quality < this are REMOVED (default 0.5).
        separator:         String placed between blocks in text output.
    """

    def __init__(
        self,
        budget: int = 8000,
        quality_threshold: float = 0.5,
        separator: str = "\n\n---\n\n",
    ) -> None:
        self.budget = budget
        self.quality_threshold = quality_threshold
        self.separator = separator
        self._blocks: List[PackBlock] = []

    def add(self, block: PackBlock) -> "ContextPack":
        """Add a block. Returns self for chaining."""
        self._blocks.append(block)
        return self

    def clear(self) -> "ContextPack":
        """Remove all blocks."""
        self._blocks.clear()
        return self

    # ── Compile ───────────────────────────────────────────────────────────

    def compile(self) -> CompiledResult:
        """Fit the joined prompt and report a single outcome per input block.

        Equal priorities retain insertion order. Decisions follow the input
        order even when the same ID appears more than once. The totals measure
        joined text, while individual decisions measure each block in isolation.
        """
        start = time.perf_counter()
        encoder = _get_encoder() if self._blocks else None
        ordered = sorted(enumerate(self._blocks), key=lambda item: _priority_rank(item[1].priority))
        parts: list[str] = []
        final_order: list[str] = []
        decisions: dict[int, Decision] = {}
        room = _char_limit(self.budget)
        raw_chars = 0
        candidates: list[tuple[PackBlock, Decision, str]] = []
        # Reuse work on repeated documents only for this invocation.
        prepared: dict[tuple[str, int | None], tuple[int, str, int]] = {}

        for index, block in ordered:
            original = block.content
            raw_chars += len(original)
            cap = block.max_tokens
            if encoder is not None:
                key = original, cap
                if key not in prepared:
                    prepared[key] = _prepare_encoded(encoder, original, cap)
                raw, text, size = prepared[key]
            else:
                text = original
                size = raw = _count_chars(len(text))
            decision = Decision(
                block_id=block.id,
                block_type=block.type,
                action=Action.REMOVED,
                reason="over total budget",
                priority=block.priority,
                tokens_before=raw,
                quality=block.quality,
            )
            decisions[index] = decision
            if block.quality is not None and block.quality < self.quality_threshold:
                decision.reason = (
                    f"below quality threshold ({block.quality:.2f} < {self.quality_threshold:.2f})"
                )
                continue
            if not original or (cap is not None and cap <= 0):
                decision.reason = "empty content" if not original else "no block budget"
                continue
            remaining = room - (len(self.separator) if parts else 0)
            if self.budget <= 0 or (encoder is None and remaining <= 0):
                continue

            if encoder is None and cap is not None and raw > cap:
                text = _clip_chars(original, _char_limit(cap))
                size = _count_chars(len(text))
            if not text:
                decision.reason = "no complete character fits the block budget"
                continue

            # The character estimator can account for joins incrementally.
            # The tokenizer has to measure across each text boundary.
            if encoder is None and len(text) > remaining:
                if _priority_rank(block.priority) > 1:
                    continue
                text = _clip_chars(original, remaining)
                size = _count_chars(len(text))
                decision.action = Action.TRUNCATED
                decision.reason = "conversation budget exceeded"
            elif cap is not None and raw > cap:
                decision.action = Action.COMPACTED
                decision.reason = f"exceeded block budget (max {cap:,})"
                decision.method = "extractive_truncation"
            else:
                decision.action = Action.KEPT
                decision.reason = f"{block.priority} priority — within budget"
            decision.tokens_after = size
            if encoder is not None:
                candidates.append((block, decision, text))
            else:
                parts.append(text)
                final_order.append(block.id)
                room = remaining - len(text)

        if encoder is not None:
            all_unchanged = len(candidates) == len(ordered) and all(
                d.action is Action.KEPT for d in decisions.values()
            )
            output_text, output_tokens, final_order, input_tokens = _fit_encoded(
                encoder, candidates, self.separator, self.budget
            )
            if not all_unchanged:
                input_tokens = _count_tokens(
                    self.separator.join(block.content for _, block in ordered)
                )
        else:
            output_text = self.separator.join(parts)
            output_tokens = _count_chars(len(output_text))
            raw_chars += len(self.separator) * max(0, len(ordered) - 1)
            input_tokens = _count_chars(raw_chars)
        report = CompileReport(
            input_blocks=len(ordered),
            output_blocks=len(final_order),
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            budget=self.budget,
            compile_time_ms=(time.perf_counter() - start) * 1000.0,
            decisions=[decisions[i] for i in range(len(ordered))],
            final_order=final_order,
        )
        return CompiledResult(text=output_text, report=report)
