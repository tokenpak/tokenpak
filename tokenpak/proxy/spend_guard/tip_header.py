# SPDX-License-Identifier: Apache-2.0
"""``[TIP: ...]`` header parser, stripper, and directive registry.

Grammar (v1):

    [TIP: <key>(=<value>)?( <key>(=<value>)?)*]

The header MUST appear at the very front of the first text segment in the
latest user turn (after optional leading whitespace). Mid-sentence tokens
are NOT directives — they're content the model should see.

This module is the single source of truth for the v1 directive vocabulary.
Adding a new directive means adding to ``DIRECTIVE_REGISTRY`` here and
nowhere else (per ``feedback_always_dynamic``).
"""

from __future__ import annotations

import json
import re
from typing import Callable, Optional

from ._gemini import guard_view
from .contracts import TIPDirective

# ---------------------------------------------------------------------------
# Directive registry — single source of truth for v1 functions
# ---------------------------------------------------------------------------

# Each entry: function name → (handler, doc).
# Handler signature: (directive: TIPDirective, value: str | None) -> None
# (mutates directive in place).


def _set_allow(d: TIPDirective, v: Optional[str]) -> None:
    if v in ("once", "15m", "session"):
        d.allow_scope = v  # type: ignore[assignment]  # v is validated to one of the three literal scope strings just above but stays typed as Optional[str]; allow_scope expects the narrower Literal
    # ``allow=on`` is treated as ``allow=session`` for ergonomics.
    elif v in ("on", "true", "1"):
        d.allow_scope = "session"


def _set_bypass(d: TIPDirective, v: Optional[str]) -> None:
    if v is None or v in ("on", "true", "1", "yes"):
        d.bypass = True
    elif v in ("off", "false", "0", "no"):
        d.bypass = False


def _set_max(d: TIPDirective, v: Optional[str]) -> None:
    if not v:
        return
    v = v.strip()
    # $X.YY → max_cost_usd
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
    # Bare number → tokens
    try:
        d.max_tokens = int(float(v))
    except ValueError:
        pass


def _set_estimate(d: TIPDirective, v: Optional[str]) -> None:
    if v is None or v in ("on", "true", "1", "yes"):
        d.estimate_only = True


def _set_cancel(d: TIPDirective, v: Optional[str]) -> None:
    if v is None or v in ("on", "true", "1", "yes"):
        d.cancel = True


def _set_reroute(d: TIPDirective, v: Optional[str]) -> None:
    if v is None or v.lower() in ("skip", "off", "false", "0", "no"):
        d.reroute_skip = True
    elif v.lower() in ("on", "true", "1", "yes"):
        d.reroute_skip = False


def _set_reason(d: TIPDirective, v: Optional[str]) -> None:
    if v is not None:
        # Strip surrounding quotes if present.
        v = v.strip()
        if (v.startswith('"') and v.endswith('"')) or (v.startswith("'") and v.endswith("'")):
            v = v[1:-1]
        d.reason = v


DIRECTIVE_REGISTRY: dict[str, tuple[Callable[[TIPDirective, Optional[str]], None], str]] = {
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

# Match `[TIP: ...]` at the very beginning of a user-text segment, allowing
# only leading whitespace before the bracket. Capture the inside.
_TIP_RE = re.compile(r"^\s*\[TIP:([^\]]*)\]\s*", re.IGNORECASE)

# Tokenize key=value pairs inside the TIP body. Values can be:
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


def parse_tip_header(text: str) -> tuple[Optional[TIPDirective], str]:
    """Parse a leading ``[TIP: ...]`` header from a string.

    Returns ``(directive, remainder)``. If no header is present (or it isn't
    at the start), returns ``(None, original_text)``.
    """
    if not text:
        return None, text
    m = _TIP_RE.match(text)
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


def _take_directive(content: list, start: int) -> Optional[TIPDirective]:
    """Remove the directive of a message from its text block, and return it."""
    from .intent import human_block

    block, last = human_block(content, start), human_block(content, start or 1)
    if block is None:
        return None
    directive, rest = parse_tip_header(str(block["text"]))
    if last is not None and last is not block:
        # "[TIP: cancel]" approves nothing. So it also counts as the last text of any message.
        stop, text = parse_tip_header(str(last["text"]))
        if stop is not None and stop.cancel:
            if directive and stop.max_cost_usd is None and stop.max_tokens is None:
                # It ends a hold, and it does not lift the limit of the message.
                stop.max_cost_usd, stop.max_tokens = directive.max_cost_usd, directive.max_tokens
            directive, last["text"] = stop, text
    block["text"] = rest
    return directive


def parse_and_strip_tip_header(body: bytes, start: int = 0) -> tuple[Optional[TIPDirective], bytes]:
    """Strip a leading ``[TIP: ...]`` from the latest user's first text segment.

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
        body_text = body.decode("utf-8", errors="replace")
        body_json = json.loads(body_text)
    except Exception:
        # Non-JSON body — try a raw-prefix strip.
        d, rem = parse_tip_header(body.decode("utf-8", errors="replace"))
        return d, rem.encode("utf-8") if d else body

    if not isinstance(body_json, dict):
        return None, body

    msgs = guard_view(body_json).get("messages") or []
    if not isinstance(msgs, list):
        msgs = []

    # The actionable directive is on the latest user turn. Within that
    # turn only the first text segment is a directive surface.
    for msg in reversed(msgs):
        if not isinstance(msg, dict) or msg.get("role") != "user":
            continue
        content = msg.get("content")
        if isinstance(content, str):
            d, rem = parse_tip_header(content)
            if d is None:
                return None, body
            msg["content"] = rem
            return d, json.dumps(body_json).encode("utf-8")
        if isinstance(content, list) and (d := _take_directive(content, start)):
            return d, json.dumps(body_json).encode("utf-8")
        # Only inspect the latest user message.
        break

    # OpenAI Responses API: inspect and strip the first user-text segment.
    # Full-history requests may contain reasoning and tool items; those are
    # intentionally ignored and preserved byte-for-byte unless a TIP header
    # is actually found in a user segment.
    inputs = body_json.get("input")
    if isinstance(inputs, str):
        d, rem = parse_tip_header(inputs)
        if d is None:
            return None, body
        body_json["input"] = rem
        return d, json.dumps(body_json).encode("utf-8")
    if isinstance(inputs, list):
        # Codex may send the complete Responses history.  The actionable
        # directive belongs to the current (last) user turn, not an earlier
        # user prompt retained in that history.  Within that turn the TIP
        # contract still applies to its first user-text segment.
        for item in reversed(inputs):
            if not isinstance(item, dict) or item.get("role") != "user":
                continue
            content = item.get("content")
            if isinstance(content, str):
                d, rem = parse_tip_header(content)
                if d is None:
                    return None, body
                item["content"] = rem
                return d, json.dumps(body_json).encode("utf-8")
            if isinstance(content, list) and (d := _take_directive(content, start)):
                return d, json.dumps(body_json).encode("utf-8")
            # Only inspect the latest Responses user message.
            break

    return None, body


def strip_tip_header(text: str) -> str:
    """Convenience: strip a leading [TIP: ...] from a string."""
    _, rem = parse_tip_header(text)
    return rem


__all__ = [
    "DIRECTIVE_REGISTRY",
    "parse_tip_header",
    "parse_and_strip_tip_header",
    "strip_tip_header",
]
