# SPDX-License-Identifier: Apache-2.0
"""tokenpak/compression/pack.py — High-level ContextPack API with compile reports.

Provides the developer-facing compile() API with full transparency:

    from tokenpak.compression.pack import ContextPack, PackBlock

    pack = ContextPack(budget=8000)
    pack.add(PackBlock(id="system_prompt", type="instructions", content="...", priority="critical"))
    pack.add(PackBlock(id="api_docs",      type="knowledge",     content="...", priority="high",   max_tokens=1000))
    pack.add(PackBlock(id="search_003",    type="evidence",      content="...", priority="medium", quality=0.3))
    pack.add(PackBlock(id="history",       type="conversation",  content="...", priority="low",    max_tokens=650))

    compiled = pack.compile()
    print(compiled.report)              # human-readable terminal report
    print(compiled.text)                # rendered prompt
    print(compiled.report.to_json())    # Langfuse-ready dict

Priority order is critical, high, medium, then low. Equal priorities keep
insertion order. Only medium and low blocks are quality-filtered. Explicit
block caps apply before the overall budget. Use compile(strict=True) to
refuse a request if the critical instructions would be cut by the total cap.
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Tuple

from tokenpak.core._limits import check_count, check_fraction, check_text
from tokenpak.core.tokens import count_tokens, tokenizer_name, truncate_to_tokens

from .report import Action, CompileReport, Decision

# ── Priority ordering ─────────────────────────────────────────────────────

_PRIORITY_RANK: dict[str, int] = {
    "critical": 0,
    "high": 1,
    "medium": 2,
    "low": 3,
}


def _priority_rank(p: str) -> int:
    if type(p) is str and (rank := _PRIORITY_RANK.get(p)) is not None:
        return rank
    check_text(p, "priority")
    try:
        return _PRIORITY_RANK[p.lower()]
    except KeyError:
        raise ValueError("priority must be critical, high, medium or low.") from None


# ── PackBlock — input descriptor ─────────────────────────────────────────


@dataclass
class PackBlock:
    """A single content block to be evaluated during compile().

    Args:
        id:         Label used in the report. Use distinct names when possible.
        type:       Block type label (instructions, knowledge, evidence,
                    conversation, context, …).
        content:    Raw text content.
        priority:   'critical' | 'high' | 'medium' | 'low'
        quality:    0–1 score for filtering medium and low priority content.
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
        if system is not None:
            check_text(system, "system")
        if system:
            msgs.append({"role": "system", "content": system})
        if self.text:
            msgs.append({"role": "user", "content": self.text})
        return msgs

    def to_anthropic(self, user: Optional[str] = None) -> Tuple[str, List[Dict[str, Any]]]:
        """Return ``(system_prompt, messages)`` in Anthropic SDK format.

        Pass the current user turn for a sendable request. Omitting it
        returns the context and an empty list for callers that add turns.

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
            return self.text, []
        check_text(user, "user")
        return self.text, [{"role": "user", "content": user}]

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
) -> str:
    """Level 2 convenience helper — pack a prompt in one call.

    No configuration required. Builds a ContextPack, adds your content as
    priority-ranked blocks, compiles, and returns the plain-text result.

    Args:
        system:  System/instruction text (critical priority).
        docs:    Knowledge/document text (high priority).
        history: Conversation history (low priority — first to be trimmed).
        budget:  Total token budget (default 8000).
        strict:  Raise ValueError if the system text would be cut.

    Returns:
        Compiled plain-text prompt ready for any LLM.

    Example::

        from tokenpak import pack_prompt
        prompt = pack_prompt(system="You are helpful.", docs=my_docs, budget=4096)
    """
    pack = ContextPack(budget=budget)
    for name, value in (("system", system), ("docs", docs), ("history", history)):
        if value is not None:
            check_text(value, name)
    if system:
        pack.add(PackBlock(id="system", type="instructions", content=system, priority="critical"))
    if docs:
        pack.add(PackBlock(id="docs", type="knowledge", content=docs, priority="high"))
    if history:
        pack.add(PackBlock(id="history", type="conversation", content=history, priority="low"))
    return pack.compile(strict=strict).to_prompt()


# ── ContextPack — main class ──────────────────────────────────────────────


class ContextPack:
    """Budget-aware context compiler with full transparency reports.

    Args:
        budget:            Total token budget for the compiled output.
        quality_threshold: Filter optional evidence below this score (default 0.5).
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

    def _fit(
        self, order: list[int], parts: list[str], decisions: list[Decision], strict: bool
    ) -> list[int]:
        """Select whole blocks first, with a partial last high or critical block."""
        # Measure the protected prefix as delivered. Tokens can merge at
        # boundaries, so adding standalone counts can reject a valid prompt.
        required: list[int] = []
        for i in order:  # sorted by priority
            if self._blocks[i].priority.lower() != "critical":
                break
            required.append(i)
        prefix = self.separator.join(parts[i] for i in required)
        used = count_tokens(prefix)
        if used > self.budget:
            if strict:
                raise ValueError(
                    f"critical blocks need {used} tokens, budget is {self.budget}. "
                    "Increase the budget or supply explicit block caps."
                )
            required, prefix, used = [], "", 0

        # The fallback counts the joined character length, including any
        # remainder from previous parts. BPE counts are verified after joining.
        by_chars = tokenizer_name() is None
        remaining = self.budget - used
        if by_chars:
            remaining = 4 * self.budget + (3 if self.budget else 0) - len(prefix)
        gap = len(self.separator) if by_chars else count_tokens(self.separator)
        selected = required.copy()
        for i in order[len(required) :]:
            decision = decisions[i]
            available = remaining - (gap if selected else 0)
            cost = len(parts[i]) if by_chars else decision.tokens_after
            if cost > available:
                cap = available // 4 if by_chars else available
                if by_chars and available > 0 and cap == 0 and self.budget:
                    # The per-block counter has a one-token minimum.
                    cap = 1
                if cap > 0 and decision.priority.lower() in ("critical", "high"):
                    source = parts[i][:available] if by_chars else parts[i]
                    cut, actual = truncate_to_tokens(source, cap)
                    if cut:
                        parts[i] = cut
                        decision.action = Action.TRUNCATED
                        decision.reason = "truncated to fit total budget"
                        decision.tokens_after = actual
                        decision.method = None
                        cost = len(cut) if by_chars else actual
                if cost > available:
                    _remove_for_budget(decision)
                    continue
            remaining = available - cost
            selected.append(i)

        # With subword tokenizers a boundary can also increase the count.
        # Find a verified fitting prefix without removing a protected block.
        if (
            not by_chars
            and count_tokens(self.separator.join(parts[i] for i in selected)) > self.budget
        ):
            lo, hi = len(required), len(selected) - 1
            while lo < hi:
                mid = (lo + hi + 1) // 2
                if (
                    count_tokens(self.separator.join(parts[i] for i in selected[:mid]))
                    <= self.budget
                ):
                    lo = mid
                else:
                    hi = mid - 1
            for i in selected[lo:]:
                _remove_for_budget(decisions[i])
            del selected[lo:]
        return selected

    def compile(self, *, strict: bool = False) -> CompiledResult:
        """Render a prompt and one decision per input in insertion order.

        Report totals count the entire input and output, including separators.
        Per-block decisions count the text of that block alone. In strict mode
        the total limit may never shorten or discard a critical block. A cap
        explicitly set on a critical block still applies.
        """
        started = time.perf_counter()
        check_count(self.budget, "budget")
        check_fraction(self.quality_threshold, "quality_threshold")
        check_text(self.separator, "separator")
        if not isinstance(strict, bool):
            raise ValueError("strict must be a boolean.")

        # Use input positions as identity. Repeated labels from retrieval
        # sources must not overwrite each other's content or token counts.
        decisions: list[Decision] = []
        parts: list[str] = []
        tiers: list[list[int]] = [[], [], [], []]
        cuts: dict[tuple[str, int], tuple[str, int, str]] = {}
        by_chars = tokenizer_name() is None
        modified = False
        for index, block in enumerate(self._blocks):
            check_text(block.id, "id")
            check_text(block.type, "type")
            check_text(block.content, "content")
            rank = _priority_rank(block.priority)
            tiers[rank].append(index)
            if block.max_tokens is not None:
                check_count(block.max_tokens, "max_tokens")
            if block.quality is not None:
                check_fraction(block.quality, "quality")

            text = block.content
            # The character estimator needs only the length. Avoid taking
            # a shared cache lock and retaining short excerpts in this path.
            if by_chars:
                before = (len(text) // 4 or 1) if text else 0
            else:
                before = count_tokens(text)
            after = before
            action = Action.KEPT
            if rank >= 2 and block.quality is not None and block.quality < self.quality_threshold:
                text, after = "", 0
                action = Action.REMOVED
                reason = (
                    f"below quality threshold ({block.quality:.2f} < {self.quality_threshold:.2f})"
                )
            elif block.max_tokens is not None and before > block.max_tokens:
                # Retrieval can return identical code chunks with different
                # source IDs. Reuse the cut while keeping distinct receipts.
                key = (text, block.max_tokens)
                if key not in cuts:
                    excerpt, used = truncate_to_tokens(text, block.max_tokens)
                    cuts[key] = (excerpt, used, f"exceeded block budget (max {block.max_tokens:,})")
                text, after, reason = cuts[key]
                action = Action.COMPACTED if text else Action.REMOVED
            elif not text:
                action = Action.REMOVED
                reason = "empty content"
            else:
                reason = f"{block.priority} priority"

            modified = modified or text is not block.content
            parts.append(text)
            decisions.append(
                Decision(
                    block.id,
                    block.type,
                    action,
                    reason,
                    block.priority,
                    before,
                    after,
                    quality=block.quality,
                    method="extractive_truncation" if action == Action.COMPACTED else None,
                )
            )

        ordered = tiers[0] + tiers[1] + tiers[2] + tiers[3]
        survivors = [i for i in ordered if parts[i]]
        output = None
        if by_chars:
            # Count characters across block boundaries before rendering.
            # This avoids temporarily assembling every dropped file twice.
            total_chars = sum(map(len, parts))
            total_chars += max(0, len(survivors) - 1) * len(self.separator)
            output_tokens = max(1, total_chars // 4) if survivors else 0
            input_tokens = output_tokens
            if modified:
                contents = [b.content for b in self._blocks if b.content]
                chars = sum(map(len, contents)) + (len(contents) - 1) * len(self.separator)
                input_tokens = max(1, chars // 4) if contents else 0
        else:
            output = self.separator.join(parts[i] for i in survivors)
            output_tokens = count_tokens(output)
            input_tokens = output_tokens
            if modified:
                input_tokens = count_tokens(
                    self.separator.join(
                        self._blocks[i].content for i in ordered if self._blocks[i].content
                    )
                )

        if output_tokens > self.budget:
            survivors = self._fit(survivors, parts, decisions, strict)
            output = self.separator.join(parts[i] for i in survivors)
            output_tokens = count_tokens(output)
        elif output is None:
            output = self.separator.join(parts[i] for i in survivors)

        report = CompileReport(
            input_blocks=len(self._blocks),
            output_blocks=len(survivors),
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            budget=self.budget,
            compile_time_ms=(time.perf_counter() - started) * 1000,
            decisions=decisions,
            final_order=[self._blocks[i].id for i in survivors],
        )
        return CompiledResult(text=output, report=report)


def _remove_for_budget(decision: Decision) -> None:
    decision.action = Action.REMOVED
    decision.reason = "over total budget"
    decision.tokens_after = 0
    decision.method = None


__all__ = [
    "Action",
    "CompileReport",
    "CompiledResult",
    "ContextPack",
    "Decision",
    "PackBlock",
    "pack_prompt",
]
