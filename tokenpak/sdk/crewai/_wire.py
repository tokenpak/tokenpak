# SPDX-License-Identifier: Apache-2.0
"""Shared wire-format handoffs for the two standalone CrewAI integrations.

crewai-tokenpak and tokenpak-agents import ``TokenPakHandoff`` from here. The
bundled ``tokenpak.sdk.crewai.handoff.TokenPakHandoff`` keeps its own
dictionary-only behavior.
"""

from __future__ import annotations

import json
import math
import sys
import warnings
from collections.abc import Mapping
from copy import deepcopy
from itertools import islice
from typing import Any

from tokenpak.core._limits import check_count, check_text
from tokenpak.orchestration.handoff import HandoffBlock, HandoffManager, HandoffWire, TokenPak
from tokenpak.sdk._context import check_rate, estimate

__all__ = ["TokenPakHandoff"]


def _check_json(value: Any, field: str) -> str:
    """Return compact-enough JSON text, or name the field that a wire cannot carry."""
    try:
        text = json.dumps(value, sort_keys=True, ensure_ascii=False, allow_nan=False)
        text.encode("utf-8")
    except (TypeError, ValueError, RecursionError) as exc:
        raise ValueError(f"{field} must be JSON data with valid UTF-8 text.") from exc
    return text


def _check_blocks(blocks: Any, field: str) -> list[HandoffBlock]:
    if blocks is None:
        return []
    if not isinstance(blocks, (list, tuple)):
        raise ValueError(f"{field} must be a list of HandoffBlock objects.")
    for index, block in enumerate(blocks):
        where = f"{field}[{index}]"
        if not isinstance(block, HandoffBlock):
            raise ValueError(f"{where} must be a HandoffBlock.")
        for name in ("type", "id", "content"):
            check_text(getattr(block, name), f"{where}.{name}")
        if not isinstance(block.metadata, Mapping):
            raise ValueError(f"{where}.metadata must be an object.")
        _check_json(block.metadata, f"{where}.metadata")
    return list(blocks)


def _check_state(state: Any) -> None:
    if not isinstance(state, Mapping):
        raise ValueError("state must be an object.")


def _read_wire(wire: Any) -> HandoffWire:
    """Parse a wire and refuse any shape that the sender could not have written."""
    check_text(wire, "wire")
    try:
        payload = json.loads(wire)
    except (ValueError, RecursionError) as exc:
        raise ValueError("Invalid handoff wire: not JSON.") from exc
    if not isinstance(payload, dict):
        raise ValueError("Invalid handoff wire: expected an object.")
    for key in ("metadata", "pack"):
        if key in payload and not isinstance(payload[key], dict):
            raise ValueError(f"Invalid handoff wire: {key} must be an object.")
    blocks = payload.get("pack", {}).get("blocks", [])
    if not isinstance(blocks, list) or not all(isinstance(b, dict) for b in blocks):
        raise ValueError("Invalid handoff wire: pack.blocks must be a list of objects.")
    try:
        handoff = HandoffWire.from_wire(wire)
    except (KeyError, TypeError, AttributeError, RecursionError) as exc:
        raise ValueError(f"Invalid handoff wire: {type(exc).__name__}") from exc
    for name in ("from_agent", "to_agent", "summary"):
        check_text(getattr(handoff, name), name)
    _check_json(handoff.metadata, "metadata")
    _check_blocks(handoff.pack.blocks, "pack.blocks")
    return handoff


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
        if manager is not None and not callable(getattr(manager, "create_handoff", None)):
            raise ValueError("manager must provide create_handoff().")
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
        _check_state(state)
        check_text(from_agent, "from_agent")
        check_text(to_agent, "to_agent")
        check_text(what_was_done, "what_was_done")
        check_text(whats_next, "whats_next")
        extra = _check_blocks(extra_blocks, "extra_blocks")
        task = HandoffBlock(
            type="task_state", id="state", content="", metadata={"budget": self.budget}
        )
        pack = TokenPak([task, *extra])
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
        handoff = _read_wire(wire)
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
        _check_state(state)
        return deepcopy(state)

    def _compress_state(self, state: dict[str, Any], *, reserved: int = 0) -> str:
        return self._fit(state, reserved)[1]

    def _fit(self, state: dict[str, Any], reserved: int) -> tuple[dict[str, Any], str]:
        """Charge labels and separators. Only free text can be shortened."""
        check_count(self.budget, "budget")
        check_count(self.keep_recent, "keep_recent")
        check_rate(self.avg_tokens_per_char)
        _check_state(state)
        limit = int(min(sys.maxsize, self.budget / self.avg_tokens_per_char))
        if math.ceil(limit * self.avg_tokens_per_char) > self.budget:
            limit -= 1
        remaining = limit - reserved
        if remaining < 0:
            raise ValueError("Handoff evidence and headings exceed budget")
        result = []
        lines: list[str] = []
        for key in islice(reversed(list(state)), self.keep_recent):
            check_text(key, "state key")
            value = state[key]
            if isinstance(value, str):
                check_text(value, "state value")
                text = value
            else:
                text = _check_json(value, "state value")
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
