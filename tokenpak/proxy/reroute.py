# SPDX-License-Identifier: Apache-2.0
"""TPK Session Reroute — automatic continue-vs-cold-start forecasting and circuit breaker.

Evaluates whether continuing an active coding-agent session (with warm, expired, or
cold prompt cache) is cheaper or more expensive than cold-starting a fresh session
seeded with a compact TPK Handoff Pak.

Core economics:
  - Continuing a warm cached session still pays ``cache_read_rate`` on the entire
    accumulated history EVERY turn, and if the provider's cache TTL expires (e.g.,
    5 min on Anthropic ephemeral cache), the very next turn pays a full
    ``cache_write_rate`` (1.25x or more) rewrite penalty on the entire stale history.
  - Pivoting off-topic drags irrelevant history into every cached read while
    degrading answer quality; cold-starting drops stale history to ~0–250 tokens
    (or a compact TPK Handoff Pak for on-topic continuation).

Modes (mirrors TokenPakGuard):
  - ``off``: disabled.
  - ``advise`` (default): evaluates every request with zero upstream calls,
    emits ``X-TokenPak-Reroute*`` headers, and writes a ready-to-use TPK Handoff
    Pak whenever cold-starting wins — never blocks.
  - ``enforce``: pauses before upstream send with HTTP 402
    (``error.type = "tokenpak_reroute_recommended"``) carrying the exact cost
    comparison, break-even turns, and ready-to-paste TPK Handoff Pak; callers
    can continue anyway with ``[TPK: reroute=skip]`` or ``[TPK: allow=once]``.
    Nobody can answer in a sub-agent, so text there skips no pause. With
    ``reroute.subagents: advise`` its requests go on and the advice is recorded.
"""

from __future__ import annotations

import contextlib
import hashlib
import itertools
import json
import os
import re
import sqlite3
import time
import uuid
from contextvars import ContextVar
from dataclasses import asdict, dataclass, replace
from datetime import datetime, timezone
from functools import partial
from pathlib import Path
from typing import Any, Callable, Iterator, Literal, Mapping, Optional, Union, cast

from tokenpak import _json_output, _paths
from tokenpak.core._handoff_mode import HandoffMode, resolve_handoff_mode
from tokenpak.core._ledger_time import request_epoch
from tokenpak.core._reroute_mode import resolve_reroute_mode, resolve_subagent_mode
from tokenpak.proxy._handoff_check import (
    OMITTED_REASON,
    HandoffOmitted,
    check_json,
    handoff_name,
    is_from_live_request,
    is_live,
    omission_record,
    remove_stale_files,
    remove_unchanged,
    saved_bytes,
    write_private_text,
)
from tokenpak.proxy._monitor_usage import answered as _answered
from tokenpak.proxy._monitor_usage import count as _count
from tokenpak.proxy._monitor_usage import history_select as _history_select
from tokenpak.proxy._request_text import output_limit, request_messages, request_parts
from tokenpak.telemetry._sqlite_uri import begin_read, connect_readonly, is_absent

RerouteMode = Literal["off", "advise", "enforce"]
RerouteAction = Literal["continue", "warn_reroute", "reroute"]
CacheWarmth = Literal["warm", "expired", "cold"]
DriftLabel = Literal["on_topic", "partial_shift", "topic_pivot"]

ERR_REROUTE_RECOMMENDED = "tokenpak_reroute_recommended"
HTTP_REROUTE = 402
#: The reason for an omission that could not take the older handoff of the session away.
NOT_REPLACED_REASON = "older_handoff_could_not_be_replaced"

_STOPWORDS: frozenset[str] = frozenset(
    {
        "the",
        "and",
        "for",
        "with",
        "that",
        "this",
        "from",
        "have",
        "will",
        "your",
        "about",
        "into",
        "what",
        "when",
        "where",
        "which",
        "there",
        "their",
        "they",
        "them",
        "then",
        "than",
        "also",
        "just",
        "like",
        "make",
        "some",
        "more",
        "only",
        "please",
        "could",
        "would",
        "should",
        "need",
        "want",
        "check",
        "look",
        "help",
        "thanks",
        "thank",
        "okay",
        "sure",
        "done",
        "here",
        "does",
        "dont",
        "cant",
        "file",
        "code",
        "line",
        "function",
        "method",
        "class",
        "test",
        "tests",
        "true",
        "false",
        "none",
        "null",
        "return",
        "import",
        "const",
        "let",
        "var",
        "def",
        "self",
    }
)

_PIVOT_CUE_RE = re.compile(
    r"\b("
    r"switch(?:ing)?\s+(?:to|over\s+to|gears)"
    r"|new\s+(?:task|topic|subject|project|question|issue|feature|repo)"
    r"|different\s+(?:topic|subject|task|project|repo|question)"
    r"|pivot(?:ing)?\s+to"
    r"|unrelated(?:\s+question|\s+task)?"
    r"|completely\s+separate"
    r"|change\s+of\s+subject"
    r"|forget\s+about\s+(?:that|earlier|the\s+above)"
    r"|moving\s+on\s+to\s+something\s+else"
    r"|separate\s+question"
    r")\b",
    re.IGNORECASE,
)

_PATH_EXTENSIONS = (
    "py|ts|tsx|js|jsx|rs|go|java|cpp|c|h|md|json|yaml|yml|toml|sql|sh|ps1|astro|css|html"
)
_NAME_EXTENSIONS = "py|ts|tsx|js|jsx|rs|go|java|cpp|md|json|yaml|yml|toml|sql|sh|ps1|astro"
# Longest path segment or file name, and most segments, a match may hold.
_PATH_SEGMENT_MAX = 255
_PATH_SEGMENTS_MAX = 64
# A match never spans more characters than this, so a scan window that
# starts this far before an extension cannot miss a match holding it.
_PATH_SPAN_MAX = _PATH_SEGMENTS_MAX * (_PATH_SEGMENT_MAX + 1) + _PATH_SEGMENT_MAX + 16

# File paths and file names in prompt text (TPK-009). A path starts only
# where a run of path characters starts (``(?<![\w.-])``, and not right
# after ``segment/``), and a name only where a run of name characters starts,
# so each run is scanned from one place instead of from every character.
# Segment and token lengths are bounded. Use ``_iter_file_paths`` to read
# matches: the text is in the ``path`` or ``name`` group.
_FILE_PATH_RE = re.compile(
    r"(?<![\w.-])(?<![\w.-]/)"
    rf"(?P<path>(?:[\w.-]{{1,{_PATH_SEGMENT_MAX}}}/){{1,{_PATH_SEGMENTS_MAX}}}"
    rf"[\w.-]{{1,{_PATH_SEGMENT_MAX}}}\.(?:{_PATH_EXTENSIONS})\b)"
    rf"|(?<![\w-])-{{0,16}}(?P<name>\w[\w-]{{0,{_PATH_SEGMENT_MAX - 1}}}"
    rf"\.(?:{_NAME_EXTENSIONS})\b)",
    re.IGNORECASE,
)
# Every match holds one of these, so text without one is skipped at once.
_FILE_EXTENSION_RE = re.compile(rf"\.(?:{_PATH_EXTENSIONS})\b", re.IGNORECASE)
_PATH_RUN_RE = re.compile(r"[\w./-]*")


def _iter_file_paths(text: str) -> Iterator[str]:
    """Yield the file paths and names in *text*, in order, in linear time.

    Only runs of path characters that hold a known extension are scanned,
    each once, within ``_PATH_SPAN_MAX`` characters of the extension.
    """
    if not isinstance(text, str) or not text:
        return
    hits = _FILE_EXTENSION_RE.finditer(text)
    first = next(hits, None)
    if first is None:
        return
    size = len(text)
    reversed_text = text[::-1]
    scanned_to = 0
    for hit in itertools.chain((first,), hits):
        at = hit.start()
        if at < scanned_to:
            continue
        floor = max(scanned_to, at - _PATH_SPAN_MAX)
        back = _PATH_RUN_RE.match(reversed_text, size - at, size - floor)
        start = at - ((back.end() - (size - at)) if back else 0)
        forward = _PATH_RUN_RE.match(text, hit.end())
        end = forward.end() if forward else hit.end()
        for match in _FILE_PATH_RE.finditer(text, start, end):
            yield match.group(match.lastgroup or 0)
        scanned_to = end


class _OutOfTime(Exception):
    """The recommendation for a held request takes too long."""


class _TimeLimit:
    """The time that the recommendation for one held request can take.

    Python cannot stop a thread, so there is none: the work asks between its steps whether
    it can go on. Nothing works on the request, or keeps it, after the answer.
    """

    def __init__(self, seconds: float, encoder: Any = None) -> None:
        self.seconds = seconds
        #: Counts the whole request, also if another thread loads the vocabulary meanwhile.
        self.encoder = encoder
        self.ends = time.perf_counter() + seconds
        self.reached = False
        #: The messages, the threshold and the result of the last topic check.
        self.drift: Optional[tuple[list[Any], float, TopicDriftResult]] = None

    def left(self) -> float:
        return self.ends - time.perf_counter()

    def check(self, share: float = 0.0) -> None:
        """Stop unless more than this *share* of the time is left."""
        if self.reached or self.left() <= self.seconds * share:
            self.reached = True
            raise _OutOfTime

    def wait(self, longest: float) -> float:
        """How long a database can make the request wait."""
        return min(longest, max(0.0, self.left()))

    def hold(self, conn: sqlite3.Connection) -> None:
        """Let *conn* wait for a lock only once, and stop a query that reads a long table."""
        conn.set_progress_handler(lambda: self.left() <= 0, 10_000)
        conn.execute("BEGIN")


#: Only the 402 of a held request sets it, for its own thread.
_TIME_LIMIT: ContextVar[Optional[_TimeLimit]] = ContextVar("tokenpak_time_limit", default=None)


def _check_time(share: float = 0.0) -> None:
    limit = _TIME_LIMIT.get()
    if limit is not None:
        limit.check(share)


_IDENT_RE = re.compile(r"\b[a-z][a-z0-9]*(?:_[a-z0-9]+)+\b|\b[A-Z][a-z0-9]+[A-Z][A-Za-z0-9]*\b")
_WORD_RE = re.compile(r"[a-zA-Z][a-zA-Z0-9_-]{2,}")


@dataclass(frozen=True)
class RerouteConfig:
    """Configuration for TokenPak automatic Session Reroute."""

    enabled: bool = True
    mode: RerouteMode = "advise"
    horizon_turns: int = 6
    min_history_tokens: int = 12_000
    min_savings_usd: float = 0.02
    min_savings_pct: float = 15.0
    drift_threshold: float = 0.72
    cache_ttl_seconds: int = 300
    handoff_compression_ratio: float = 0.08
    min_handoff_tokens: int = 400
    max_handoff_tokens: int = 2_500
    pivot_handoff_tokens: int = 250
    write_handoff_pak: bool = True
    handoff_dir: str = ""
    handoff: HandoffMode = HandoffMode()
    #: ``advise``: ``enforce`` does not pause a sub-agent, it only records the recommendation.
    subagents: str = "enforce"

    def resolved_handoff_dir(self) -> Path:
        """The folder of the checked files. Versions up to 1.37.0 wrote into the one above."""
        if self.handoff_dir:
            return Path(self.handoff_dir) / "checked"
        return _paths.write_under("paks", "handoffs") / "checked"


def _parse_bool(val: Any, default: bool) -> bool:
    if isinstance(val, bool):
        return val
    if type(val) is int and val in (0, 1):
        return val == 1  # a settings file can have 0 or 1 without quotes
    if isinstance(val, str):
        low = val.strip().lower()
        if low in ("1", "true", "yes", "on"):
            return True
        if low in ("0", "false", "no", "off"):
            return False
    return default


def _saved_section(name: str, config_path: Optional[Union[str, Path]] = None) -> dict[str, Any]:
    """The section *name* of the configuration file, or nothing."""
    from tokenpak.core.config_loader import config_read_path, read_file

    try:
        section = read_file(Path(config_path) if config_path else config_read_path()).get(name)
    except (OSError, ValueError):
        section = None
    return dict(section) if isinstance(section, dict) else {}


def _unknown_mode_warnings() -> list[str]:
    """What to say about each configured mode that is not a known one."""
    saved = _saved_section("reroute")
    found = (
        resolve_reroute_mode(saved.get("mode"), os.environ),
        resolve_subagent_mode(saved.get("subagents"), os.environ),
    )
    return [f"{name}: {problem}" for _, name, problem in found if problem]


def load_reroute_config(config_path: Optional[Union[str, Path]] = None) -> RerouteConfig:
    """Load RerouteConfig from ``config.yaml`` / ``config.json`` (``reroute:``) + env overrides."""
    raw = _saved_section("reroute", config_path)

    enabled = _parse_bool(
        os.environ.get("TOKENPAK_REROUTE_ENABLED", raw.get("enabled", True)),
        True,
    )
    mode = cast(RerouteMode, resolve_reroute_mode(raw.get("mode"), os.environ)[0])
    if not enabled:
        mode = "off"

    def _int(env_k: str, key: str, default: int, lo: int = 0) -> int:
        v = os.environ.get(env_k, raw.get(key, default))
        try:
            return max(lo, int(v))
        except (TypeError, ValueError, OverflowError):
            return default

    def _float(env_k: str, key: str, default: float, lo: float = 0.0) -> float:
        v = os.environ.get(env_k, raw.get(key, default))
        try:
            return max(lo, float(v))
        except (TypeError, ValueError, OverflowError):
            return default

    return RerouteConfig(
        enabled=enabled and mode != "off",
        mode=mode,
        horizon_turns=_int("TOKENPAK_REROUTE_HORIZON_TURNS", "horizon_turns", 6, lo=1),
        min_history_tokens=_int(
            "TOKENPAK_REROUTE_MIN_HISTORY_TOKENS", "min_history_tokens", 12_000, lo=0
        ),
        min_savings_usd=_float("TOKENPAK_REROUTE_MIN_SAVINGS_USD", "min_savings_usd", 0.02, lo=0.0),
        min_savings_pct=_float("TOKENPAK_REROUTE_MIN_SAVINGS_PCT", "min_savings_pct", 15.0, lo=0.0),
        drift_threshold=min(
            1.0, _float("TOKENPAK_REROUTE_DRIFT_THRESHOLD", "drift_threshold", 0.72, lo=0.1)
        ),
        cache_ttl_seconds=_int(
            "TOKENPAK_REROUTE_CACHE_TTL_SECONDS", "cache_ttl_seconds", 300, lo=30
        ),
        handoff_compression_ratio=min(
            0.5,
            _float("TOKENPAK_REROUTE_HANDOFF_RATIO", "handoff_compression_ratio", 0.08, lo=0.01),
        ),
        min_handoff_tokens=_int(
            "TOKENPAK_REROUTE_MIN_HANDOFF_TOKENS", "min_handoff_tokens", 400, lo=0
        ),
        max_handoff_tokens=_int(
            "TOKENPAK_REROUTE_MAX_HANDOFF_TOKENS", "max_handoff_tokens", 2_500, lo=100
        ),
        pivot_handoff_tokens=_int(
            "TOKENPAK_REROUTE_PIVOT_HANDOFF_TOKENS", "pivot_handoff_tokens", 250, lo=0
        ),
        write_handoff_pak=_parse_bool(
            os.environ.get("TOKENPAK_REROUTE_WRITE_HANDOFF", raw.get("write_handoff_pak", True)),
            True,
        ),
        handoff_dir=str(
            os.environ.get("TOKENPAK_REROUTE_HANDOFF_DIR", raw.get("handoff_dir", "")) or ""
        ),
        handoff=resolve_handoff_mode(raw, os.environ, reroute_on=enabled and mode != "off"),
        subagents=resolve_subagent_mode(raw.get("subagents"), os.environ)[0],
    )


@dataclass(frozen=True)
class TopicDriftResult:
    """Lexical + file/identifier topic-drift assessment between prior history and current turn."""

    score: float
    label: DriftLabel
    reason: str
    explicit_pivot_cue: bool = False
    shared_terms: int = 0
    current_terms: int = 0
    new_files: tuple[str, ...] = ()
    history_files: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "score": round(self.score, 4),
            "label": self.label,
            "reason": self.reason,
            "explicit_pivot_cue": self.explicit_pivot_cue,
            "shared_terms": self.shared_terms,
            "current_terms": self.current_terms,
            "new_files": list(self.new_files),
            "history_files": list(self.history_files),
        }


@dataclass(frozen=True)
class TurnCostPoint:
    """Cumulative continue-vs-cold-start cost at turn ``turn``."""

    turn: int
    continue_cum_usd: float
    cold_start_cum_usd: float
    net_savings_usd: float


@dataclass(frozen=True)
class RerouteDecision:
    """Complete continue-vs-cold-start decision and break-even forecast."""

    action: RerouteAction
    model: str
    session_id: str
    cache_state: CacheWarmth
    caching_active: bool
    seconds_since_last_turn: Optional[float]
    system_tokens: int
    history_tokens: int
    current_turn_tokens: int
    total_input_tokens: int
    effective_handoff_tokens: int
    tokens_shed: int
    output_tokens_p50: int
    horizon_turns: int
    continue_cost_usd: float
    cold_start_cost_usd: float
    turn1_continue_usd: float
    turn1_cold_start_usd: float
    turn1_savings_usd: float
    savings_usd: float
    savings_pct: float
    break_even_turns: Optional[int]
    context_utilization_pct: Optional[float]
    topic_drift: TopicDriftResult
    reasons: tuple[str, ...] = ()
    turn_curve: tuple[TurnCostPoint, ...] = ()
    handoff_pak_path: Optional[str] = None
    seed_prompt: Optional[str] = None
    tip_handoff_pak: Optional[dict[str, Any]] = None
    bypassed: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "action": self.action,
            "model": self.model,
            "session_id": self.session_id,
            "cache_state": self.cache_state,
            "caching_active": self.caching_active,
            "seconds_since_last_turn": (
                round(self.seconds_since_last_turn, 1)
                if self.seconds_since_last_turn is not None
                else None
            ),
            "tokens": {
                "system_and_tools": self.system_tokens,
                "history": self.history_tokens,
                "current_turn": self.current_turn_tokens,
                "total_input": self.total_input_tokens,
                "handoff_pak_estimate": self.effective_handoff_tokens,
                "tokens_shed": self.tokens_shed,
                "output_p50": self.output_tokens_p50,
            },
            "horizon_turns": self.horizon_turns,
            "break_even_turns": self.break_even_turns,
            "savings_usd": round(self.savings_usd, 6),
            "savings_pct": round(self.savings_pct, 2),
            "economics": {
                "continue_horizon_usd": round(self.continue_cost_usd, 6),
                "cold_start_horizon_usd": round(self.cold_start_cost_usd, 6),
                "turn1_continue_usd": round(self.turn1_continue_usd, 6),
                "turn1_cold_start_usd": round(self.turn1_cold_start_usd, 6),
                "turn1_savings_usd": round(self.turn1_savings_usd, 6),
                "savings_usd": round(self.savings_usd, 6),
                "savings_pct": round(self.savings_pct, 2),
                "break_even_turns": self.break_even_turns,
                "context_utilization_pct": (
                    round(self.context_utilization_pct, 1)
                    if self.context_utilization_pct is not None
                    else None
                ),
            },
            "topic_drift": self.topic_drift.to_dict(),
            "reasons": list(self.reasons),
            "turn_curve": [asdict(pt) for pt in self.turn_curve],
            "handoff_pak_path": self.handoff_pak_path,
            "seed_prompt": self.seed_prompt,
            "tip_handoff_pak": self.tip_handoff_pak,
            "bypassed": self.bypassed,
        }

    def response_headers(self) -> dict[str, str]:
        """Compact advisory HTTP headers safe for every proxy response."""
        hdrs = {
            "X-TokenPak-Reroute": self.action,
            "X-TokenPak-Reroute-Cache-State": self.cache_state,
            "X-TokenPak-Reroute-Savings-Usd": f"{self.savings_usd:.4f}",
            "X-TokenPak-Reroute-Savings-Pct": f"{self.savings_pct:.1f}",
            "X-TokenPak-Reroute-Drift": f"{self.topic_drift.score:.2f}:{self.topic_drift.label}",
        }
        if self.break_even_turns is not None:
            hdrs["X-TokenPak-Reroute-Break-Even-Turns"] = str(self.break_even_turns)
        if self.handoff_pak_path:
            hdrs["X-TokenPak-Reroute-Handoff-Path"] = self.handoff_pak_path
        return hdrs


# ---------------------------------------------------------------------------
# Helpers: message text extraction, token breakdown, topic drift, history lookup
# ---------------------------------------------------------------------------


def _message_text(msg: Any) -> str:
    if not isinstance(msg, Mapping):
        return ""
    content = msg.get("content", "")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for block in content:
            if isinstance(block, str):
                parts.append(block)
            elif isinstance(block, Mapping):
                txt = block.get("text") or block.get("content") or ""
                if isinstance(txt, str) and txt:
                    parts.append(txt)
        return "\n".join(parts)
    return str(content) if content else ""


def _turn_directives(body: Mapping[str, Any], *, start: int = 0) -> list[Any]:
    """The directives at the start of the latest user turn, as TokenPakGuard reads them."""
    from tokenpak.proxy.tokenpak_guard.directive import parse_directive
    from tokenpak.proxy.tokenpak_guard.intent import human_block

    for msg in reversed(request_messages(body)):
        if isinstance(msg, Mapping) and msg.get("role") == "user":
            content = msg.get("content")
            if isinstance(content, list):
                if start > 0:
                    block = human_block(content, start)
                    texts = [str(block["text"])] if block else []
                else:
                    blocks = human_block(content), human_block(content, 1)
                    texts = [str(block["text"]) for block in blocks if block]
            else:
                texts = [_message_text(msg)]
            return [found for text in texts if (found := parse_directive(text)[0])]
    return []


def has_reroute_skip_directive(body: Mapping[str, Any], *, start: int = 0) -> bool:
    """Return True if the latest user turn starts with ``[TPK: reroute=skip]`` / ``allow=once``.

    Reads Messages and Chat ``messages`` and Responses ``input`` (a string or a list of
    items), the same turns the TokenPakGuard TPK header parser strips the directive from.
    When ``start > 0``, inspects only the raw reply slice starting at ``start``.
    """
    return any(
        d.reroute_skip or d.allow_scope or d.bypass for d in _turn_directives(body, start=start)
    )


def _approved_once(body: Mapping[str, Any], *, start: int = 0) -> bool:
    """Whether the latest user turn starts with an approval for one request.

    As in TokenPakGuard, ``bypass`` is one, unless a lasting ``allow`` is beside it.
    """
    return any(
        d.allow_scope == "once" or (d.bypass and not d.allow_scope)
        for d in _turn_directives(body, start=start)
    )


def _extract_terms_and_files(text: str) -> tuple[set[str], set[str], set[str]]:
    _check_time()
    files = {path.lower() for path in _iter_file_paths(text)}
    _check_time()
    # A long conversation repeats most of its words, so change the case of each only once.
    idents = {name.lower() for name in set(_IDENT_RE.findall(text))}
    _check_time()
    words = {word.lower() for word in set(_WORD_RE.findall(text))} - _STOPWORDS
    return words, files, idents


def compute_topic_drift(
    messages: list[Any],
    *,
    drift_threshold: float = 0.72,
) -> TopicDriftResult:
    """Detect whether the latest user turn pivots away from the session's cached history."""
    limit = _TIME_LIMIT.get()
    if limit is None:
        return _topic_drift(messages, drift_threshold)
    # The preview of a held request asks again, for the same messages.
    if limit.drift is None or limit.drift[:2] != (messages, drift_threshold):
        limit.drift = messages, drift_threshold, _topic_drift(messages, drift_threshold)
    return limit.drift[2]


def _topic_drift(messages: list[Any], drift_threshold: float) -> TopicDriftResult:
    if not messages or len(messages) < 2:
        return TopicDriftResult(
            score=0.0,
            label="on_topic",
            reason="insufficient_history",
        )

    # Locate latest user message and everything before it
    last_user_idx = -1
    for i in range(len(messages) - 1, -1, -1):
        if isinstance(messages[i], Mapping) and messages[i].get("role") == "user":
            last_user_idx = i
            break
    if last_user_idx <= 0:
        return TopicDriftResult(
            score=0.0,
            label="on_topic",
            reason="first_user_turn",
        )

    cur_text = _message_text(messages[last_user_idx])
    hist_text = "\n".join(_message_text(m) for m in messages[:last_user_idx])

    explicit_cue = bool(_PIVOT_CUE_RE.search(cur_text))
    cur_words, cur_files, cur_idents = _extract_terms_and_files(cur_text)
    hist_words, hist_files, hist_idents = _extract_terms_and_files(hist_text)

    cur_all = cur_words | cur_idents | cur_files
    hist_all = hist_words | hist_idents | hist_files

    # Short follow-ups ("yes", "run pytest", "looks good") stay on-topic unless explicit pivot cue or brand-new files.
    new_files = tuple(sorted(cur_files - hist_files))
    if len(cur_all) <= 8 and not explicit_cue and not (new_files and hist_files):
        return TopicDriftResult(
            score=0.0,
            label="on_topic",
            reason="short_followup_protected",
            explicit_pivot_cue=False,
            shared_terms=len(cur_all & hist_all),
            current_terms=len(cur_all),
            new_files=new_files[:8],
            history_files=tuple(sorted(hist_files)[:8]),
        )

    if not cur_all or not hist_all:
        score = 0.85 if explicit_cue else 0.0
        label: DriftLabel = "topic_pivot" if score >= drift_threshold else "on_topic"
        return TopicDriftResult(
            score=score,
            label=label,
            reason="explicit_pivot_cue" if explicit_cue else "empty_terms",
            explicit_pivot_cue=explicit_cue,
        )

    shared_words = len(cur_all & hist_all)
    word_sim = shared_words / max(1, len(cur_all))

    # File-scope signal: referencing completely disjoint file paths vs established history files is strong drift.
    file_penalty = 0.0
    if cur_files and hist_files:
        shared_files = len(cur_files & hist_files)
        if shared_files == 0:
            file_penalty = 0.25
        else:
            word_sim = min(1.0, word_sim + 0.25 * (shared_files / len(cur_files)))

    score = min(1.0, max(0.0, (1.0 - word_sim) + file_penalty))
    if explicit_cue:
        score = max(score, 0.82)

    if score >= drift_threshold:
        label = "topic_pivot"
        reason = (
            "explicit_pivot_cue"
            if explicit_cue
            else ("disjoint_files_and_topic" if file_penalty > 0 else "low_lexical_overlap")
        )
    elif score >= 0.45:
        label = "partial_shift"
        reason = "moderate_topic_shift"
    else:
        label = "on_topic"
        reason = "aligned_with_session_history"

    return TopicDriftResult(
        score=round(score, 4),
        label=label,
        reason=reason,
        explicit_pivot_cue=explicit_cue,
        shared_terms=shared_words,
        current_terms=len(cur_all),
        new_files=new_files[:8],
        history_files=tuple(sorted(hist_files)[:8]),
    )


#: How much text a held request counts between two looks at the time.
_COUNT_CHARS = 100_000
#: No token of the vocabulary goes from a letter to an ASCII character that is none. So the
#: tokens of two parts that meet there are the tokens of the whole text.
_PART_END = re.compile(r"[A-Za-z](?=[\x00-@\[-`{-\x7f])")


def _count_in_time(text: str, encoder: Any) -> int:
    """The result of ``count_tokens`` with this *encoder*, counted in parts."""
    from tokenpak.proxy.token_cache import _token_count_cached

    _check_time()
    if encoder is None or not text:
        return _token_count_cached(text, None) if text else 0
    total = start = 0
    while start < len(text):
        _check_time()
        found = _PART_END.search(text, start + _COUNT_CHARS)
        end = found.end() if found else len(text)
        total += _token_count_cached(text[start:end], encoder)
        start = end
    return total


def _decompose(
    body: Mapping[str, Any], count: Optional[Callable[[str], int]] = None
) -> tuple[int, int, int, set[str], int]:
    """The tokens of each section, the cache markers, and the tokens up to the last one."""
    from tokenpak.proxy.token_cache import count_tokens

    limit = _TIME_LIMIT.get()
    if count is None and limit is not None:
        count = partial(_count_in_time, encoder=limit.encoder)
    count = count or count_tokens
    counts = {"system": 0, "history": 0, "current": 0}
    markers: set[str] = set()
    marked = 0
    for section, text, marker in request_parts(body):
        _check_time()
        counts[section] += count(text)
        if marker:
            markers.add(marker)
            marked = sum(counts.values())
    return counts["system"], counts["history"], counts["current"], markers, marked


def _provider_keeps_history(body: Mapping[str, Any]) -> bool:
    """Whether earlier messages are at the provider, so that the request does not show their size.

    The item that a Responses request refers to can also come without a type. A compaction item
    is different: it brings its content. The row before it has the size that the compaction
    removed. A stored prompt or a cached document is no conversation.
    """
    return bool(body.get("previous_response_id") or body.get("conversation")) or any(
        isinstance(item, Mapping)
        and (
            item.get("type") == "item_reference"
            or (item.get("type") is None and bool(item.get("id")) and "role" not in item)
        )
        for item in request_messages(body)
    )


def decompose_request_tokens(
    body: Mapping[str, Any], *, count: Optional[Callable[[str], int]] = None
) -> tuple[int, int, int, bool]:
    """Return ``(system_and_tools_tokens, history_tokens, current_turn_tokens, has_cache_markers)``."""
    system, history, current, markers, _ = _decompose(body, count)
    return system, history, current, bool(markers)


# Seconds that a cached prefix stays after its last use, and the price of writing
# it as a multiple of the input price.
# https://platform.claude.com/docs/en/build-with-claude/prompt-caching
# https://developers.openai.com/api/docs/guides/prompt-caching
_CACHE_LIFETIMES = {
    "5m": (300, 1.25),
    "mixed": (300, 1.25),
    "1h": (3_600, 2.0),
    "30m": (1_800, 1.25),
    "12h": (43_200, 2.5),
}


# Earlier models that keep a prefix longer, unless the request says "in_memory".
# The guide names no fixed time: typically around 30 minutes.
_RETAINED = re.compile(
    r"gpt-(4\.1|5|5\.1|5\.2|5\.4|5\.5)(-pro|-codex(-max|-mini)?|-chat-latest)?(-\d{4}-\d\d-\d\d)?"
)


@dataclass(frozen=True)
class _CacheTerms:
    seconds: int
    write_multiple: float
    automatic: bool  # the provider caches without markers


def _cache_terms(
    model: str, requested: Optional[str], observed: Optional[str], default_seconds: int
) -> _CacheTerms:
    """How long the cache of this conversation stays, and what the next write costs.

    What the request asks for counts first: a subagent can use another lifetime in
    the same session.
    """
    from tokenpak.models import get_pricing, get_registry

    name = model.lower().rsplit("/", 1)[-1]
    provider = get_registry().resolve(name).provider if name else ""
    if provider == "openai":
        version = re.match(r"gpt-(\d{1,3})(?:\.(\d{1,3}))?(?![\da-z])", name)
        if not version or (int(version[1]), int(version[2] or 0)) < (5, 6):
            if requested != "in_memory" and _RETAINED.fullmatch(name):
                default_seconds = 1_800
            # A write costs normal input. Without a lower price for cached input, there is no cache.
            pricing = get_pricing(name)
            read = pricing.cache_read_per_mtok if pricing is not None else None
            cached = pricing is not None and read is not None and read < pricing.input_per_mtok
            return _CacheTerms(default_seconds, 1.0, cached)
        return _CacheTerms(*_CACHE_LIFETIMES["12h" if requested == "12h" else "30m"], True)
    if provider == "google":
        return _CacheTerms(default_seconds, 1.0, False)
    for lifetime in (requested, observed):
        if lifetime in ("5m", "1h", "mixed"):
            return _CacheTerms(*_CACHE_LIFETIMES[lifetime], False)
    return _CacheTerms(default_seconds, _CACHE_LIFETIMES["5m"][1], False)


def _requested_lifetime(body: Mapping[str, Any], markers: set[str]) -> Optional[str]:
    if markers:
        return "1h" if markers == {"1h"} else "5m"
    options = body.get("prompt_cache_options")
    if isinstance(options, Mapping) and options.get("ttl") == "12h":
        return "12h"
    return "in_memory" if body.get("prompt_cache_retention") == "in_memory" else None


def _read_session_cache_context(
    db_path: Optional[Union[str, Path]],
    session_id: str,
    *,
    model: str = "",
    requested: Optional[str] = None,
    now_epoch: Optional[float] = None,
    cache_ttl_seconds: int = 300,
) -> tuple[Optional[CacheWarmth], Optional[float], Optional[int], Optional[str], Optional[str]]:
    """Inspect the answered rows of ``session_id`` in ``monitor.db`` (read-only static SQL).

    Returns ``(inferred_cache_state, seconds_since_last_turn, last_input_tokens,
    last_model, observed_cache_lifetime)``. Every model has its own cache, and a
    request that used none (a title, a short prompt) says nothing about it.

    The rows of sub-agents have the same session. One with their mark does not count, unless
    the session has no other.
    """
    nothing = None, None, None, None, None
    if not db_path or not session_id:
        return nothing
    path = Path(db_path)
    if not path.is_file():
        return nothing

    limit = _TIME_LIMIT.get()
    try:
        conn = connect_readonly(path, timeout=2.0 if limit is None else limit.wait(2.0))
    except Exception:
        return nothing

    try:
        if limit is not None:
            limit.hold(conn)  # The next step then sees the time.
        cols = {str(r[1]) for r in conn.execute("PRAGMA table_info(requests)").fetchall()}
        if not cols or "session_id" not in cols:
            return nothing
        conn.row_factory = sqlite3.Row
        now = now_epoch if now_epoch is not None else time.time()

        lead = " AND is_subagent IS NOT 1" if "is_subagent" in cols else ""

        def latest(condition: str, *values: str) -> Optional[sqlite3.Row]:
            row: Optional[sqlite3.Row] = conn.execute(
                _history_select(cols, reroute=True)
                + " WHERE session_id = ?"
                + _answered(cols)
                + lead
                + condition
                + " ORDER BY id DESC LIMIT 1",
                (session_id, *values),
            ).fetchone()
            return row

        def age(row: sqlite3.Row) -> Optional[float]:
            if "timestamp" not in cols or not row["timestamp"]:
                return None
            epoch = request_epoch(str(row["timestamp"]))
            return max(0.0, now - epoch) if epoch is not None else None

        row = latest("")
        if row is None and lead:
            lead = ""  # Each row is of a sub-agent.
            row = latest("")
        if row is None:
            return nothing
        last_in = (_count(row["input_tokens"]) or 0) if "input_tokens" in cols else None
        last_model = str(row["model"] or "") if "model" in cols else None

        model = model or last_model or ""
        same_model = " AND model = ?" if "model" in cols else ""
        values = (model,) if same_model else ()
        used = " OR ".join(
            f"({name} > 0 AND typeof({name}) != 'text')"
            for name in ("cache_read_tokens", "cache_creation_tokens")
            if name in cols
        )
        cached = latest(f"{same_model} AND ({used})", *values) if used else None
        if cached is None:
            return "cold", age(row), last_in, last_model, None
        observed: Optional[str] = None
        # Only Claude reports a lifetime. Without an index, this reads the whole table.
        if not requested and "ttl_attribution" in cols and "claude" in model.lower():
            wrote = latest(same_model + " AND ttl_attribution IN ('5m', '1h', 'mixed')", *values)
            observed = str(wrote["ttl_attribution"]) if wrote is not None else None
        seconds = _cache_terms(model, requested, observed, cache_ttl_seconds).seconds
        idle = age(cached)
        state: CacheWarmth = "expired" if idle is not None and idle >= seconds else "warm"
        return state, age(row), last_in, last_model, observed
    except Exception:
        return nothing
    finally:
        conn.close()


def _prompt_rates(model: str, write_multiple: float, tokens: int) -> tuple[float, ...]:
    """Input, output, cache read and cache write price per MTok for a prompt of this size."""
    from tokenpak.models import get_pricing

    pricing = get_pricing(model) if model else None
    if pricing is None:
        return 3.0, 15.0, 0.30, 3.0 * write_multiple
    pricing = pricing.for_prompt(tokens)
    inp = float(pricing.input_per_mtok)
    read = pricing.cache_read_per_mtok
    return (
        inp,
        float(pricing.output_per_mtok),
        float(read) if read is not None else inp * 0.10,
        inp * write_multiple,
    )


def _context_window(model: str) -> Optional[int]:
    try:
        from tokenpak.proxy.tokenpak_guard._context_window import get_model_max_context

        return get_model_max_context(model)
    except Exception:
        return None


def _usd(tokens: float, rate_per_mtok: float) -> float:
    return (max(0.0, tokens) * rate_per_mtok) / 1_000_000.0


# ---------------------------------------------------------------------------
# TPK-1.x Handoff Pak generation for cold starts
# ---------------------------------------------------------------------------


def _check_request(body: Mapping[str, Any], text: Optional[str], findings: Any = None) -> None:
    # The longest step, and it cannot stop halfway. It takes about as long as all steps
    # before it together, so it starts only in the first half of the time.
    _check_time(0.5)
    check_json(text or json.dumps(body, ensure_ascii=False, default=str), found=findings)


def build_reroute_handoff_pak(
    body: Mapping[str, Any],
    *,
    session_id: str,
    model: str,
    topic_drift: TopicDriftResult,
    tokens_shed: int,
    savings_usd: Optional[float],
    max_summary_chars: int = 2400,
    request_text: Optional[str] = None,
    request_findings: Any = None,
) -> tuple[dict[str, Any], str]:
    """Build a local-only TPK-1.x ``handoff`` Pak and concise seed prompt for cold-starting.

    Raises ``HandoffOmitted`` if the request or the finished handoff holds a credential.
    *request_text* is the JSON as it came in: it also has directives and repeated fields.
    *savings_usd* is ``None`` without a forecast, and the handoff then says so.
    """
    _check_request(body, request_text, request_findings)
    pak, seed = _handoff_parts(
        body, session_id, model, topic_drift, tokens_shed, savings_usd, max_summary_chars
    )
    check_json(_handoff_text(pak, seed))
    return pak, seed


def _handoff_parts(
    body: Mapping[str, Any],
    session_id: str,
    model: str,
    topic_drift: TopicDriftResult,
    tokens_shed: int,
    savings_usd: Optional[float],
    max_summary_chars: int = 2400,
) -> tuple[dict[str, Any], str]:
    from tokenpak.protocol.pak import (
        Pak,
        PakAuthority,
        PakConfidence,
        PakPrivacy,
        PakPrivacyClass,
        PakRetention,
        PakRetentionPolicy,
        PakScope,
        PakSource,
        PakSourceType,
        PakStatus,
        PakSubtype,
    )
    from tokenpak.proxy._handoff_seed import _render_seed_with_stats, select_handoff_seed

    seed = select_handoff_seed(body)
    if seed.reported_state:
        # Joining lines can assemble a credential that was split across lines;
        # check the assembled state even when budget truncation omits it from seed_prompt.
        check_json(json.dumps(list(seed.reported_state), ensure_ascii=False))
    # A name from the raw conversation goes in only if the redacted seed has it too.
    safe_files = {name.lower() for name in seed.files}
    drift = topic_drift.to_dict()
    for names in ("new_files", "history_files"):
        drift[names] = [name for name in drift[names] if name in safe_files]
    pivot = topic_drift.label == "topic_pivot"
    if pivot:
        header = [
            "# Fresh Session Seed (TPK Handoff — Topic Pivot)",
            f"Prior session history ({tokens_shed:,} stale tokens) was dropped on topic pivot.",
        ]
    else:
        saving = (
            "savings not estimated" if savings_usd is None else f"est. savings ${savings_usd:.4f}"
        )
        header = [
            "# TPK Session Handoff Pak",
            f"Carried over from session `{session_id or 'local'}` (shed {tokens_shed:,} raw history tokens, {saving}).",
        ]
    listed = ""
    for name in (drift["new_files"] if pivot else sorted(seed.files))[:12]:
        if len(listed) + len(name) <= 300:
            listed += f", {name}" if listed else name
    if listed:
        header.append(("Active files: " if pivot else "Referenced files: ") + listed)

    seed_prompt, rendered_constraints_omitted, rendered_follow_ups_omitted, request_truncated = (
        _render_seed_with_stats(
            seed,
            header,
            established=not pivot,
            limit=max_summary_chars,
            request_heading="Task:" if pivot else "Next request:",
        )
    )
    now_iso = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    source_hash = hashlib.sha256(seed_prompt.encode("utf-8")).hexdigest()

    pak = Pak(
        pak_id=f"pak_reroute_{uuid.uuid4().hex[:12]}",
        pak_type=PakSubtype.HANDOFF,
        title=f"Session Reroute Handoff ({topic_drift.label})",
        summary=seed_prompt,
        scope=PakScope(
            project=session_id or None,
            topic=topic_drift.label,
        ),
        source=PakSource(
            platform="tokenpak_reroute",
            source_type=PakSourceType.LLM_RESPONSE,
            created_at=now_iso,
            source_hash=source_hash,
        ),
        status=PakStatus.PROPOSED,
        authority=PakAuthority.LLM_GENERATED,
        confidence=PakConfidence.HIGH
        if topic_drift.label == "topic_pivot"
        else PakConfidence.MEDIUM,
        retention=PakRetentionPolicy(ttl=PakRetention.SESSION),
        privacy=PakPrivacy(class_=PakPrivacyClass.LOCAL_ONLY),
    )
    pak_dict = pak.to_dict()
    seed_meta = seed.metadata()
    if rendered_constraints_omitted:
        seed_meta["constraints_omitted"] = (
            int(seed_meta["constraints_omitted"]) + rendered_constraints_omitted
        )
    if rendered_follow_ups_omitted:
        seed_meta["follow_ups_omitted"] = (
            int(seed_meta["follow_ups_omitted"]) + rendered_follow_ups_omitted
        )
    seed_meta["request_truncated"] = bool(request_truncated)
    if seed.candidates and any(cand not in seed_prompt for cand in seed.candidates):
        seed_meta["candidates_shortened"] = True
    pak_dict["reroute_metadata"] = {
        "source_session_id": session_id,
        "model": model,
        "topic_drift": drift,
        "referenced_files": sorted(seed.files),
        "next_task": "",  # The user chooses from the candidates.
        "tokens_shed": tokens_shed,
        "estimated_savings_usd": None if savings_usd is None else round(savings_usd, 6),
        **seed_meta,
    }
    return pak_dict, seed_prompt


def _handoff_text(pak_dict: dict[str, Any], seed_prompt: str) -> str:
    return json.dumps({"pak": pak_dict, "seed_prompt": seed_prompt}, indent=2)


def _saved_metadata(path: Path, session_id: str) -> dict[str, Any]:
    """The metadata of the handoff of this session in *path*, empty if there is none."""
    try:
        raw = saved_bytes(path)
        if not raw:
            return {}
        pak = json.loads(raw)["pak"]
        if not isinstance(pak, Mapping) or "omitted" in pak:
            return {}
        metadata = pak["reroute_metadata"]
        if isinstance(metadata, dict) and metadata.get("source_session_id") == session_id:
            return metadata
    except (OSError, ValueError, LookupError, TypeError, RecursionError):
        pass
    return {}


def _prepare_checked_persist_payload(
    pak_dict: Mapping[str, Any], seed_prompt: str
) -> tuple[str, Optional[Mapping[str, Any]]]:
    """Serialize, DLP-check, and return immutable text to write plus checked metadata.

    Always scans the full handoff JSON first so no secret anywhere in ``pak_dict``
    or ``seed_prompt`` can slip through. When :func:`requires_authorization_export`
    holds on the checked Pak, constructs the non-portable local seed record
    exclusively from the parsed immutable snapshot (never re-reading mutable
    caller dicts) and scans the exact serialized bytes that will be written.
    """
    from tokenpak.protocol._handoff_limits import requires_authorization_export

    full_text = _handoff_text(pak_dict, seed_prompt)
    check_json(full_text)
    checked_obj = json.loads(full_text)
    checked_pak = checked_obj.get("pak") if isinstance(checked_obj, dict) else None
    checked_seed = checked_obj.get("seed_prompt", "") if isinstance(checked_obj, dict) else ""
    checked_meta = (
        checked_pak.get("reroute_metadata")
        if isinstance(checked_pak, Mapping)
        and isinstance(checked_pak.get("reroute_metadata"), Mapping)
        else None
    )
    if isinstance(checked_pak, Mapping) and requires_authorization_export(checked_pak):
        source = checked_pak.get("source")
        created_at = source.get("created_at", "") if isinstance(source, Mapping) else ""
        pak_id = (
            checked_pak.get("pak_id")
            if isinstance(checked_pak.get("pak_id"), str)
            else "local_seed"
        )
        gated_record = {
            "pak": {
                "title": "Handoff requires authorization export",
                "pak_id": pak_id,
                "source": {"created_at": created_at},
                "reroute_metadata": dict(checked_meta) if isinstance(checked_meta, Mapping) else {},
                "authorization_required": True,
                "local_seed_only": True,
            },
            "seed_prompt": checked_seed if isinstance(checked_seed, str) else "",
            "authorization_required": True,
            "local_seed_only": True,
            "pak_omitted_reason": "authorization_export_gate_required",
        }
        gated_text = json.dumps(gated_record, indent=2)
        check_json(gated_text)
        return gated_text, checked_meta
    return full_text, checked_meta


def _persist_checked_handoff(
    text: str,
    cfg: RerouteConfig,
    session_id: str,
    keep_live: bool,
    *,
    new_metadata: Optional[Mapping[str, Any]] = None,
) -> Optional[str]:
    """Write already-checked immutable handoff text best-effort."""
    with contextlib.suppress(Exception):
        return _write_text(text, cfg, session_id, keep_live, new_metadata=new_metadata)
    return None


def persist_handoff_pak(
    pak_dict: dict[str, Any],
    seed_prompt: str,
    cfg: RerouteConfig,
    session_id: str,
    *,
    keep_live: bool = False,
) -> Optional[str]:
    """Write a TPK Handoff Pak to ``<tokenpak_home>/paks/handoffs/checked/`` best-effort.

    On POSIX only the owner can read the file. On Windows the folder decides. If the
    check refuses the Pak, the call raises, and the file gets the record of an omission.

    With *keep_live*, a file that a real request of this session wrote stays. A handoff
    without any task never replaces one of this session that has a task.
    """
    if not cfg.write_handoff_pak:
        return None
    live = is_live(pak_dict)
    try:
        persist_text, checked_meta = _prepare_checked_persist_payload(pak_dict, seed_prompt)
    except Exception:
        if not _write_omission(cfg, session_id, live, keep_live):
            raise HandoffOmitted(NOT_REPLACED_REASON) from None
        raise
    return _persist_checked_handoff(
        persist_text, cfg, session_id, keep_live, new_metadata=checked_meta
    )


def _write_text(
    text: str,
    cfg: RerouteConfig,
    session_id: str,
    keep_live: bool,
    *,
    new_metadata: Optional[Mapping[str, Any]] = None,
) -> Optional[str]:
    """Write the text that the check has read, or a record. ``None`` if the old file stays."""
    from tokenpak.proxy._handoff_seed import replaces_seed

    out_path = cfg.resolved_handoff_dir() / handoff_name(session_id)
    out_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    if keep_live and session_id and is_from_live_request(out_path):
        return None
    if session_id and isinstance(new_metadata, Mapping):
        saved = _saved_metadata(out_path, session_id)
        if saved and not replaces_seed(saved, new_metadata):
            return None
    remove_stale_files(out_path.parent)
    write_private_text(out_path, text)
    return str(out_path)


def _write_omission(cfg: RerouteConfig, session_id: str, live: bool, keep_live: bool) -> bool:
    """Take the older handoff of the session away. ``False`` if a file is still there."""
    path = cfg.resolved_handoff_dir() / handoff_name(session_id)
    before = saved_bytes(path)
    try:
        record = _handoff_text(omission_record(live_request=live), "")
        _write_text(record, cfg, session_id, keep_live)
    except Exception:
        return remove_unchanged(path, before)
    return True


# ---------------------------------------------------------------------------
# Core Evaluator
# ---------------------------------------------------------------------------


def evaluate_reroute(
    body: Mapping[str, Any],
    *,
    db_path: Optional[Union[str, Path]] = None,
    session_id: str = "",
    config: Optional[RerouteConfig] = None,
    cache_state_override: Optional[CacheWarmth] = None,
    cache_lifetime_override: Optional[str] = None,
    history_tokens_override: Optional[int] = None,
    system_tokens_override: Optional[int] = None,
    current_turn_tokens_override: Optional[int] = None,
    drift_override: Optional[float] = None,
    horizon_turns_override: Optional[int] = None,
    now_epoch: Optional[float] = None,
    include_handoff: bool = True,
    live_request: bool = False,
    request_text: Optional[str] = None,
    reply_start: int = 0,
) -> RerouteDecision:
    """Compute continue-vs-cold-start economics, topic drift, and reroute recommendation.

    Works both on live ``/v1/messages`` proxy requests (with optional ``monitor.db``
    session history) and offline simulations (via ``*_override`` parameters).
    *live_request* is for a request that goes to the provider, not a question about one.

    Without *include_handoff*, the decision has had no credential check. Use
    ``checked_decision`` before its names go into an answer.
    """
    cfg = config or load_reroute_config()
    model = str(body.get("model") or "")
    horizon = max(
        1, horizon_turns_override if horizon_turns_override is not None else cfg.horizon_turns
    )

    sys_tok, hist_tok, cur_tok, markers, _ = _decompose(body)
    has_earlier_messages = hist_tok > 0
    if system_tokens_override is not None:
        sys_tok = max(0, int(system_tokens_override))
    if history_tokens_override is not None:
        hist_tok = max(0, int(history_tokens_override))
    if current_turn_tokens_override is not None:
        cur_tok = max(1, int(current_turn_tokens_override))
    total_in = sys_tok + hist_tok + cur_tok

    # Check bypass directive ([TPK: reroute=skip] / [TPK: allow=once] / [TPK: bypass=on])
    bypassed = has_reroute_skip_directive(body, start=reply_start)

    # Read monitor.db cache warmth & calibrated output estimate
    requested = _requested_lifetime(body, markers)
    db_cache_state, age_s, db_last_in, db_last_model, observed = _read_session_cache_context(
        db_path,
        session_id,
        model=model,
        requested=requested,
        now_epoch=now_epoch,
        cache_ttl_seconds=cfg.cache_ttl_seconds,
    )
    if not model and db_last_model:
        model = db_last_model
    if (
        hist_tok == 0
        and history_tokens_override is None
        # Else a live request has its whole history: the size of another row is not its size.
        and (not live_request or _provider_keeps_history(body))
        and db_last_in
        and db_last_in > sys_tok + cur_tok
    ):
        hist_tok = db_last_in - sys_tok
        total_in = sys_tok + hist_tok + cur_tok

    if cache_state_override is not None:
        cache_state: CacheWarmth = cache_state_override
    elif db_cache_state is not None:
        cache_state = db_cache_state
    elif markers:
        cache_state = "warm"
    else:
        cache_state = "cold"

    terms = _cache_terms(
        model, requested, cache_lifetime_override or observed, cfg.cache_ttl_seconds
    )
    caching_active = bool(markers) or terms.automatic or cache_state in ("warm", "expired")

    # Calibrated per-turn output estimate (reuses PR #719 empirical-Bayes estimator)
    limit = output_limit(body)
    output_p50 = min(600, limit) if limit is not None else 600
    if db_path:
        _check_time()
        try:
            from tokenpak.proxy.forecast_endpoint import estimate_output_tokens

            out_50, _, _, _ = estimate_output_tokens(model, limit, db_path, session_id=session_id)
            if out_50 > 0:
                output_p50 = int(out_50)
        except Exception:
            pass  # Keep the capped fallback when calibration is unavailable.

    # Topic drift
    if drift_override is not None:
        d_score = min(1.0, max(0.0, float(drift_override)))
        d_label: DriftLabel = (
            "topic_pivot"
            if d_score >= cfg.drift_threshold
            else ("partial_shift" if d_score >= 0.45 else "on_topic")
        )
        drift = TopicDriftResult(
            score=round(d_score, 4), label=d_label, reason="explicit_drift_override"
        )
    else:
        # Responses input is read as turns; the provider-bound request is unchanged.
        drift = compute_topic_drift(request_messages(body), drift_threshold=cfg.drift_threshold)

    # Effective compact TPK Handoff Pak size
    if hist_tok == 0:
        handoff_tok = 0
    elif drift.label == "topic_pivot":
        handoff_tok = 0 if drift.score >= 0.85 else min(hist_tok, cfg.pivot_handoff_tokens)
    else:
        raw_h = int(round(hist_tok * cfg.handoff_compression_ratio))
        handoff_tok = min(hist_tok, max(cfg.min_handoff_tokens, min(cfg.max_handoff_tokens, raw_h)))
    tokens_shed = max(0, hist_tok - handoff_tok)

    ctx_win = _context_window(model)
    ctx_util_pct = (total_in * 100.0 / ctx_win) if (ctx_win and ctx_win > 0) else None

    def price(known: int, new: int) -> float:
        """One turn: input that the provider saw before, new input, and the answer."""
        inp, out, read, write = _prompt_rates(model, terms.write_multiple, known + new)
        if not caching_active:
            read = write = inp
        return _usd(known, read) + _usd(new, write) + _usd(output_p50, out)

    # Turn-by-turn cumulative cost simulation over horizon H
    # Growth per subsequent turn: modest follow-up user turn + assistant output
    followup_user_tok = min(max(120, cur_tok), 800)
    growth_per_turn = followup_user_tok + output_p50

    cont_cum = 0.0
    cold_cum = 0.0
    turn1_cont = 0.0
    turn1_cold = 0.0
    break_even: Optional[int] = None
    curve: list[TurnCostPoint] = []

    for t in range(1, horizon + 1):
        # Continue the session, or start a fresh one with the compact TPK Handoff Pak.
        if t == 1:
            if cache_state == "warm":
                c_turn = price(sys_tok + hist_tok, cur_tok)
            else:
                # Expired or cold: the provider reads (and writes) the entire prompt again.
                c_turn = price(0, sys_tok + hist_tok + cur_tok)
            cold_turn = price(0, sys_tok + handoff_tok + cur_tok)
            turn1_cont, turn1_cold = c_turn, cold_turn
        else:
            # What the turns before this one sent on top of the first request.
            # The last answer is new input, like the next message.
            sent = (t - 2) * growth_per_turn
            c_turn = price(sys_tok + hist_tok + cur_tok + sent, growth_per_turn)
            cold_turn = price(sys_tok + handoff_tok + cur_tok + sent, growth_per_turn)

        cont_cum += c_turn
        cold_cum += cold_turn
        net = cont_cum - cold_cum
        if break_even is None and net > 1e-9:
            break_even = t
        curve.append(
            TurnCostPoint(
                turn=t,
                continue_cum_usd=round(cont_cum, 6),
                cold_start_cum_usd=round(cold_cum, 6),
                net_savings_usd=round(net, 6),
            )
        )

    savings_usd = cont_cum - cold_cum
    savings_pct = (savings_usd / cont_cum * 100.0) if cont_cum > 0 else 0.0
    turn1_savings_usd = turn1_cont - turn1_cold

    # Decision rule
    reasons: list[str] = []
    action: RerouteAction = "continue"

    if hist_tok < cfg.min_history_tokens:
        reasons.append(
            f"history_below_threshold ({hist_tok:,} < {cfg.min_history_tokens:,} tokens)"
        )
    else:
        if cache_state == "expired" and turn1_savings_usd > 0:
            reasons.append("cache_expired_rewrite_penalty")
        if drift.label == "topic_pivot":
            reasons.append(f"topic_pivot_detected (drift={drift.score:.2f})")
        elif drift.label == "partial_shift":
            reasons.append(f"partial_topic_shift (drift={drift.score:.2f})")
        if ctx_util_pct is not None and ctx_util_pct >= 70.0:
            reasons.append(f"high_context_utilization ({ctx_util_pct:.1f}%)")

        meets_econ = (
            savings_usd >= cfg.min_savings_usd
            and savings_pct >= cfg.min_savings_pct
            and break_even is not None
            and break_even <= horizon
        )
        if meets_econ and break_even is not None:
            reasons.append(
                f"cold_start_saves_${savings_usd:.4f} ({savings_pct:.1f}%)_break_even_turn_{break_even}"
            )
            if (
                drift.label == "topic_pivot"
                or (cache_state == "expired" and turn1_savings_usd > 0)
                or (break_even <= 3 and savings_pct >= 25.0)
                or (ctx_util_pct is not None and ctx_util_pct >= 70.0)
            ):
                action = "reroute"
            else:
                action = "warn_reroute"
        elif (
            drift.label == "topic_pivot"
            and hist_tok >= cfg.min_history_tokens * 2
            and savings_usd > 0
        ):
            reasons.append("topic_pivot_on_large_session_sheds_stale_context")
            action = "warn_reroute"
        else:
            reasons.append("continuing_warm_cache_remains_cheaper")

    decision = RerouteDecision(
        action=action,
        model=model,
        session_id=session_id,
        cache_state=cache_state,
        caching_active=caching_active,
        seconds_since_last_turn=age_s,
        system_tokens=sys_tok,
        history_tokens=hist_tok,
        current_turn_tokens=cur_tok,
        total_input_tokens=total_in,
        effective_handoff_tokens=handoff_tok,
        tokens_shed=tokens_shed,
        output_tokens_p50=output_p50,
        horizon_turns=horizon,
        continue_cost_usd=cont_cum,
        cold_start_cost_usd=cold_cum,
        turn1_continue_usd=turn1_cont,
        turn1_cold_start_usd=turn1_cold,
        turn1_savings_usd=turn1_savings_usd,
        savings_usd=savings_usd,
        savings_pct=savings_pct,
        break_even_turns=break_even,
        context_utilization_pct=ctx_util_pct,
        topic_drift=drift,
        reasons=tuple(reasons),
        turn_curve=tuple(curve),
        bypassed=bypassed,
    )
    if not include_handoff:
        return decision
    # A handoff goes with a recommendation. A live request with only a warning has none.
    # A question without the earlier messages knows less than the last real request of
    # the session, so it does not replace what that request wrote.
    return checked_decision(
        decision,
        body,
        build=action == "reroute" or (action == "warn_reroute" and not live_request),
        live_request=live_request,
        request_text=request_text,
        save_to=cfg if action == "reroute" and cfg.write_handoff_pak else None,
        keep_live=not (live_request or has_earlier_messages),
    )


def _evaluate_subagent(
    body: Mapping[str, Any],
    *,
    session_id: str,
    config: RerouteConfig,
    cache_state_override: Optional[CacheWarmth] = None,
    **kwargs: Any,
) -> RerouteDecision:
    """``evaluate_reroute`` for a request of a sub-agent, from what the request itself has.

    The usage database has no name of a sub-agent: its rows and those of the lead have the
    same session. So the size, the model, the idle time, the cache state and the cache
    lifetime of the latest row can be those of another agent, and none of them is used.
    The length of an answer comes from all rows of the model, as in a new session.
    """
    model = str(body.get("model") or "")
    # An item that no user wrote is from an earlier turn of this sub-agent. If the provider
    # caches without a marker, that turn is in the cache; nothing shows that it has expired.
    answered = any(
        isinstance(item, Mapping) and item.get("role") not in ("user", "system", "developer")
        for item in request_messages(body)
    )
    automatic = _cache_terms(
        model, _requested_lifetime(body, set()), None, config.cache_ttl_seconds
    ).automatic
    decision = evaluate_reroute(
        body,
        session_id="",  # Without a session, no row of one is read.
        config=config,
        cache_state_override=cache_state_override or ("warm" if answered and automatic else None),
        **kwargs,
    )
    return replace(decision, session_id=session_id)


def checked_decision(
    decision: RerouteDecision,
    body: Mapping[str, Any],
    *,
    build: bool = True,
    live_request: bool = False,
    request_text: Optional[str] = None,
    request_findings: Any = None,
    save_to: Optional[RerouteConfig] = None,
    keep_live: bool = False,
) -> RerouteDecision:
    """*decision*, with a Handoff Pak of *body* if *build* is set, and its file (*save_to*).

    After a finding or any failure it has no handoff and no text of the request, but
    ``OMITTED_REASON``. The recommendation stays the same.
    """
    omitted = replace(
        decision,
        model="",
        session_id="",
        topic_drift=replace(decision.topic_drift, new_files=(), history_files=()),
        reasons=(*decision.reasons, OMITTED_REASON),
        handoff_pak_path=None,
        seed_prompt=None,
        tip_handoff_pak=None,
    )
    try:
        _check_request(body, request_text, request_findings)
        if not build:
            check_json(json.dumps([decision.model, decision.session_id]))
            return decision
        pak_dict, seed_prompt = _handoff_parts(
            body,
            decision.session_id,
            decision.model,
            decision.topic_drift,
            decision.tokens_shed,
            decision.savings_usd,
        )
        if live_request:
            pak_dict["reroute_metadata"]["live_request"] = True
        if save_to:
            persist_text, checked_meta = _prepare_checked_persist_payload(pak_dict, seed_prompt)
        else:
            persist_text, checked_meta = "", None
            check_json(_handoff_text(pak_dict, seed_prompt))
    except Exception:
        if save_to and not _write_omission(save_to, decision.session_id, live_request, keep_live):
            return replace(omitted, reasons=(*omitted.reasons, NOT_REPLACED_REASON))
        return omitted
    path = None
    if save_to:
        path = _persist_checked_handoff(
            persist_text,
            save_to,
            decision.session_id,
            keep_live,
            new_metadata=checked_meta,
        )
    return replace(
        decision, handoff_pak_path=path, seed_prompt=seed_prompt, tip_handoff_pak=pak_dict
    )


def build_reroute_block_response(decision: RerouteDecision) -> bytes:
    """Build structured HTTP 402 JSON response for ``reroute.mode == 'enforce'``."""
    if decision.seed_prompt:
        fresh = "a fresh session with the generated Handoff Pak"
        # Claude Code and Codex show only this text, not the other fields of the answer.
        start = "Start a new session with a short summary of the work so far"
    else:
        fresh = "a fresh session"
        start = (
            "No handoff was made, because a check found a possible credential or could not finish. "
            "Start a new session with a short summary of your own"
        )
    payload = {
        "error": {
            "type": ERR_REROUTE_RECOMMENDED,
            "message": (
                f"Session Reroute paused this request before provider send: "
                f"starting {fresh} saves "
                f"~${decision.savings_usd:.4f} ({decision.savings_pct:.1f}%) over the next "
                f"{decision.horizon_turns} turns (break-even: turn {decision.break_even_turns}, "
                f"cache={decision.cache_state}, drift={decision.topic_drift.label}). "
                f"{start}, or prepend "
                f"'[TPK: reroute=skip]' / '[TPK: allow=once]' to continue this session anyway."
            ),
            "action": decision.action,
            "cache_state": decision.cache_state,
            "continue_horizon_usd": round(decision.continue_cost_usd, 6),
            "cold_start_horizon_usd": round(decision.cold_start_cost_usd, 6),
            "savings_usd": round(decision.savings_usd, 6),
            "savings_pct": round(decision.savings_pct, 2),
            "break_even_turns": decision.break_even_turns,
            "tokens_shed": decision.tokens_shed,
            "topic_drift": decision.topic_drift.to_dict(),
            "reasons": list(decision.reasons),
            "handoff_pak_path": decision.handoff_pak_path,
            "seed_prompt": decision.seed_prompt,
            "retryable": True,
            "bypass_directive": "[TPK: reroute=skip]",
        }
    }
    return _json_output.dumps(payload).encode()


def _subagent_block_response(decision: RerouteDecision) -> bytes:
    """The same response for a sub-agent, in which nobody can answer.

    The lead agent gets only the text, as the result of the sub-agent, so it names only what
    works from there. Only the user can change the setting.
    """
    response = json.loads(build_reroute_block_response(decision))
    response["error"].update(
        message=(
            "Session Reroute paused this request of a subagent before provider send: "
            "a fresh subagent is estimated to save "
            f"~${decision.savings_usd:.4f} ({decision.savings_pct:.1f}%) over the next "
            f"{decision.horizon_turns} turns (break-even: turn {decision.break_even_turns}, "
            f"cache={decision.cache_state}, drift={decision.topic_drift.label}). "
            "Nobody can answer in a subagent, and text in its prompt does not skip this pause. "
            "Do not send the same request again, and do not start the same task again unchanged. "
            "Start a new subagent with a short summary of the work so far, or with a smaller task. "
            "Or the user can set 'reroute.subagents: advise' in the TokenPak settings. Then "
            "requests of subagents go on, and the recommendation is only recorded."
        ),
        retryable=False,
        bypass_directive=None,
    )
    return _json_output.dumps(response).encode()


def _record_subagent(decision: RerouteDecision, agent: str, *, paused: bool) -> None:
    """One row in the audit log of the guard for a pause of a sub-agent, or for one left out."""
    with contextlib.suppress(Exception):
        from tokenpak.proxy.tokenpak_guard.audit import write_audit, write_audit_async
        from tokenpak.proxy.tokenpak_guard.policy import load_config

        # A refusal is written before its answer, and advice does not delay its request.
        write = write_audit if paused else write_audit_async
        write(
            load_config().audit_db_path,
            event_type="reroute_pause" if paused else "reroute_advice",
            session_id=decision.session_id,
            decision_str="block" if paused else "allow",
            reason="reroute_recommended:subagent",
            projected_tokens=decision.total_input_tokens,
            extra={
                "subagent": agent,
                "savings_usd": round(decision.savings_usd, 6),
                "horizon_turns": decision.horizon_turns,
            },
        )


#: A scan without a window reads this many of the newest requests. Like each scan, it
#: takes only answered requests with a session name.
_SCANNED_REQUESTS = 100_000


def scan_recent_reroute_opportunities(
    db_path: Union[str, Path],
    *,
    hours: int = 24,
    config: Optional[RerouteConfig] = None,
) -> dict[str, Any]:
    """Read-only retrospective scan of ``monitor.db`` sessions to quantify reroute savings.

    ``available`` is false when the ledger cannot be read, and when a ledger without times
    is asked for a window. Then ``reason`` is ``no_request_times``. ``complete`` is false when
    the ledger has more requests than a scan without a window reads. Then ``scanned_from`` is
    the time of the first request that was read.
    """
    cfg = config or load_reroute_config()
    path = Path(db_path)
    empty = {
        "db_path": str(path),
        "window_hours": hours,
        "sessions_scanned": 0,
        "reroute_candidates": 0,
        "estimated_saveable_usd": 0.0,
        "sessions": [],
        "available": True,
        "complete": True,
    }
    if is_absent(path):
        return empty
    unreadable = {**empty, "available": False, "complete": False}

    try:
        conn = connect_readonly(path, timeout=3.0)
    except Exception:
        return unreadable

    try:
        begin_read(conn)
        cols = {str(r[1]) for r in conn.execute("PRAGMA table_info(requests)").fetchall()}
        if not cols or "session_id" not in cols or "input_tokens" not in cols:
            return unreadable
        conn.row_factory = sqlite3.Row
        has_ts = "timestamp" in cols
        select = _history_select(cols, reroute=True)
        where = f" WHERE session_id IS NOT NULL AND TRIM(session_id) != ''{_answered(cols)} "
        cutoff_local = cutoff_utc = ""
        part: dict[str, Any] = {"complete": True}
        if hours > 0:
            if not has_ts:
                return {**unreadable, "reason": "no_request_times"}
            from datetime import timedelta

            delta = timedelta(hours=int(hours))
            cutoff_local = (datetime.now() - delta).strftime("%Y-%m-%d %H:%M:%S")
            cutoff_utc = (datetime.now(timezone.utc) - delta).strftime("%Y-%m-%d %H:%M:%S")
            rows = conn.execute(
                select
                + where
                + "AND REPLACE(SUBSTR(timestamp, 1, 19), 'T', ' ') >= ? ORDER BY id ASC",
                (min(cutoff_local, cutoff_utc),),
            )
        else:
            (last,) = conn.execute("SELECT MAX(id) FROM requests").fetchone()
            # The first request of the scan, and the one before it.
            first_two = conn.execute(
                f"SELECT id, {'timestamp' if has_ts else 'NULL'} "  # nosec B608 - fixed names
                f"FROM requests{where}AND id <= ? ORDER BY id DESC LIMIT 2 OFFSET ?",
                (last, _SCANNED_REQUESTS - 1),
            ).fetchall()
            if len(first_two) == 2:
                when = first_two[0][1]
                part = {"complete": False, "scanned_from": None if when is None else str(when)}
            rows = conn.execute(
                select + where + "AND id BETWEEN ? AND ? ORDER BY id ASC",
                (first_two[0][0] if first_two else 0, last),
            )

        # Each session's estimate needs only its first input size, last observation,
        # turn count and the last use of each model's cache. Stream through the
        # ordered history. The rows of sub-agents count only in a session without others.
        by_sess: dict[str, tuple[int, sqlite3.Row, int]] = {}
        caches: dict[tuple[str, str], tuple[sqlite3.Row, Optional[str]]] = {}
        lead = by_sess, caches
        agents: tuple[dict[str, Any], dict[tuple[str, str], Any]] = {}, {}
        for r in rows:
            if cutoff_utc:
                raw_ts = str(r["timestamp"] or "").strip()
                is_local_iso = "T" in raw_ts and not (raw_ts.endswith("Z") or "+" in raw_ts[10:])
                if raw_ts and raw_ts.replace("T", " ")[:19] < (
                    cutoff_local if is_local_iso else cutoff_utc
                ):
                    continue
            # Group by the exact identifier. Trimming would combine distinct sessions.
            sid = r["session_id"]
            if not isinstance(sid, str) or not sid.strip():
                continue
            by_sess, caches = agents if "is_subagent" in cols and r["is_subagent"] == 1 else lead
            previous = by_sess.get(sid)
            first = previous[0] if previous else int(r["input_tokens"] or 0)
            by_sess[sid] = (first, r, previous[2] + 1 if previous else 1)
            if any(
                isinstance(r[name], (int, float)) and r[name] > 0
                for name in ("cache_read_tokens", "cache_creation_tokens")
                if name in cols
            ):
                key = sid, str(r["model"] or "") if "model" in cols else ""
                reported = "ttl_attribution" in cols and "claude" in key[1].lower()
                lifetime = r["ttl_attribution"] if reported else None
                if lifetime not in _CACHE_LIFETIMES:
                    lifetime = caches[key][1] if key in caches else None
                caches[key] = r, lifetime

        by_sess, caches = lead
        # The main conversation can have its requests before the window.
        others = (
            f"SELECT 1 FROM requests{where}"  # nosec B608 - fixed conditions
            "AND is_subagent IS NOT 1 AND session_id = ?"
        )
        only = {
            sid
            for sid in agents[0].keys() - by_sess.keys()
            if conn.execute(others, (sid,)).fetchone() is None
        }
        caches.update((key, value) for key, value in agents[1].items() if key[0] in only)
        by_sess.update((sid, value) for sid, value in agents[0].items() if sid in only)

        sess_rows: list[dict[str, Any]] = []
        total_saveable = 0.0
        n_cand = 0
        now_ep = time.time()
        for sid, (first_in, last, turns) in by_sess.items():
            model = str(last["model"] or "") if "model" in cols else ""
            in_tok = int(last["input_tokens"] or 0)
            if turns == 1:
                est_sys = min(12_000, max(2_000, int(first_in * 0.25)))
            else:
                est_sys = min(16_000, max(2_000, int(first_in * 0.7)))
            est_sys = min(est_sys, in_tok)
            est_hist = max(0, in_tok - est_sys - 300)
            cached, lifetime = caches.get((sid, model), (None, None))
            c_state: CacheWarmth = "cold"
            if cached is not None:
                epoch = request_epoch(str(cached["timestamp"])) if has_ts else None
                stays = _cache_terms(model, None, lifetime, cfg.cache_ttl_seconds).seconds
                idle = epoch is not None and now_ep - epoch >= stays
                c_state = "expired" if idle else "warm"
            dec = evaluate_reroute(
                {"model": model, "messages": []},
                db_path=None,
                session_id=sid,
                config=cfg,
                cache_state_override=c_state,
                cache_lifetime_override=lifetime,
                system_tokens_override=est_sys,
                history_tokens_override=est_hist,
                current_turn_tokens_override=300,
                include_handoff=False,
            )
            if dec.action in ("reroute", "warn_reroute") and dec.savings_usd > 0:
                n_cand += 1
                total_saveable += dec.savings_usd
            sess_rows.append(
                {
                    "session_id": sid,
                    "model": model,
                    "turns": turns,
                    "latest_input_tokens": in_tok,
                    "cache_state": c_state,
                    "action": dec.action,
                    "savings_usd": round(dec.savings_usd, 4),
                    "savings_pct": round(dec.savings_pct, 1),
                    "break_even_turns": dec.break_even_turns,
                }
            )
        sess_rows.sort(key=lambda x: -float(x["savings_usd"]))
        return {
            "db_path": str(path),
            "window_hours": hours,
            "sessions_scanned": len(by_sess),
            "reroute_candidates": n_cand,
            "estimated_saveable_usd": round(total_saveable, 4),
            "sessions": sess_rows[:20],
            "available": True,
            **part,
        }
    except Exception:
        return unreadable
    finally:
        conn.close()


__all__ = (
    "CacheWarmth",
    "DriftLabel",
    "ERR_REROUTE_RECOMMENDED",
    "HTTP_REROUTE",
    "RerouteAction",
    "RerouteConfig",
    "RerouteDecision",
    "RerouteMode",
    "TopicDriftResult",
    "TurnCostPoint",
    "build_reroute_block_response",
    "build_reroute_handoff_pak",
    "compute_topic_drift",
    "decompose_request_tokens",
    "evaluate_reroute",
    "has_reroute_skip_directive",
    "load_reroute_config",
    "persist_handoff_pak",
    "scan_recent_reroute_opportunities",
)
