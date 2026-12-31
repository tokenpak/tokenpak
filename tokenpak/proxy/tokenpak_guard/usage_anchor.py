# SPDX-License-Identifier: Apache-2.0
"""Bounded process-local provider usage anchors; no request content is retained."""

from __future__ import annotations

import hashlib
import json
import math
import re
import threading
from collections import OrderedDict
from collections.abc import Iterator
from dataclasses import dataclass, replace
from itertools import pairwise
from typing import Any, Mapping

from tokenpak.core import shared_json

from ._gemini import _get, guard_view
from .intent import human_block

__all__: list[str] = []

_LOCK = threading.Lock()
_MAX_ANCHORS = 256
# One session can hold several conversations at a time: a main one, its subagents
# and requests that a client sends in the background. Each keeps some earlier
# counts, because the next question can continue any of them.
_MAX_SESSION_ANCHORS = 128
_MAX_CONVERSATION_ANCHORS = 8
# Text costs up to about four times the character estimate (code, CJK scripts).
# More than that means tokens that the request did not show.
_MAX_SCALE = 4.0
# No request is this large.
_LARGEST_COUNT = 1_000_000_000
_TEXT_TYPES = ("text", "input_text", "output_text")


@dataclass(frozen=True)
class UsageAnchor:
    input_tokens: int
    history_count: int
    history_digest: bytes
    overhead_tokens: int
    # Estimate of the same request, and the allowance on top of it.
    estimated_tokens: int
    unreadable_tokens: int
    # The provider added stored history, so the estimate covers only a part.
    stored_history: bool
    # Names of the stored content that the provider added to the request.
    stored_input: frozenset[str]
    started_at: float
    # Digests of the earlier counts that this request continued.
    continues: frozenset[bytes] = frozenset()


@dataclass(frozen=True)
class Projection:
    """Input of the next request, from what the provider counted for an earlier one."""

    input_tokens: int
    # Allowance on top, for files whose size the request does not show.
    unreadable_tokens: int = 0
    # Files in the part that the provider has not counted yet. None when the
    # provider's count says nothing about the files of this request.
    new_file_tokens: int | None = None
    # What the provider counted for the earlier part of this conversation. No
    # more than this can come from the cache.
    counted_tokens: int | None = None
    # Share of input_tokens that is only the estimate of encrypted reasoning. The
    # provider has not counted it yet.
    encrypted_tokens: int = 0


@dataclass(frozen=True)
class _Prefix:
    digest: bytes
    # Where the rest of the history starts: an item, and a block of its content.
    item: int
    block: int


_ANCHORS: OrderedDict[tuple[str, str], tuple[UsageAnchor, ...]] = OrderedDict()


def _parts(history: list[Any]) -> Iterator[tuple[object, int, int]]:
    """The content of a history in order, with the position behind each part.

    Clients send one conversation in different shapes: text as a string or as a
    block, and a second user message (such as the "yes" that approves a held
    request) on its own or merged into the first. A ``[TPK: ...]`` directive is
    removed before the send and is there again in the next request. All of these
    give the same parts.
    """
    from ._transition import _framed, without_directives

    for index, item in enumerate(history):
        if isinstance(item, str):
            item = {"role": "user", "content": item}
        content = item.get("content") if isinstance(item, dict) else None
        if not isinstance(content, (str, list)) or not isinstance(item.get("role"), str):
            yield item, index + 1, 0
            continue
        other = {
            key: value
            for key, value in item.items()
            if key not in ("role", "content", "cache_control")
            and (key, value) != ("type", "message")
        }
        role = item["role"]
        empty = True
        blocks = [content] if isinstance(content, str) else content
        frames = _framed(blocks) if role == "user" else {}
        refused = {at: words.strip() for words, calls in frames.values() for at in calls}
        for number, block in enumerate(blocks, 1):
            if isinstance(block, dict) and (words := refused.get(number - 1)):
                block = {**block, "content": without_directives(block["content"], words)}
            text = block
            if isinstance(block, dict) and block.get("type", "text") in _TEXT_TYPES:
                if not block.keys() - {"type", "text", "cache_control"}:
                    text = block.get("text")
            if isinstance(text, str):
                if role == "user":
                    text = without_directives(text, frames.get(number - 1, ("",))[0])
                # Claude Code ends a text with a line break when it merges another.
                text = text.removesuffix("\n")
                if not text:
                    continue
                block = ["text", text]
            empty = False
            done = (index, number) if number < len(blocks) else (index + 1, 0)
            yield [role, other, block], *done
        if empty and other:  # for example tool calls without text
            yield [role, other], index + 1, 0


def _prefixes(history: list[Any], counts: set[int]) -> dict[int, _Prefix]:
    """The first ``count`` parts of the history, for each count asked and for all."""
    digest = hashlib.sha256()
    found = {}
    count = item = block = 0
    for count, (part, item, block) in enumerate(_parts(history), 1):
        _add(digest, part)
        if count in counts:
            found[count] = _Prefix(digest.digest(), item, block)
    found[count] = _Prefix(digest.digest(), item, block)
    return found


@dataclass(frozen=True)
class _Question:
    """The two one-way comparisons needed to recognize a late reply."""

    turn: str
    field: str
    count: int
    digest: str

    @classmethod
    def from_body(cls, body: bytes) -> _Question:
        from .intent import approval_turn

        turn = approval_turn(body)
        try:
            field, count, digest = _question_prefix(body)
        except ValueError:
            return cls(turn, "", 0, "")
        return cls(turn, field, count, digest)

    def encode(self, asked: str = "") -> str:
        """As the question record of a hold, see ``pending._question_record``."""
        return json.dumps([asked, self.turn, self.field, self.count, self.digest])

    @classmethod
    def decode(cls, encoded: str) -> _Question:
        data = json.loads(encoded)
        if isinstance(data, list) and len(data) == 5:
            _, turn, field, count, digest = data
            if (
                isinstance(turn, str)
                and re.fullmatch("[0-9a-f]{64}", turn)
                and isinstance(digest, str)
                and type(count) is int
                and count >= 0
                and (
                    (field in ("messages", "input") and re.fullmatch("[0-9a-f]{64}", digest))
                    or (field == "" and count == 0 and digest == "")
                )
            ):
                return cls(turn, field, count, digest)
        raise ValueError("Invalid expired question digest")


def _last_user(history: list[Any]) -> int:
    return next(
        (
            i
            for i in reversed(range(len(history)))
            if isinstance(history[i], dict) and history[i].get("role") == "user"
        ),
        -1,
    )


def _question_prefix(body: bytes) -> tuple[str, int, str]:
    _, field, old = _shape(body)
    question = _prefixes(old[: _last_user(old) + 1], set())
    count = max(question)
    return field, count, question[count].digest.hex()


def reply_start(body: bytes, held: bytes | _Question) -> int:
    """Where a reply starts in the user message that also has the held question.

    After a refused request, Claude Code merges the next message of the user into
    the one that was refused. The result is the position of the first block that
    the held request did not have, or 0 when the reply is a message of its own or
    the user typed nothing behind the question.
    """
    try:
        _, other, new = _shape(body)
        if isinstance(held, _Question):
            field, count, digest = held.field, held.count, held.digest
        else:
            field, count, digest = _question_prefix(held)
    except ValueError:
        return 0
    if field != other:
        return 0
    end = _last_user(new)
    found = _prefixes(new[: end + 1], {count}).get(count)
    # The question must end inside the last message. A position in another one
    # says nothing about the last one.
    if not count or found is None or found.item != end:
        return 0
    if found.digest.hex() != digest:
        return 0
    return found.block if human_block(new[found.item]["content"], found.block) else 0


def _rest(history: list[Any], prefix: _Prefix) -> list[Any]:
    """The part of the history behind a prefix."""
    rest = history[prefix.item :]
    if prefix.block:
        first = rest[0]
        rest[0] = {"role": first["role"], "content": first["content"][prefix.block :]}
    return rest


def _add(digest: hashlib._Hash, value: object) -> None:
    # Hash the content tree, not volatile cache placement. An iterative walk
    # also avoids making the usage floor depend on Python's recursion limit.
    stack = [value]
    while stack:
        item = stack.pop()
        if isinstance(item, dict):
            keys = sorted(key for key in item if key != "cache_control")
            digest.update(f"d{len(keys)}:".encode())
            for key in reversed(keys):
                stack.extend((item[key], key))
        elif isinstance(item, list):
            digest.update(f"l{len(item)}:".encode())
            stack.extend(reversed(item))
        else:
            encoded = json.dumps(item, separators=(",", ":")).encode()
            digest.update(f"v{len(encoded)}:".encode())
            digest.update(encoded)


def _continued(anchors: tuple[UsageAnchor, ...], known: dict[int, _Prefix]) -> list[UsageAnchor]:
    """The anchors of the conversation that has these prefixes."""
    return [
        anchor
        for anchor in anchors
        if anchor.history_count in known
        and known[anchor.history_count].digest == anchor.history_digest
    ]


def _surplus(chain: list[UsageAnchor]) -> UsageAnchor | None:
    """The anchor to drop from a full conversation: the one closest to its neighbors.

    The first one and the last one stay, so the anchors cover the whole
    conversation. A request that branched off early still finds a near one. An
    anchor that added a file stays as long as others can go. Without it, the
    guard asks about the file again.
    """
    if len(chain) < _MAX_CONVERSATION_ANCHORS:
        return None
    chain = sorted(chain, key=lambda item: item.history_count)
    plain = [
        number
        for number, (before, item) in enumerate(pairwise(chain), 1)
        if item.unreadable_tokens == before.unreadable_tokens
    ]
    last = len(chain) - 1
    if plain == [last]:
        return chain[last]
    number = min(
        (number for number in plain or range(last) if 0 < number < last),
        key=lambda number: chain[number + 1].history_count - chain[number - 1].history_count,
    )
    return chain[number]


def _shape(body: bytes) -> tuple[dict[str, Any], str, list[Any]]:
    parsed = shared_json.read(body)
    if not isinstance(parsed, dict):
        raise ValueError("request is not an object")
    parsed = guard_view(parsed)
    field = "messages" if "messages" in parsed else "input"
    history = parsed.get(field)
    if isinstance(history, str):
        history = [history]
    if not isinstance(history, list):
        raise ValueError("request has no supported history")
    return parsed, field, history


def _size(parsed: dict[str, Any], model: str) -> tuple[int, int, int]:
    """Estimated input, the files in it, and the allowance for unreadable files."""
    from .estimator import measure

    size = measure(parsed, model)
    return size.cached + size.fresh, size.files, size.unreadable


def _encrypted(parsed: dict[str, Any], model: str) -> int:
    """Estimated tokens of the encrypted reasoning."""
    from .estimator import encrypted_reasoning

    return encrypted_reasoning(parsed, model)


def _continues_stored_history(parsed: dict[str, Any]) -> bool:
    """Whether the provider adds history that this request does not carry."""
    return bool(parsed.get("previous_response_id") or parsed.get("conversation"))


def _stored_input(parsed: dict[str, Any], history: list[Any]) -> frozenset[str]:
    """Names of the content that the request does not show and the provider fills in."""

    def field(value: object, name: str) -> object:
        return _get(value, name) if isinstance(value, dict) else None

    names = [
        field(parsed, "cachedContent"),
        field(field(parsed, "prompt"), "id"),
        # Google's copy of the Chat Completions API
        field(field(parsed, "google"), "cachedContent"),
        field(field(field(parsed, "extra_body"), "google"), "cachedContent"),
        *(item.get("id") or "?" for item in history if field(item, "type") == "item_reference"),
    ]
    return frozenset(str(name) for name in names if name)


def _appended(
    anchors: tuple[UsageAnchor, ...],
    anchor: UsageAnchor,
    added: int,
    *,
    allowance: int,
    refers: bool,
) -> tuple[int, int]:
    """Input of the part behind a count, and the uncertain part on top.

    Other requests can have continued the same count: before the user edited a
    question, or in the background. This part can hold the same text as theirs,
    or the same file. Then it costs at most as much more than its estimate, and
    than its own ``allowance`` for files, as theirs did.
    """
    expected = most = added
    for item in anchors:
        if anchor.history_digest not in item.continues:
            continue
        cost = item.input_tokens - anchor.input_tokens
        shown = max(0, item.estimated_tokens - anchor.estimated_tokens)
        unreadable = max(0, item.unreadable_tokens - anchor.unreadable_tokens)
        excess = max(0, cost - shown)
        ratio = min(cost / max(1, shown + unreadable), _MAX_SCALE)
        if item.stored_input <= anchor.stored_input:  # no new stored content in its cost
            expected = max(expected, min(math.ceil(added * ratio), added + excess))
        # Tokens that nothing in the other request explains can come back in this one.
        hidden = refers or cost > _MAX_SCALE * (shown + unreadable)
        if not hidden:  # only what both requests can hold costs more than its estimate
            text = min(added, shown) * (_MAX_SCALE - 1)
            files = cost - shown - min(allowance, unreadable)
            files = min(files, allowance * (_MAX_SCALE - 1))
            # Text that is long enough can be the content of a file that is gone.
            content = cost - added if cost <= added * _MAX_SCALE else 0
            excess = min(excess, max(text, files, content))
        most = max(most, expected, added + excess)
    return expected, math.ceil(most) - expected


def _other_history(anchor: UsageAnchor, current: int, *, refers: bool) -> tuple[int, int]:
    """Input of a request with another history, and the uncertain part on top.

    The estimate is corrected by how far it was off last time. If the last
    request held files of unknown size, that is a range: its lower end counts as
    input, and the rest as an allowance.
    """
    most = anchor.input_tokens + current
    low, high, hidden = 1.0, _MAX_SCALE, refers
    if not (anchor.stored_history or anchor.stored_input):
        low = anchor.input_tokens / max(1, anchor.estimated_tokens + anchor.unreadable_tokens)
        high = anchor.input_tokens / max(1, anchor.estimated_tokens)
        # Tokens that the last request did not show can come back in this one.
        hidden = hidden or low > _MAX_SCALE
    expected = max(current, min(math.ceil(current * min(low, _MAX_SCALE)), most))
    upper = most if hidden else min(math.ceil(current * min(high, _MAX_SCALE)), most)
    return expected, max(0, upper - expected)


def stream_finished(sse_bytes: bytes) -> bool:
    """Whether an OpenAI Chat or Gemini stream reached its end. They have no final event type."""
    from tokenpak.proxy.streaming import iter_sse_events

    done = re.search(rb"(?m)^data:\s*\[DONE\]\s*$", sse_bytes[-1024:])
    field, reason = ("choices", "finish_reason") if done else ("candidates", "finishReason")
    for event in iter_sse_events(sse_bytes):
        choices = event.get(field) if isinstance(event, dict) else None
        if isinstance(choices, list) and any(
            isinstance(choice, dict) and choice.get(reason) for choice in choices
        ):
            return True
    return False


def _observed_input(usage: Mapping[str, object], provider: str) -> int:
    """Total input that the provider counted, or 0 when the usage does not say.

    Anthropic cache buckets are disjoint input; the input total of OpenAI and
    Google already includes cached input.
    """
    if provider == "anthropic":
        names = ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens")
    elif "input_tokens" in usage:
        names = ("input_tokens",)
    elif "promptTokenCount" in usage:
        names = ("promptTokenCount",)
    else:  # Chat Completions, which Google has too
        names = ("prompt_tokens",)
    if names[0] not in usage:
        return 0
    total = 0
    for name in names:
        value = usage.get(name, 0)
        if type(value) is not int or value < 0:
            return 0
        total += value
    return total if total <= _LARGEST_COUNT else 0


def record_completed(
    body: bytes,
    model: str,
    session_id: str,
    usage: Mapping[str, object] | None,
    *,
    provider: str,
    started_at: float,
) -> None:
    """Observe a successfully completed provider response, never estimates.

    Only the providers themselves count every file, so the count of a gateway or
    a custom provider is not used.

    Missing/invalid usage leaves the existing anchors intact. A completion
    replaces the anchor of the same history, unless that one is newer.
    """
    if (
        not session_id
        or not model
        or not usage
        or provider not in ("anthropic", "openai", "openai-codex", "google")
    ):
        return
    total = _observed_input(usage, provider)
    if total <= 0:
        return
    parsed, field, history = _shape(body)
    key = session_id, model
    # Hash outside of the lock. An anchor that another request adds meanwhile
    # stays, so the worst case is one anchor too many.
    prefixes = _prefixes(history, {anchor.history_count for anchor in _ANCHORS.get(key, ())})
    count = max(prefixes)
    if not count:  # no content: every other history would continue it
        return
    overhead, _, _ = _size({**parsed, field: []}, model)
    estimated, _, unreadable = _size(parsed, model)
    anchor = UsageAnchor(
        input_tokens=total,
        history_count=count,
        history_digest=prefixes[count].digest,
        overhead_tokens=overhead,
        estimated_tokens=estimated,
        unreadable_tokens=unreadable,
        stored_history=_continues_stored_history(parsed),
        stored_input=_stored_input(parsed, history),
        started_at=started_at,
    )
    with _LOCK:
        anchors = _ANCHORS.get(key, ())
        chain = _continued(anchors, prefixes)
        kind = count, anchor.stored_input
        same = next((old for old in chain if (old.history_count, old.stored_input) == kind), None)
        if same and same.started_at > started_at:
            return
        anchor = replace(anchor, continues=frozenset(item.history_digest for item in chain))
        dropped = same or _surplus(chain)
        kept = [old for old in anchors if old is not dropped]
        kept.append(anchor)
        kept.sort(key=lambda item: item.started_at)
        _ANCHORS[key] = tuple(kept[-_MAX_SESSION_ANCHORS:])
        _ANCHORS.move_to_end(key)
        while len(_ANCHORS) > _MAX_ANCHORS:
            _ANCHORS.popitem(last=False)


def counts_of(session_id: str) -> dict[str, tuple[UsageAnchor, ...]]:
    """The counts of a session at this moment, by model."""
    with _LOCK:
        return {
            model: anchors
            for (session, model), anchors in _ANCHORS.items()
            if session == session_id
        }


def project(
    body: bytes,
    model: str,
    session_id: str,
    *,
    known_counts: tuple[UsageAnchor, ...] | None = None,
) -> Projection | None:
    """Expected input from the provider's own counts, or None without one.

    A matching prefix is established with a digest, not retained content.

    - The request continues a known conversation: what the provider counted for
      it, plus the estimate of the appended part. If other requests continued
      the same count, that part can hold the text of one of them, so what they
      cost above their estimate counts too.
    - The history was rewritten (compaction, cleared tool results), or belongs
      to another conversation of the session (a subagent): the old count says
      nothing about this request, and the provider receives only what the
      request carries. Use the estimate of the request, corrected by how far
      the estimate was off last time. If the last request cost more than it
      showed, or this one names stored content, the old count stays as an
      allowance.
    - An earlier request named stored content that this one does not name: its
      count says nothing about this request.
    - The provider adds stored history (``previous_response_id``): the last
      count plus this request.

    No sharing across sessions or models is permitted. ``known_counts`` are the counts
    that this session and model had at an earlier moment, see :func:`counts_of`.
    """
    if not session_id or not model:
        return None
    if known_counts is not None:
        anchors = known_counts
    else:
        with _LOCK:
            anchors = _ANCHORS.get((session_id, model), ())
    if not anchors:
        return None
    parsed, field, history = _shape(body)
    if _continues_stored_history(parsed):
        current, _, unreadable = _size(parsed, model)
        return Projection(
            anchors[-1].input_tokens + current,
            unreadable,
            encrypted_tokens=_encrypted(parsed, model),
        )
    stored = _stored_input(parsed, history)
    # A count with stored content says nothing about a request without it.
    anchors = tuple(item for item in anchors if not item.stored_input or item.stored_input & stored)
    if not anchors:
        return None
    refers = bool(stored)
    prefixes = _prefixes(history, {anchor.history_count for anchor in anchors})
    known = [item for item in _continued(anchors, prefixes) if item.stored_input <= stored]
    if known:
        # The count that has the most of the stored content goes first.
        anchor = max(
            known, key=lambda item: (len(item.stored_input), item.history_count, item.started_at)
        )
        rest = _rest(history, prefixes[anchor.history_count])
        added, files, unreadable = _size({field: rest}, model)
        overhead, _, _ = _size({**parsed, field: []}, model)
        added += max(0, overhead - anchor.overhead_tokens)
        plain = added - _encrypted({field: rest}, model)
        plain, _ = _appended(anchors, anchor, plain, allowance=unreadable, refers=refers)
        added, uncertain = _appended(anchors, anchor, added, allowance=unreadable, refers=refers)
        return Projection(
            anchor.input_tokens + added,
            unreadable + uncertain,
            files,
            anchor.input_tokens,
            encrypted_tokens=added - plain,
        )
    current, _, unreadable = _size(parsed, model)
    plain = current - _encrypted(parsed, model)
    plain, _ = _other_history(anchors[-1], plain, refers=refers)
    expected, uncertain = _other_history(anchors[-1], current, refers=refers)
    return Projection(expected, unreadable + uncertain, encrypted_tokens=expected - plain)


def project_or_none(body: bytes, model: str, session_id: str) -> Projection | None:
    """:func:`project`, or None for a history of an unsupported shape."""
    try:
        return project(body, model, session_id)
    except (ValueError, TypeError, AttributeError):
        return None


def projection_floor(body: bytes, model: str, session_id: str) -> int:
    """:func:`project` as one number, 0 without an earlier provider count."""
    projection = project(body, model, session_id)
    return projection.input_tokens + projection.unreadable_tokens if projection else 0


def reset_for_testing() -> None:
    with _LOCK:
        _ANCHORS.clear()
