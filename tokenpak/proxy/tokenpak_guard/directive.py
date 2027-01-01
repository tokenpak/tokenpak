# SPDX-License-Identifier: Apache-2.0
"""``[TPK: ...]`` (and legacy TIP-prefixed) inline directive parser and registry.

Grammar (TPK-1.0):

    [TPK: <key>(=<value>)?( <key>(=<value>)?)*]

Legacy TIP-prefixed headers are accepted with identical semantics for full
backwards compatibility.

The header MUST appear at the very front of the first text segment in the
latest user turn (after optional leading whitespace). Mid-sentence tokens
are NOT directives — they are content the model should see.

This module is the single source of truth for the v1 directive vocabulary.
Adding a new directive means adding to ``DIRECTIVE_REGISTRY`` here and
nowhere else.
"""

from __future__ import annotations

import json
import math
import re
from contextlib import suppress
from itertools import islice
from json import decoder, scanner
from typing import Any, Callable, Optional

from tokenpak.core import shared_json

from ._gemini import guard_view
from .contracts import ProtocolDirective, TIPDirective

# ---------------------------------------------------------------------------
# Directive registry — single source of truth for v1 functions
# ---------------------------------------------------------------------------

# Each entry: function name -> (handler, doc).
# Handler signature: (directive: ProtocolDirective, value: str | None) -> None
# (mutates directive in place).


def _set_allow(d: ProtocolDirective, v: Optional[str]) -> None:
    if v in ("once", "15m", "session"):
        d.allow_scope = v  # type: ignore[assignment]  # v is validated to one of the three literal scope strings just above but stays typed as Optional[str]; allow_scope expects the narrower Literal
    # ``allow=on`` is treated as ``allow=session`` for ergonomics.
    elif v in ("on", "true", "1"):
        d.allow_scope = "session"


def _set_bypass(d: ProtocolDirective, v: Optional[str]) -> None:
    if v is None or v in ("on", "true", "1", "yes"):
        d.bypass = True
    elif v in ("off", "false", "0", "no"):
        d.bypass = False


def _set_max(d: ProtocolDirective, v: Optional[str]) -> None:
    """Of more limits of one kind, the lowest counts."""
    if not v:
        return
    v = v.strip()
    # $X.YY -> max_cost_usd
    if v.startswith("$"):
        try:
            cost = float(v[1:])
            if math.isfinite(cost):  # Else that is no limit.
                d.max_cost_usd = cost if d.max_cost_usd is None else min(cost, d.max_cost_usd)
        except ValueError:
            pass
        return
    # Nk_tokens / Nm_tokens / N_tokens
    m = re.match(r"^([0-9]+(?:\.[0-9]+)?)([km])?_?tokens?$", v.lower())
    if m:
        n = float(m.group(1))
        suf = m.group(2)
        tokens = int(n * {"k": 1_000, "m": 1_000_000}.get(suf or "", 1))
    else:
        # Bare number -> tokens
        try:
            tokens = int(float(v))
        except ValueError:
            return
    d.max_tokens = tokens if d.max_tokens is None else min(tokens, d.max_tokens)


def _reads_limit(v: Optional[str]) -> bool:
    found = TIPDirective()
    with suppress(OverflowError):
        _set_max(found, v)
    return found.max_tokens is not None or found.max_cost_usd is not None


def _unread(text: str) -> str:
    """What TokenPak cannot read, for the answer: short and without secrets."""
    if not text:
        return ""
    from tokenpak.security.dlp import DLPScanner

    said = re.sub(r"[^\x20-\x7e]+", " ", DLPScanner(mode="redact").redact(text)).strip()
    return said if len(said) <= 40 else f"{said[:37]}..."


def _set_estimate(d: ProtocolDirective, v: Optional[str]) -> None:
    if v is None or v in ("on", "true", "1", "yes"):
        d.estimate_only = True


def _set_cancel(d: ProtocolDirective, v: Optional[str]) -> None:
    if v is None or v in ("on", "true", "1", "yes"):
        d.cancel = True


def _set_reroute(d: ProtocolDirective, v: Optional[str]) -> None:
    if v is None or v.lower() in ("skip", "off", "false", "0", "no"):
        d.reroute_skip = True
    elif v.lower() in ("on", "true", "1", "yes"):
        d.reroute_skip = False


def _set_reason(d: ProtocolDirective, v: Optional[str]) -> None:
    if v is not None:
        # Strip surrounding quotes if present.
        v = v.strip()
        if (v.startswith('"') and v.endswith('"')) or (v.startswith("'") and v.endswith("'")):
            v = v[1:-1]
        d.reason = v


DIRECTIVE_REGISTRY: dict[str, tuple[Callable[[ProtocolDirective, Optional[str]], None], str]] = {
    "allow": (_set_allow, "Authorize the held request: once / 15m / session."),
    "bypass": (_set_bypass, "Skip Yes/No prompt; still subject to hard-block."),
    "max": (_set_max, "Cost ceiling ($N) or token ceiling (Nk_tokens / Nm_tokens)."),
    "estimate": (_set_estimate, "Return RiskEstimate JSON, no provider call."),
    "cancel": (_set_cancel, "Discard any pending request for this session."),
    "reroute": (_set_reroute, "Control Session Reroute check for this turn: skip / on."),
    "reason": (_set_reason, "Free-text annotation for audit log."),
}


# ---------------------------------------------------------------------------
# Parser
# ---------------------------------------------------------------------------

# Match `[TPK: ...]` or legacy TIP-prefixed headers at the very beginning of a user-text
# segment, allowing only leading whitespace before the bracket. Capture the inside. A "]"
# between the quotes of a value, such as reason="[ABC-1] x", does not end it. Quotes without
# a "]" need no rule of their own, so the pattern tries each place once.
_INSIDE = r"[^\]=]*(?:=(?:\"[^\"\]\n]*\][^\"\n]*\"(?=[\s,;\]])|'[^'\]\n]*\][^'\n]*'(?=[\s,;\]]))?[^\]=]*)*"
_DIRECTIVE_RE = re.compile(rf"^\s*\[(?:TPK|TIP):({_INSIDE})\]\s*", re.IGNORECASE)
_TIP_RE = _DIRECTIVE_RE

# Tokenize key=value pairs inside the directive body. Values can be:
# - bare alphanumerics ("once", "on", "1m_tokens")
# - $-prefixed amounts ("$10", "$10.50")
# - quoted strings ("planned refactor")
_KV_RE = re.compile(
    r"""
    (?P<key>\w+(?:[^\w\s=,;"'\]]+\w+)*)
    (?:=(?:
        "(?P<qval>[^"]*)" |
        '(?P<sval>[^']*)' |
        (?P<bval>[^\s\]]+)
    ))?
""",
    re.VERBOSE,
)


def parse_directive(text: str) -> tuple[Optional[ProtocolDirective], str]:
    """Parse a leading ``[TPK: ...]`` (or legacy) directive header from a string.

    Returns ``(directive, remainder)``. If no header is present (or it isn't
    at the start), returns ``(None, original_text)``. Of more headers right behind
    it, only the ``max`` counts, and it can only lower a limit.
    """
    directive, remainder, _ = _parse_all(text)
    return directive, remainder


def _parse_all(text: str) -> tuple[Optional[ProtocolDirective], str, str]:
    """``parse_directive``, and the text behind the last of the headers."""
    from ._transition import limits_of, with_limits
    from .intent import human_text

    directive, remainder = _parse_one(text)
    if directive is None:
        return None, text, text
    more, rest = _parse_one(remainder)
    while more is not None:
        directive = with_limits(directive, limits_of(more), framed=True) or directive
        more, rest = _parse_one(rest)
    directive.unread_max = _unread(directive.unread_max)
    directive.bare = not human_text(remainder)
    return directive, remainder, rest


def _parse_one(text: str) -> tuple[Optional[ProtocolDirective], str]:
    """One header, with its unreadable ``max`` as the user wrote it."""
    m = _DIRECTIVE_RE.match(text) if text else None
    if not m:
        return None, text

    inside = m.group(1).strip()
    directive = TIPDirective(raw=m.group(0).strip())

    for kv in _KV_RE.finditer(inside):
        key = kv.group("key").lower()
        val = kv.group("qval") or kv.group("sval") or kv.group("bval")
        if re.search(r"(?:^|\W)max", key):  # A doubtful limit is a limit.
            if not (key == "max" and _reads_limit(val)):
                said = "max=" if key == "max" and not val else kv.group()
                directive.unread_max = directive.unread_max or said
        handler = DIRECTIVE_REGISTRY.get(key)
        if handler is None:
            directive.unknown_keys.append(key)
            if "cancel" in re.split(r"\W+", key):
                directive.cancel = True  # A doubtful wish to stop is a wish to stop.
            continue
        try:
            handler[0](directive, val)
        except Exception:
            directive.unknown_keys.append(f"{key}=parse_error")

    return directive, text[m.end() :]


#: An object of the request, one of its fields, the new text of that field, and the position
#: of what goes away.
_Change = tuple[dict[str, Any], str, str, int]


def _read(text: str, stopped: bool = False) -> tuple[Optional[ProtocolDirective], str, int]:
    """The directive of a text, the text without it, and its position.

    Behind background information only ``cancel`` counts here. ``read_turn`` reads the limits
    and estimates there, and an approval does not count. With ``stopped``, when the message has
    a cancel, which approves nothing, each directive there is read.
    """
    from .intent import human_start

    directive, rest = parse_directive(text)
    if directive is None and (start := human_start(text)):
        found, words = parse_directive(text[start:])
        if found is not None and (stopped or found.cancel):
            return found, text[:start] + words, start
    return directive, rest, 0


def _in_blocks(content: list, start: int) -> tuple[Optional[ProtocolDirective], list[_Change]]:
    """The directive in the text blocks of a message, and how to remove it."""
    from .intent import human_block

    block, last = human_block(content, start), human_block(content, start or 1)
    if block is None:
        return None, []
    directive, rest, behind = _read(str(block["text"]))
    changes: list[_Change] = [(block, "text", rest, behind)]
    if last is not None and last is not block:
        # "[TPK: cancel]" approves nothing. So it also counts as the last text of any message.
        stop, rest, at = _read(str(last["text"]))
        if stop is not None and stop.cancel:
            if directive is None:
                directive, first, behind = _read(str(block["text"]), stopped=True)
                changes = [(block, "text", first, behind)]
            hidden = bool(at or behind)
            if directive and (hidden or stop.max_cost_usd is None and stop.max_tokens is None):
                # It ends a hold, and it does not lift the limit of the message.
                for name in ("max_cost_usd", "max_tokens"):
                    limits = (getattr(directive, name), getattr(stop, name))
                    setattr(stop, name, min((n for n in limits if n is not None), default=None))
                # Behind background information it also lifts no estimate, and no cancel without
                # words in front of it: with ``bare`` nothing is sent.
                quiet = directive.estimate_only or directive.cancel and directive.bare
                stop.bare = stop.bare or hidden and quiet
            directive = stop
            changes.append((last, "text", rest, at))
    return directive, changes


def _find_directive(
    request: dict[str, Any], start: int
) -> tuple[Optional[ProtocolDirective], list[_Change]]:
    """The directive of the latest user turn, and how to remove it from *request*."""
    view = guard_view(request)  # Its text parts are the objects of the request.
    for field in ("messages", "input"):
        history = view.get(field)
        if field == "input" and isinstance(history, str):
            directive, rest, at = _read(history)
            return directive, [(request, "input", rest, at)]
        # A client can send its complete history. A directive in an earlier
        # question is not for this request.
        for message in reversed(history) if isinstance(history, list) else ():
            if not isinstance(message, dict) or message.get("role") != "user":
                continue
            content = message.get("content")
            if isinstance(content, str):
                directive, rest, at = _read(content)
                return directive, [(message, "content", rest, at)]
            if isinstance(content, list):
                directive, changes = _in_blocks(content, start)
                if directive is not None:
                    return directive, changes
            break
    return None, []


class _Located(str):
    """A string of a request, with the position of its JSON text."""

    begin = 0  # behind the first quotation mark


class _Object(dict[str, Any]):
    """An object of a request, with the position of its JSON text."""

    begin = end = 0


#: A part of the request text that goes away. True for an object of a list, which goes
#: away together with its comma.
_Place = tuple[int, int, bool]

#: The JSON text of one character.
_CHARACTER_RE = re.compile(
    r"\\u[dD][89abAB][0-9a-fA-F]{2}\\u[dD][c-fC-F][0-9a-fA-F]{2}|\\u[0-9a-fA-F]{4}|\\.|.", re.DOTALL
)
_COMMA_RE = re.compile(r"[ \t\r\n]*,[ \t\r\n]*")


def _load(text: str) -> Any:
    """``json.loads(text)``, with the positions when this version of Python can give them."""
    from tokenpak.proxy.prompt_builder import _reject_duplicate_json_keys

    def string(source: str, begin: int, strict: bool = True) -> tuple[_Located, int]:
        value, end = decoder.scanstring(source, begin, strict)  # type: ignore[attr-defined]
        found = _Located(value)
        found.begin = begin
        return found, end

    try:
        reader: Any = json.JSONDecoder(
            object_pairs_hook=lambda pairs: _Object(_reject_duplicate_json_keys(pairs))
        )
        read_object = reader.parse_object

        def located(state: tuple[str, int], *rest: Any) -> tuple[Any, int]:
            found, end = read_object(state, *rest)
            found.begin, found.end = state[1] - 1, end
            return found, end

        reader.parse_string, reader.parse_object = string, located
        reader.scan_once = scanner.py_make_scanner(reader)  # type: ignore[attr-defined]
        return reader.decode(text)
    except Exception:  # Also when the reader of another Python version has other parts.
        return json.loads(text)


def _characters(text: str, value: Any, start: int, count: int) -> list[_Place]:
    """The place of ``value[start : start + count]``. Empty when it is not known."""
    if not isinstance(value, _Located) or count <= 0:
        return []
    begin = end = value.begin
    characters = islice(_CHARACTER_RE.finditer(text, value.begin), start + count)
    for number, found in enumerate(characters, 1):
        end = found.end()
        if number == start:
            begin = end
    return [(begin, end, False)]


def _object(value: Any) -> list[_Place]:
    """The place of an object in a list. Empty when it is not known."""
    return [(value.begin, value.end, True)] if isinstance(value, _Object) else []


def _remove(text: str, own: dict[str, Any], places: list[_Place]) -> bytes:
    """Write *own*, the request that ``_load`` read from *text*, without what went away.

    This cuts the *places* out of *text*, so the rest keeps its bytes: numbers,
    escapes and spaces. It writes the whole request again, as JSON output does, for
    a key that comes twice, for very deep nesting, and for a number without a finite
    value (the later checks refuse its ``Infinity``).
    """
    outer: list[_Place] = []
    for place in sorted(places, key=lambda place: (place[0], -place[1])):
        if not outer or place[0] >= outer[-1][1]:  # Not inside an object that goes away.
            outer.append(place)
    kept: list[str] = []
    rest = len(text)
    for begin, end, item in reversed(outer):
        if item and (comma := _COMMA_RE.match(text, end, rest)):
            end = comma.end()
        elif item:
            before = begin
            while text[before - 1] in " \t\r\n":
                before -= 1
            begin = before - 1 if text[before - 1] == "," else begin
        kept.append(text[end:rest])
        rest = begin
    kept.append(text[:rest])
    cut = "".join(reversed(kept))
    written = json.dumps(own)
    try:
        same = json.dumps(json.loads(cut), allow_nan=False) == written
    except (ValueError, RecursionError):
        same = False
    return (cut if same else written).encode("utf-8")


def parse_and_strip_directive(
    body: bytes, start: int = 0
) -> tuple[Optional[ProtocolDirective], bytes]:
    """Strip a leading ``[TPK: ...]`` (or legacy) directive from the latest user turn.

    Segments with only background information of the client do not count. With
    ``start``, the position of a reply that is merged into the held question, it
    is the last segment behind that position. ``cancel`` always counts in the last one.

    Operates on parsed Anthropic ``/v1/messages``, OpenAI Responses
    ``/v1/responses`` and Gemini request shapes. For other shapes, attempts a
    leading-prefix strip on the decoded body and re-encodes.

    Returns ``(directive, modified_body)``. ``modified_body is body``
    when no directive is present (zero-cost path).
    """
    if not body:
        return None, body

    try:
        body_json = shared_json.read(body, "replace")
    except Exception:
        # Non-JSON body — try a raw-prefix strip.
        d, rem = parse_directive(body.decode("utf-8", errors="replace"))
        return d, rem.encode("utf-8") if d else body

    if not isinstance(body_json, dict) or _find_directive(body_json, start)[0] is None:
        return None, body

    # Other code reads the same parsed body, so the directive leaves a copy.
    text = body.decode("utf-8", errors="replace")
    own = _load(text)
    directive, changes = _find_directive(own, start)
    places: list[_Place] = []
    for holder, field, rest, at in changes:
        places += _characters(text, holder[field], at, len(holder[field]) - len(rest))
        holder[field] = rest
    return directive, _remove(text, own, places)


def _directive_identity(d: ProtocolDirective) -> tuple[Any, ...]:
    """Return a comparable identity for a parsed directive header."""
    return (
        d.raw.strip(),
        d.allow_scope,
        d.bypass,
        d.cancel,
        d.max_cost_usd,
        d.max_tokens,
        d.estimate_only,
        d.reroute_skip,
        d.reason,
        tuple(d.unknown_keys),
    )


def _reject_non_finite_constant(token: str) -> Any:
    raise ValueError(f"non-finite JSON constant: {token}")


def _strip_expected_merged_directive(
    body: bytes,
    expected: ProtocolDirective,
    *,
    reply_at: int = 0,
) -> Optional[bytes]:
    """Strip the exact *expected* merged control directive from *body*, or return None.

    Fails closed (returns ``None``) if *body* is not a strict UTF-8 JSON object
    (including non-finite constants or numeric literals that reserialize as
    non-finite), if no candidate block matches *expected*'s identity, if the
    match is ambiguous (multiple matching blocks, or only in the held prefix
    ``idx < reply_at`` when ``reply_at > 0``), or if the remainder still starts
    with a directive matching *expected*.
    """
    if not body or json.detect_encoding(body) != "utf-8":
        return None
    try:
        request = body.decode("utf-8")
        json.loads(request, parse_constant=_reject_non_finite_constant)
        own = _load(request)
    except Exception:
        return None
    if not isinstance(own, dict):
        return None

    expected_id = _directive_identity(expected)
    expected_raw_lower = expected.raw.strip().lower()
    view = guard_view(own)
    target_holder: Optional[dict[str, Any]] = None
    target_field = ""
    target_rest = ""
    remaining_texts: list[str] = []

    for field in ("messages", "input"):
        history = view.get(field)
        if field == "input" and isinstance(history, str):
            cand, rest = parse_directive(history)
            if cand is None or _directive_identity(cand) != expected_id or rest == history:
                return None
            again, _ = parse_directive(rest)
            if again is not None and _directive_identity(again) == expected_id:
                return None
            target_holder, target_field, target_rest = own, "input", rest
            remaining_texts = [rest]
            break
        if not isinstance(history, list):
            continue
        latest_user: Optional[dict[str, Any]] = None
        for message in reversed(history):
            if isinstance(message, dict) and message.get("role") == "user":
                latest_user = message
                break
        if latest_user is None:
            continue
        content = latest_user.get("content")
        if isinstance(content, str):
            cand, rest = parse_directive(content)
            if cand is None or _directive_identity(cand) != expected_id or rest == content:
                return None
            again, _ = parse_directive(rest)
            if again is not None and _directive_identity(again) == expected_id:
                return None
            target_holder, target_field, target_rest = latest_user, "content", rest
            remaining_texts = [rest]
            break
        if isinstance(content, list):
            matches: list[tuple[int, dict[str, Any], str]] = []
            text_blocks: list[tuple[int, dict[str, Any]]] = []
            for idx, blk in enumerate(content):
                if (
                    isinstance(blk, dict)
                    and blk.get("type", "text") in ("text", "input_text")
                    and isinstance(blk.get("text"), str)
                ):
                    text_blocks.append((idx, blk))
                    cand, rest = parse_directive(blk["text"])
                    if (
                        cand is not None
                        and _directive_identity(cand) == expected_id
                        and rest != blk["text"]
                    ):
                        matches.append((idx, blk, rest))
            # Reject duplicate matching directives anywhere in the latest user turn,
            # even when reply_at > 0 (held prefix duplicates must also fail closed).
            if len(matches) != 1:
                return None
            match_idx, blk, rest = matches[0]
            if reply_at > 0 and reply_at < len(content) and match_idx < reply_at:
                return None
            again, _ = parse_directive(rest)
            if again is not None and _directive_identity(again) == expected_id:
                return None
            target_holder, target_field, target_rest = blk, "text", rest
            remaining_texts = [
                rest if idx == match_idx else str(b["text"]) for idx, b in text_blocks
            ]
            break
        break

    if target_holder is None:
        return None
    # Fail closed if the recognized raw directive token still survives anywhere in
    # the latest user turn (for example mid-text in another block after collapse).
    if expected_raw_lower and any(expected_raw_lower in txt.lower() for txt in remaining_texts):
        return None
    try:
        json.dumps(own, allow_nan=False)
        old = target_holder[target_field]
        places = _characters(request, old, 0, len(old) - len(target_rest))
        target_holder[target_field] = target_rest
        serialized = _remove(request, own, places)
    except (TypeError, ValueError):
        return None
    return serialized if serialized != body else None


def strip_directive(text: str) -> str:
    """Convenience: strip a leading ``[TPK: ...]`` (or legacy) directive from a string."""
    _, rem = parse_directive(text)
    return rem


# Backwards-compatible aliases for legacy tip_header callers.
parse_tip_header = parse_directive
parse_and_strip_tip_header = parse_and_strip_directive
strip_tip_header = strip_directive

__all__ = [
    "DIRECTIVE_REGISTRY",
    "parse_directive",
    "parse_and_strip_directive",
    "strip_directive",
    "parse_tip_header",
    "parse_and_strip_tip_header",
    "strip_tip_header",
]
