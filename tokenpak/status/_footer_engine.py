# SPDX-License-Identifier: Apache-2.0
"""What the companion footer can say, and how that becomes text.

A host, such as Claude Code or Antigravity, describes its session in a
:class:`FooterInput`. A :class:`FooterLayout` says which widgets are on, in which order
and in which mode. :func:`build_footer_model` asks each of these widgets for its segment,
and :func:`render_text` joins the segments to a width.

Nothing here reads a file, a database or the network: a widget without data says nothing.
"""

from __future__ import annotations

import datetime
import math
import re
import unicodedata
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from decimal import ROUND_HALF_UP, Decimal, localcontext
from types import MappingProxyType
from typing import Any, NamedTuple

__all__: list[str] = []

DEFAULT_CACHE_TTL_SECONDS = 300.0
_LONGEST_CACHE = 3600.0 + 60.0  # And a minute for the clocks of two programs.
ALWAYS, ALERT = "always", "alert"
#: How the client pays the provider. ``unknown``: the client said nothing about it.
SUBSCRIPTION, API, UNKNOWN = "subscription", "api", "unknown"
# Native Codex rows use the same gap. A wrapped row never strands a delimiter.
SEPARATOR = "  "

_RATE_LIMIT_WARN_THRESHOLD = 70.0
_BUDGET_WARN_RATIO = 0.80
_CONTEXT_WARN_PERCENT = 80.0
_RUNWAY_WARN_TURNS = 5
# A window up to this size is long above 200,000 tokens, a larger one at three quarters.
_SMALL_WINDOW = 250_000
_LONG_CONTEXT_TOKENS = 200_000
_LONG_CONTEXT_RATIO = 0.75
_COMPACT_COLUMNS = 95

_TTL_DURATION_RE = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*([smhd]?)\s*$", re.IGNORECASE)
_TTL_UNITS: dict[str, float] = {"": 1.0, "s": 1.0, "m": 60.0, "h": 3600.0, "d": 86400.0}

_GUARD_TONES = {"amber": "warn", "soft_block": "danger", "hard_stop": "danger"}
_CONSTRAINTS = {
    "budget": "budget",
    "context_soft": "context",
    "context_hard": "context limit",
    "rolling_cap": "rolling cap",
}


# -- Numbers and text ---------------------------------------------------------


def _finite_number(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        number = float(value)
    except OverflowError:  # An integer with hundreds of digits.
        return None
    return number if math.isfinite(number) else None


def _amount(value: object) -> float | None:
    """A finite number that is not negative."""
    number = _finite_number(value)
    return number if number is not None and number >= 0.0 else None


# The sequences of a terminal: OSC, DCS and their relatives up to the terminator, CSI, the rest.
_ESCAPES_RE = re.compile(
    r"(?:\x1b[\]PX^_]|[\x90\x98\x9d-\x9f])[^\x07\x1b\x9c]*(?:\x07|\x1b\\|\x9c)?"
    r"|(?:\x1b\[|\x9b)[0-?]*[ -/]*[@-~]?"
    r"|\x1b[ -/]*[0-~]?"
)


def _clean_text(value: object) -> str:
    """One line without escape sequences, control characters or extra spacing."""
    if not isinstance(value, str):
        return ""
    text = _ESCAPES_RE.sub(" ", value[:4096])
    return " ".join(
        "".join(
            " " if char == "|" or unicodedata.category(char) in _NOT_PRINTED else char
            for char in text
        ).split()
    )


_NOT_PRINTED = frozenset({"Cc", "Cf", "Cn", "Co", "Cs", "Zl", "Zp"})


def _cell_width(text: str) -> int:
    """How many columns of a terminal the text takes."""
    width = 0
    for char in text:
        if char == "\ufe0f":  # Asks for the colour form of the character before it.
            width += 1
        elif unicodedata.category(char) not in ("Mn", "Me"):
            width += 2 if unicodedata.east_asian_width(char) in "WF" else 1
    return width


def _clip(text: str, cells: int, *, keep_end: bool = False) -> str:
    """Shorten free text. Never use it for a number."""
    if _cell_width(text) <= cells:
        return text
    kept: list[str] = []
    room = cells - 1
    for char in reversed(text) if keep_end else text:
        room -= _cell_width(char)
        if room < 0:
            break
        kept.append(char)
    return "…" + "".join(reversed(kept)) if keep_end else "".join(kept) + "…"


def _usd(value: float) -> str:
    return f"${value:.4f}" if 0.0 < value < 0.01 else f"${value:.2f}"


def _tokens(value: float) -> str:
    for size, unit, digits in ((1_000_000, "M", 1), (1_000, "k", 0)):
        # 999,600 is 1.0M and not 1000k.
        if value >= size - size / 2_000:
            return f"{value / size:.{digits}f}{unit}"
    return f"{value:.0f}"


# -- Cache lifetime -----------------------------------------------------------


def parse_ttl_seconds(
    raw: object,
    *,
    default: float = DEFAULT_CACHE_TTL_SECONDS,
) -> float:
    """Parse a TTL string/number (e.g. ``'5m'``, ``'1h'``, ``300``) to seconds."""
    number = _finite_number(raw)
    if isinstance(raw, str):
        match = _TTL_DURATION_RE.match(raw)
        if match:
            number = float(match.group(1)) * _TTL_UNITS[match.group(2).lower()]
    return number if number is not None and math.isfinite(number) and number > 0.0 else default


def cache_tier(remaining_seconds: float, ttl_seconds: float) -> str:
    """Classify remaining cache TTL into ``Hot``, ``Warm``, or ``Expired``."""
    if not math.isfinite(remaining_seconds) or remaining_seconds <= 0.0:
        return "Expired"
    ttl = ttl_seconds if math.isfinite(ttl_seconds) and ttl_seconds > 0.0 else 300.0
    warm_cutoff = ttl * 0.40 if ttl <= 600.0 else min(900.0, ttl * 0.25)
    if remaining_seconds <= warm_cutoff:
        return "Warm"
    return "Hot"


def format_countdown(seconds: float, *, approximate: bool = False) -> str:
    """Format remaining seconds as ``4m15s``, ``45s``, or ``1h00m``."""
    whole = max(0, int(math.ceil(seconds))) if math.isfinite(seconds) else 0
    if whole >= 3600:
        body = f"{whole // 3600}h{(whole % 3600) // 60:02d}m"
    elif whole >= 60:
        body = f"{whole // 60}m{whole % 60:02d}s"
    else:
        body = f"{whole}s"
    return f"~{body}" if approximate else body


def _format_wait(seconds: float) -> str:
    """Like :func:`format_countdown`, with days for a weekly or monthly limit."""
    hours = int(seconds // 3600)
    return f"{hours // 24}d{hours % 24:02d}h" if hours >= 24 else format_countdown(seconds)


def format_expiry_clock(expires_epoch: float) -> str:
    """Format an epoch timestamp as a compact local clock time like ``6:09p``."""
    dt = datetime.datetime.fromtimestamp(expires_epoch).astimezone()
    hour = dt.hour % 12 or 12
    suffix = "a" if dt.hour < 12 else "p"
    return f"{hour}:{dt.minute:02d}{suffix}"


def _clock(expires_epoch: float | None) -> str:
    """The local time, or nothing for a time that no calendar has."""
    if expires_epoch is None:
        return ""
    try:
        return format_expiry_clock(expires_epoch)
    except (OverflowError, OSError, ValueError):
        return ""


def format_cache_segment(
    remaining_seconds: float,
    ttl_seconds: float,
    *,
    expires_epoch: float | None = None,
    approximate: bool = False,
    include_clock: bool = True,
    include_cold_hint: bool = True,
    prefix_cache: bool = False,
    clock_only: bool = False,
    minimum: bool = False,
) -> str:
    """Format the cache warmth/expiry segment consistently across surfaces.

    When *clock_only* is True (for event-driven hosts without an idle refresh
    timer such as Antigravity ``agy``), emits ``exp ~8:36p`` instead of a
    countdown that would freeze while idle; still reports ``Expired`` if a
    redraw occurs after the TTL has elapsed.

    With *minimum*, the provider keeps the cache at least this long, and perhaps
    longer: ``Hot ≥27m10s``, and ``maybe cold`` after that time.
    """
    tier = cache_tier(remaining_seconds, ttl_seconds)
    lead = "Cache " if prefix_cache else ""
    if tier == "Expired":
        if minimum:
            return f"{lead}maybe cold"
        return f"{lead}Expired (cold start)" if include_cold_hint else f"{lead}Expired"
    clock = _clock(expires_epoch) if clock_only or include_clock else ""
    mark = "≥" if minimum else "~" if approximate else ""
    if clock_only and clock:
        return f"{lead}exp {mark}{clock}"
    countdown = mark + format_countdown(remaining_seconds)
    until = f" (til {clock})" if include_clock and clock else ""
    return f"{lead}{tier} {countdown}{until}"


# -- What a host knows about its session --------------------------------------


@dataclass(frozen=True)
class LimitWindow:
    """One limit of the user's plan. ``kind`` is ``5h``, ``7d`` or ``other``."""

    kind: str
    label: str
    used_percent: float
    resets_at: float | None = None


@dataclass(frozen=True)
class PromptCache:
    """What Claude Code says about the cache of its main conversation.

    ``None`` stands for a field that it did not give.
    """

    ttl_seconds: float | None = None
    #: When the cached prefix goes cold. ``None`` after an answer without cache tokens.
    expires_at: float | None = None
    warm: bool | None = None
    #: False: no answer of this session had cache tokens.
    caching_observed: bool | None = None


@dataclass(frozen=True)
class CacheRule:
    """How long the provider keeps the cache in this session, as far as anybody knows.

    Without ``window_seconds`` there is no clock, and ``label`` says why, for example
    ``unknown`` or ``no documented expiry``.
    """

    window_seconds: float | None = None
    #: The provider keeps it at least this long, perhaps longer.
    is_minimum: bool = False
    #: False: a read does not move the end, only a new write does.
    refresh_on_hit: bool = True
    #: A guess from the settings, not a fact of the provider.
    approximate: bool = False
    label: str = ""
    #: Explicitly set by user via TOKENPAK_CACHE_TTL override.
    is_override: bool = False
    #: Provider docs imply refresh-on-hit without explicitly guaranteeing it.
    refresh_implied: bool = False
    #: Minimum prefix tokens required by the provider for prompt caching.
    min_prefix_tokens: int | None = None


@dataclass(frozen=True)
class FooterInput:
    """The facts of one session. A fact that the host does not give stays ``None`` or empty."""

    now: float = 0.0
    session_id: str = ""
    model: str = ""
    cwd: str = ""
    git_branch: str = ""

    context_percent: float | None = None
    context_tokens: float | None = None
    context_window: float | None = None
    over_200k: bool = False

    cache_hit_percent: float | None = None
    cache_touched_at: float | None = None
    cache_ttl_seconds: float = DEFAULT_CACHE_TTL_SECONDS
    cache_ttl_approximate: bool = False
    cache_expired: bool = False
    #: The host draws only after an event, so a countdown would stand still.
    clock_only: bool = False
    #: What the provider's cache prices saved on the last request, from known prices only.
    cache_saved_usd: float | None = None

    cost_usd: float | None = None
    #: Credits of a plan are no dollars, and nobody here knows their price.
    cost_credits: float | None = None
    turn_cost_usd: float | None = None
    daily_spent_usd: float | None = None
    #: ``0`` means that there is no budget, ``None`` that nobody said.
    daily_budget_usd: float | None = None

    guard_state: str = ""
    advisory: str = ""
    #: The ``session_economics`` object of a status snapshot, as plain JSON.
    economics: Mapping[str, Any] = field(default_factory=dict)

    limits: tuple[LimitWindow, ...] = ()
    #: ``proxy`` or ``direct``, as the launcher chose it.
    routing: str = ""
    #: ``subscription``, ``api``, ``unknown`` or empty (no data), and a detail such as
    #: ``Bedrock`` or ``credits``.
    connection: str = ""
    connection_detail: str = ""
    #: The client's own data about its cache. It counts before ``cache_rule``.
    prompt_cache: PromptCache | None = None
    #: Without it, ``cache_ttl_seconds`` and ``cache_ttl_approximate`` count.
    cache_rule: CacheRule | None = None
    update_version: str = ""
    memory_available: bool = False
    last_sent_at: float | None = None


class FooterSegment(NamedTuple):
    """One field of the footer, for any renderer. A low ``priority`` stays longest."""

    id: str
    text: str
    priority: int
    tone: str
    is_alert: bool
    short_text: str = ""


@dataclass(frozen=True)
class FooterLayout:
    """The widgets that are on, by row, and the mode of each that has one."""

    rows: tuple[tuple[str, ...], ...]
    modes: Mapping[str, str] = field(default_factory=dict)
    #: Where the list comes from, such as ``default`` or ``clients.claude.items``.
    source: str = "default"

    @property
    def items(self) -> tuple[str, ...]:
        return tuple(item for row in self.rows for item in row)


@dataclass(frozen=True)
class FooterModel:
    rows: tuple[tuple[FooterSegment, ...], ...] = ()

    @property
    def segments(self) -> tuple[FooterSegment, ...]:
        return tuple(segment for row in self.rows for segment in row)


# -- Widgets ------------------------------------------------------------------


class _View(NamedTuple):
    """Where a widget appears."""

    compact: bool = False
    after: str = ""  # The widget directly before it in the same row.
    #: Provider cache, connection-money, and rate-limit rules always apply so hiding
    #: the connection badge in a custom layout can never bypass the STOP rule.
    provider_rules: bool = True
    has_connection: bool = False


class _Said(NamedTuple):
    text: str
    tone: str = "neutral"
    alert: bool = False
    short_text: str = ""


_Build = Callable[[FooterInput, _View], "_Said | None"]


@dataclass(frozen=True)
class FooterWidget:
    """One entry of the registry."""

    id: str
    description: str
    priority: int
    build: _Build
    #: ``alert`` shows the widget only while it warns about something.
    mode: str = ALWAYS
    #: False for a widget that never warns, so ``alert`` would hide it for ever.
    can_alert: bool = False


def _brand(_data: FooterInput, _view: _View) -> _Said:
    return _Said("TokenPak", "accent")


def _session_id(data: FooterInput, _view: _View) -> _Said | None:
    return _Said(data.session_id[:8]) if data.session_id else None


def _model(data: FooterInput, _view: _View) -> _Said | None:
    text = _clip(_clean_text(data.model), 32)
    return _Said(text, "model") if text else None


def _cwd(data: FooterInput, _view: _View) -> _Said | None:
    text = _clip(_clean_text(data.cwd), 40, keep_end=True)
    return _Said(text, "path") if text else None


def _git_branch(data: FooterInput, _view: _View) -> _Said | None:
    text = _clip(_clean_text(data.git_branch), 40)
    return _Said(f"git {text}", "branch") if text else None


def _context(data: FooterInput, _view: _View) -> _Said | None:
    used = data.context_percent
    if used is None or not 0.0 <= used <= 100.0:
        return None
    alert = used >= _CONTEXT_WARN_PERCENT
    return _Said(f"context {used:.0f}%", "warn" if alert else "usage", alert)


def _long_context(data: FooterInput, _view: _View) -> _Said | None:
    used, window = data.context_tokens, data.context_window
    if window is not None and window > _SMALL_WINDOW:
        # The host's flag counts from 200,000 tokens in each window.
        alert = used is not None and used >= window * _LONG_CONTEXT_RATIO
    else:
        alert = data.over_200k or (used is not None and used > _LONG_CONTEXT_TOKENS)
    if used is None:
        return _Said("long context >200k tokens", "warn", True) if alert else None
    size = f"/{_tokens(window)}" if window else ""
    text = f"{_tokens(used)}{size} tokens"
    return _Said(f"long context {text}", "warn", True) if alert else _Said(text, "usage")


def _cache_hit(data: FooterInput, _view: _View) -> _Said | None:
    if data.cache_hit_percent is None:
        return None
    return _Said(f"Cache {data.cache_hit_percent:.1f}%", "usage")


def _cache_ttl(data: FooterInput, view: _View) -> _Said | None:
    touched, ttl = data.cache_touched_at, data.cache_ttl_seconds
    rule, known = (data.cache_rule, data.prompt_cache) if view.provider_rules else (None, None)
    cold = data.cache_expired
    if known is not None and known.caching_observed is False:
        return _Said("no cache seen", "state")
    end = known.expires_at if known is not None else None
    if known is not None and known.warm is False:
        touched, ttl, cold = data.now, known.ttl_seconds or ttl, True
    elif known is not None and end is not None and end <= data.now + _LONGEST_CACHE:
        # A cache of Claude Code lasts one hour at most. A later end is no time in seconds.
        ttl = known.ttl_seconds or max(ttl, end - data.now)
        # The end that Claude Code gives counts before a guess of the proxy.
        touched, rule, cold = end - ttl, CacheRule(ttl), False
    if (
        rule is not None
        and rule.min_prefix_tokens is not None
        and data.cache_hit_percent is None
        and data.context_tokens is not None
        and data.context_tokens < rule.min_prefix_tokens
        and not (known is not None and known.caching_observed is True)
    ):
        return _Said("no cache", "state")
    if touched is None:
        return None
    if rule is not None and rule.window_seconds is None:
        if cold:
            rule = CacheRule(ttl)  # Without a clock, but cold all the same.
        else:
            label = _clip(_clean_text(rule.label), 32) or "unknown"
            short = "TTL unknown" if label in ("unknown", "no documented expiry") else ""
            return _Said(f"Cache {label}", "state", short_text=short)
    if rule is not None and rule.window_seconds is not None:
        ttl = rule.window_seconds
    approximate = rule.approximate if rule is not None else data.cache_ttl_approximate
    # A known end, such as a change of the model, is no "maybe".
    minimum = rule is not None and rule.is_minimum and not cold
    expires = touched + ttl
    # A touch that a clock of another program puts after now gives no more than the lifetime.
    remaining = 0.0 if cold else min(ttl, max(0.0, expires - data.now))
    tier = cache_tier(remaining, ttl)
    suffix = ""
    if rule is not None and rule.is_override:
        suffix = " (override)"
    elif rule is not None and rule.refresh_implied and not cold:
        suffix = " (implied)"

    def display(*, brief: bool) -> str:
        full = not (brief or view.compact)
        return (
            format_cache_segment(
                remaining,
                ttl,
                expires_epoch=expires,
                approximate=approximate,
                include_clock=full,
                include_cold_hint=full,
                prefix_cache=not brief and view.after != "cache-hit",
                clock_only=data.clock_only,
                minimum=minimum,
            )
            + suffix
        )

    tone = {"Hot": "ok", "Warm": "warn"}.get(tier, "warn" if minimum else "danger")
    return _Said(display(brief=False), tone, tier != "Hot", display(brief=True))


def _connection(data: FooterInput, _view: _View) -> _Said | None:
    badge = {SUBSCRIPTION: "Sub", API: "API", UNKNOWN: "?"}.get(data.connection)
    # A question mark alone says nothing. It belongs beside a cost or a cache clock.
    figures = (data.cost_usd, data.cost_credits, data.cache_touched_at, data.prompt_cache)
    if badge is None or (badge == "?" and all(figure is None for figure in figures)):
        return None
    detail = _clip(_clean_text(data.connection_detail), 16)
    # An API key shows in another colour than a plan.
    return _Said(f"{badge}·{detail}" if detail else badge, "accent" if badge == "API" else "state")


def _priced(data: FooterInput, view: _View, text: str) -> str:
    """A plan has no price for one request. Its dollars are what the API would cost."""
    by_plan = view.provider_rules and data.connection == SUBSCRIPTION
    return f"API-equiv {text}" if by_plan else text


def _cache_saved(data: FooterInput, _view: _View) -> _Said | None:
    saved = data.cache_saved_usd
    if saved is None or saved < 0.0001:
        return None
    return _Said(
        f"provider cache saved {_priced(data, _view, f'~{_usd(saved)}')} last call", "usage"
    )


def _last_sent(data: FooterInput, _view: _View) -> _Said | None:
    sent = _amount(data.last_sent_at)
    when = _clock(sent) if sent and sent <= data.now else ""
    return _Said(f"last-sent {when}", "state") if when else None


def _session_amounts(data: FooterInput) -> str:
    total, credits = _amount(data.cost_usd), _amount(data.cost_credits)
    costs = []
    if total is not None:
        # Round the reported total once, at display time. Never sum rounded turns.
        with localcontext() as ctx:
            ctx.rounding = ROUND_HALF_UP
            costs.append(f"${Decimal(str(total or 0)):.2f}")
    if credits is not None:
        costs.append(f"{credits:.2f} credits")
    return ", ".join(costs)


def _session_cost(data: FooterInput, view: _View) -> _Said | None:
    amounts = _session_amounts(data)
    if not amounts:
        return None
    # Custom rows can place the connection elsewhere or show only the total.
    label = "session"
    if not view.has_connection:
        label = {SUBSCRIPTION: "Sub Session", API: "API Session"}.get(data.connection, label)
    return _Said(f"{label} {amounts}", "usage")


def _session_field(data: FooterInput, connection: FooterSegment) -> FooterSegment:
    """Keep the connection and its optional total together when Codex wraps."""
    amounts = _session_amounts(data)
    label = f"{connection.text} Session"
    return FooterSegment(
        "session-cost" if amounts else "connection",
        f"{label} {amounts}" if amounts else label,
        WIDGET_REGISTRY["session-cost"].priority if amounts else connection.priority,
        connection.tone,
        False,
        connection.text,
    )


def _guard(data: FooterInput, _view: _View) -> _Said | None:
    state = data.guard_state
    if state == "allow":
        return _Said("guard allow", "ok")
    tone = _GUARD_TONES.get(state)
    return _Said(f"guard {state}", tone, True) if tone else None


def _daily_budget(data: FooterInput, _view: _View) -> _Said | None:
    spent, budget = data.daily_spent_usd, data.daily_budget_usd
    if budget is None or budget <= 0.0:
        return None
    if spent is None:
        return _Said(f"cap ${budget:.2f}/d", "limit")
    alert = spent / budget >= _BUDGET_WARN_RATIO
    tone = "danger" if spent >= budget else "warn" if alert else "limit"
    figure = _priced(data, _view, f"${spent:.2f}/${budget:.2f}")
    return _Said(f"today {figure}{'!' if alert else ''}", tone, alert)


def _advisory(data: FooterInput, _view: _View) -> _Said | None:
    return _Said(data.advisory, "accent", True) if data.advisory else None


def _limit(kind: str) -> _Build:
    def build(data: FooterInput, _view: _View) -> _Said | None:
        # API connections pay per token and never show subscription plan-% windows
        # (5h/7d), while gateway spend limits ("other") remain visible for API users.
        if _view.provider_rules and data.connection == API and kind != "other":
            return None
        # A plan can have several limits of one kind. The fullest one stops the user first.
        found = [limit for limit in data.limits if limit.kind == kind and limit.used_percent >= 0.0]
        if not found:
            return None
        limit = max(found, key=lambda window: window.used_percent)
        used = limit.used_percent
        text = f"{_clip(_clean_text(limit.label), 32)} {used:.0f}%"
        if limit.resets_at is not None and limit.resets_at > data.now:
            text += f" ({_format_wait(limit.resets_at - data.now)})"
        alert = used >= _RATE_LIMIT_WARN_THRESHOLD
        return _Said(text, "danger" if used >= 100.0 else "warn" if alert else "limit", alert)

    return build


def _proxy_status(data: FooterInput, _view: _View) -> _Said | None:
    if data.routing == "direct":
        return _Said("proxy off", "warn", True)
    # The launcher chose this route. Only a request would show that the proxy still answers.
    return _Said("via proxy", "state") if data.routing == "proxy" else None


def _update_pending(data: FooterInput, _view: _View) -> _Said | None:
    version = _clip(_clean_text(data.update_version), 24)
    return _Said(f"update {version} pending", "accent", True) if version else None


def _recall(data: FooterInput, _view: _View) -> _Said | None:
    return _Said("memory available", "state") if data.memory_available else None


# The widgets below read the contract in `tokenpak.core.contracts.session_economics`.


def _part(data: FooterInput, *path: str) -> Mapping[str, Any]:
    node: object = data.economics
    for key in path:
        node = node.get(key) if isinstance(node, Mapping) else None
    return node if isinstance(node, Mapping) else {}


def _known(node: Mapping[str, Any]) -> tuple[float, str] | None:
    """The value of a ``NumericValue`` or ``CostValue`` and ``~`` for an estimate."""
    mark = {"observed": "", "estimated": "~"}.get(str(node.get("state")))
    value = _amount(node.get("value"))
    return None if mark is None or value is None else (value, mark)


def _count(value: object) -> int | None:
    return value if type(value) is int and value >= 0 else None


def _proxy_cost(data: FooterInput, _view: _View) -> _Said | None:
    cost = _part(data, "facts", "cost_usd")
    known = _known(cost)
    if known is None or cost.get("basis") not in ("provider_bill", "rate_card"):
        return None
    return _Said(f"proxy {_priced(data, _view, f'{known[1]}{_usd(known[0])}')}", "usage")


def _burn_rate(data: FooterInput, view: _View) -> _Said | None:
    usd = _known(_part(data, "state", "burn_usd_per_turn"))
    tokens = _known(_part(data, "state", "burn_tokens_per_turn"))
    if usd is not None:
        text = f"burn {_priced(data, view, f'{usd[1]}{_usd(usd[0])}')}/turn"
    elif tokens is not None:
        text = f"burn {tokens[1]}{_tokens(tokens[0])} tokens/turn"
    else:
        return None
    slope = _part(data, "state").get("burn_slope")
    if slope in ("up", "down"):
        text += f" {slope}"
    return _Said(text, "warn" if slope == "up" else "usage", slope == "up")


def _runway(data: FooterInput, _view: _View) -> _Said | None:
    runway = _part(data, "runway")
    turns = _count(runway.get("turns"))
    limit = _CONSTRAINTS.get(str(runway.get("binding_constraint")))
    if runway.get("status") != "available" or turns is None or limit is None:
        return None
    alert = turns <= _RUNWAY_WARN_TURNS
    plural = "" if turns == 1 else "s"
    return _Said(f"runway ~{turns} turn{plural} ({limit})", "warn" if alert else "limit", alert)


def _forecast(data: FooterInput, view: _View) -> _Said | None:
    forecast = _part(data, "forecast")
    if forecast.get("status") != "available":
        return None
    units = (
        ("remaining_cost_usd_likely_50", _usd, ""),
        ("remaining_tokens_likely_50", _tokens, " tokens"),
    )
    for name, show, unit in units:
        band = _part(data, "forecast", name)
        low, high = _amount(band.get("low")), _amount(band.get("high"))
        if (
            band.get("state") == "estimated"
            and low is not None
            and high is not None
            and low <= high
        ):
            text = f"{show(low)}-{show(high)}"
            text = _priced(data, view, text) if show is _usd else text
            return _Said(f"remain est {text}{unit} (50%)", "usage")
    return None


def _request_health(data: FooterInput, _view: _View) -> _Said | None:
    usage = _part(data, "recorded_usage")
    failed, total = _count(usage.get("failed_requests")), _count(usage.get("requests_total"))
    if failed is None or not total or failed > total:
        return None
    if failed:
        return _Said(f"{failed}/{total} requests failed", "warn", True)
    return _Said(f"{total} request{'' if total == 1 else 's'} ok", "ok")


_WIDGETS = (
    FooterWidget("brand", "the name TokenPak", 0, _brand),
    FooterWidget("session-id", "the start of the session ID", 1, _session_id),
    FooterWidget("model", "the model of the session", 3, _model),
    FooterWidget("cwd", "the working folder", 6, _cwd),
    FooterWidget("git-branch", "the Git branch of the working folder", 5, _git_branch),
    FooterWidget("context", "how full the context window is", 2, _context, can_alert=True),
    FooterWidget(
        "long-context",
        "the tokens of a long context window",
        4,
        _long_context,
        ALERT,
        can_alert=True,
    ),
    FooterWidget("cache-hit", "the share of the last prompt from the cache", 2, _cache_hit),
    FooterWidget("cache-ttl", "when the prompt cache expires", 1, _cache_ttl, can_alert=True),
    FooterWidget("connection", "Sub / API identifies a plan or an API key", 2, _connection),
    FooterWidget("last-sent", "local time of the last send observed by TokenPak", 1, _last_sent),
    FooterWidget(
        "cache-saved", "what the cache saved on the last request, at list prices", 6, _cache_saved
    ),
    FooterWidget(
        "session-cost",
        "session total rounded to cents (Sub Session estimates equivalent API cost)",
        3,
        _session_cost,
    ),
    FooterWidget("proxy-cost", "the session cost that the proxy recorded", 5, _proxy_cost),
    FooterWidget("burn-rate", "cost or tokens per turn", 5, _burn_rate, can_alert=True),
    FooterWidget("runway", "turns until a limit stops the session", 4, _runway, can_alert=True),
    FooterWidget("forecast", "the likely remaining cost or tokens", 6, _forecast),
    FooterWidget("guard", "the state of the guard", 2, _guard, ALERT, can_alert=True),
    FooterWidget(
        "daily-budget", "today's cost and the daily budget", 4, _daily_budget, can_alert=True
    ),
    FooterWidget("advisory", "advice to start a new session", 3, _advisory, ALERT, can_alert=True),
    FooterWidget("rate-5h", "the 5-hour limit of the plan", 5, _limit("5h"), ALERT, True),
    FooterWidget("rate-7d", "the weekly limit of the plan", 5, _limit("7d"), ALERT, True),
    FooterWidget("rate-other", "other limits of the plan", 5, _limit("other"), ALERT, True),
    FooterWidget(
        "request-health", "requests that failed in this session", 5, _request_health, ALERT, True
    ),
    FooterWidget(
        "proxy-status", "if the client goes through the proxy", 2, _proxy_status, ALERT, True
    ),
    FooterWidget("recall", "if the journal has entries", 6, _recall),
    FooterWidget(
        "update-pending",
        "an update that is ready for the next start",
        6,
        _update_pending,
        ALERT,
        True,
    ),
)

#: Every widget by its ID, in the order of a footer that shows them all.
WIDGET_REGISTRY: Mapping[str, FooterWidget] = MappingProxyType(
    {widget.id: widget for widget in _WIDGETS}
)


# -- From facts to text -------------------------------------------------------


def build_footer_model(
    data: FooterInput,
    layout: FooterLayout,
    max_columns: int | None = None,
) -> FooterModel:
    """Ask each widget of the layout for its segment.

    A narrow footer (below 95 columns) uses the short form of the cache expiry.
    """
    compact = max_columns is not None and max_columns < _COMPACT_COLUMNS
    has_connection = "connection" in layout.items
    rows: list[tuple[FooterSegment, ...]] = []
    for names in layout.rows:
        row: list[FooterSegment] = []
        for index, name in enumerate(names):
            widget = WIDGET_REGISTRY.get(name)
            if widget is None:
                continue
            # Join only adjacent choices. A custom order or row break stays intact.
            if (
                name == "session-cost"
                and row
                and row[-1].id == "connection"
                and names[index - 1] == "connection"
                and data.connection in (SUBSCRIPTION, API)
            ):
                row[-1] = _session_field(data, row[-1])
                continue
            said = widget.build(
                data, _View(compact, row[-1].id if row else "", has_connection=has_connection)
            )
            if said is None or not said.text:
                continue
            mode = layout.modes.get(name, widget.mode) if widget.can_alert else ALWAYS
            if mode == ALERT and not said.alert:
                continue
            row.append(
                FooterSegment(
                    name, said.text, widget.priority, said.tone, said.alert, said.short_text
                )
            )
        if row:
            rows.append(tuple(row))
    return FooterModel(tuple(rows))


def _fit(row: tuple[FooterSegment, ...], columns: int | None) -> str:
    """Join the segments. Drop the least important ones until the line fits."""
    active = list(row)
    while active:
        line = SEPARATOR.join(segment.text for segment in active)
        if columns is None or columns <= 0 or _cell_width(line) <= columns:
            return line
        # A nearby hit rate already identifies the cache. Try its shorter expiry
        # before dropping another field, only while the hit rate remains visible.
        if any(s.id == "cache-hit" for s in active):
            short = SEPARATOR.join(
                s.short_text if s.id == "cache-ttl" and s.short_text else s.text for s in active
            )
            if _cell_width(short) <= columns:
                return short
        # The highest number is the least important; of two equal ones the right one goes.
        index = max(range(len(active)), key=lambda index: (active[index].priority, index))
        field = active[index]
        if field.id == "session-cost" and field.short_text:
            # Lose the price before shortening "Sub Session" or "API Session".
            active[index] = field._replace(id="connection", text=f"{field.short_text} Session")
        elif field.id == "connection" and field.short_text:
            active[index] = field._replace(
                text=field.short_text,
                short_text="",
                priority=WIDGET_REGISTRY["connection"].priority,
            )
        else:
            active.pop(index)
            # A countdown next to a cache hit rate borrowed its "Cache" label.
            # Restore it when the hit rate no longer fits.
            if field.id == "cache-hit" and index < len(active):
                following = active[index]
                if following.id == "cache-ttl" and "cache" not in following.text.lower():
                    active[index] = following._replace(text=f"Cache {following.text}")
    return ""


def render_text(model: FooterModel, max_columns: int | None = None) -> str:
    """Plain text with one line for each row, and ``""`` when nothing is to say."""
    return "\n".join(line for row in model.rows if (line := _fit(row, max_columns)))
