# SPDX-License-Identifier: Apache-2.0
"""tokenpak/pack.py — High-level ContextPack API with compile reports.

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

Default compilation filters low-quality blocks, applies per-block caps and
uses priority to spend the remaining content budget. Later blocks win ties.
A critical or high-priority block may be shortened or dropped. Separators
are outside that budget. Use compile(strict=True) when the entire rendered
prompt must fit and critical context cannot be dropped to make room.
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from dataclasses import field as _field
from typing import Any, Dict, List, Optional, Tuple, cast

from .report import Action, CompileReport, Decision

# ── Token counting (reuse budgeter's approach) ────────────────────────────

try:
    from functools import lru_cache as _lru_cache

    import tiktoken

    _USE_TOKENIZER = True

    @_lru_cache(maxsize=1)
    def _pack_encoder() -> Any:
        """Load the default vocabulary on first use, never at import time."""
        return tiktoken.encoding_for_model("gpt-4")

    def _count_tokens(text: str) -> int:
        return len(_pack_encoder().encode(text))

    def _prefix(tokens: list[int], max_tokens: int) -> str:
        return cast(str, _pack_encoder().decode(tokens[:max_tokens])) + "..."

    def _truncate_to_tokens(text: str, max_tokens: int) -> str:
        tokens = _pack_encoder().encode(text)
        if len(tokens) <= max_tokens:
            return text
        return _prefix(tokens, max_tokens)

    def _measure_tokenized(
        blocks: list[PackBlock], threshold: float
    ) -> tuple[dict[str, int], dict[tuple[str, int], tuple[str, int]]]:
        """Reuse counts and capped text during this call. Never retain token arrays."""
        seen: dict[str, int] = {}
        counts: dict[str, int] = {}
        cuts: dict[tuple[str, int], tuple[str, int]] = {}
        for block in blocks:
            text = block.content
            if text not in seen:
                ids = _pack_encoder().encode(text)
                seen[text] = len(ids)
                cap = block.max_tokens
                if (
                    cap is not None
                    and len(ids) > cap
                    and (block.quality is None or block.quality >= threshold)
                ):
                    excerpt = _prefix(ids, cap)
                    cuts[text, cap] = excerpt, _count_tokens(excerpt)
                del ids  # Release this block before encoding the next one.
            counts[block.id] = seen[text]
        return counts, cuts

except ImportError:
    _USE_TOKENIZER = False

    def _count_tokens(text: str) -> int:
        return max(1, len(text) // 4)

    def _truncate_to_tokens(text: str, max_tokens: int) -> str:
        approx = max_tokens * 4
        return text[:approx] + ("..." if len(text) > approx else "")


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
        id:         Unique identifier (used in report + final_order).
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
    # Disclose the strict counter without altering the serialized report,
    # constructor positionals, equality or the repr of existing results.
    tokenizer: Optional[str] = _field(default=None, compare=False, repr=False, kw_only=True)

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

    def to_anthropic(self, user: Optional[str] = None) -> Tuple[str, List[Dict[str, Any]]]:
        """Return ``(system_prompt, messages)`` in Anthropic SDK format.

        Without ``user`` the message list is empty, for callers that add
        their own turns. Pass the current, nonempty user turn for a sendable
        request.

        Example::

            from anthropic import Anthropic
            system, messages = compiled.to_anthropic("Explain the change.")
            Anthropic().messages.create(
                model="claude-3-5-sonnet-latest",
                max_tokens=1024,
                system=system,
                messages=messages,
            )
        """
        if user is None:
            return (self.text, [])
        from tokenpak.core._limits import check_text

        check_text(user, "user")
        if not user.strip():
            raise ValueError("user must not be empty.")
        return (self.text, [{"role": "user", "content": user}])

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
    *,
    strict: bool = False,
    tokenizer: str = "auto",
) -> str:
    """Level 2 convenience helper — pack a prompt in one call.

    No configuration required. Builds a ContextPack, adds your content as
    priority-ranked blocks, compiles, and returns the plain-text result.

    Args:
        system:  Critical instructions. Use strict mode to prevent budget trimming.
        docs:    Knowledge/document text (high priority).
        history: Conversation history (low priority — first to be trimmed).
        budget:  Total token budget (default 8000).
        strict:  Opt in to ``ContextPack.compile(strict=True)``: the whole
                 rendered prompt fits ``budget`` and ``ValueError`` is raised
                 if the system text would be cut.
        tokenizer: In strict mode use "estimate" to stay offline, or
                   "cl100k_base" to require that vocabulary. By default
                   use tiktoken if installed or estimate characters / 4.

    Returns:
        Compiled plain-text prompt ready for any LLM.

    Example::

        from tokenpak import pack_prompt
        prompt = pack_prompt(system="You are helpful.", docs=my_docs, budget=4096)
    """
    if strict is not False:
        _check_strict(strict)
        from tokenpak.core._limits import check_text

        for name, value in (("system", system), ("docs", docs), ("history", history)):
            if value is not None:
                check_text(value, name)
    pack = ContextPack(budget=budget)
    if system:
        pack.add(PackBlock(id="system", type="instructions", content=system, priority="critical"))
    if docs:
        pack.add(PackBlock(id="docs", type="knowledge", content=docs, priority="high"))
    if history:
        pack.add(PackBlock(id="history", type="conversation", content=history, priority="low"))
    return pack.compile(strict=strict, tokenizer=tokenizer).to_prompt()


def _check_strict(strict: object) -> None:
    if not isinstance(strict, bool):
        raise ValueError("strict must be a boolean.")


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

    def compile(self, *, strict: bool = False, tokenizer: str = "auto") -> CompiledResult:
        """Compile all blocks into a budgeted output with a full report.

        ``strict=True`` opts in to a whole rendered prompt limit: the text,
        separators included, fits ``budget``, critical blocks are never cut
        or dropped by the total limit, and ``ValueError`` is raised when they
        cannot fit. The default keeps the per-block accounting below.

        In strict mode, tokenizer="estimate" never loads vocabulary data.
        This is an approximate limit, about four characters per token.
        "cl100k_base" requires tiktoken. "auto" uses tiktoken when installed.
        Loading tiktoken data for the first time may require a download.
        Inspect result.tokenizer to see which strict counter was used.

        Returns:
            CompiledResult with .text and .report attributes.
        """
        if strict is not False:
            _check_strict(strict)
            from tokenpak.core.tokens import _prompt_counting

            from ._bounded_pack import compile_strict

            with _prompt_counting(tokenizer) as counter:
                result = compile_strict(self)
                result.tokenizer = counter
                return result
        if tokenizer != "auto":
            raise ValueError("Set strict=True to choose a tokenizer.")
        t_start = time.perf_counter()

        # Retain only the reusable lengths and capped text for this call.
        # The character estimate needs no cache or hashing of large documents.
        if _USE_TOKENIZER:
            block_tokens, cuts = _measure_tokenized(self._blocks, self.quality_threshold)
        else:
            block_tokens = {b.id: _count_tokens(b.content) for b in self._blocks}
            cuts = {}
        input_tokens_total = sum(block_tokens.values())

        decisions: list[Decision] = []
        kept_blocks: list[tuple[PackBlock, str, int]] = []  # (block, text, tokens)

        # Legacy receipts group blocks by ID. When IDs repeat, retain
        # the original order of decisions for that ID across priorities.
        repeated = len(block_tokens) != len(self._blocks)
        ordered = (
            sorted(self._blocks, key=lambda b: _priority_rank(b.priority))
            if repeated
            else self._blocks
        )

        for block in ordered:
            raw_tokens = block_tokens[block.id]

            # ── Quality filter (REMOVED) ──────────────────────────────
            if block.quality is not None and block.quality < self.quality_threshold:
                decisions.append(
                    Decision(
                        block_id=block.id,
                        block_type=block.type,
                        action=Action.REMOVED,
                        reason=(
                            f"below quality threshold "
                            f"({block.quality:.2f} < {self.quality_threshold:.2f})"
                        ),
                        priority=block.priority,
                        tokens_before=raw_tokens,
                        tokens_after=0,
                        quality=block.quality,
                    )
                )
                continue

            text = block.content

            # ── Block-level cap (COMPACTED) ───────────────────────────
            if block.max_tokens is not None and raw_tokens > block.max_tokens:
                cached = cuts.get((text, block.max_tokens)) if _USE_TOKENIZER else None
                if cached is None:
                    text = _truncate_to_tokens(text, block.max_tokens)
                    after_tokens = _count_tokens(text)
                else:
                    text, after_tokens = cached
                decisions.append(
                    Decision(
                        block_id=block.id,
                        block_type=block.type,
                        action=Action.COMPACTED,
                        reason=f"exceeded block budget (max {block.max_tokens:,})",
                        method="extractive_truncation",
                        priority=block.priority,
                        tokens_before=raw_tokens,
                        tokens_after=after_tokens,
                    )
                )
                kept_blocks.append((block, text, after_tokens))
                continue

            # ── Tentative KEPT ────────────────────────────────────────
            kept_blocks.append((block, text, raw_tokens))

        # Process highest priority first. Later blocks win ties, matching
        # the legacy reversed stable sort. Filtering preserves that order.
        kept_blocks.reverse()
        kept_blocks.sort(key=lambda item: _priority_rank(item[0].priority))

        final_kept: list[tuple[PackBlock, str, int]] = []
        running_total = 0

        for block, text, tokens in kept_blocks:
            if running_total + tokens <= self.budget:
                final_kept.append((block, text, tokens))
                running_total += tokens
            else:
                # Can we TRUNCATE to fit remaining budget?
                remaining = self.budget - running_total
                if remaining > 0 and block.priority in ("critical", "high"):
                    truncated = _truncate_to_tokens(text, remaining)
                    after_tokens = _count_tokens(truncated)
                    final_kept.append((block, truncated, after_tokens))
                    running_total += after_tokens
                    decisions.append(
                        Decision(
                            block_id=block.id,
                            block_type=block.type,
                            action=Action.TRUNCATED,
                            reason="conversation budget exceeded",
                            priority=block.priority,
                            tokens_before=tokens,
                            tokens_after=after_tokens,
                        )
                    )
                else:
                    # REMOVED due to budget
                    decisions.append(
                        Decision(
                            block_id=block.id,
                            block_type=block.type,
                            action=Action.REMOVED,
                            reason="over total budget — dropped lowest priority block",
                            priority=block.priority,
                            tokens_before=tokens,
                            tokens_after=0,
                            quality=block.quality,
                        )
                    )

        # Blocks that were quietly KEPT (no special action) need decisions too
        decision_ids = {d.block_id for d in decisions}

        for block, text, tokens in final_kept:
            if block.id not in decision_ids:
                decisions.append(
                    Decision(
                        block_id=block.id,
                        block_type=block.type,
                        action=Action.KEPT,
                        reason=(
                            "critical priority"
                            if block.priority == "critical"
                            else f"{block.priority} priority — within budget"
                        ),
                        priority=block.priority,
                        tokens_before=block_tokens[block.id],
                        tokens_after=tokens,
                        quality=block.quality,
                    )
                )

        if repeated:
            # A repeated ID inherits its last declared priority for rendering.
            ranks = {b.id: _priority_rank(b.priority) for b in self._blocks}
            final_kept.sort(key=lambda item: ranks[item[0].id])

        # Each receipt still follows the input order.
        original_order = {b.id: i for i, b in enumerate(self._blocks)}
        decisions.sort(key=lambda d: original_order[d.block_id])

        # ── Build output text ─────────────────────────────────────────
        parts = [text for _, text, _ in final_kept]
        output_text = self.separator.join(parts)

        output_tokens = running_total
        final_order = [b.id for b, _, _ in final_kept]

        t_end = time.perf_counter()
        compile_time_ms = (t_end - t_start) * 1000.0

        report = CompileReport(
            input_blocks=len(self._blocks),
            output_blocks=len(final_kept),
            input_tokens=input_tokens_total,
            output_tokens=output_tokens,
            budget=self.budget,
            compile_time_ms=compile_time_ms,
            decisions=decisions,
            final_order=final_order,
        )

        return CompiledResult(text=output_text, report=report)
