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
import math
import re
from decimal import Decimal
from typing import Callable, Optional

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
        raise ValueError("Missing ceiling")
    v = v.strip()
    if v.startswith("$"):
        amount = Decimal(v[1:])
        if not amount.is_finite() or amount < 0:
            raise ValueError("Invalid cost ceiling")
        cost = float(amount)
        if not math.isfinite(cost) or (amount and not cost):
            raise ValueError("Cost ceiling is out of range")
        d.max_cost_usd = cost
        return

    # Scale the decimal digits exactly. For example 1.001k means 1001,
    # even on platforms where int(1.001 * 1000) would return 1000.
    m = re.fullmatch(r"([0-9]+(?:\.[0-9]+)?)([km])?_?tokens?", v.lower())
    if m:
        places = {"k": 3, "m": 6}.get(m.group(2) or "", 0)
        v = f"{m.group(1)}e{places}"
    count = Decimal(v)
    if not count.is_finite() or not 0 <= count < 2**53 or count != count.to_integral_value():
        raise ValueError("Invalid token ceiling")
    d.max_tokens = int(count)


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
_TIP_RE = re.compile(r"^\s*\[TIP:\s*([^\]]*)\] ?", re.IGNORECASE)
# Most coding histories carry no directive. Decode only plausible matches,
# including the dotted/dotless I spellings recognized by Unicode IGNORECASE.
_RAW_TIP = re.compile(rb"\[t(?:i|\xc4[\xb0\xb1])p:", re.IGNORECASE)

# Tokenize key=value pairs inside the TIP body. Values can be:
# - bare alphanumerics ("once", "on", "1m_tokens")
# - $-prefixed amounts ("$10", "$10.50")
# - quoted strings ("planned refactor")
_KV_RE = re.compile(
    r"""
    (?P<key>[a-zA-Z_]+)
    (?:\s*=\s*(?:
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

    inside = m.group(1).strip()
    directive = TIPDirective(raw=m.group(0).strip())

    for kv in _KV_RE.finditer(inside):
        key = kv.group("key").lower()
        val = next((kv.group(i) for i in ("qval", "sval", "bval") if kv.group(i) is not None), None)
        if val is not None and key != "reason":
            val = val.lower()
        handler = DIRECTIVE_REGISTRY.get(key)
        if handler is None:
            directive.unknown_keys.append(key)
            continue
        try:
            handler[0](directive, val)
        except Exception:
            directive.unknown_keys.append(f"{key}=parse_error")

    # A single separator belongs to the header. Keep newlines and code indentation.
    remainder = text[m.end() :]
    return directive, remainder


def parse_and_strip_tip_header(body: bytes) -> tuple[Optional[TIPDirective], bytes]:
    """Strip a leading ``[TIP: ...]`` from the latest user's first text segment.

    Operates on parsed Anthropic ``/v1/messages`` and OpenAI Responses
    ``/v1/responses`` request shapes. For other shapes, attempts a
    leading-prefix strip on the decoded body and re-encodes.

    Returns ``(directive, modified_body)``. ``modified_body is body``
    when no directive is present. Escaped JSON still takes the full parser path.
    """
    # Check the newest turn first on long histories. Any Unicode escape
    # could be part of a directive, so fall back to JSON for those requests.
    recent = len(body) > 4096 and _RAW_TIP.search(body, len(body) - 4096)
    if not recent and b"\\u" not in body and not _RAW_TIP.search(body):
        return None, body

    body_text = body.decode("utf-8", errors="replace")
    try:
        body_json = json.loads(body_text)
    except (ValueError, RecursionError):
        # Non-JSON body — try a raw-prefix strip.
        d, rem = parse_tip_header(body_text)
        return d, rem.encode("utf-8") if d else body

    if not isinstance(body_json, dict):
        return None, body

    msgs = body_json.get("messages") or []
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
        if isinstance(content, list):
            for blk in content:
                if isinstance(blk, dict) and blk.get("type") in ("text", "input_text"):
                    d, rem = parse_tip_header(str(blk.get("text") or ""))
                    if d is None:
                        return None, body
                    blk["text"] = rem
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
            if isinstance(content, list):
                for block in content:
                    if not isinstance(block, dict):
                        continue
                    if block.get("type") not in ("input_text", "text"):
                        continue
                    d, rem = parse_tip_header(str(block.get("text") or ""))
                    if d is None:
                        return None, body
                    block["text"] = rem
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
