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
import re
from dataclasses import replace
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
    if not v:
        return
    v = v.strip()
    # $X.YY -> max_cost_usd
    if v.startswith("$"):
        try:
            d.max_cost_usd = float(v[1:])
        except ValueError:
            pass
        return
    # Nk_tokens / Nm_tokens / N_tokens
    m = re.match(r"^([0-9]+(?:\.[0-9]+)?)([km])?_?tokens?$", v.lower())
    if m:
        n = float(m.group(1))
        suf = m.group(2)
        mult = {"k": 1_000, "m": 1_000_000}.get(suf or "", 1)
        d.max_tokens = int(n * mult)
        return
    # Bare number -> tokens
    try:
        d.max_tokens = int(float(v))
    except ValueError:
        pass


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
# segment, allowing only leading whitespace before the bracket. Capture the inside.
_DIRECTIVE_RE = re.compile(r"^\s*\[(?:TPK|TIP):([^\]]*)\]\s*", re.IGNORECASE)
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
    at the start), returns ``(None, original_text)``.
    """
    if not text:
        return None, text
    m = _DIRECTIVE_RE.match(text)
    if not m:
        return None, text

    from .intent import human_text

    inside = m.group(1).strip()
    directive = TIPDirective(raw=m.group(0).strip())

    for kv in _KV_RE.finditer(inside):
        key = kv.group("key").lower()
        val = kv.group("qval") or kv.group("sval") or kv.group("bval")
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

    remainder = text[m.end() :]
    directive.bare = not human_text(remainder)
    return directive, remainder


#: An object of the request, one of its fields, and the new text of that field.
_Change = tuple[dict[str, Any], str, str]


def _in_blocks(
    content: list, start: int
) -> tuple[Optional[ProtocolDirective], list[_Change], list[tuple[int, ProtocolDirective]]]:
    """The directive in the text blocks of a message, how to remove it, and removed slots."""
    from .intent import human_block

    block, last = human_block(content, start), human_block(content, start or 1)
    if block is None:
        return None, [], []
    block_idx = next((i for i, item in enumerate(content) if item is block), 0)
    directive, rest = parse_directive(str(block["text"]))
    changes: list[_Change] = [(block, "text", rest)]
    removed: list[tuple[int, ProtocolDirective]] = []
    if directive is not None:
        removed.append((block_idx, replace(directive)))
    if last is not None and last is not block:
        # "[TPK: cancel]" approves nothing. So it also counts as the last text of any message.
        stop, text = parse_directive(str(last["text"]))
        if stop is not None and stop.cancel:
            last_idx = next((i for i, item in enumerate(content) if item is last), block_idx)
            removed.append((last_idx, replace(stop)))
            if directive and stop.max_cost_usd is None and stop.max_tokens is None:
                # It ends a hold, and it does not lift the limit of the message.
                stop.max_cost_usd, stop.max_tokens = directive.max_cost_usd, directive.max_tokens
            directive = stop
            changes.append((last, "text", text))
    return directive, changes, removed


def _find_directive(
    request: dict[str, Any], start: int
) -> tuple[Optional[ProtocolDirective], list[_Change], list[tuple[int, ProtocolDirective]]]:
    """The directive of the latest user turn, how to remove it, and removed slots."""
    view = guard_view(request)  # Its text parts are the objects of the request.
    for field in ("messages", "input"):
        history = view.get(field)
        if field == "input" and isinstance(history, str):
            directive, rest = parse_directive(history)
            removed = [(-1, replace(directive))] if directive is not None else []
            return directive, [(request, "input", rest)], removed
        # A client can send its complete history. A directive in an earlier
        # question is not for this request.
        for message in reversed(history) if isinstance(history, list) else ():
            if not isinstance(message, dict) or message.get("role") != "user":
                continue
            content = message.get("content")
            if isinstance(content, str):
                directive, rest = parse_directive(content)
                removed = [(-1, replace(directive))] if directive is not None else []
                return directive, [(message, "content", rest)], removed
            if isinstance(content, list):
                directive, changes, removed = _in_blocks(content, start)
                if directive is not None:
                    return directive, changes, removed
            break
    return None, [], []


def _parse_and_strip_directive_with_removed(
    body: bytes, start: int = 0
) -> tuple[Optional[ProtocolDirective], bytes, tuple[tuple[int, ProtocolDirective], ...]]:
    """Strip a leading directive and return ``(directive, modified_body, removed_slots)``."""
    if not body:
        return None, body, ()

    try:
        body_json = shared_json.read(body, "replace")
    except Exception:
        # Non-JSON body — try a raw-prefix strip.
        d, rem = parse_directive(body.decode("utf-8", errors="replace"))
        if d is None:
            return None, body, ()
        return d, rem.encode("utf-8"), ((-1, replace(d)),)

    if not isinstance(body_json, dict) or _find_directive(body_json, start)[0] is None:
        return None, body, ()

    # Other code reads the same parsed body, so the directive leaves a copy.
    own = json.loads(body.decode("utf-8", errors="replace"))
    directive, changes, removed = _find_directive(own, start)
    for holder, field, text in changes:
        holder[field] = text
    return directive, json.dumps(own).encode("utf-8"), tuple(removed)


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
    directive, modified, _ = _parse_and_strip_directive_with_removed(body, start)
    return directive, modified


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
        own = json.loads(body.decode("utf-8"), parse_constant=_reject_non_finite_constant)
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
    target_holder[target_field] = target_rest
    try:
        serialized = json.dumps(own, allow_nan=False).encode("utf-8")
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
