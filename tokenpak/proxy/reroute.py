# SPDX-License-Identifier: Apache-2.0
"""TIP Session Reroute — automatic continue-vs-cold-start forecasting and circuit breaker.

Evaluates whether continuing an active coding-agent session (with warm, expired, or
cold prompt cache) is cheaper or more expensive than cold-starting a fresh session
seeded with a compact TIP Handoff Pak.

Core economics:
  - Continuing a warm cached session still pays ``cache_read_rate`` on the entire
    accumulated history EVERY turn, and if the provider's cache TTL expires (e.g.,
    5 min on Anthropic ephemeral cache), the very next turn pays a full
    ``cache_write_rate`` (1.25x) rewrite penalty on the entire stale history.
  - Pivoting off-topic drags irrelevant history into every cached read while
    degrading answer quality; cold-starting drops stale history to ~0–250 tokens
    (or a compact TIP Handoff Pak for on-topic continuation).

Modes (mirrors TIP Spend Guard):
  - ``off``: disabled.
  - ``advise`` (default): evaluates every request with zero upstream calls,
    emits ``X-TokenPak-Reroute*`` headers, and writes a ready-to-use TIP Handoff
    Pak whenever cold-starting wins — never blocks.
  - ``enforce``: pauses before upstream send with HTTP 402
    (``error.type = "tokenpak_reroute_recommended"``) carrying the exact cost
    comparison, break-even turns, and ready-to-paste TIP Handoff Pak; callers
    can continue anyway with ``[TIP: reroute=skip]`` or ``[TIP: allow=once]``.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import sqlite3
import time
import uuid
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from heapq import nlargest
from pathlib import Path
from typing import Any, Literal, Mapping, Optional, Union

from tokenpak import _json_output, _paths
from tokenpak.core._limits import check_count, check_fraction
from tokenpak.tip.control_plane_contract import MAX_REROUTE_TURNS

RerouteMode = Literal["off", "advise", "enforce"]
RerouteAction = Literal["continue", "warn_reroute", "reroute"]
CacheWarmth = Literal["warm", "expired", "cold"]
DriftLabel = Literal["on_topic", "partial_shift", "topic_pivot"]

ERR_REROUTE_RECOMMENDED = "tokenpak_reroute_recommended"
HTTP_REROUTE = 402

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

_FILE_PATH_RE = re.compile(
    r"(?:[\w.-]+/)+[\w.-]+\.(?:py|ts|tsx|js|jsx|rs|go|java|cpp|c|h|md|json|yaml|yml|toml|sql|sh|ps1|astro|css|html)\b"
    r"|\b[\w-]+\.(?:py|ts|tsx|js|jsx|rs|go|java|cpp|md|json|yaml|yml|toml|sql|sh|ps1|astro)\b",
    re.IGNORECASE,
)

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

    def resolved_handoff_dir(self) -> Path:
        if self.handoff_dir:
            return Path(self.handoff_dir)
        return _paths.write_under("paks", "handoffs")


def _parse_bool(val: Any, default: bool) -> bool:
    if isinstance(val, bool):
        return val
    if isinstance(val, str):
        low = val.strip().lower()
        if low in ("1", "true", "yes", "on"):
            return True
        if low in ("0", "false", "no", "off"):
            return False
    return default


def load_reroute_config(config_path: Optional[Union[str, Path]] = None) -> RerouteConfig:
    """Load RerouteConfig from ``config.yaml`` / ``config.json`` (``reroute:``) + env overrides."""
    raw: dict[str, Any] = {}
    cfg_candidates: list[Path] = []
    if config_path:
        cfg_candidates.append(Path(config_path))
    else:
        yaml_cfg = _paths.resolve_existing("config.yaml")
        if yaml_cfg is not None:
            cfg_candidates.append(yaml_cfg)
        read_cfg = _paths.config_read_path()
        if read_cfg is not None and read_cfg not in cfg_candidates:
            cfg_candidates.append(read_cfg)

    for cfg_file in cfg_candidates:
        if not cfg_file.is_file():
            continue
        try:
            text = cfg_file.read_text(encoding="utf-8")
            if cfg_file.suffix.lower() == ".json":
                loaded = json.loads(text)
            else:
                import yaml  # type: ignore[import-untyped]

                loaded = yaml.safe_load(text)
            if isinstance(loaded, dict) and isinstance(loaded.get("reroute"), dict):
                raw = dict(loaded["reroute"])
                break
        except Exception:
            continue

    enabled = _parse_bool(
        os.environ.get("TOKENPAK_REROUTE_ENABLED", raw.get("enabled", True)),
        True,
    )
    mode_raw = (
        str(os.environ.get("TOKENPAK_REROUTE_MODE", raw.get("mode", "advise"))).strip().lower()
    )
    mode: RerouteMode = mode_raw if mode_raw in ("off", "advise", "enforce") else "advise"  # type: ignore[assignment]
    if not enabled:
        mode = "off"

    def _int(env_k: str, key: str, default: int, lo: int = 0) -> int:
        v = os.environ.get(env_k, raw.get(key, default))
        if isinstance(v, bool) or isinstance(v, float) and not v.is_integer():
            return default
        try:
            n = int(v)
            return max(lo, n) if n < 2**53 else default
        except (TypeError, ValueError, OverflowError):
            return default

    def _float(env_k: str, key: str, default: float, lo: float = 0.0) -> float:
        v = os.environ.get(env_k, raw.get(key, default))
        try:
            n = float(v)
            return max(lo, n) if math.isfinite(n) and not isinstance(v, bool) else default
        except (TypeError, ValueError, OverflowError):
            return default

    return RerouteConfig(
        enabled=enabled and mode != "off",
        mode=mode,
        horizon_turns=min(
            MAX_REROUTE_TURNS, _int("TOKENPAK_REROUTE_HORIZON_TURNS", "horizon_turns", 6, lo=1)
        ),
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
    pricing_source: str = "fallback"
    rate_bands: tuple[str, ...] = ()
    assumed_cache_rates: bool = False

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
                "pricing_source": self.pricing_source,
                "rate_bands": list(self.rate_bands),
                "assumed_cache_rates": self.assumed_cache_rates,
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
        from tokenpak.tip.control_plane_contract import RerouteHeaderContract

        return RerouteHeaderContract(
            action=self.action,
            cache_state=self.cache_state,
            savings_usd=self.savings_usd,
            savings_pct=self.savings_pct,
            drift=f"{self.topic_drift.score:.2f}:{self.topic_drift.label}",
            break_even_turns=self.break_even_turns,
            handoff_pak_path=self.handoff_pak_path,
            bypassed=self.bypassed,
        ).to_headers()


# ---------------------------------------------------------------------------
# Helpers: message text extraction, token breakdown, topic drift, history lookup
# ---------------------------------------------------------------------------


def _session_messages(body: Mapping[str, Any]) -> list[Any]:
    """Normalize chat and Responses input without touching provider-owned items."""
    messages = body.get("messages")
    if isinstance(messages, list):
        return messages
    items = body.get("input")
    if isinstance(items, str):
        return [{"role": "user", "content": items}]
    history: list[Any] = []
    if isinstance(items, list):
        for item in items:
            if not isinstance(item, Mapping):
                continue
            if item.get("role"):
                history.append(item)
            elif item.get("type") == "function_call":
                history.append({"role": "assistant", "function_call": item})
            elif item.get("type") == "function_call_output":
                history.append({"role": "tool", "content": item.get("output", "")})
    return history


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


def has_reroute_skip_directive(body: Mapping[str, Any]) -> bool:
    """Return True if the latest user message starts with ``[TIP: reroute=skip]`` / ``allow=once``."""
    msgs = _session_messages(body)
    if not msgs:
        return False
    for msg in reversed(msgs):
        if isinstance(msg, Mapping) and msg.get("role") == "user":
            from tokenpak.proxy.spend_guard.tip_header import parse_tip_header

            # As with stripping, inspect only the first text segment. A quoted
            # reason or a later content block must never act as a directive.
            content = msg.get("content")
            if isinstance(content, list):
                content = next(
                    (
                        part.get("text")
                        for part in content
                        if isinstance(part, Mapping) and part.get("type") in ("text", "input_text")
                    ),
                    None,
                )
            if not isinstance(content, str):
                return False
            directive, _ = parse_tip_header(content)
            return bool(
                directive and (directive.allow_scope or directive.bypass or directive.reroute_skip)
            )
    return False


def _extract_terms_and_files(text: str) -> tuple[set[str], set[str], set[str]]:
    files = {m.group(0).lower() for m in _FILE_PATH_RE.finditer(text.replace("\\", "/"))}
    idents = {m.group(0).lower() for m in _IDENT_RE.finditer(text)}
    words = {
        m.group(0).lower() for m in _WORD_RE.finditer(text) if m.group(0).lower() not in _STOPWORDS
    }
    return words, files, idents


def compute_topic_drift(
    messages: list[Any],
    *,
    drift_threshold: float = 0.72,
) -> TopicDriftResult:
    """Detect whether the latest user turn pivots away from the session's cached history."""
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


def decompose_request_tokens(body: Mapping[str, Any]) -> tuple[int, int, int, bool]:
    """Return ``(system_and_tools_tokens, history_tokens, current_turn_tokens, has_cache_markers)``."""
    from tokenpak.core.tokens import count_tokens

    has_cache_markers = False

    def count_value(value: Any) -> int:
        if value is None:
            return 0
        if isinstance(value, str):
            return count_tokens(value)
        return count_tokens(json.dumps(value, separators=(",", ":"), ensure_ascii=False))

    def content_tokens(content: Any) -> int:
        nonlocal has_cache_markers
        if not isinstance(content, list):
            return count_value(content)
        total = 0
        for block in content:
            if not isinstance(block, Mapping):
                total += count_value(block)
                continue
            if block.get("cache_control"):
                has_cache_markers = True
            if block.get("type") == "tool_use":
                total += count_value(block.get("name")) + count_value(block.get("input"))
            else:
                total += count_value(block.get("text") or block.get("content"))
        return total

    sys_tokens = content_tokens(body.get("system", body.get("instructions")))
    for tool in body.get("tools") or []:
        if not isinstance(tool, Mapping):
            continue
        if tool.get("cache_control"):
            has_cache_markers = True
        function = tool.get("function")
        spec = function if isinstance(function, Mapping) else tool
        sys_tokens += count_value(spec.get("name")) + count_value(spec.get("description"))
        schema = spec.get("input_schema", spec.get("parameters"))
        if isinstance(schema, Mapping):
            sys_tokens += count_value(schema)

    msgs = _session_messages(body)
    hist_tokens = cur_tokens = 0
    if isinstance(msgs, list):
        for msg in msgs:
            if not isinstance(msg, Mapping):
                continue
            tokens = content_tokens(msg.get("content"))
            tokens += count_value(msg.get("tool_calls") or msg.get("function_call"))
            if msg.get("role") in ("system", "developer"):
                sys_tokens += tokens
            else:
                hist_tokens += cur_tokens
                cur_tokens = tokens

    return sys_tokens, hist_tokens, cur_tokens, has_cache_markers


def _parse_iso_epoch(ts: str) -> Optional[float]:
    if not ts:
        return None
    try:
        cleaned = ts.strip().replace("Z", "+00:00")
        dt = datetime.fromisoformat(cleaned)
        # SQLite datetime('now') is UTC. The monitor's offset-free T
        # timestamps are local. Explicit ISO offsets always take precedence.
        if dt.tzinfo is None and "T" not in cleaned:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except Exception:
        return None


def _session_rows(
    conn: sqlite3.Connection,
    columns: set[str],
    *,
    session_id: str | None = None,
    cutoff: float | None = None,
) -> sqlite3.Cursor:
    """Read only forecast fields, with bound values and fixed SQL identifiers."""
    sql = """
        SELECT session_id, model, timestamp, input_tokens,
               cache_read_tokens, cache_creation_tokens
        FROM requests"""
    if (
        not {"model", "timestamp", "input_tokens", "cache_read_tokens", "cache_creation_tokens"}
        <= columns
    ):
        # Some older monitors lack one or more measurements. An empty
        # right side adds NULL only for missing names. Shared names come
        # from requests. This avoids reading large request/response bodies
        # even on older layouts, without changing the database.
        sql += """
            NATURAL LEFT JOIN (
                SELECT NULL AS model, NULL AS timestamp, NULL AS input_tokens,
                       NULL AS cache_read_tokens, NULL AS cache_creation_tokens
                WHERE 0
            )"""

    params: list[Any] = []
    if session_id is not None:
        sql += " WHERE session_id = ?"
        params.append(session_id)
    else:
        sql += " WHERE session_id IS NOT NULL AND TRIM(session_id) != ''"
        if cutoff is not None and "timestamp" in columns:
            # Cheap date prefilter. The exact pass below respects offsets.
            sql += " AND timestamp >= ?"
            params.append(datetime.fromtimestamp(cutoff - 86400, timezone.utc).date().isoformat())
    if "status_code" in columns:
        sql += " AND status_code BETWEEN 200 AND 299"
    if session_id is not None:
        sql += (
            " ORDER BY id DESC LIMIT 1"
            if "id" in columns
            else " ORDER BY requests.rowid DESC LIMIT 1"
        )
    else:
        sql += " ORDER BY id ASC" if "id" in columns else " ORDER BY requests.rowid ASC"
    return conn.execute(sql, params)


def _read_session_cache_context(
    db_path: Optional[Union[str, Path]],
    session_id: str,
    *,
    now_epoch: Optional[float] = None,
    cache_ttl_seconds: int = 300,
) -> tuple[Optional[CacheWarmth], Optional[float], Optional[int], Optional[str]]:
    """Inspect latest completed row in ``monitor.db`` for ``session_id`` (read-only static SQL).

    Returns ``(inferred_cache_state, seconds_since_last_turn, last_input_tokens, last_model)``.
    """
    if not db_path or not session_id:
        return None, None, None, None
    path = Path(db_path)
    if not path.is_file():
        return None, None, None, None

    try:
        conn = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=2.0)
    except Exception:
        return None, None, None, None

    try:
        conn.execute("PRAGMA query_only = ON")
        cols = {str(r[1]) for r in conn.execute("PRAGMA table_info(requests)").fetchall()}
        if not cols or "session_id" not in cols:
            return None, None, None, None
        conn.row_factory = sqlite3.Row
        row = _session_rows(conn, cols, session_id=session_id).fetchone()
        if row is None:
            return None, None, None, None

        now = now_epoch if now_epoch is not None else time.time()
        ts_epoch = (
            _parse_iso_epoch(str(row["timestamp"]))
            if "timestamp" in cols and row["timestamp"]
            else None
        )
        age_s = max(0.0, now - ts_epoch) if ts_epoch is not None else None

        cr = int(row["cache_read_tokens"] or 0) if "cache_read_tokens" in cols else 0
        cc = int(row["cache_creation_tokens"] or 0) if "cache_creation_tokens" in cols else 0
        last_in = int(row["input_tokens"] or 0) if "input_tokens" in cols else None
        last_model = str(row["model"] or "") if "model" in cols else None

        if cr > 0 or cc > 0:
            if age_s is not None and age_s >= cache_ttl_seconds:
                return "expired", age_s, last_in, last_model
            return "warm", age_s, last_in, last_model
        return "cold", age_s, last_in, last_model
    except Exception:
        return None, None, None, None
    finally:
        conn.close()


def _model_rates(pricing: Any) -> tuple[float, float, float, float]:
    """Normalize the selected catalog row or rate band for one path."""
    inp = float(pricing.input_per_mtok) if pricing is not None else 3.0
    out = float(pricing.output_per_mtok) if pricing is not None else 15.0
    cr = getattr(pricing, "cache_read_per_mtok", None)
    cw = getattr(pricing, "cache_write_per_mtok", None)
    return (
        inp,
        out,
        float(cr) if cr is not None else inp * 0.10,
        float(cw) if cw is not None else inp * 1.25,
    )


def _usd(tokens: float, rate_per_mtok: float) -> float:
    return (max(0.0, tokens) * rate_per_mtok) / 1_000_000.0


# ---------------------------------------------------------------------------
# TIP-1.x Handoff Pak generation for cold starts
# ---------------------------------------------------------------------------


def build_reroute_handoff_pak(
    body: Mapping[str, Any],
    *,
    session_id: str,
    model: str,
    topic_drift: TopicDriftResult,
    tokens_shed: int,
    savings_usd: float,
    max_summary_chars: int = 2400,
) -> tuple[dict[str, Any], str]:
    """Build a local-only TIP-1.x ``handoff`` Pak and concise seed prompt for cold-starting."""
    from tokenpak.tip.pak import (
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

    msgs = _session_messages(body)
    last_user = ""
    recent_assistant: list[str] = []
    files_seen: set[str] = set()

    for idx, msg in enumerate(msgs):
        txt = _message_text(msg).strip()
        if not txt:
            continue
        for m in _FILE_PATH_RE.finditer(txt.replace("\\", "/")):
            files_seen.add(m.group(0))
        role = msg.get("role") if isinstance(msg, Mapping) else ""
        if role == "user":
            last_user = txt
        elif role == "assistant" and idx >= max(0, len(msgs) - 6):
            first_lines = [ln.strip() for ln in txt[:1024].splitlines() if ln.strip()][:3]
            if first_lines:
                recent_assistant.append(" ".join(first_lines)[:320])

    # Strip any leading [TIP: ...] header from the carryover task prompt
    clean_task = re.sub(r"^\s*\[TIP:[^\]]*\]\s*", "", last_user, flags=re.IGNORECASE).strip()

    seed_lines: list[str] = []
    if topic_drift.label == "topic_pivot":
        seed_lines.append("# Fresh Session Seed (TIP Handoff — Topic Pivot)")
        seed_lines.append(
            f"Prior session history ({tokens_shed:,} stale tokens) was dropped on topic pivot."
        )
        if topic_drift.new_files:
            seed_lines.append("Active files: " + ", ".join(topic_drift.new_files[:8]))
        task_label = "Task"
    else:
        seed_lines.append("# TIP Session Handoff Pak")
        seed_lines.append(
            f"Carried over from session `{session_id or 'local'}` (shed {tokens_shed:,} raw history tokens, est. savings ${savings_usd:.4f})."
        )
        if files_seen:
            seed_lines.append("Referenced files: " + ", ".join(sorted(files_seen)[:12]))
        if recent_assistant:
            seed_lines.append("\nRecent established state:")
            for snip in recent_assistant[-3:]:
                seed_lines.append(f"- {snip}")
        task_label = "Next request"

    # Reserve the actual task before file lists or assistant excerpts. Keep
    # the closing constraints visible when the request itself is too long.
    check_count(max_summary_chars, "max_summary_chars")
    task = clean_task
    if task:
        prefix = seed_lines[0] + "\n\n" + task_label + ":\n"
        available = max_summary_chars - len(prefix)
        if available < 24:
            prefix = ""
            available = max_summary_chars
        if len(task) > available:
            marker = "\n…[shortened]…\n" if available >= 32 else "…" if available else ""
            side = (available - len(marker)) // 2
            tail = available - len(marker) - side
            task = task[:side] + marker + (task[-tail:] if tail else "")
        if prefix:
            prefix = seed_lines[0]
            suffix = "\n\n" + task_label + ":\n" + task
            for section in seed_lines[1:]:
                if len(prefix) + len(suffix) + len(section) + 1 <= max_summary_chars:
                    prefix += "\n" + section
            seed_prompt = prefix + suffix
        else:
            seed_prompt = task
    else:
        seed_prompt = "\n".join(seed_lines)[:max_summary_chars]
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
    pak_dict["reroute_metadata"] = {
        "source_session_id": session_id,
        "model": model,
        "topic_drift": topic_drift.to_dict(),
        "referenced_files": sorted(files_seen)[:20],
        "next_task": task,
        "next_task_truncated": task != clean_task,
        "tokens_shed": tokens_shed,
        "estimated_savings_usd": round(savings_usd, 6),
    }
    return pak_dict, seed_prompt


def persist_handoff_pak(
    pak_dict: dict[str, Any], seed_prompt: str, cfg: RerouteConfig, session_id: str
) -> Optional[str]:
    """Write a TIP Handoff Pak to ``<tokenpak_home>/paks/handoffs/`` best-effort."""
    if not cfg.write_handoff_pak:
        return None
    try:
        out_dir = cfg.resolved_handoff_dir()
        out_dir.mkdir(parents=True, exist_ok=True)
        safe_sid = re.sub(r"[^a-zA-Z0-9_.-]+", "_", session_id or "default")[:48]
        if session_id and (
            safe_sid != session_id or safe_sid != safe_sid.lower() or safe_sid == "default"
        ):
            safe_sid += "_" + hashlib.sha256(session_id.encode("utf-8")).hexdigest()[:12]
        out_path = out_dir / f"reroute_{safe_sid}.pak.json"
        payload = {"pak": pak_dict, "seed_prompt": seed_prompt}
        from tokenpak.vault._atomic import _atomic_write

        _atomic_write(out_path, json.dumps(payload, allow_nan=False, indent=2))
        return str(out_path)
    except Exception:
        return None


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
    history_tokens_override: Optional[int] = None,
    system_tokens_override: Optional[int] = None,
    current_turn_tokens_override: Optional[int] = None,
    drift_override: Optional[float] = None,
    horizon_turns_override: Optional[int] = None,
    now_epoch: Optional[float] = None,
    include_handoff: bool = True,
) -> RerouteDecision:
    """Compute continue-vs-cold-start economics, topic drift, and reroute recommendation.

    Works both on live ``/v1/messages`` proxy requests (with optional ``monitor.db``
    session history) and offline simulations (via ``*_override`` parameters).
    """
    cfg = config or load_reroute_config()
    model = str(body.get("model") or "")
    horizon = horizon_turns_override if horizon_turns_override is not None else cfg.horizon_turns
    check_count(horizon, "horizon_turns")
    if not 1 <= horizon <= MAX_REROUTE_TURNS:
        raise ValueError(f"horizon_turns must be between 1 and {MAX_REROUTE_TURNS}")
    if "input" in body and not isinstance(body.get("messages"), list):
        body = {**body, "messages": _session_messages(body)}
    if not isinstance(include_handoff, bool):
        raise ValueError("include_handoff must be a boolean")
    if cache_state_override not in (None, "cold", "expired", "warm"):
        raise ValueError("cache_state must be cold, expired or warm")
    for name, override in (
        ("system_tokens", system_tokens_override),
        ("history_tokens", history_tokens_override),
        ("current_turn_tokens", current_turn_tokens_override),
    ):
        if override is not None:
            check_count(override, name)
    if drift_override is not None:
        check_fraction(drift_override, "drift")

    sys_tok, hist_tok, cur_tok, has_cache_markers = decompose_request_tokens(body)
    if system_tokens_override is not None:
        sys_tok = max(0, int(system_tokens_override))
    if history_tokens_override is not None:
        hist_tok = max(0, int(history_tokens_override))
    if current_turn_tokens_override is not None:
        cur_tok = current_turn_tokens_override
    total_in = sys_tok + hist_tok + cur_tok

    # Check bypass directive ([TIP: reroute=skip] / [TIP: allow=once] / [TIP: bypass=on])
    bypassed = has_reroute_skip_directive(body)

    # Read monitor.db cache warmth & calibrated output estimate
    db_cache_state, age_s, db_last_in, db_last_model = _read_session_cache_context(
        db_path, session_id, now_epoch=now_epoch, cache_ttl_seconds=cfg.cache_ttl_seconds
    )
    if not model and db_last_model:
        model = db_last_model
    if (
        hist_tok == 0
        and history_tokens_override is None
        and db_last_in
        and db_last_in > sys_tok + cur_tok
    ):
        hist_tok = db_last_in - sys_tok
        total_in = sys_tok + hist_tok + cur_tok

    if cache_state_override is not None:
        cache_state: CacheWarmth = cache_state_override
    elif db_cache_state is not None:
        cache_state = db_cache_state
    elif has_cache_markers:
        cache_state = "warm"
    else:
        cache_state = "cold"

    caching_active = has_cache_markers or cache_state in ("warm", "expired")

    # Calibrated per-turn output estimate (reuses PR #719 empirical-Bayes estimator)
    cap = (
        body.get("max_tokens") or body.get("max_output_tokens") or body.get("max_completion_tokens")
    )
    output_p50 = 600
    if db_path:
        try:
            from tokenpak.proxy.forecast_endpoint import estimate_output_tokens

            out_50, _, _, _ = estimate_output_tokens(model, cap, db_path, session_id=session_id)
            if out_50 > 0:
                output_p50 = int(out_50)
        except Exception:
            output_p50 = 600

    if isinstance(cap, int) and not isinstance(cap, bool) and cap > 0:
        output_p50 = min(output_p50, cap)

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
        msgs = _session_messages(body)
        drift = compute_topic_drift(msgs, drift_threshold=cfg.drift_threshold)

    # Effective compact TIP Handoff Pak size
    if hist_tok == 0:
        handoff_tok = 0
    elif drift.label == "topic_pivot":
        handoff_tok = 0 if drift.score >= 0.85 else min(hist_tok, cfg.pivot_handoff_tokens)
    else:
        raw_h = int(round(hist_tok * cfg.handoff_compression_ratio))
        handoff_tok = min(hist_tok, cfg.max_handoff_tokens, max(cfg.min_handoff_tokens, raw_h))
    tokens_shed = max(0, hist_tok - handoff_tok)

    # Look up a model once. A long continuing session and a short handoff
    # can occupy different price bands, including on later simulated turns.
    from tokenpak.models import PricingContext, get_pricing

    pricing = get_pricing(model) if model else None
    pricing_source = pricing.source if pricing is not None else "fallback"
    try:
        from tokenpak.proxy.spend_guard._context_window import get_context_window

        ctx_win = get_context_window(model)
    except Exception:
        ctx_win = getattr(pricing, "max_input_tokens", None)
    ctx_util_pct = (total_in * 100.0 / ctx_win) if (ctx_win and ctx_win > 0) else None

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

    bands_used: set[str] = set()
    assumed_cache_rates = False
    base_rates = _model_rates(pricing)

    def turn_cost(tokens: int, read_tokens: int = 0) -> float:
        nonlocal assumed_cache_rates
        band = None
        if pricing is not None and pricing.rate_bands:
            band = pricing.rate_band_for(
                PricingContext(
                    input_tokens=tokens,
                    cache_ttl_seconds=int(cfg.cache_ttl_seconds)
                    if caching_active and cfg.cache_ttl_seconds >= 1
                    else None,
                )
            )
        if band is not None:
            bands_used.add(band.band_id)
        source = band or pricing
        inp_rate, out_rate, read_rate, write_rate = (
            _model_rates(band) if band is not None else base_rates
        )
        if caching_active:
            if (
                source is None
                or source.cache_write_per_mtok is None
                or (read_tokens and source.cache_read_per_mtok is None)
            ):
                assumed_cache_rates = True
            input_cost = _usd(read_tokens, read_rate) + _usd(tokens - read_tokens, write_rate)
        else:
            input_cost = _usd(tokens, inp_rate)
        return input_cost + _usd(output_p50, out_rate)

    for t in range(1, horizon + 1):
        added = (t - 1) * growth_per_turn
        continuing = total_in + added
        restarting = sys_tok + handoff_tok + cur_tok + added
        if t == 1:
            warm_read = sys_tok + hist_tok if cache_state == "warm" else 0
            c_turn = turn1_cont = turn_cost(continuing, warm_read)
            cold_turn = turn1_cold = turn_cost(restarting)
        else:
            c_turn = turn_cost(continuing, continuing - followup_user_tok)
            cold_turn = turn_cost(restarting, restarting - followup_user_tok)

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

    if bypassed:
        reasons.append("reroute_bypassed")
    elif not cfg.enabled or cfg.mode == "off":
        reasons.append("reroute_disabled")
    elif hist_tok < cfg.min_history_tokens:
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
        if meets_econ:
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
        elif savings_usd > 0:
            reasons.append("savings_below_threshold")
        else:
            reasons.append("continuing_session_remains_cheaper")

    # Build TIP Handoff Pak when recommending reroute (or when explicitly requested via include_handoff)
    pak_dict: Optional[dict[str, Any]] = None
    seed_prompt: Optional[str] = None
    handoff_path: Optional[str] = None
    if include_handoff and action in ("reroute", "warn_reroute"):
        pak_dict, seed_prompt = build_reroute_handoff_pak(
            body,
            session_id=session_id,
            model=model,
            topic_drift=drift,
            tokens_shed=tokens_shed,
            savings_usd=savings_usd,
        )
        if action == "reroute":
            handoff_path = persist_handoff_pak(pak_dict, seed_prompt, cfg, session_id)

    return RerouteDecision(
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
        handoff_pak_path=handoff_path,
        seed_prompt=seed_prompt,
        tip_handoff_pak=pak_dict,
        bypassed=bypassed,
        pricing_source=pricing_source,
        rate_bands=tuple(sorted(bands_used)),
        assumed_cache_rates=assumed_cache_rates,
    )


def build_reroute_block_response(decision: RerouteDecision) -> bytes:
    """Build structured HTTP 402 JSON response for ``reroute.mode == 'enforce'``."""
    payload = {
        "error": {
            "type": ERR_REROUTE_RECOMMENDED,
            "message": (
                f"TIP Session Reroute paused this request before provider send: "
                f"starting a fresh session with the generated TIP Handoff Pak saves "
                f"~${decision.savings_usd:.4f} ({decision.savings_pct:.1f}%) over the next "
                f"{decision.horizon_turns} turns (break-even: turn {decision.break_even_turns}, "
                f"cache={decision.cache_state}, drift={decision.topic_drift.label}). "
                f"Start a new session with the seed_prompt below, or prepend "
                f"'[TIP: reroute=skip]' / '[TIP: allow=once]' to continue this session anyway."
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
            "bypass_directive": "[TIP: reroute=skip]",
        }
    }
    return _json_output.dumps(payload).encode()


def scan_recent_reroute_opportunities(
    db_path: Union[str, Path],
    *,
    hours: int = 24,
    config: Optional[RerouteConfig] = None,
) -> dict[str, Any]:
    """Read-only retrospective scan of ``monitor.db`` sessions to quantify reroute savings."""
    cfg = config or load_reroute_config()
    path = Path(db_path)
    empty = {
        "db_path": str(path),
        "window_hours": hours,
        "sessions_scanned": 0,
        "reroute_candidates": 0,
        "estimated_saveable_usd": 0.0,
        "sessions": [],
    }
    if not path.is_file():
        return empty

    try:
        conn = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=3.0)
    except Exception:
        return empty

    try:
        conn.execute("PRAGMA query_only = ON")
        cols = {str(r[1]) for r in conn.execute("PRAGMA table_info(requests)").fetchall()}
        if not cols or "session_id" not in cols or "input_tokens" not in cols:
            return empty
        conn.row_factory = sqlite3.Row
        has_ts = "timestamp" in cols
        now_ep = time.time()
        cutoff = now_ep - hours * 3600 if has_ts and hours > 0 else None
        # Only the initial size, latest row and turn count affect the forecast.
        # The monitor can contain very large request/response payloads.
        by_sess: dict[str, tuple[int, sqlite3.Row, int]] = {}
        for row in _session_rows(conn, cols, cutoff=cutoff):
            if cutoff is not None:
                stamp = _parse_iso_epoch(str(row["timestamp"] or ""))
                if stamp is None or stamp < cutoff:
                    continue
            sid = str(row["session_id"]).strip()
            try:
                size = int(row["input_tokens"] or 0)
            except (ValueError, TypeError, OverflowError):
                continue
            if size < 0:
                continue
            first, _, turns = by_sess.get(sid, (size, row, 0))
            by_sess[sid] = (first, row, turns + 1)

        sess_rows: list[dict[str, Any]] = []
        total_saveable = 0.0
        n_cand = 0
        for sid, (first_in, last, turns) in by_sess.items():
            model = str(last["model"] or "") if "model" in cols else ""
            in_tok = int(last["input_tokens"] or 0)
            cr_tok = int(last["cache_read_tokens"] or 0) if "cache_read_tokens" in cols else 0
            cc_tok = (
                int(last["cache_creation_tokens"] or 0) if "cache_creation_tokens" in cols else 0
            )
            if turns == 1:
                est_sys = min(12_000, max(2_000, int(first_in * 0.25)))
            else:
                est_sys = min(16_000, max(2_000, int(first_in * 0.7)))
            est_sys = min(est_sys, in_tok)
            est_hist = max(0, in_tok - est_sys - 300)
            age_s: Optional[float] = None
            if has_ts and last["timestamp"]:
                ep = _parse_iso_epoch(str(last["timestamp"]))
                if ep is not None:
                    age_s = max(0.0, now_ep - ep)
            if cr_tok > 0 or cc_tok > 0:
                c_state: CacheWarmth = (
                    "expired" if age_s is not None and age_s >= cfg.cache_ttl_seconds else "warm"
                )
            else:
                c_state = "cold"
            dec = evaluate_reroute(
                {"model": model, "messages": []},
                db_path=None,
                session_id=sid,
                config=cfg,
                cache_state_override=c_state,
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
        return {
            "db_path": str(path),
            "window_hours": hours,
            "sessions_scanned": len(by_sess),
            "reroute_candidates": n_cand,
            "estimated_saveable_usd": round(total_saveable, 4),
            "sessions": nlargest(20, sess_rows, key=lambda x: float(x["savings_usd"])),
        }
    except Exception:
        return empty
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
