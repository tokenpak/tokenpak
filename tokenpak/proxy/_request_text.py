# SPDX-License-Identifier: Apache-2.0
"""The text visible to local count, forecast and session reroute estimates."""

from __future__ import annotations

import json
from collections.abc import Iterator, Mapping
from typing import Any, Literal

Section = Literal["system", "history", "current"]


def has_request_content(body: Mapping[str, Any]) -> bool:
    if "messages" in body:
        return isinstance(body["messages"], list)
    return isinstance(body.get("input"), (str, list))


def request_messages(body: Mapping[str, Any]) -> list[Any]:
    """View Responses input as turns without changing any provider-bound object."""
    if "messages" in body:
        messages = body["messages"]
        return messages if isinstance(messages, list) else []
    inputs = body.get("input")
    if isinstance(inputs, str):
        return [{"role": "user", "content": inputs}]
    return inputs if isinstance(inputs, list) else []


def output_limit(body: Mapping[str, Any]) -> int | None:
    for field in ("max_tokens", "max_output_tokens", "max_completion_tokens"):
        value = body.get(field)
        if type(value) is int and value > 0:
            return value
    return None


def _function_text(function: Mapping[str, Any]) -> Iterator[str]:
    name = function.get("name")
    if isinstance(name, str) and name:
        yield name
    arguments = function.get("arguments", function.get("input"))
    if isinstance(arguments, (dict, list)):
        yield json.dumps(arguments, ensure_ascii=False, separators=(",", ":"))
    elif isinstance(arguments, str) and arguments:
        yield arguments


def _marker(value: object) -> str:
    """The lifetime that a cache marker asks for, empty without a marker."""
    if not value:
        return ""
    return "1h" if isinstance(value, Mapping) and value.get("ttl") == "1h" else "5m"


def _content_parts(value: object) -> Iterator[tuple[str, str]]:
    """Walk nested text blocks, keeping cache markers and skipping opaque data."""
    pending = [(value, "")]
    while pending:
        block, marked = pending.pop()
        if isinstance(block, str):
            if block:
                yield block, marked
        elif isinstance(block, list):
            pending.extend((item, marked) for item in reversed(block))
        elif isinstance(block, Mapping):
            if block.get("cache_control"):
                # A marker counts even on a block with no text, such as an image.
                marked = _marker(block["cache_control"])
                yield "", marked
            kind = block.get("type")
            if kind in (
                "tool_use",
                "server_tool_use",
                "mcp_tool_use",
                "function_call",
                "custom_tool_call",
            ):
                for argument in _function_text(block):
                    yield argument, marked
            elif kind in ("function_call_output", "custom_tool_call_output"):
                pending.append((block.get("output"), marked))
            elif kind == "document":
                source = block.get("source")
                if isinstance(source, Mapping):
                    if source.get("type") == "text":
                        pending.append((source.get("data"), marked))
                    elif source.get("type") == "content":
                        pending.append((source.get("content"), marked))
            elif kind in ("text", "input_text", "output_text", "summary_text", None):
                text = block.get("text")
                if isinstance(text, str) and text:
                    yield text, marked
                elif "content" in block:
                    pending.append((block["content"], marked))
            elif kind == "thinking":
                thought = block.get("thinking")
                if isinstance(thought, str) and thought:
                    yield thought, marked
            elif kind == "search_result":
                # The provider bills the source and title beside the content.
                # Citation settings and cited_text are not billed input.
                pending.append((block.get("content"), marked))
                pending.extend((block.get(field), marked) for field in ("title", "source"))
            elif kind in ("message", "tool_result", "mcp_tool_result"):
                pending.append((block.get("content"), marked))
            else:
                # Count any other block as origin/main did: its text or content.
                fallback = block.get("text") or block.get("content")
                if fallback:
                    yield str(fallback), marked


def _tool_parts(tools: object) -> Iterator[tuple[str, str]]:
    if not isinstance(tools, list):
        return
    for tool in tools:
        if not isinstance(tool, Mapping):
            continue
        marked = _marker(tool.get("cache_control"))
        function = tool.get("function", tool)
        if isinstance(function, Mapping):
            marked = marked or _marker(function.get("cache_control"))
        if marked:
            yield "", marked
        if not isinstance(function, Mapping):
            continue
        for field in ("name", "description"):
            value = function.get(field)
            if isinstance(value, str) and value:
                yield value, marked
        schema = function.get("input_schema", function.get("parameters"))
        if isinstance(schema, dict):
            yield json.dumps(schema, ensure_ascii=False, separators=(",", ":")), marked


def _message_parts(message: object) -> Iterator[tuple[str, str]]:
    yield from _content_parts(message)
    if not isinstance(message, Mapping):
        return
    # Chat Completions attaches calls beside the assistant's content.
    calls = message.get("tool_calls")
    if isinstance(calls, list):
        for call in calls:
            if isinstance(call, Mapping) and isinstance(call.get("function"), Mapping):
                for text in _function_text(call["function"]):
                    yield text, ""
    legacy = message.get("function_call")
    if isinstance(legacy, Mapping):
        for text in _function_text(legacy):
            yield text, ""


def request_parts(body: Mapping[str, Any]) -> Iterator[tuple[Section, str, str]]:
    """Yield the section, text and explicit cache marker ("5m", "1h") of each component.

    A marked block yields empty text as well, so a marker never depends on text.
    The order is that of the provider's cache: tools, system prompt, messages.
    """
    for text, marked in _tool_parts(body.get("tools", body.get("functions"))):
        yield "system", text, marked
    for text, marked in _content_parts(body.get("system", body.get("instructions"))):
        yield "system", text, marked
    messages = request_messages(body)
    for index, message in enumerate(messages):
        section: Section
        if isinstance(message, Mapping) and message.get("role") in ("system", "developer"):
            section = "system"
        else:
            section = "current" if index == len(messages) - 1 else "history"
        for text, marked in _message_parts(message):
            yield section, text, marked
    if body.get("cache_control"):
        # Automatic caching: the provider puts the marker behind the last block.
        yield "current", "", _marker(body["cache_control"])
