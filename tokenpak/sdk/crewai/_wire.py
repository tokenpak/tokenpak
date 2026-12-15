# SPDX-License-Identifier: Apache-2.0
"""Shared wire-format handoffs for the two standalone CrewAI integrations."""

from __future__ import annotations

import json
import math
import sys
import warnings
from copy import deepcopy
from itertools import islice
from typing import Any

from tokenpak.core._limits import check_count, check_text
from tokenpak.orchestration.handoff import HandoffBlock, HandoffManager, HandoffWire, TokenPak
from tokenpak.sdk._context import check_rate, estimate


class TokenPakHandoff:
    """Fit the final prompt, including headings and additional evidence, to a character-based estimate."""

    def __init__(
        self,
        budget: int = 2000,
        keep_recent: int = 10,
        manager: HandoffManager | None = None,
        *,
        avg_tokens_per_char: float = 0.25,
    ):
        check_count(budget, "budget")
        check_count(keep_recent, "keep_recent")
        check_rate(avg_tokens_per_char)
        self.budget = budget
        self.keep_recent = keep_recent
        self.avg_tokens_per_char = avg_tokens_per_char
        self._manager = manager

    def prepare_handoff(
        self,
        state: dict[str, Any],
        from_agent: str,
        to_agent: str,
        what_was_done: str = "",
        whats_next: str = "",
        extra_blocks: list[HandoffBlock] | None = None,
    ) -> str:
        """Create portable JSON. Preserve all evidence or fail before writing a tracking record."""
        task = HandoffBlock(
            type="task_state", id="state", content="", metadata={"budget": self.budget}
        )
        pack = TokenPak([task, *(extra_blocks or [])])
        task.content = self._compress_state(state, reserved=len(pack.to_prompt()))
        if estimate(pack.to_prompt(), self.avg_tokens_per_char) > self.budget:
            raise ValueError("Rendered handoff exceeds budget")
        wire = HandoffWire(
            pack=pack,
            from_agent=from_agent,
            to_agent=to_agent,
            summary=f"Done: {what_was_done} | Next: {whats_next}"
            if what_was_done or whats_next
            else "",
            metadata={"what_was_done": what_was_done, "whats_next": whats_next},
        )
        payload = wire.to_wire()
        try:
            if self._manager is None:
                self._manager = HandoffManager()
            self._manager.create_handoff(
                from_agent=from_agent,
                to_agent=to_agent,
                what_was_done=what_was_done,
                whats_next=whats_next,
                metadata={"wire_id": wire.id},
            )
        except (ValueError, OSError) as exc:
            warnings.warn(
                f"Wire created but local tracking failed: {exc}", RuntimeWarning, stacklevel=2
            )
        return payload

    def receive_handoff_wire(self, wire: str) -> dict[str, Any]:
        """Read the sender's validated pack and the explicit next action."""
        handoff = HandoffWire.from_wire(wire)
        return {
            "pack": handoff.pack,
            "prompt": handoff.pack.to_prompt(),
            "metadata": handoff.metadata,
            "from_agent": handoff.from_agent,
            "to_agent": handoff.to_agent,
            "summary": handoff.summary,
        }

    def prepare_handoff_dict(self, state: dict[str, Any]) -> dict[str, Any]:
        """Fit recent fields as labelled lines and detach nested state."""
        return self._fit(state, 0)[0]

    def receive_handoff(self, state: dict[str, Any]) -> dict[str, Any]:
        """Keep the historical dictionary interface without sharing mutable values."""
        return deepcopy(state)

    def _compress_state(self, state: dict[str, Any], *, reserved: int = 0) -> str:
        return self._fit(state, reserved)[1]

    def _fit(self, state: dict[str, Any], reserved: int) -> tuple[dict[str, Any], str]:
        """Charge labels and separators. Only free text can be shortened."""
        check_count(self.budget, "budget")
        check_count(self.keep_recent, "keep_recent")
        check_rate(self.avg_tokens_per_char)
        limit = int(min(sys.maxsize, self.budget / self.avg_tokens_per_char))
        if math.ceil(limit * self.avg_tokens_per_char) > self.budget:
            limit -= 1
        remaining = limit - reserved
        if remaining < 0:
            raise ValueError("Handoff evidence and headings exceed budget")
        result = []
        lines = []
        for key in islice(reversed(state), self.keep_recent):
            check_text(key, "state key")
            value = state[key]
            text = (
                value
                if isinstance(value, str)
                else json.dumps(value, sort_keys=True, ensure_ascii=False, allow_nan=False)
            )
            check_text(text, "state value")
            label = f"{key}: "
            room = remaining - len(label) - int(bool(lines))
            if len(text) > room:
                if lines:
                    break
                if not isinstance(value, str) or room < 4:
                    raise ValueError("Latest handoff field exceeds budget")
                value = text = text[: room - 3] + "..."
            result.append((key, deepcopy(value)))
            lines.append(label + text)
            remaining = room - len(text)
        return dict(reversed(result)), "\n".join(reversed(lines))
