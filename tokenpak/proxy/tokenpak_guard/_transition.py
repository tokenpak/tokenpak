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
from itertools import chain
from typing import Any, Iterator, Optional

from tokenpak.core import shared_json

from ._gemini import _items, guard_view
from .contracts import TIPDirective
from .directive import _characters, _load, _object, _parse_all, _Place, _remove
from .intent import _NEGATIVE, _POSITIVE, _normalize, _typed, human_start

__all__: list[str] = []

# Claude Code puts words of its own around what the user types at a refused tool call, and
# around a message that the user sends while the agent works. The exact text counts here.
_REFUSED_RESULT = (
    "The user doesn't want to proceed with this tool use. The tool use was rejected (eg. if it"
    " was a file edit, the new_string was NOT written to the file). To tell you how to proceed,"
    " the user said:\n"
)
_REFUSED = "[Tool call refused by user] "
_DURING_WORK = "The user sent a new message while you were working:\n"
_DURING_WORK_END = (
    "\n\nThis is how Claude Code surfaces messages the user sends mid-turn \u2014 within the"
    " running turn, often alongside the next tool result, rather than as a separate conversation"
    " turn. Address the message above as you continue this turn."
)


@dataclass(frozen=True)
class Part:
    """One piece of the user turn that is not background information."""

    message: int
    block: int  # -1 when the content of the message is a string
    text: Optional[str]  # without its directives; None for a file or a tool result
    tip: Optional[TIPDirective]
    media: bool
    #: What the user typed, when the client put words of its own around it. It approves nothing.
    framed: Optional[str] = None
    #: The refused tool calls of the same message that repeat these words.
    refusals: tuple[int, ...] = ()
    #: Whether a directive stands in front, also one that counts for nothing. It is never sent.
    marked: bool = False

    @property
    def withdraws(self) -> bool:
        """Whether the user stopped something with this text. An estimate stops nothing."""
        if self.tip and self.tip.estimate_only:
            return False
        return bool(self.tip and self.tip.cancel) or _normalize(self.text or "") in _NEGATIVE

    @property
    def counts(self) -> bool:
        """Whether the user limits or stops something in a text of the client."""
        return self.framed is not None and (self.tip is not None or self.withdraws)

    @property
    def not_approved(self) -> bool:
        """Whether an approval stands in a text of the client, where it does not count."""
        tip, words = _directives(self.framed or "")
        allows = bool(tip and (tip.allow_scope or tip.bypass))
        return allows or _normalize(words) in _POSITIVE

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
    #: Whether the result of a tool stands in front of the turn. No answer had it yet.
    results: bool = False

    @property
    def has_content(self) -> bool:
        """Whether a text, a file or the result of a tool is left without the directives."""
        return self.results or any(part.text is None or part.text for part in self.parts)


def _directives(text: str) -> tuple[Optional[TIPDirective], str]:
    first, _, rest = _parse_all(text)
    return first, rest


def _framed(content: list[Any]) -> dict[int, tuple[str, tuple[int, ...]]]:
    """The words of the user in each text of Claude Code, and the refused calls that have them too.

    A tool, a file or an agent can write the same text. So this counts only in a text block
    behind a result, and the words of a refusal must also be those of a refused call.
    """
    found: dict[int, tuple[str, tuple[int, ...]]] = {}
    refused: dict[str, list[int]] = {}
    behind = False
    for number, block in enumerate(content):
        if not isinstance(block, dict):
            continue
        if block.get("type") == "tool_result":
            behind, said = True, block.get("content")
            if block.get("is_error") is True and isinstance(said, str):
                if said.startswith(_REFUSED_RESULT):
                    words = said[len(_REFUSED_RESULT) :].strip()
                    refused.setdefault(words, []).append(number)
            continue
        text = block.get("text") if block.get("type", "text") in ("text", "input_text") else None
        if not behind or not isinstance(text, str):
            continue
        if text.startswith(_DURING_WORK) and text.rstrip("\n").endswith(_DURING_WORK_END):
            found[number] = text[len(_DURING_WORK) :].rstrip("\n")[: -len(_DURING_WORK_END)], ()
        elif text.startswith(_REFUSED) and (words := text[len(_REFUSED) :]).strip() in refused:
            # The first text takes its results, so that no directive is taken out twice.
            found[number] = words, tuple(refused[words.strip()])
            refused[words.strip()] = []
    return found


def stricter(tip: Optional[TIPDirective]) -> Optional[TIPDirective]:
    """What a directive says that sends or approves less than without it."""
    limits = limits_of(tip, estimate=True)
    if tip is None or not tip.cancel:
        return limits
    return replace(limits or TIPDirective(raw=tip.raw, limit_only=True), cancel=True, bare=tip.bare)


def _history(view: dict[str, Any]) -> list[Any]:
    for name in ("messages", "input"):
        history = view.get(name)
        if isinstance(history, str):
            return [{"role": "user", "content": history}]
        if isinstance(history, list) and history:
            return history
    return []


def _read_parts(index: int, item: Any, digest: hashlib._Hash) -> Iterator[Part]:
    """The parts of the message *item*, if it is from the user. *digest* gets what they say."""
    from .usage_anchor import _add

    if not isinstance(item, dict) or item.get("role") != "user":
        return
    content = item.get("content")
    blocks = list(enumerate(content)) if isinstance(content, list) else [(-1, content)]
    frames = _framed(content) if isinstance(content, list) else {}
    for number, block in blocks:
        kind = block.get("type", "text") if isinstance(block, dict) else "text"
        tip = None
        text: Optional[str] = None
        media = False
        framed, refusals = frames.get(number, ("", ()))
        marked = False
        if kind in ("text", "input_text"):
            typed = _typed(block)
            if not typed:
                continue
            tip, rest = _directives(framed or typed)
            text, marked = rest.strip(), tip is not None
            if framed:
                tip = stricter(tip)
                # A "no" and a directive alone are read without the words of the client.
                if not (_normalize(text) in _NEGATIVE or tip and not text):
                    text = typed.replace(framed.strip(), text) if tip else typed
            # A text of the client counts as it came, with its directives. Without them a new
            # one would be a part of a question in front of it, and it would be lost.
            if name := typed if framed else text:
                digest.update(f"t{len(name)}:{name}".encode("utf-8", "surrogatepass"))
        elif kind == "tool_result":
            digest.update(f"r{block.get('tool_use_id')}:".encode("utf-8", "surrogatepass"))
        else:
            media = True
            digest.update(b"m:")
            _add(digest, block)
        yield Part(index, number, text, tip, media, framed or None, refusals, marked)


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
    seen_user = results = False
    for index in range(len(history) - 1, -1, -1):
        item = history[index]
        role = item.get("role") if isinstance(item, dict) else None
        kind = str(item.get("type")) if isinstance(item, dict) else ""
        if role in ("system", "developer"):
            continue
        if role == "user":
            start, seen_user = index, True
        elif seen_user:
            results = role in ("tool", "function") or kind.endswith("_output")
            break
        elif role or not isinstance(item, dict) or kind.endswith("_output"):
            newest = False  # Codex can also send a call without a result behind the text.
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
        for part in _read_parts(index, history[index], digest):
            parts.append(part)
            keys.append(digest.copy().hexdigest())
    return Turn(tuple(parts), tuple(keys), before.hexdigest(), newest, conversation, results)


def as_typed(body: bytes, turn: Turn) -> bytes:
    """The request to read the reply from: what counts in a text of the client is a plain text.

    So one rule decides about both. Only ``strip_turn`` of the request itself is ever sent.
    """
    counts = [part for part in turn.parts if part.counts]
    if not counts:
        return body
    own = json.loads(body.decode("utf-8", errors="replace"))
    history = _history(guard_view(own))
    for part in counts:
        text = f"{part.tip.raw if part.tip else ''} {part.text}".strip()
        history[part.message]["content"][part.block]["text"] = text
    return json.dumps(own).encode("utf-8")


def newest_stop(parts: tuple[Part, ...], read: Optional[TIPDirective]) -> Optional[TIPDirective]:
    """The newest ``cancel`` of these texts, or else the newest ``estimate``.

    A cancel next to an estimate, also one that was ``read`` already, sends nothing.
    """
    tips = [part.tip for part in parts if part.tip is not None]
    stops = [tip for tip in tips if tip.cancel]
    asks = [tip for tip in tips if tip.estimate_only]
    if not stops and not asks:
        return None
    newest = (stops or asks)[-1]
    asked = bool(asks or read and read.estimate_only)
    bare = asked or any(tip.bare for tip in stops)
    return replace(stricter(newest) or newest, bare=bare)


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


def next_turns(body: bytes, text: str) -> tuple[str, str]:
    """``intent.approval_turn`` of the next request with the reply ``text``.

    The first one is for a client that sends only its newest text, the second one for a client
    that sends its history again.
    """
    view = guard_view(shared_json.read(body, "replace"))
    earlier = json.dumps([view.get("previous_response_id"), view.get("conversation")])
    said = [json.dumps(text)]
    alone = hashlib.sha256(f"[{earlier}, [{said[0]}]]".encode()).hexdigest()
    for item in reversed(_history(view)):
        if isinstance(item, dict) and item.get("role") == "user":
            content = item.get("content")
            for block in reversed(content) if isinstance(content, list) else [content]:
                if typed := _typed(block):
                    said.append(json.dumps(typed))
    whole = ", ".join(reversed(said))
    return alone, hashlib.sha256(f"[{earlier}, [{whole}]]".encode()).hexdigest()


def _place_of(text: str, words: str = "") -> tuple[int, int]:
    """The position and the length of the directives in front of what the user typed."""
    start = text.index(words) if words else human_start(text)
    words = words or text[start:]
    return start, len(words) - len(_directives(words)[1])


def without_directives(text: str, words: str = "") -> str:
    """A text as ``strip_turn`` sends it. ``words`` is what the user typed in a text of the client."""
    start, count = _place_of(text, words)
    return text[:start] + text[start + count :]


def _turns_before(body: bytes, end: int) -> Iterator[tuple[Part, ...]]:
    """The parts of each user turn in front of the message *end*, the nearest first."""
    history = _history(guard_view(shared_json.read(body, "replace")))
    users: list[int] = []
    for index in range(end - 1, -2, -1):
        item = history[index] if index >= 0 else None
        role = item.get("role") if isinstance(item, dict) else None
        if role == "user":
            users.append(index)
        elif users and role not in ("system", "developer"):
            digest = hashlib.sha256()
            found = (_read_parts(number, history[number], digest) for number in reversed(users))
            yield tuple(chain.from_iterable(found))
            users = []


def strip_turn(body: bytes, turn: Turn) -> bytes:
    """The request without the control directives in its newest user turn.

    A text that was only a directive goes away with its block, or with its message, because
    providers refuse an empty text. Without anything else to send, the last one stays, and the
    caller answers such a request itself. See ``only_directives``.

    When the whole turn goes away, the one in front of it is the newest. Its directives go
    too, as in the request that the client sends without that turn. A directive of it that
    stayed could count again, for example a ``reroute=skip``.
    """
    if turn.parts and (turn.results or not turn.newest):
        groups = [turn.parts]
        earlier = _turns_before(body, turn.parts[0].message)
        while groups[-1] and all(part.text == "" for part in groups[-1]):
            groups.append(next(earlier, ()))
        turn = replace(turn, parts=tuple(chain.from_iterable(reversed(groups))))
    marked = [part for part in turn.parts if part.marked]
    if not marked:
        return body
    request = body.decode("utf-8", errors="replace")
    own = _load(request)
    view = guard_view(own)
    history = _history(view)
    places: list[_Place] = []

    def strip(holder: dict[str, Any], name: str, words: str = "") -> None:
        old = holder[name]
        start, count = _place_of(old, words)
        holder[name] = without_directives(old, words)
        places.extend(_characters(request, old, start, count))

    if isinstance(view.get("input"), str) and not view.get("messages"):
        strip(own, "input")
        return _remove(request, own, places)
    left = turn.has_content or not turn.newest
    drop: list[tuple[int, dict[str, Any]]] = []
    for part in marked:
        message = history[part.message]
        holder = message if part.block < 0 else message["content"][part.block]
        name = "content" if part.block < 0 else "text"
        if isinstance(holder, str):
            continue
        strip(holder, name, part.framed or "")
        for number in part.refusals:
            strip(message["content"][number], "content", (part.framed or "").strip())
        if not holder[name].strip() and (left or part is not turn.parts[-1]):
            drop.append((part.message, holder))
    # A Gemini view only shares its text parts with the request.
    messages, field = (history, "content") if view is own else (_items(own["contents"]), "parts")
    for index, holder in reversed(drop):
        blocks = messages[index][field]
        if isinstance(blocks, list):
            number = next(n for n, block in enumerate(blocks) if block is holder)
            places += _object(blocks.pop(number))
        if not isinstance(blocks, list) or not blocks:
            places += _object(messages.pop(index))
    return _remove(request, own, places)


def strip_directives(body: bytes) -> bytes:
    """The request without the control directives in its newest user turn."""
    return strip_turn(body, read_turn(body))


def only_directives(body: bytes) -> bool:
    """Whether the user wrote only control directives, so nothing is left to send.

    With an answer behind that text, or the result of a tool on either side of it, the
    request goes on without the text.
    """
    turn = read_turn(body)
    return turn.newest and not turn.has_content and any(part.marked for part in turn.parts)


def limits_of(tip: Optional[TIPDirective], *, estimate: bool = False) -> Optional[TIPDirective]:
    """What a directive still says when it can no longer approve: its ceilings."""
    if tip is None:
        return None
    asks = estimate and tip.estimate_only
    if tip.max_cost_usd is None and tip.max_tokens is None and not (asks or tip.unread_max):
        return None
    return TIPDirective(
        raw=tip.raw,
        max_cost_usd=tip.max_cost_usd,
        max_tokens=tip.max_tokens,
        unread_max=tip.unread_max,
        estimate_only=asks,
        limit_only=True,
    )


def with_limits(
    tip: Optional[TIPDirective], limits: Optional[TIPDirective], *, framed: bool = False
) -> Optional[TIPDirective]:
    """``tip`` with the lower of both ceilings. It never approves more than before.

    A ``bypass`` with a ceiling of its own releases more than one without. With ``framed``,
    when a limit can be from another text, the ``limits`` do not count as its own. A limit that
    TokenPak cannot read stays. Only ``_inbound_hold`` knows which approval replaces it.
    """
    if limits is None or tip is None:
        return tip or limits

    def lower(one: Any, other: Any) -> Any:
        return min((value for value in (one, other) if value is not None), default=None)

    own = tip.max_cost_usd is not None or tip.max_tokens is not None
    acts = own or tip.allow_scope or tip.bypass
    if framed and tip.bypass and not own:
        acts = False  # It still releases what it releases alone.
    return replace(
        tip,
        max_cost_usd=lower(tip.max_cost_usd, limits.max_cost_usd),
        max_tokens=lower(tip.max_tokens, limits.max_tokens),
        unread_max=tip.unread_max or limits.unread_max,
        estimate_only=tip.estimate_only or limits.estimate_only,
        limit_only=tip.limit_only or not acts,
    )
