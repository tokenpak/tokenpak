# SPDX-License-Identifier: Apache-2.0
"""Which question a reply belongs to, read from the user turn itself.

A user turn is everything the user sent since the last answer of the model. A
client keeps a refused question in it, so the turn can hold earlier questions
and replies in front of the newest one, as blocks of one message or as messages
of their own. TokenPakGuard records each question it asks about, and a reply
belongs to the last one of them in its turn. Nothing else is recovered from the
history: when that question is not the held one, the reply acts on nothing.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, replace
from typing import Any, Optional

from tokenpak.core import shared_json

from ._gemini import guard_view
from .contracts import TIPDirective
from .directive import parse_directive
from .intent import _NEGATIVE, _POSITIVE, _normalize, _typed

__all__: list[str] = []


@dataclass(frozen=True)
class Part:
    """One piece of the user turn that is not background information."""

    message: int
    block: int  # -1 when the content of the message is a string
    text: Optional[str]  # without its directives; None for a file or a tool result
    tip: Optional[TIPDirective]
    media: bool

    @property
    def withdraws(self) -> bool:
        """Whether the user stopped something with this text. An estimate stops nothing."""
        if self.tip and self.tip.estimate_only:
            return False
        return bool(self.tip and self.tip.cancel) or _normalize(self.text or "") in _NEGATIVE

    @property
    def approves(self) -> bool:
        """Whether this text alone is an approval."""
        if self.withdraws or self.tip and self.tip.estimate_only:
            return False
        allows = bool(self.tip and (self.tip.allow_scope or self.tip.bypass))
        return allows or _normalize(self.text or "") in _POSITIVE


@dataclass(frozen=True)
class Turn:
    """The newest user turn. ``keys[n]`` identifies its first ``n + 1`` parts."""

    parts: tuple[Part, ...] = ()
    keys: tuple[str, ...] = ()
    #: Identifies the conversation and what the user typed in front of the turn.
    before: str = ""
    #: False when an answer or the result of a tool follows the last text of the user.
    newest: bool = True
    #: Identifies the ``conversation`` that the request names, or "" without one.
    conversation: str = ""


def _directives(text: str) -> tuple[Optional[TIPDirective], str]:
    first, rest = parse_directive(text)
    found = first
    while found is not None:
        found, rest = parse_directive(rest)
    return first, rest


def _history(view: dict[str, Any]) -> list[Any]:
    for name in ("messages", "input"):
        history = view.get(name)
        if isinstance(history, str):
            return [{"role": "user", "content": history}]
        if isinstance(history, list) and history:
            return history
    return []


def read_turn(body: bytes) -> Turn:
    """Read the newest user turn of a request, in one pass over it.

    The identity is the same for the Messages, Chat Completions and Responses
    shapes of a text, and for one message with blocks or several messages.
    """
    try:
        parsed = shared_json.read(body, "replace")
        view = guard_view(parsed) if isinstance(parsed, dict) else {}
        history = _history(view)
    except (ValueError, AttributeError):
        return Turn()
    start = len(history)
    newest = True
    seen_user = False
    for index in range(len(history) - 1, -1, -1):
        item = history[index]
        role = item.get("role") if isinstance(item, dict) else None
        if role in ("system", "developer"):
            continue
        if role == "user":
            start, seen_user = index, True
        elif seen_user:
            break
        elif role or not isinstance(item, dict) or str(item.get("type")).endswith("_output"):
            newest = False  # Codex can also send a call without a result behind the text.
    from .usage_anchor import _add

    before = hashlib.sha256()
    for name in ("previous_response_id", "conversation"):
        if view.get(name) is not None:
            before.update(json.dumps([name, view[name]]).encode())
    named = view.get("conversation")
    if isinstance(named, dict):  # The API takes an id and an object with that id.
        named = named.get("id")
    conversation = hashlib.sha256(json.dumps(named).encode()).hexdigest() if named else ""
    for item in history[:start]:
        if isinstance(item, dict) and item.get("role") == "user":
            content = item.get("content")
            for block in content if isinstance(content, list) else [content]:
                if typed := _typed(block):
                    before.update(f"t{len(typed)}:{typed}".encode("utf-8", "surrogatepass"))
    parts: list[Part] = []
    keys: list[str] = []
    digest = hashlib.sha256(b"user turn")
    for index in range(start, len(history)):
        item = history[index]
        if not isinstance(item, dict) or item.get("role") != "user":
            continue
        content = item.get("content")
        blocks = list(enumerate(content)) if isinstance(content, list) else [(-1, content)]
        for number, block in blocks:
            kind = block.get("type", "text") if isinstance(block, dict) else "text"
            tip = None
            text: Optional[str] = None
            media = False
            if kind in ("text", "input_text"):
                typed = _typed(block)
                if not typed:
                    continue
                tip, rest = _directives(typed)
                text = rest.strip()
                if text:
                    digest.update(f"t{len(text)}:{text}".encode("utf-8", "surrogatepass"))
            elif kind == "tool_result":
                digest.update(f"r{block.get('tool_use_id')}:".encode("utf-8", "surrogatepass"))
            else:
                media = True
                digest.update(b"m:")
                _add(digest, block)
            parts.append(Part(index, number, text, tip, media))
            keys.append(digest.copy().hexdigest())
    return Turn(tuple(parts), tuple(keys), before.hexdigest(), newest, conversation)


def newest_item(body: bytes) -> tuple[str, str]:
    """What the newest item of a request is, and which tool call a result answers.

    It is a ``question`` (a text of the user), a ``tool_result``, or ``unknown``. Files and
    background information in a user message do not count. A result without the id of its
    call has its position in the history instead.
    """
    history = _history(guard_view(shared_json.read(body, "replace")))
    for index in range(len(history) - 1, -1, -1):
        item = history[index]
        if not isinstance(item, dict):
            break
        role = item.get("role")
        if role in ("system", "developer"):
            continue
        if role in ("tool", "function") or not role and str(item.get("type")).endswith("_output"):
            return "tool_result", str(item.get("call_id") or item.get("tool_call_id") or index)
        if role != "user":
            break
        content = item.get("content")
        for block in reversed(content if isinstance(content, list) else [content]):
            if isinstance(block, dict) and block.get("type") == "tool_result":
                return "tool_result", str(block.get("tool_use_id") or index)
            if _typed(block):
                return "question", ""
    return "unknown", ""


def published_turns(body: bytes, turn: Turn) -> list[str]:
    """``intent.approval_turn`` of the request up to each part of the turn.

    A hold of an earlier release has no other record of its question.
    """
    view = guard_view(shared_json.read(body, "replace"))
    earlier = json.dumps([view.get("previous_response_id"), view.get("conversation")])
    digest = hashlib.sha256(f"[{earlier}, [".encode())
    comma = b""
    found: list[str] = []
    ends = {(part.message, part.block) for part in turn.parts}
    for index, item in enumerate(_history(view)):
        if not isinstance(item, dict) or item.get("role") != "user":
            continue
        content = item.get("content")
        for number, block in enumerate(content) if isinstance(content, list) else [(-1, content)]:
            text = _typed(block)
            if text:
                digest.update(comma + json.dumps(text).encode())
                comma = b", "
            if (index, number) in ends:
                whole = digest.copy()
                whole.update(b"]]")
                found.append(whole.hexdigest())
    return found


def strip_turn(body: bytes, turn: Turn) -> bytes:
    """The request without the control directives in its newest user turn.

    A text that was only a directive goes away with its block, or with its
    message, because providers refuse an empty text. The last one stays.
    """
    marked = [part for part in turn.parts if part.tip is not None]
    if not marked:
        return body
    own = json.loads(body.decode("utf-8", errors="replace"))
    view = guard_view(own)
    history = _history(view)
    if isinstance(view.get("input"), str) and not view.get("messages"):
        own["input"] = _directives(view["input"])[1]
        return json.dumps(own).encode("utf-8")
    drop: list[tuple[int, int]] = []
    for part in marked:
        message = history[part.message]
        holder = message if part.block < 0 else message["content"][part.block]
        name = "content" if part.block < 0 else "text"
        if isinstance(holder, str):
            continue
        holder[name] = _directives(holder[name])[1]
        if not holder[name].strip() and part is not turn.parts[-1]:
            drop.append((part.message, part.block))
    if view is own:  # A Gemini view only shares its text parts with the request.
        for index, number in reversed(drop):
            if number >= 0:
                del history[index]["content"][number]
            if number < 0 or not history[index]["content"]:
                del history[index]
    return json.dumps(own).encode("utf-8")


def limits_of(tip: Optional[TIPDirective], *, estimate: bool = False) -> Optional[TIPDirective]:
    """What a directive still says when it can no longer approve: its ceilings."""
    if tip is None:
        return None
    asks = estimate and tip.estimate_only
    if tip.max_cost_usd is None and tip.max_tokens is None and not asks:
        return None
    return TIPDirective(
        raw=tip.raw,
        max_cost_usd=tip.max_cost_usd,
        max_tokens=tip.max_tokens,
        estimate_only=asks,
        limit_only=True,
    )


def with_limits(
    tip: Optional[TIPDirective], limits: Optional[TIPDirective]
) -> Optional[TIPDirective]:
    """``tip`` with the lower of both ceilings. It never approves more than before."""
    if limits is None or tip is None:
        return tip or limits

    def lower(one: Any, other: Any) -> Any:
        return min((value for value in (one, other) if value is not None), default=None)

    acts = tip.allow_scope or tip.bypass or tip.max_cost_usd is not None
    acts = acts or tip.max_tokens is not None
    return replace(
        tip,
        max_cost_usd=lower(tip.max_cost_usd, limits.max_cost_usd),
        max_tokens=lower(tip.max_tokens, limits.max_tokens),
        estimate_only=tip.estimate_only or limits.estimate_only,
        limit_only=tip.limit_only or not acts,
    )
