"""AutoGen conversation context compression via TokenPak."""

import inspect
import json
from copy import deepcopy
from dataclasses import dataclass
from functools import wraps
from typing import Any, Callable, Dict, List, Optional

from tokenpak.core._limits import check_count, check_text
from tokenpak.sdk._context import select_history

from .message import compress_messages


@dataclass
class TokenPakCompressionReport:
    """Report of compression metrics for an AutoGen conversation."""

    agent_name: str
    original_tokens: int
    compressed_tokens: int
    compression_ratio: float
    messages_compressed: int
    tools_compressed: int
    system_prompt_length: int

    def to_dict(self) -> Dict[str, Any]:
        """Convert report to dictionary."""
        return {
            "agent_name": self.agent_name,
            "original_tokens": self.original_tokens,
            "compressed_tokens": self.compressed_tokens,
            "compression_ratio": f"{self.compression_ratio:.2%}",
            "messages_compressed": self.messages_compressed,
            "tools_compressed": self.tools_compressed,
            "system_prompt_length": self.system_prompt_length,
        }

    def __str__(self) -> str:
        """Human-readable compression report."""
        return (
            f"TokenPak Compression Report ({self.agent_name})\n"
            f"  Original tokens: {self.original_tokens}\n"
            f"  Compressed tokens: {self.compressed_tokens}\n"
            f"  Compression ratio: {self.compression_ratio:.2%}\n"
            f"  Messages compressed: {self.messages_compressed}\n"
            f"  Tools compressed: {self.tools_compressed}\n"
            f"  System prompt length: {self.system_prompt_length}"
        )


@dataclass
class AgentContextConfig:
    """Configuration for per-agent context compression."""

    max_tokens: int = 4096
    preserve_recent_messages: int = 5
    compress_system_prompt: bool = True
    compress_tools: bool = True
    compress_history: bool = True


@dataclass
class _Binding:
    agent: Any
    target: Any
    method: str
    original: Any
    wrapper: Any
    name: str
    inherited: bool


def _message_info(message: Any) -> dict[str, Any]:
    """Measure a native AgentChat message without converting the value sent to the model."""
    if isinstance(message, dict):
        size = len(_encode(message))
        kind, role = message.get("type"), message.get("role")
        calls = message.get("tool_calls") or message.get("function_call")
        content = message.get("content")
    elif callable(getattr(message, "model_dump_json", None)):
        size = len(message.model_dump_json())
        kind, role = getattr(message, "type", None), None
        content = getattr(message, "content", None)
        calls = False
    else:
        raise TypeError("Expected a model message with model_dump_json() or a dictionary")
    if kind == "SystemMessage":
        role = "system"
    elif kind == "FunctionExecutionResultMessage":
        role = "tool"
    elif kind == "AssistantMessage" and isinstance(content, list):
        calls = True
    return {"message": message, "role": role, "tool_calls": bool(calls), "size": size + 1}


class TokenPakConversationHook:
    """Budget AgentChat model history or a custom agent's get_context() dictionary.

    Native history budgets include the serialized message list. Reserve space
    separately for system messages and tools appended by the agent itself.
    """

    def __init__(self) -> None:
        self.agents_patched: List[str] = []
        self.reports: Dict[str, TokenPakCompressionReport] = {}
        self._originals: dict[int, _Binding] = {}

    def compress_agent(
        self,
        agent: Any,
        config: Optional[AgentContextConfig] = None,
    ) -> None:
        """Patch one context instance. Repeated installation on the same agent is a no-op."""
        key = id(agent)
        if key in self._originals:
            return
        settings = config or AgentContextConfig()
        name = getattr(agent, "name", "unknown")
        target, method = agent, "get_context"
        transform: Callable[[Any, str, AgentContextConfig], Any] = self._compress_context
        if not callable(getattr(agent, method, None)):
            target, method = getattr(agent, "model_context", None), "get_messages"
            transform = self._select_model_messages
        original = getattr(target, method, None)
        if not callable(original):
            raise TypeError("Agent needs get_context() or model_context.get_messages()")
        if any(entry.target is target for entry in self._originals.values()):
            raise ValueError("This model context is already attached to another agent")

        @wraps(original)
        def compressed_get_context(*args: Any, **kwargs: Any) -> Any:
            return transform(original(*args, **kwargs), name, settings)

        @wraps(original)
        async def async_get_context(*args: Any, **kwargs: Any) -> Any:
            return transform(await original(*args, **kwargs), name, settings)

        wrapper = (
            async_get_context if inspect.iscoroutinefunction(original) else compressed_get_context
        )
        inherited = (
            hasattr(target, "__dict__")
            and method not in vars(target)
            and inspect.isfunction(getattr(type(target), method, None))
        )
        setattr(target, method, wrapper)
        self._originals[key] = _Binding(agent, target, method, original, wrapper, name, inherited)
        self.agents_patched.append(name)

    def restore_agent(self, agent: Any) -> None:
        """Restore the original callable without overwriting a newer external patch."""
        entry = self._originals.pop(id(agent), None)
        if entry:
            if getattr(entry.target, entry.method, None) is entry.wrapper:
                if entry.inherited:
                    delattr(entry.target, entry.method)
                else:
                    setattr(entry.target, entry.method, entry.original)
            self.agents_patched.remove(entry.name)

    def _select_model_messages(
        self, messages: list[Any], agent_name: str, config: AgentContextConfig
    ) -> list[Any]:
        """Select a view over native messages. Never edit the agent's stored conversation."""
        self.reports.pop(agent_name, None)
        check_count(config.max_tokens, "max_tokens")
        check_count(config.preserve_recent_messages, "preserve_recent_messages")
        if not isinstance(messages, list):
            raise TypeError("model_context.get_messages() must return a list")
        rows = [_message_info(item) for item in messages]
        # Each row includes one comma. Add one bracket here to account for
        # both array delimiters, then the extra character for an empty list.
        size = 1 + sum(row["size"] for row in rows) + int(not rows)
        limit = config.max_tokens * 4
        selected = rows
        if size > limit and config.compress_history and rows:
            selected = select_history(
                rows,
                limit - 1,
                lambda row: row["size"],
                keep_recent=max(1, config.preserve_recent_messages),
                field="max_tokens",
            )
        after = 1 + sum(row["size"] for row in selected) + int(not selected)
        if after > limit:
            raise ValueError("Required model context exceeds max_tokens")
        before_tokens, after_tokens = (size + 3) // 4, (after + 3) // 4
        self.reports[agent_name] = TokenPakCompressionReport(
            agent_name=agent_name,
            original_tokens=before_tokens,
            compressed_tokens=after_tokens,
            compression_ratio=(before_tokens - after_tokens) / before_tokens,
            messages_compressed=len(rows) - len(selected),
            tools_compressed=0,
            system_prompt_length=0,
        )
        return [row["message"] for row in selected]

    def get_report(self, agent_name: str) -> Optional[TokenPakCompressionReport]:
        """Return the last successful compression for this display name."""
        return self.reports.get(agent_name)

    def _compress_context(
        self, context: Dict[str, Any], agent_name: str, config: AgentContextConfig
    ) -> Dict[str, Any]:
        self.reports.pop(agent_name, None)
        check_count(config.max_tokens, "max_tokens")
        check_count(config.preserve_recent_messages, "preserve_recent_messages")
        if not isinstance(context, dict):
            raise TypeError("get_context must return a dictionary")
        original_tokens = self._estimate_tokens(_encode(context))
        result = dict(context)
        messages_compressed = tools_compressed = 0
        if config.compress_system_prompt and isinstance(result.get("system_prompt"), str):
            result["system_prompt"] = self._normalize_text(result["system_prompt"])
        if config.compress_tools and isinstance(context.get("tools"), list):
            result["tools"] = deepcopy(context["tools"])
            for before, tool in zip(context["tools"], result["tools"]):
                if isinstance(tool, dict):
                    _normalize_descriptions(tool)
                    tools_compressed += int(tool != before)
        if config.compress_history and isinstance(context.get("messages"), list):
            messages = list(context["messages"])
            cutoff = max(0, len(messages) - config.preserve_recent_messages)
            changed = set()
            for i, msg in enumerate(messages[:cutoff]):
                if (
                    isinstance(msg, dict)
                    and isinstance(msg.get("content"), str)
                    and msg.get("role") not in ("system", "developer", "tool", "function")
                    and not msg.get("tool_calls")
                    and not msg.get("function_call")
                ):
                    content = self._normalize_text(msg["content"])
                    if content != msg["content"]:
                        messages[i] = {**msg, "content": content}
                        changed.add(id(messages[i]))
            result["messages"] = []
            # An empty array already includes both brackets. Reserve a comma
            # per retained item and refund one comma for the first item.
            available = config.max_tokens * 4 - len(_encode(result)) + 1
            if all(isinstance(msg, dict) for msg in messages):
                messages = select_history(
                    messages,
                    available,
                    lambda msg: len(_encode(msg)) + 1,
                    keep_recent=config.preserve_recent_messages,
                    field="max_tokens",
                )
            messages_compressed = len(context["messages"]) - len(messages)
            messages_compressed += sum(id(msg) in changed for msg in messages)
            result["messages"] = messages
        compressed_tokens = self._estimate_tokens(_encode(result))
        if compressed_tokens > config.max_tokens:
            raise ValueError("Required context exceeds max_tokens")
        prompt = result.get("system_prompt")
        self.reports[agent_name] = TokenPakCompressionReport(
            agent_name=agent_name,
            original_tokens=original_tokens,
            compressed_tokens=compressed_tokens,
            compression_ratio=(original_tokens - compressed_tokens) / original_tokens,
            messages_compressed=messages_compressed,
            tools_compressed=tools_compressed,
            system_prompt_length=len(prompt) if isinstance(prompt, str) else 0,
        )
        return result

    @staticmethod
    def _normalize_text(text: str) -> str:
        if "```" in text or "~~~" in text or "\t" in text or "`" in text:
            return text
        # Preserve common unfenced code, stack traces, patches and structured data.
        if any(c in text for c in ("=", "{", "}", ";", "\n    ", ":\n", "\n+", "\n-", "\n#")):
            return text
        return " ".join(text.split())

    @staticmethod
    def _estimate_tokens(text: str) -> int:
        return max(1, (len(text) + 3) // 4)


def _encode(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":"))


def _normalize_descriptions(tool: dict[str, Any]) -> None:
    """Normalize schema descriptions on a private copy, leaving defaults and examples alone."""
    if isinstance(tool.get("description"), str):
        tool["description"] = TokenPakConversationHook._normalize_text(tool["description"])
    for key in ("function", "parameters", "items"):
        if isinstance(tool.get(key), dict):
            _normalize_descriptions(tool[key])
    props = tool.get("properties")
    if isinstance(props, dict):
        for prop in props.values():
            if isinstance(prop, dict):
                _normalize_descriptions(prop)


class TokenPakAssistant:
    """Lightweight AutoGen-compatible assistant with TokenPak budget management.

    Provides message receiving, context compression, and handoff integration
    for AutoGen multi-agent workflows.
    """

    def __init__(self, name: str, budget: int = 4000, manager=None):
        check_count(budget, "budget")
        self.name = name
        self.budget = budget
        self.manager = manager
        self._messages: List[Dict[str, Any]] = []

    def receive_message(self, content: str, sender_name: str = "user") -> None:
        """Record an incoming message."""
        check_text(content, "content")
        check_text(sender_name, "sender_name")
        self._messages.append({"role": "user", "name": sender_name, "content": content})

    def get_messages(self, compress: bool = False) -> List[Dict[str, Any]]:
        """Return messages, optionally compressed to budget."""
        if not compress or not self._messages:
            return [message.copy() for message in self._messages]
        return [message.copy() for message in compress_messages(self._messages, budget=self.budget)]

    def prepare_handoff(
        self,
        to_agent: str = "",
        target: str = "",
        what_was_done: str = "",
        whats_next: str = "",
        extra_blocks: Optional[List[Any]] = None,
        **kwargs,
    ) -> str:
        """Prepare a HandoffWire JSON string for another agent.

        Args:
            to_agent: Target agent name (preferred)
            target: Alias for to_agent (legacy)
            what_was_done: Summary of completed work
            whats_next: Summary of what the receiving agent should do
            extra_blocks: Optional list of HandoffBlock objects to include
            **kwargs: Additional metadata

        Returns:
            HandoffWire JSON string
        """
        from tokenpak.orchestration.handoff import HandoffWire

        from ._conversation import _fit_handoff

        recipient = to_agent or target
        pack = _fit_handoff(
            self._messages,
            self.budget,
            self.name,
            what_was_done,
            whats_next,
            extra_blocks,
            joined=False,
        )
        wire = HandoffWire(
            pack=pack,
            from_agent=self.name,
            to_agent=recipient,
            summary=what_was_done,
            metadata={**kwargs, "whats_next": whats_next},
        )
        payload = wire.to_wire()
        if self.manager is not None:
            self.manager.create_handoff(
                from_agent=self.name,
                to_agent=recipient,
                what_was_done=what_was_done,
                whats_next=whats_next,
                metadata={"wire_id": wire.id},
            )
        return payload

    def apply_handoff_wire(self, wire: str) -> List[Dict[str, Any]]:
        """Apply a HandoffWire JSON string, loading its context into this agent.

        Returns:
            List of loaded message dicts
        """
        from tokenpak.orchestration.handoff import HandoffWire

        hw = HandoffWire.from_wire(wire)
        msgs = []
        for block in hw.pack.blocks:
            if block.type in (
                "history",
                "conversation",
                "summary",
                "task_state",
                "evidence",
                "code",
                "memory",
            ):
                sender = block.metadata.get("sender") if block.type == "history" else None
                name = sender if isinstance(sender, str) and sender.strip() else hw.from_agent
                msg = {"role": "user", "content": block.content, "name": name}
                self._messages.append(msg)
                msgs.append(msg.copy())
        return msgs


__all__ = [
    "AgentContextConfig",
    "TokenPakAssistant",
    "TokenPakCompressionReport",
    "TokenPakConversationHook",
]
