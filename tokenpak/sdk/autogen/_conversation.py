# SPDX-License-Identifier: Apache-2.0
"""Standalone conversation helpers shared by autogen-tokenpak and tokenpak-agents."""

from __future__ import annotations

import json
import warnings
from collections.abc import Mapping
from copy import deepcopy
from typing import Any, Dict, List, Optional

from tokenpak.core._limits import check_count, check_text
from tokenpak.orchestration.handoff import HandoffBlock, HandoffManager, HandoffWire, TokenPak
from tokenpak.sdk._context import clip, estimate, select_history

__all__ = ["TokenPakAssistant", "budget_history"]


def _check_json(value: Any, field: str) -> None:
    """Refuse data that the wire, a handoff file or a provider request cannot carry."""
    try:
        json.dumps(value, ensure_ascii=False, allow_nan=False).encode("utf-8")
    except (TypeError, ValueError, RecursionError) as exc:
        raise ValueError(f"{field} must be JSON data with valid UTF-8 text.") from exc


def _check_blocks(blocks: Any) -> list[HandoffBlock]:
    if blocks is None:
        return []
    if not isinstance(blocks, (list, tuple)):
        raise ValueError("extra_blocks must be a list of HandoffBlock objects.")
    for index, block in enumerate(blocks):
        if not isinstance(block, HandoffBlock):
            raise ValueError(f"extra_blocks[{index}] must be a HandoffBlock.")
        for name in ("type", "id", "content"):
            check_text(getattr(block, name), f"extra_blocks[{index}].{name}")
        if not isinstance(block.metadata, Mapping):
            raise ValueError(f"extra_blocks[{index}].metadata must be an object.")
        _check_json(block.metadata, f"extra_blocks[{index}].metadata")
    return list(blocks)


def _history_cost(message: dict[str, Any]) -> int:
    """Charge tool exchanges at their compact JSON size and other turns by content."""
    if message.get("tool_calls") or message.get("function_call"):
        return estimate(message)
    return estimate(message.get("content", ""))


def budget_history(messages: list[dict[str, Any]], budget: int) -> list[dict[str, Any]]:
    """Select a recent suffix and count the ellipsis inside the character estimate."""
    check_count(budget, "budget")
    if not isinstance(messages, (list, tuple)):
        raise ValueError("messages must be a list of message objects.")
    for index, item in enumerate(messages):
        if not isinstance(item, Mapping):
            raise ValueError(f"messages[{index}] must be an object.")
        _check_json(item, f"messages[{index}]")
    if not messages or not budget:
        return []
    # A long tail may still supply useful context. Keep explicit policies and
    # tool exchanges whole, leaving the common selector to reserve them.
    prepared = []
    for index, item in enumerate(messages):
        content = item.get("content", "")
        if (
            isinstance(content, str)
            and item.get("role") not in ("system", "developer", "tool", "function")
            and not item.get("tool_calls")
            and not item.get("function_call")
        ):
            limit = budget if index == len(messages) - 1 else min(budget, 200)
            if len(content) > limit * 4:
                item = {**item, "content": clip(content, limit, 0.25)}
        prepared.append(item)
    # Keep system policy, the latest turn and complete tool exchanges.
    return deepcopy(select_history(prepared, budget, _history_cost))


def _fit_handoff(
    messages: List[Dict[str, Any]],
    budget: int,
    name: str,
    done: str,
    next_task: str,
    extra: Optional[List[HandoffBlock]],
    *,
    joined: bool,
) -> TokenPak:
    """Keep required work, evidence and the latest turn in the rendered budget.

    The standalone API uses one transcript. The bundled assistant uses
    individually addressable history blocks with the original senders.
    """
    check_count(budget, "budget")
    check_text(done, "what_was_done")
    check_text(next_task, "whats_next")
    blocks: list[HandoffBlock] = []
    if done:
        blocks.append(HandoffBlock("summary", "done", done))
    if next_task:
        blocks.append(HandoffBlock("task_state", "next", next_task))
    blocks.extend(_check_blocks(extra))
    limit = budget * 4
    if messages and joined:
        transcript = HandoffBlock(
            "conversation", "history", "", metadata={"agent": name, "budget": budget}
        )
        blocks.insert(0, transcript)
        # Charge a newline for each turn and refund the first one.
        recent = select_history(
            messages,
            limit - len(TokenPak(blocks).to_prompt()) + 1,
            lambda msg: len(msg["role"]) + 3 + len(msg["content"]),
        )
        transcript.content = "\n".join(f"{m['role']}: {m['content']}" for m in recent)
    elif messages:
        remaining = limit - len(TokenPak(blocks).to_prompt())
        count = 0
        for msg in reversed(messages):
            # The cost of msg0..msgN depends only on the number retained.
            heading = TokenPak([HandoffBlock("history", f"msg{count}", "")]).to_prompt()
            size = len(heading) + len(msg["content"]) + (2 if blocks or count else 0)
            if size > remaining:
                if not count:
                    raise ValueError("Latest message and required handoff exceed budget")
                break
            remaining -= size
            count += 1
        blocks[:0] = [
            HandoffBlock("history", f"msg{i}", msg["content"], {"sender": msg["name"]})
            for i, msg in enumerate(messages[-count:])
        ]
    pack = TokenPak(blocks)
    if len(pack.to_prompt()) > limit:
        raise ValueError("Rendered handoff exceeds budget")
    return pack


class TokenPakAssistant:
    """AutoGen-compatible assistant with compression and handoff helpers."""

    def __init__(
        self,
        name: str,
        budget: int = 4000,
        manager: Optional[HandoffManager] = None,
        *,
        agent: Any = None,
        **kwargs,
    ):
        check_count(budget, "budget")
        check_text(name, "name")
        if manager is not None and not callable(getattr(manager, "create_handoff", None)):
            raise ValueError("manager must provide create_handoff().")
        if agent is not None and not callable(getattr(agent, "generate_reply", None)):
            raise ValueError("agent must provide generate_reply().")
        self.agent = agent
        self.name = name
        self.budget = budget
        self.kwargs = kwargs
        self._messages: List[Dict[str, Any]] = []
        self._manager = manager

    def receive_message(
        self,
        message: str | None = None,
        sender: Any = None,
        sender_name: str = "",
        *,
        content: str | None = None,
    ) -> None:
        """Receive message from another participant."""
        if message is not None and content is not None:
            raise ValueError("Provide message or content only")
        value = message if message is not None else content
        check_text(value, "message")
        role = sender_name or (
            sender if isinstance(sender, str) else getattr(sender, "name", "agent")
        )
        check_text(role, "sender_name")
        self._messages.append({"role": role, "content": value})

    def get_messages(self, compress: bool = True) -> List[Dict[str, Any]]:
        """Return current messages."""
        if not isinstance(compress, bool):
            raise ValueError("compress must be a boolean.")
        if compress:
            return self._compress_messages()
        return [message.copy() for message in self._messages]

    def generate_reply(self, prompt: str = "") -> Any:
        """Delegate to a supplied agent. The legacy preview does not run a model."""
        check_text(prompt, "prompt")
        history = self._messages + ([{"role": "user", "content": prompt}] if prompt else [])
        messages = budget_history(history, self.budget)
        if self.agent is not None:
            if prompt and (not messages or messages[-1]["content"] != prompt):
                raise ValueError("Current prompt exceeds the message budget")
            for row in messages:
                if row["role"] not in ("user", "assistant", "system", "developer"):
                    row["name"], row["role"] = row["role"], "user"
            return self.agent.generate_reply(messages=messages)
        warnings.warn(
            "Offline simulation only. Pass agent= to run an agent.", RuntimeWarning, stacklevel=2
        )
        return f"[{self.name} reply based on {len(messages)} messages]"

    def prepare_handoff(
        self,
        to_agent: str = "",
        what_was_done: str = "",
        whats_next: str = "",
        extra_blocks: Optional[List[HandoffBlock]] = None,
        *,
        target: str = "",
        **metadata: Any,
    ) -> str:
        """Create a handoff wire for downstream assistant."""
        check_text(to_agent, "to_agent")
        check_text(target, "target")
        to_agent = to_agent or target
        _check_json(metadata, "metadata")
        pack = _fit_handoff(
            self._messages,
            self.budget,
            self.name,
            what_was_done,
            whats_next,
            extra_blocks,
            joined=True,
        )
        summary = ""
        if what_was_done or whats_next:
            summary = f"Done: {what_was_done} | Next: {whats_next}"

        wire_obj = HandoffWire(
            pack=pack,
            from_agent=self.name,
            to_agent=to_agent,
            summary=summary,
            metadata={**metadata, "what_was_done": what_was_done, "whats_next": whats_next},
        )

        payload = wire_obj.to_wire()
        try:
            if self._manager is None:
                self._manager = HandoffManager()
            self._manager.create_handoff(
                from_agent=self.name,
                to_agent=to_agent,
                what_was_done=what_was_done,
                whats_next=whats_next,
                metadata={"wire_id": wire_obj.id},
            )
        except (OSError, ValueError) as exc:
            warnings.warn(
                f"Wire created but local tracking failed: {exc}", RuntimeWarning, stacklevel=2
            )

        return payload

    def apply_handoff_wire(self, wire: str) -> TokenPak:
        """Apply handoff wire as first message and return its pack."""
        check_text(wire, "wire")
        try:
            handoff = HandoffWire.from_wire(wire)
        except (KeyError, TypeError, AttributeError, RecursionError) as exc:
            raise ValueError(f"Invalid handoff wire: {type(exc).__name__}") from exc
        check_text(handoff.from_agent, "from_agent")
        _check_blocks(handoff.pack.blocks)
        prompt = handoff.pack.to_prompt()
        if prompt:
            self._messages.insert(0, {"role": handoff.from_agent, "content": prompt})
        return handoff.pack

    def _compress_messages(self) -> List[Dict[str, Any]]:
        """Return tail of conversation that fits budget; compress each message."""
        return budget_history(self._messages, self.budget)
