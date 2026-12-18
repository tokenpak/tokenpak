# SPDX-License-Identifier: Apache-2.0
"""tokenpak.security.dlp
=====================

Gitleaks-pattern DLP (Data Loss Prevention) scanner for outbound prompts.

Scans text for common secrets and PII before forwarding to LLM providers.
This is the Free-tier subset of the I4 Security/PII/DLP architecture
component — gitleaks patterns only. Full ML-based PII detection stays
Enterprise (I4).

Modes (configured via TOKENPAK_DLP_MODE env var or DLPScanner constructor):
  warn   (default) — logs findings, does not modify text
  redact            — replaces matches with [REDACTED:rule_id]
  block             — raises DLPBlockError if any finding detected

Email addresses are personal data, not secrets, and are common in prompts, so
the ``email`` rule is opt-in in ``warn`` and ``block`` mode: pass
``pii_email=True`` or set ``TOKENPAK_DLP_PII_EMAIL=1``. ``redact`` mode keeps
it on by default (support bundles rely on it), and ``TOKENPAK_DLP_PII_EMAIL=0``
or ``pii_email=False`` turns it off there.

Scanning cost is linear in the text. Each rule's regex is tried only where its
match can start: at a literal prefix (``AKIA``, ``ghp_``, ``xox``,
``sk_live_``, ``SG.``, ``-----BEGIN``, ``password``, ``api_key`` and so on,
ASCII case-insensitive where the rule is) or at the start of a run of three
ASCII digits (SSN and phone). Token and value lengths are bounded (1024
characters), and the case-insensitive rules fold and match spaces in ASCII
only.

Pattern source: written from public specifications.
  - AWS key formats: AWS documentation (public)
  - SSN format: NIST / US government public specification
  - Email: RFC 5321 / OWASP reference patterns
  - GitHub/Slack/Stripe tokens: vendor public documentation formats
  - No code or patterns were copied from the gitleaks project source tree.
    The gitleaks project is MIT-licensed; these patterns are independently
    derived from public sources and are compatible with Apache-2.0.

Public API:
  class DLPScanner:
    .scan(text: str) -> list[DLPMatch]
    .redact(text: str) -> str
    .block_check(text: str) -> bool   # True = clean, False = secrets found
  class DLPMatch
  class DLPBlockError(Exception)

Environment variables:
  TOKENPAK_DLP_MODE      warn|redact|block  (default: warn)
  TOKENPAK_DLP_PII_EMAIL 1|0                (default: on in redact mode only)
"""

from __future__ import annotations

import json
import logging
import math
import os
import re
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass
from typing import Any, Dict, Iterator, List, Optional, Tuple

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Public types
# ---------------------------------------------------------------------------


@dataclass
class DLPMatch:
    """A single secret/PII finding from a DLP scan."""

    rule_id: str
    description: str
    match_text: str
    start: int
    end: int
    severity: str  # critical | high | medium | low


class DLPBlockError(Exception):
    """Raised in block mode when secrets are detected in outbound text."""

    def __init__(self, findings: List[DLPMatch]) -> None:
        self.findings = findings
        super().__init__(f"DLP block: {len(findings)} secret(s) detected in outbound text")


# ---------------------------------------------------------------------------
# Pattern rules (internal)
# ---------------------------------------------------------------------------


@dataclass
class _Rule:
    rule_id: str
    description: str
    pattern: re.Pattern  # type: ignore[type-arg]  # re.Pattern has no type parameter here, which strict generics requires; all _Rule patterns are compiled from str regexes
    severity: str  # critical | high | medium | low
    # Literal ASCII prefixes that every match starts with; the regex is only
    # tried where one occurs (in lower case, compared case-insensitively,
    # when ``fold``).
    needles: Tuple[bytes, ...] = ()
    fold: bool = False
    # Every match starts where a run of three or more ASCII digits starts.
    digits: bool = False
    # Byte sets a match needs: for each set, the text holds at least one of
    # its bytes. Checked first, with one ``in`` (memchr) per byte, so text
    # without them skips the rule's slower prefix searches.
    requires: Tuple[bytes, ...] = ()
    # Not in the default rule set (DLPScanner ``pii_email``).
    opt_in: bool = False


# Patterns written from public specifications — NOT copied from gitleaks source.
# See module docstring for licensing rationale.
_RULES: List[_Rule] = [
    # AWS key formats — from AWS documentation (public specification)
    _Rule(
        "aws-access-key",
        "AWS Access Key ID",
        re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
        "critical",
        needles=(b"AKIA",),
        requires=(b"K",),
    ),
    _Rule(
        "aws-secret-key",
        "AWS Secret Access Key",
        re.compile(
            r"(?ai)(?:aws_secret(?:_access)?_key|secret_access_key)\s*[=:]\s*['\"]?([0-9a-zA-Z/+=]{40})['\"]?"
        ),
        "critical",
        needles=(b"aws_secret", b"secret_access_key"),
        fold=True,
        requires=(b"_", b"=:"),
    ),
    # Generic API key assignment patterns
    _Rule(
        "generic-api-key",
        "Generic API Key",
        re.compile(r"(?ai)api[_-]?key\s*[=:]\s*['\"]?[0-9a-zA-Z_\-]{20,1024}['\"]?"),
        "high",
        needles=(b"api_key", b"api-key", b"apikey"),
        fold=True,
        requires=(b"=:",),
    ),
    # Password / secret assignments in code
    _Rule(
        "password",
        "Password in Code",
        re.compile(r"(?ai)(?:password|passwd|pwd)\s*[=:]\s*['\"][^'\"]{8,1024}['\"]"),
        "high",
        needles=(b"password", b"passwd", b"pwd"),
        fold=True,
        requires=(b"=:", b"'\""),
    ),
    _Rule(
        "generic-secret",
        "Generic Secret Assignment",
        re.compile(r"(?ai)(?:secret|api_secret|client_secret)\s*[=:]\s*['\"][^'\"]{8,1024}['\"]"),
        "high",
        needles=(b"secret", b"api_secret", b"client_secret"),
        fold=True,
        requires=(b"=:", b"'\""),
    ),
    # PII patterns
    _Rule(
        "ssn",
        "Social Security Number",
        # Excludes invalid SSN ranges (000-xx-xxxx, 666-xx-xxxx, 9xx-xx-xxxx)
        re.compile(r"\b(?!000|666|9[0-9]{2})[0-9]{3}-(?!00)[0-9]{2}-(?!0000)[0-9]{4}\b"),
        "critical",
        digits=True,
        requires=(b"-",),
    ),
    _Rule(
        "email",
        "Email Address",
        # Negative lookbehind prevents matching mid-word (e.g., variable names)
        re.compile(
            r"(?<![A-Za-z0-9_.\-])[A-Za-z0-9._%+\-]{1,64}@[A-Za-z0-9.\-]{1,253}\.[A-Za-z]{2,63}"
            r"(?![A-Za-z0-9_.\-])"
        ),
        "medium",
        opt_in=True,
    ),
    _Rule(
        "phone",
        "Phone Number",
        # Requires separators to reduce false positives on plain digit sequences
        re.compile(r"\b[0-9]{3}[-. ][0-9]{3}[-. ][0-9]{4}\b"),
        "low",
        digits=True,
    ),
    # Cryptographic key blocks
    _Rule(
        "private-key-block",
        "Private Key PEM Block",
        re.compile(r"-----BEGIN (?:RSA |EC |DSA |OPENSSH |PGP )?PRIVATE KEY-----"),
        "critical",
        needles=(b"-----BEGIN ",),
        requires=(b"-",),
    ),
    # Vendor-specific token formats — from public vendor documentation
    _Rule(
        "github-token",
        "GitHub Personal Access Token",
        re.compile(r"\bghp_[A-Za-z0-9]{36}\b"),
        "critical",
        needles=(b"ghp_",),
        requires=(b"_",),
    ),
    _Rule(
        "slack-token",
        "Slack API Token",
        re.compile(r"\bxox[baprs]-[0-9A-Za-z\-]{10,1024}\b"),
        "high",
        needles=(b"xox",),
        requires=(b"-",),
    ),
    _Rule(
        "stripe-secret-key",
        "Stripe Secret Key",
        re.compile(r"\bsk_live_[0-9a-zA-Z]{24}\b"),
        "critical",
        needles=(b"sk_live_",),
        requires=(b"_",),
    ),
    _Rule(
        "sendgrid-key",
        "SendGrid API Key",
        re.compile(r"\bSG\.[0-9A-Za-z._\-]{22,1024}\b"),
        "high",
        needles=(b"SG.",),
        requires=(b"G",),
    ),
    _Rule(
        "access-token",
        "Access / Bearer Token Assignment",
        re.compile(
            r"(?ai)(?:access_token|auth_token|bearer_token)\s*[=:]\s*['\"]?[0-9a-zA-Z._\-]{20,1024}['\"]?"
        ),
        "high",
        needles=(b"access_token", b"auth_token", b"bearer_token"),
        fold=True,
        requires=(b"_", b"=:"),
    ),
]

# Maps every ASCII digit to "0" and every other byte to "x".
_DIGIT_MAP = bytes(48 if 48 <= b <= 57 else 120 for b in range(256))


class _Haystack:
    """Byte views of a text, one byte per character, for literal searches.

    Characters outside Latin-1 (and lone surrogates) become ``?``, so a byte
    offset is the character offset in the text.
    """

    def __init__(self, text: str) -> None:
        self.raw = text.encode("latin-1", "replace")
        self._folded: Optional[bytes] = None
        self._digit_starts: Optional[List[int]] = None
        self._present: Dict[int, bool] = {}

    def has_any(self, chars: bytes) -> bool:
        """Whether the text holds any of these ASCII bytes (memchr per byte)."""
        for byte in chars:
            found = self._present.get(byte)
            if found is None:
                found = self._present[byte] = bytes((byte,)) in self.raw
            if found:
                return True
        return False

    @property
    def folded(self) -> bytes:
        if self._folded is None:
            self._folded = self.raw.lower()  # ASCII only, length preserved
        return self._folded

    @property
    def digit_starts(self) -> List[int]:
        """Offsets where a run of three or more ASCII digits starts."""
        if self._digit_starts is None and not self.has_any(b"0123456789"):
            self._digit_starts = []
        if self._digit_starts is None:
            mapped = self.raw.translate(_DIGIT_MAP)
            starts: List[int] = []
            pos = mapped.find(b"000")
            while pos >= 0:
                starts.append(pos)
                end = mapped.find(b"x", pos)
                if end < 0:
                    break
                pos = mapped.find(b"000", end)
            self._digit_starts = starts
        return self._digit_starts


def _candidate_starts(rule: _Rule, hay: _Haystack) -> List[int]:
    if not all(hay.has_any(chars) for chars in rule.requires):
        return []
    if rule.digits:
        return hay.digit_starts
    source = hay.folded if rule.fold else hay.raw
    found: List[int] = []
    for needle in rule.needles:
        pos = source.find(needle)
        while pos >= 0:
            found.append(pos)
            pos = source.find(needle, pos + 1)
    return sorted(set(found)) if len(rule.needles) > 1 else found


def _rule_matches(rule: _Rule, text: str, hay: _Haystack) -> Iterator["re.Match[str]"]:
    """Non-overlapping matches of a rule, left to right, as ``finditer`` gives."""
    if not rule.digits and not rule.needles:
        # Email: a match starts before its "@"; the bounded pattern is linear.
        if "@" in text:
            yield from rule.pattern.finditer(text)
        return
    end = -1
    for start in _candidate_starts(rule, hay):
        if start < end:
            continue
        match = rule.pattern.match(text, start)
        if match is not None:
            yield match
            end = max(match.end(), start + 1)


# ---------------------------------------------------------------------------
# Warning de-duplication
# ---------------------------------------------------------------------------

_WARN_INTERVAL_SECONDS = 60.0
_WARN_KEYS_MAX = 64
_warn_lock = threading.Lock()
# (action, rule ids) -> [time last logged, warnings suppressed since]
_warn_state: OrderedDict[Tuple[str, Tuple[str, ...]], List[float]] = OrderedDict()


def _warn_findings(
    log: logging.Logger,
    findings: List[DLPMatch],
    *,
    action: str = "detected in outbound request",
    hint: str = "",
    now: Optional[float] = None,
) -> bool:
    """Log one warning per distinct set of rules per minute; count the rest.

    The warning names each rule once with its count, never the matched text.
    Returns True when a warning was logged.
    """
    if not findings:
        return False
    counts: Dict[str, int] = {}
    for finding in findings:
        counts[finding.rule_id] = counts.get(finding.rule_id, 0) + 1
    key = (action, tuple(sorted(counts)))
    moment = time.monotonic() if now is None else now
    with _warn_lock:
        state = _warn_state.get(key)
        if state is not None and 0 <= moment - state[0] < _WARN_INTERVAL_SECONDS:
            state[1] += 1
            return False
        suppressed = int(state[1]) if state is not None else 0
        _warn_state[key] = [moment, 0]
        _warn_state.move_to_end(key)
        while len(_warn_state) > _WARN_KEYS_MAX:
            _warn_state.popitem(last=False)
    summary = ", ".join(
        rule_id if count == 1 else f"{rule_id} x{count}"
        for rule_id, count in sorted(counts.items())
    )
    log.warning(
        "tokenpak.dlp: %d secret(s) %s: %s%s%s",
        len(findings),
        action,
        summary,
        f" ({suppressed} similar warning(s) suppressed in the last minute)" if suppressed else "",
        hint,
    )
    return True


# ---------------------------------------------------------------------------
# DLPScanner
# ---------------------------------------------------------------------------


# String fields that hold opaque provider data, which redaction would corrupt.
_OPAQUE_JSON_FIELDS = frozenset({"encrypted_content"})


def _refuse_json_constant(name: str) -> Any:
    """Refuse ``NaN`` and ``Infinity``, which ``json.dumps`` cannot write as JSON."""
    raise ValueError(f"non-standard JSON constant {name}")


def _finite_json_float(token: str) -> float:
    """Parse a JSON float, refusing one that overflows to infinity (``1e400``)."""
    value = float(token)
    if not math.isfinite(value):
        raise ValueError(f"JSON number {token[:32]!r} is out of range")
    return value


def _unique_json_object(pairs: List[Any]) -> Dict[str, Any]:
    """Build a JSON object, refusing a repeated key that re-serializing would drop."""
    result: Dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("repeated JSON object key")
        result[key] = value
    return result


class DLPScanner:
    """Secret and PII scanner using gitleaks-derived regex patterns.

    Parameters
    ----------
    mode : str, optional
        ``warn`` (default), ``redact``, or ``block``.
        Falls back to ``TOKENPAK_DLP_MODE`` env var, then ``warn``.
    pii_email : bool, optional
        Include the ``email`` rule. Falls back to ``TOKENPAK_DLP_PII_EMAIL``
        (``1``/``true``/``yes``/``on`` or ``0``/``false``/``no``/``off``),
        then on in ``redact`` mode and off otherwise.
    """

    def __init__(self, mode: Optional[str] = None, *, pii_email: Optional[bool] = None) -> None:
        self.mode: str = mode or os.environ.get("TOKENPAK_DLP_MODE", "warn")
        if self.mode not in ("warn", "redact", "block"):
            logger.warning(
                "tokenpak.dlp: unknown mode %r — falling back to 'warn'",
                self.mode,
            )
            self.mode = "warn"
        if pii_email is None:
            raw = os.environ.get("TOKENPAK_DLP_PII_EMAIL", "").strip().lower()
            if raw in ("1", "true", "yes", "on"):
                pii_email = True
            elif raw in ("0", "false", "no", "off"):
                pii_email = False
            else:
                pii_email = self.mode == "redact"
        self.pii_email: bool = bool(pii_email)
        self._rules: List[_Rule] = [
            rule
            for rule in _RULES
            if not rule.opt_in or (rule.rule_id == "email" and self.pii_email)
        ]

    def _matches(self, text: str) -> Iterator[Tuple[_Rule, "re.Match[str]"]]:
        hay = _Haystack(text)
        for rule in self._rules:
            for match in _rule_matches(rule, text, hay):
                yield rule, match

    def scan(self, text: str) -> List[DLPMatch]:
        """Scan *text* for secrets and PII.

        Returns a list of :class:`DLPMatch` objects (empty if clean).
        Does not modify *text* regardless of the scanner mode.
        """
        return [
            DLPMatch(
                rule_id=rule.rule_id,
                description=rule.description,
                match_text=m.group(0),
                start=m.start(),
                end=m.end(),
                severity=rule.severity,
            )
            for rule, m in self._matches(text)
        ]

    def redact(self, text: str) -> str:
        """Return a copy of *text* with all secrets replaced by
        ``[REDACTED:<rule_id>]`` placeholders.

        Overlapping spans are handled by keeping the first match (lowest
        start offset). Replacement is applied end-to-start to preserve
        character offsets.
        """
        # Sorted by start only: on a tie the earlier rule's placeholder wins.
        spans = sorted(
            ((m.start(), m.end(), f"[REDACTED:{rule.rule_id}]") for rule, m in self._matches(text)),
            key=lambda span: span[0],
        )
        if not spans:
            return text

        merged: List[Tuple[int, int, str]] = []
        for start, end, replacement in spans:
            if merged and start < merged[-1][1]:
                # Overlapping — keep the first placeholder, extend its coverage
                prev_start, prev_end, prev_repl = merged[-1]
                if end > prev_end:
                    merged[-1] = (prev_start, end, prev_repl)
            else:
                merged.append((start, end, replacement))

        parts: List[str] = []
        cursor = 0
        for start, end, replacement in merged:
            parts.append(text[cursor:start])
            parts.append(replacement)
            cursor = end
        parts.append(text[cursor:])
        return "".join(parts)

    def _redact_request_text(self, text: str) -> str:
        """Redact a request body, keeping it valid JSON when it is JSON.

        A JSON object or array is parsed and each string value is redacted on
        its own, so a placeholder never replaces JSON syntax. Thinking blocks
        (``"type": "thinking"`` or ``"redacted_thinking"``) are left as they
        are: the provider checks their ``signature`` against the ``thinking``
        or ``data`` text. Opaque ``encrypted_content`` values (OpenAI
        reasoning items) are kept as well. Object keys, numbers and literals
        are kept. The result is re-serialized only when something was
        redacted. Text that is not a JSON object or array, and JSON that
        re-serializing would change beyond the redaction (``NaN``,
        ``Infinity``, a number too large for a float, a repeated key), is
        redacted as text.
        """
        try:
            parsed = json.loads(
                text,
                parse_constant=_refuse_json_constant,
                parse_float=_finite_json_float,
                object_pairs_hook=_unique_json_object,
            )
        except (ValueError, RecursionError):
            return self.redact(text)
        if not isinstance(parsed, (dict, list)):
            return self.redact(text)
        changed = False
        stack: List[Any] = [parsed]
        while stack:
            node = stack.pop()
            if isinstance(node, dict):
                if node.get("type") in ("thinking", "redacted_thinking"):
                    continue
                items = [(k, v) for k, v in node.items() if k not in _OPAQUE_JSON_FIELDS]
            else:
                items = list(enumerate(node))
            for key, value in items:
                if isinstance(value, str):
                    redacted = self.redact(value)
                    if redacted != value:
                        node[key] = redacted
                        changed = True
                elif isinstance(value, (dict, list)):
                    stack.append(value)
        if not changed:
            return text
        try:
            out = json.dumps(parsed, ensure_ascii=False, allow_nan=False)
            out.encode("utf-8")
        except UnicodeEncodeError:
            # A lone surrogate (a JSON escape such as \ud800 in the request)
            # cannot be written as UTF-8; keep it as its escape.
            out = json.dumps(parsed, ensure_ascii=True, allow_nan=False)
        return out

    def block_check(self, text: str) -> bool:
        """Return ``True`` if *text* is clean (no secrets), ``False`` otherwise.

        Call this in block mode to determine whether to reject the request.
        """
        return next(self._matches(text), None) is None
