# SPDX-License-Identifier: Apache-2.0
"""Bounded process-local provider usage anchors; no request content is retained."""

from __future__ import annotations

import hashlib
import json
import math
import threading
from collections import OrderedDict
from dataclasses import dataclass
from typing import Any, Mapping

__all__: list[str] = []

_LOCK = threading.Lock()
_MAX_ANCHORS = 256
# One session can hold several conversations at a time: a main one and its subagents.
_MAX_CONVERSATIONS = 8
# Text costs up to about four times the character estimate (code, CJK scripts).
# More than that means tokens that the request did not show.
_MAX_SCALE = 4.0


@dataclass(frozen=True)
class UsageAnchor:
    input_tokens: int
    history_count: int
    history_digest: bytes
    overhead_tokens: int
    # Estimate of the same request, or 0 when the request did not show all of its input.
    estimated_tokens: int
    started_at: float


@dataclass(frozen=True)
class Projection:
    """Input of the next request, from what the provider counted for an earlier one."""

    input_tokens: int
    # Allowance on top, for files whose size the request does not show.
    unreadable_tokens: int = 0
    # Files in the part that the provider has not counted yet. None when no
    # earlier request of this conversation is known.
    new_file_tokens: int | None = None


_ANCHORS: OrderedDict[tuple[str, str], tuple[UsageAnchor, ...]] = OrderedDict()


def _prefix_digests(history: list[Any], counts: set[int]) -> dict[int, bytes]:
    """Digest of the first ``count`` items of the history, for each count asked."""
    digest = hashlib.sha256()
    digests = {}
    for count in range(len(history) + 1):
        if count:
            _add(digest, history[count - 1])
        if count in counts:
            digests[count] = digest.digest()
    return digests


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


def _continued(anchors: tuple[UsageAnchor, ...], digests: dict[int, bytes]) -> list[UsageAnchor]:
    """The anchors of the conversation that has these prefixes."""
    return [a for a in anchors if digests.get(a.history_count) == a.history_digest]


def _shape(body: bytes) -> tuple[dict[str, Any], str, list[Any]]:
    parsed = json.loads(body)
    if not isinstance(parsed, dict):
        raise ValueError("request is not an object")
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


def _continues_stored_history(parsed: dict[str, Any]) -> bool:
    """Whether the provider adds history that this request does not carry."""
    return bool(parsed.get("previous_response_id") or parsed.get("conversation"))


def _observed_input(usage: Mapping[str, object], provider: str) -> int:
    """Total input that the provider counted, or 0 when the usage does not say.

    Anthropic cache buckets are disjoint input; OpenAI's input total already
    includes cached input.
    """
    if provider == "anthropic":
        names = ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens")
    elif "input_tokens" in usage:
        names = ("input_tokens",)
    else:
        names = ("prompt_tokens",)
    if names[0] not in usage:
        return 0
    total = 0
    for name in names:
        value = usage.get(name, 0)
        if type(value) is not int or value < 0:
            return 0
        total += value
    return total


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

    Missing/invalid usage leaves the existing anchors intact. A completion
    replaces the anchor of the conversation that it continues, and a late
    completion of an older request replaces no newer one.
    """
    if (
        not session_id
        or not model
        or not usage
        or provider not in ("anthropic", "openai", "openai-codex")
    ):
        return
    total = _observed_input(usage, provider)
    if total <= 0:
        return
    parsed, field, history = _shape(body)
    if not history:
        return
    overhead, _, _ = _size({**parsed, field: []}, model)
    estimated, _, unreadable = _size(parsed, model)
    if unreadable or _continues_stored_history(parsed):
        estimated = 0
    key = session_id, model
    # Hash outside of the lock. An anchor that another request adds meanwhile
    # stays, so the worst case is one anchor too many.
    counts = {anchor.history_count for anchor in _ANCHORS.get(key, ())}
    digests = _prefix_digests(history, counts | {len(history)})
    anchor = UsageAnchor(
        total, len(history), digests[len(history)], overhead, estimated, started_at
    )
    with _LOCK:
        anchors = _ANCHORS.get(key, ())
        earlier = _continued(anchors, digests)
        newer = [old for old in earlier if old.started_at > started_at]
        if any(old.history_count == len(history) for old in newer):
            return
        kept = [old for old in anchors if old not in earlier or old in newer]
        kept.append(anchor)
        kept.sort(key=lambda item: item.started_at)
        _ANCHORS[key] = tuple(kept[-_MAX_CONVERSATIONS:])
        _ANCHORS.move_to_end(key)
        while len(_ANCHORS) > _MAX_ANCHORS:
            _ANCHORS.popitem(last=False)


def project(body: bytes, model: str, session_id: str) -> Projection | None:
    """Expected input from the provider's own counts, or None without one.

    A matching prefix is established with a digest, not retained content.

    - The request continues a known conversation: what the provider counted for
      it, plus the estimate of the appended part.
    - The history was rewritten (compaction, cleared tool results), or belongs
      to another conversation of the session (a subagent): the old count says
      nothing about this request, and the provider receives only what the
      request carries. Use the estimate of the request, corrected by how far
      the estimate was off last time.
    - The provider adds stored history (``previous_response_id``): the last
      count plus this request.

    No sharing across sessions or models is permitted.
    """
    if not session_id or not model:
        return None
    with _LOCK:
        anchors = _ANCHORS.get((session_id, model), ())
    if not anchors:
        return None
    parsed, field, history = _shape(body)
    latest = anchors[-1]
    if _continues_stored_history(parsed):
        current, _, unreadable = _size(parsed, model)
        return Projection(latest.input_tokens + current, unreadable)
    digests = _prefix_digests(history, {anchor.history_count for anchor in anchors})
    known = _continued(anchors, digests)
    if known:
        anchor = max(known, key=lambda item: (item.history_count, item.started_at))
        added, files, unreadable = _size({field: history[anchor.history_count :]}, model)
        overhead, _, _ = _size({**parsed, field: []}, model)
        added += max(0, overhead - anchor.overhead_tokens)
        return Projection(anchor.input_tokens + added, unreadable, files)
    current, _, unreadable = _size(parsed, model)
    scale = latest.input_tokens / latest.estimated_tokens if latest.estimated_tokens else 1.0
    scaled = math.ceil(current * min(scale, _MAX_SCALE))
    return Projection(min(scaled, latest.input_tokens + current), unreadable)


def projection_floor(body: bytes, model: str, session_id: str) -> int:
    """:func:`project` as one number, 0 without an earlier provider count."""
    projection = project(body, model, session_id)
    return projection.input_tokens + projection.unreadable_tokens if projection else 0


def reset_for_testing() -> None:
    with _LOCK:
        _ANCHORS.clear()
