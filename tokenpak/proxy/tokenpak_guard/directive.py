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
    (?P<key>[a-zA-Z_]+)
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


def _in_blocks(content: list, start: int) -> tuple[Optional[ProtocolDirective], list[_Change]]:
    """The directive in the text blocks of a message, and how to remove it."""
    from .intent import human_block

    block, last = human_block(content, start), human_block(content, start or 1)
    if block is None:
        return None, []
    directive, rest = parse_directive(str(block["text"]))
    changes: list[_Change] = [(block, "text", rest)]
    if last is not None and last is not block:
        # "[TPK: cancel]" approves nothing. So it also counts as the last text of any message.
        stop, text = parse_directive(str(last["text"]))
        if stop is not None and stop.cancel:
            if directive and stop.max_cost_usd is None and stop.max_tokens is None:
                # It ends a hold, and it does not lift the limit of the message.
                stop.max_cost_usd, stop.max_tokens = directive.max_cost_usd, directive.max_tokens
            directive = stop
            changes.append((last, "text", text))
    return directive, changes


def _find_directive(
    request: dict[str, Any], start: int
) -> tuple[Optional[ProtocolDirective], list[_Change]]:
    """The directive of the latest user turn, and how to remove it from *request*."""
    view = guard_view(request)  # Its text parts are the objects of the request.
    for field in ("messages", "input"):
        history = view.get(field)
        if field == "input" and isinstance(history, str):
            directive, rest = parse_directive(history)
            return directive, [(request, "input", rest)]
        # A client can send its complete history. A directive in an earlier
        # question is not for this request.
        for message in reversed(history) if isinstance(history, list) else ():
            if not isinstance(message, dict) or message.get("role") != "user":
                continue
            content = message.get("content")
            if isinstance(content, str):
                directive, rest = parse_directive(content)
                return directive, [(message, "content", rest)]
            if isinstance(content, list):
                directive, changes = _in_blocks(content, start)
                if directive is not None:
                    return directive, changes
            break
    return None, []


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
    own = json.loads(body.decode("utf-8", errors="replace"))
    directive, changes = _find_directive(own, start)
    for holder, field, text in changes:
        holder[field] = text
    return directive, json.dumps(own).encode("utf-8")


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
