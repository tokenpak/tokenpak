# SPDX-License-Identifier: Apache-2.0
"""The TokenPak footer inside Codex.

Codex can draw the tree of an MCP resource below its prompt. It reads the resource about
once a second, and each read brings the state of the thread that the user sees. This
module turns that state into the facts of the shared footer engine, and the segments of
the engine into a tree of the elements that version 1 of the Codex protocol has.

A read uses no network, no database and no other program.
"""

from __future__ import annotations

import os
import time
from collections.abc import Collection, Mapping
from dataclasses import dataclass
from typing import Any, NamedTuple

from tokenpak.companion import _footer
from tokenpak.companion._footer import _short_path, _table, _text
from tokenpak.status import _footer_state
from tokenpak.status._footer_config import resolve_layout
from tokenpak.status._footer_engine import (
    API,
    DEFAULT_CACHE_TTL_SECONDS,
    SEPARATOR,
    SUBSCRIPTION,
    UNKNOWN,
    WIDGET_REGISTRY,
    CacheRule,
    FooterInput,
    FooterModel,
    FooterSegment,
    LimitWindow,
    _amount,
    _finite_number,
    build_footer_model,
    parse_ttl_seconds,
)
from tokenpak.status.binding import valid_session

__all__: list[str] = []

_MAX_THREADS = 32
#: Codex reads the thread on the screen about once a second. After a longer break, nobody
#: knows when the requests since the last read were made.
_MAX_BREAK_SECONDS = 10.0
_MAX_COUNT = 2**63  # Codex counts in signed 64-bit numbers.
# Codex refuses a tree with more than 16 KiB of text. A character has at most four bytes,
# and each widget is at most once in a layout.
_MAX_TEXT = 16 * 1024 // 4 // len(WIDGET_REGISTRY)
#: Codex does not say how wide its terminal is, so the cache expiry has its short form.
_COLUMNS = 80

# Text and badges have different color names. Codex refuses a whole tree with a wrong one.
_TEXT_COLORS = {
    "model": "status-model",
    "path": "status-path",
    "branch": "status-branch",
    "state": "status-state",
    "usage": "status-usage",
    "limit": "status-limit",
    "accent": "accent",
    "ok": "green",
    "warn": "yellow",
    "danger": "red",
}
_BADGE_COLORS = {"accent": "info", "ok": "success", "warn": "warning", "danger": "danger"}
#: Widgets that say a state in a few words. Their warnings are badges.
_LONG_CACHE = 12 * 3600.0
_READ_FLOOR = 30 * 60.0
_BADGES = frozenset({"guard", "advisory", "proxy-status", "update-pending"})


# -- What the thread used -----------------------------------------------------


class _Usage(NamedTuple):
    """The counters of a thread since it began. ``total`` includes the cached tokens."""

    total: int
    read: int
    written: int
    output: int


@dataclass
class _Thread:
    usage: _Usage
    read_at: float
    hit_percent: float | None = None
    cache_touched_at: float | None = None
    #: The last write. A cache of 12 hours counts from there.
    cache_written_at: float | None = None
    #: Model and reasoning of the last request that used the cache. A cache belongs to
    #: one model and one reasoning effort.
    cache_prefix: tuple[str, str] | None = None
    cold: bool = False


def _usage(thread: Mapping[str, Any]) -> _Usage | None:
    counters = _table(_table(thread, "usage"), "total")
    counts = []
    for name in (
        "total_input_tokens",
        "cache_read_input_tokens",
        "cache_write_input_tokens",
        "output_tokens",
    ):
        count = counters.get(name)
        if type(count) is not int or not 0 <= count < _MAX_COUNT:
            return None
        counts.append(count)
    usage = _Usage(*counts)
    return usage if usage.read + usage.written <= usage.total else None


def _usual_lifetime(model: str) -> float:
    """How long the provider keeps a prompt of this model, as the price list says it.

    The newer models of OpenAI keep it for 30 minutes, and not for the usual five.
    """
    from tokenpak.models import get_registry  # Reads the price list.

    # A new name counts as the known name that it begins with. Others have no bands.
    bands = get_registry().resolve(model).rate_bands
    lifetimes = [band.cache_ttl_seconds for band in bands if band.cache_ttl_seconds]
    return float(min(lifetimes, default=DEFAULT_CACHE_TTL_SECONDS))


class CodexFooter:
    """The footer of one connection. It remembers the counters of the last threads."""

    def __init__(self) -> None:
        self._threads: dict[str, _Thread] = {}

    def _observe(
        self, thread_id: str, usage: _Usage | None, now: float, prefix: tuple[str, str]
    ) -> _Thread | None:
        """What the thread used between two reads. That can be more than one request.

        The first read of a thread says only where its counters are. It can be an old
        thread, so its sums say nothing about the last request or about a warm cache.
        After a break, for example with another thread on the screen, they still give the
        share of the cached tokens, but no time.
        """
        known = self._threads.pop(thread_id, None)
        if known is not None:
            self._threads[thread_id] = known  # The thread that was read last is at the end.
        if not thread_id or usage is None:
            return known
        if known is None or any(new < old for new, old in zip(usage, known.usage)):
            # A new thread, or one that the user took back to an earlier point.
            known = _Thread(usage, now)
            self._threads[thread_id] = known
            if len(self._threads) > _MAX_THREADS:
                del self._threads[next(iter(self._threads))]
            return known
        total, read, written = (new - old for new, old in zip(usage[:3], known.usage[:3]))
        if total:
            known.hit_percent = 100.0 * read / total if 0 < read <= total else None
        if read or written:
            seen = now - known.read_at <= _MAX_BREAK_SECONDS
            known.cache_touched_at = now if seen else None
            if written:
                known.cache_written_at = known.cache_touched_at
            known.cache_prefix = prefix
        # The next request cannot read a cache of another model or effort. A part that
        # Codex does not give is no change.
        cached = known.cache_prefix or prefix
        known.cold = any(old and new and old != new for old, new in zip(cached, prefix))
        known.usage, known.read_at = usage, now
        return known

    def facts(
        self,
        state: object,
        *,
        environ: Mapping[str, str],
        now: float,
        wanted: Collection[str],
    ) -> FooterInput:
        """Read the state of Codex and the local files. *wanted* are the widgets that are on."""
        thread = _table(state, "thread")
        thread_id = _text(thread.get("id"))
        if not valid_session(thread_id):
            thread_id = ""
        model = _table(thread, "model")
        model_id = _text(model.get("id"))
        prefix = (model_id, _text(model.get("reasoning_level")))
        observed = self._observe(thread_id, _usage(thread), now, prefix)
        touched = observed.cache_touched_at if observed else None

        session_dir = _footer_state._resolve_session_dir(None, environ)
        snapshot = _footer_state._read_proxy_snapshot(session_dir, thread_id, now)
        hints = _footer_state._extract_proxy_hints(snapshot, now)
        ttl = hints.get("ttl_seconds") or parse_ttl_seconds(
            environ.get(_footer.CACHE_TTL_ENV_VAR), default=_usual_lifetime(model_id)
        )
        account = _table(state, "account")
        # The launcher asked Codex. Without that, only a ChatGPT sign-in has plan limits.
        plan = isinstance(account.get("rate_limits"), list) and bool(account["rate_limits"])
        connection = _footer.chosen_connection(environ) or (SUBSCRIPTION if plan else UNKNOWN)
        has_proxy_ttl = "ttl_seconds" in hints
        has_env_override = bool((environ.get(_footer.CACHE_TTL_ENV_VAR) or "").strip())
        rule = _rule(
            connection,
            lifetime=float(ttl),
            is_override=has_env_override and not has_proxy_ttl,
        )
        if rule is not None and not rule.refresh_on_hit and observed is not None:
            # The end is the later of 12 hours after the write and 30 minutes after a read.
            starts = [observed.cache_written_at, touched and touched - (ttl - _READ_FLOOR)]
            touched = max((start for start in starts if start is not None), default=None)

        context = _table(_table(thread, "usage"), "context")
        cost = _table(_table(thread, "usage"), "cost")
        folder = _text(_table(thread, "workspace").get("cwd"))
        return FooterInput(
            now=now,
            session_id=thread_id,
            model=_text(model.get("display_name")) or model_id,
            cwd=_short_path(folder),
            git_branch=_footer_state.git_branch(folder) if "git-branch" in wanted else "",
            context_percent=_amount(context.get("used_percentage")),
            context_tokens=_amount(context.get("used_tokens")),
            context_window=_amount(context.get("context_window_size")) or None,
            cache_hit_percent=observed.hit_percent if observed else None,
            cache_touched_at=touched,
            cache_ttl_seconds=float(ttl),
            cache_ttl_approximate="ttl_seconds" not in hints,
            cache_expired=bool(observed and observed.cold)
            or ("expired_at" in hints and hints["expired_at"] >= (touched or 0.0)),
            cost_usd=_amount(cost.get("total_cost_usd")),
            cost_credits=_amount(cost.get("total_credits")),
            limits=tuple(_limits(account)),
            connection=connection,
            cache_rule=rule,
            **_footer._local_facts(
                session_id=thread_id,
                environ=environ,
                session_dir=session_dir,
                snapshot=snapshot,
                hints=hints,
                now=now,
                wanted=wanted,
            ),
        )

    def render(
        self,
        state: object,
        *,
        environ: Mapping[str, str] | None = None,
        now: float | None = None,
    ) -> dict[str, Any] | None:
        """The tree for one read. ``None`` clears the footer."""
        env = os.environ if environ is None else environ
        layout = resolve_layout("codex", env)
        facts = self.facts(
            state,
            environ=env,
            now=time.time() if now is None else now,
            wanted=layout.items,
        )
        return _tree(build_footer_model(facts, layout, _COLUMNS))


_OPENAI_MIN_PREFIX = 1024


def _rule(connection: str, *, lifetime: float, is_override: bool = False) -> CacheRule:
    """What OpenAI documents for this way of paying.

    An API key keeps a prompt at least 30 minutes on the newer models, and each read
    moves that end. Codex asks for no longer time. When ``TOKENPAK_CACHE_TTL`` is set
    on an API connection, label it ``(override)`` so a user setting is never shown as
    a provider fact. For a ChatGPT sign-in, OpenAI says nothing — never show a
    countdown even if a proxy hint or ``TOKENPAK_CACHE_TTL`` is present.
    """
    if connection == API:
        # A lifetime of 12 hours counts from the write, and a read does not move it.
        return CacheRule(
            lifetime,
            is_minimum=True,
            refresh_on_hit=lifetime < _LONG_CACHE,
            is_override=is_override,
            min_prefix_tokens=_OPENAI_MIN_PREFIX,
        )
    return CacheRule(label="no documented expiry" if connection == SUBSCRIPTION else "unknown")


# -- The limits of the plan ---------------------------------------------------


def _span(minutes: object) -> str:
    """The name of a window: ``5h``, ``7d``, ``45m``."""
    if type(minutes) is not int or minutes <= 0:
        return "limit"
    for size, unit in ((1440, "d"), (60, "h")):
        if minutes % size == 0:
            return f"{minutes // size}{unit}"
    return f"{minutes}m"


def _limits(account: Mapping[str, Any]) -> list[LimitWindow]:
    """Codex names its usual limits ``codex``. Others, for example of one model, can exist."""
    found = []
    buckets = account.get("rate_limits")
    for bucket in buckets if isinstance(buckets, list) else ():
        for key in ("primary_limit", "secondary_limit"):
            window = _table(bucket, key)
            used = _amount(window.get("used_percent"))
            if used is None:
                continue
            kind = label = _span(window.get("window_minutes"))
            if bucket.get("limit_id") != "codex":
                name = _text(bucket.get("limit_name")) or _text(bucket.get("limit_id"))
                kind, label = "other", f"{name} {label}"
            elif kind not in ("5h", "7d"):
                kind = "other"
            found.append(LimitWindow(kind, label, used, _finite_number(window.get("resets_at"))))
    return found


# -- The tree -----------------------------------------------------------------


def _element(segment: FooterSegment) -> dict[str, Any]:
    # A badge adds its own padding. Reserve it for alerts so Sub/API has the same
    # spacing as every other field in the default row.
    badge = segment.is_alert and segment.id in _BADGES
    color = (
        _BADGE_COLORS.get(segment.tone, "secondary") if badge else _TEXT_COLORS.get(segment.tone)
    )
    element: dict[str, Any] = {
        "type": "badge" if badge else "text",
        "children": [segment.text[:_MAX_TEXT]],
    }
    if color is not None:
        element["props"] = {"color": color}
    return element


def _tree(model: FooterModel) -> dict[str, Any] | None:
    """Rows of fields. Codex wraps a row that is too long for the terminal.

    Its other limits (64 KiB of JSON, 256 nodes, 16 levels) are far away with one row, one
    element and one text for each widget.
    """
    rows = [
        {
            "type": "row",
            "props": {"gap": len(SEPARATOR), "rowGap": 0, "wrap": "wrap"},
            "children": [_element(segment) for segment in row],
        }
        for row in model.rows
    ]
    if len(rows) > 1:
        return {"type": "col", "props": {"gap": 0}, "children": rows}
    return rows[0] if rows else None
