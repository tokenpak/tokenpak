# SPDX-License-Identifier: Apache-2.0
"""Yes/No intent parser for spend guard approval flow.

Used only when a session has a pending block. Looks at the LAST user-text
segment of the new request body and matches it against curated positive /
negative token sets. Failing closed: anything that isn't a clean match
returns ``AMBIGUOUS`` and the user is re-prompted.
"""

from __future__ import annotations

import hashlib
import json
import re
import string
from enum import Enum
from typing import Iterator, Optional

from tokenpak.core import shared_json

from ._gemini import guard_view


class Intent(Enum):
    POSITIVE = "positive"
    NEGATIVE = "negative"
    AMBIGUOUS = "ambiguous"


_TAG = re.compile(r"<(task-notification|system-reminder)\b", re.I)
_END_TAG = re.compile(r"</(task-notification|system-reminder)\s*>", re.I)


def _name(tag: re.Match[str]) -> str:
    return tag[1].replace("\u0130", "i").lower()  # Like a back reference with ``re.I``.


def _background(text: str) -> Iterator[tuple[int, int]]:
    """The start and the end of each piece of background information.

    It has a start tag with any attributes, and ends at the next end tag of the same name. This
    reads the text once, also when many start tags have no end.
    """
    ends: dict[str, Optional[re.Match[str]]] = {}  # The next end tag of each name.
    bracket = end = 0
    for tag in _TAG.finditer(text):
        if tag.start() < end:
            continue
        if bracket < tag.end():
            bracket = text.find(">", tag.end())
            if bracket < 0:
                return
        name = _name(tag)
        found = ends.get(name)
        if name not in ends or found and found.start() < bracket:
            tags = _END_TAG.finditer(text, bracket)
            found = ends[name] = next((one for one in tags if _name(one) == name), None)
        if found:
            end = found.end()
            yield tag.start(), end


def human_text(text: str) -> str:
    kept, at = [], 0
    for start, end in _background(text):
        kept.append(text[at:start])
        at = end
    return ("".join(kept) + text[at:]).strip()


def human_start(text: str) -> int:
    """Where ``human_text`` starts, behind background information. 0 with none in front of it."""
    at = 0
    for start, end in _background(text):
        if text[at:start].strip():
            break
        at = end
    return len(text) - len(text[at:].lstrip()) if at else 0


def has_human_text(body: bytes) -> bool:
    return bool(human_text(_last_user_text(body)))


def _typed(block: object) -> str:
    """The text that the user typed in a block, directives included."""
    if isinstance(block, dict):
        block = block.get("text") if block.get("type", "text") in ("text", "input_text") else ""
    return human_text(block) if isinstance(block, str) else ""


def human_block(content: list, start: int = 0) -> dict | None:
    """The text block of a user message that can hold a directive or a merged reply.

    It is the first one with text of the user. Claude Code puts blocks with only
    background information in front of it. Behind ``start`` (see
    ``usage_anchor.reply_start``) it is the last one, because a client can merge
    several replies.
    """
    blocks = [block for block in content[start:] if isinstance(block, dict) and _typed(block)]
    return blocks[-1 if start else 0] if blocks else None


def approval_turn(body: bytes, start: int | None = None) -> str:
    """Identify a user turn by what the user typed in it and before it.

    Clients change the rest when they send a conversation again: cache markers, IDs, the
    shape of a text, background blocks, old tool results, files that the provider refused.

    With ``start`` the turn ends at the block that can hold a directive there (see
    ``human_block``). A client can merge the next message of the user behind it,
    and that one needs its own approval.
    """
    try:
        parsed = guard_view(shared_json.read(body))
        for field in ("messages", "input"):
            history = parsed.get(field)
            if isinstance(history, str):
                history = [{"role": "user", "content": history}]
            if not isinstance(history, list):
                continue
            users = [m for m in history if isinstance(m, dict) and m.get("role") == "user"]
            if not users:
                continue
            content = users[-1].get("content")
            if start is not None and isinstance(content, list):
                block = human_block(content, start)
                end = next((n for n, b in enumerate(content, 1) if b is block), None)
                users[-1] = {**users[-1], "content": content[:end]}
            contents = [user.get("content") for user in users]
            blocks = [b for c in contents for b in (c if isinstance(c, list) else [c])]
            texts = [text for text in map(_typed, blocks) if text]
            earlier = [parsed.get("previous_response_id"), parsed.get("conversation")]
            turn = json.dumps([earlier, texts])
            return hashlib.sha256(turn.encode()).hexdigest()
    except (ValueError, AttributeError):
        pass
    return hashlib.sha256(body).hexdigest()


def approval_fingerprint(body: bytes) -> str:
    """Identify a user turn without storing text; trailing tool items do not renew it."""
    try:
        parsed = guard_view(shared_json.read(body))
        for field in ("messages", "input"):
            history = parsed.get(field)
            if isinstance(history, list):
                for index in range(len(history) - 1, -1, -1):
                    if isinstance(history[index], dict) and history[index].get("role") == "user":
                        return hashlib.sha256(
                            json.dumps(history[: index + 1], sort_keys=True).encode()
                        ).hexdigest()
    except (ValueError, AttributeError):
        pass
    return hashlib.sha256(body).hexdigest()


# Single source of truth for intent vocab — extend here, not in five places.
_POSITIVE = frozenset(
    {
        "yes",
        "y",
        "yeah",
        "yep",
        "yup",
        "yea",
        "ok",
        "okay",
        "k",
        "go",
        "go ahead",
        "go for it",
        "send it",
        "proceed",
        "continue",
        "approve",
        "approved",
        "sure",
        "fine",
        "alright",
        "all right",
        "do it",
        "run it",
        "ship it",
        "let's go",
        "lets go",
        "confirm",
        "confirmed",
    }
)

_NEGATIVE = frozenset(
    {
        "no",
        "n",
        "nope",
        "nah",
        "stop",
        "halt",
        "kill",
        "kill it",
        "cancel",
        "quit",
        "exit",
        "abort",
        "block",
        "deny",
        "denied",
        "reject",
        "rejected",
        "don't",
        "dont",
        "do not",
        "nevermind",
        "never mind",
        "skip",
    }
)


def _last_user_text(body: bytes, start: int = 0) -> str:
    """Best-effort extract the trailing user-text segment.

    ``start`` is the position of a reply that is merged into the held question.

    For an Anthropic ``/v1/messages`` body, that's the last user message's
    content — which for the approval flow is what the operator just typed.
    For other shapes, returns the whole decoded body so trivial
    one-word inputs still work.
    """
    try:
        body_json = shared_json.read(body, "replace")
    except Exception:
        return body.decode("utf-8", errors="replace") if body else ""

    if not isinstance(body_json, dict):
        return ""

    body_json = guard_view(body_json)
    msgs = body_json.get("messages") or []
    if isinstance(msgs, list):
        # Walk from the end for the last user-role message
        for msg in reversed(msgs):
            if not isinstance(msg, dict):
                continue
            if msg.get("role") != "user":
                continue
            content = msg.get("content")
            if isinstance(content, str):
                return content
            if isinstance(content, list) and start:
                return str((human_block(content, start) or {}).get("text") or "")
            if isinstance(content, list):
                return "\n".join(
                    str(blk.get("text") or "")
                    for blk in content
                    if isinstance(blk, dict) and blk.get("type", "text") == "text"
                )
            break

    # OpenAI Responses API request.  A Codex request can carry the full
    # interaction history in ``input`` and may end with reasoning or tool
    # items, so locate the last user-role message rather than assuming the
    # last input item is user text.
    inputs = body_json.get("input")
    if isinstance(inputs, str):
        return inputs
    if isinstance(inputs, list):
        for item in reversed(inputs):
            if not isinstance(item, dict) or item.get("role") != "user":
                continue
            content = item.get("content")
            if isinstance(content, str):
                return content
            if isinstance(content, list) and start:
                return str((human_block(content, start) or {}).get("text") or "")
            if isinstance(content, list):
                # The approval is the trailing user-text segment.  Accept
                # both canonical Responses ``input_text`` blocks and the
                # compatible ``text`` shape used by some clients.
                for block in reversed(content):
                    if not isinstance(block, dict):
                        continue
                    if block.get("type") in ("input_text", "text"):
                        return str(block.get("text") or "")
            break
    return ""


def _normalize(s: str) -> str:
    """Lowercase, strip whitespace + trailing punctuation."""
    if not s:
        return ""
    s = s.strip().lower()
    # Strip trailing punctuation (?, !, ., ',', ';', ':')
    s = s.rstrip(string.punctuation + " \t\n\r")
    # Collapse internal whitespace
    s = re.sub(r"\s+", " ", s)
    return s


def parse_intent(body: bytes, start: int = 0) -> Intent:
    """Classify the trailing user-text as positive/negative/ambiguous.

    Returns AMBIGUOUS unless the *entire* normalized last-user-text exactly
    matches a positive or negative vocab entry. This keeps "I'll go ahead
    and write..." from being misread as a positive intent.
    """
    text = human_text(_last_user_text(body, start))
    norm = _normalize(text)
    if not norm:
        return Intent.AMBIGUOUS
    # Strict whole-string match: prevents agent text containing "yes" from
    # accidentally approving.
    if norm in _POSITIVE:
        return Intent.POSITIVE
    if norm in _NEGATIVE:
        return Intent.NEGATIVE
    return Intent.AMBIGUOUS


__all__ = ["Intent", "parse_intent"]
