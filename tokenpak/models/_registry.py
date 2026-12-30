# SPDX-License-Identifier: Apache-2.0
"""Core model registry — single source of truth for model metadata.

Thread-safe, hot-reloadable, zero heavy dependencies.
Safe to import from proxy.py's fast path.
"""

from __future__ import annotations

import json
import logging
import re
import threading
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timezone
from pathlib import Path
from sys import float_info

from ._families import PROVIDER_PREFIXES, FamilyRule, get_sorted_families
from ._pricing import PricingContext, RateBand, _long_prompt_band, select_rate_band

log = logging.getLogger(__name__)

# Path to the bundled seed catalog
_SEED_CATALOG_PATH = Path(__file__).parent / "data" / "seed_catalog.json"

# Strip trailing date suffixes like -20261015 or -20241022
_DATE_SUFFIX_RE = re.compile(r"-\d{8}$")
_GOOGLE_NAME_RE = re.compile(r"^(?:models|google)/(?=gemini)")
# A savings quote can use either snapshot date format, with consistent separators.
_SNAPSHOT_SUFFIX_RE = re.compile(r"-([0-9]{4})(-?)([0-9]{2})\2([0-9]{2})\Z")

# GPT-5 and later. The name of a new model often starts with that of an older one
# with another window, so a window of these counts for the listed name only.
_EXACT_WINDOW_RE = re.compile(r"gpt-(?:[5-9]|[1-9][0-9])(?![0-9])")

# Long-context tier marker, e.g. "claude-fable-5[1m]" — the provider's
# 1M-input-token tier of the base model.
_LONG_CONTEXT_SUFFIX = "[1m]"
_LONG_CONTEXT_TOKENS = 1_000_000
# Largest context window accepted from the catalog: a 64-bit (SQLite) integer.
_MAX_CONTEXT_TOKENS = 2**63 - 1

# Catalog cost tiers: 1=budget, 2=mid, 3=premium, 4=frontier. A row without
# a usable tier keeps the legacy default for readers of ``ModelInfo.tier``.
_CATALOG_TIERS = (1, 2, 3, 4)
_DEFAULT_TIER = 2


def _catalog_tier(value: object) -> int | None:
    """Return *value* when it is a supported catalog tier, else ``None``."""
    # bool is an int subclass, and 2.0 or "2" are not catalog tiers.
    if type(value) is int and value in _CATALOG_TIERS:
        return value
    return None


def _catalog_aliases(value: object) -> list[str] | None:
    """Return the usable aliases of a catalog row, or ``None`` for a non-list."""
    if not isinstance(value, list):
        return None
    return [alias for alias in value if type(alias) is str and alias]


def _catalog_bands(model_id: str, value: object) -> tuple[RateBand, ...]:
    """Return the price bands of a catalog row, or none of them when one is not valid.

    A band that cannot be read can be the one that applies, so another band of the
    row must not take its place in a quote. The scalar rates of the row stay.
    """
    try:
        if not isinstance(value, list):
            raise ValueError("pricing_bands is not a list")
        return tuple(RateBand.from_mapping(band) for band in value)
    except ValueError as exc:
        log.warning("Model %s: invalid price band, so it has none: %s", model_id, exc)
        return ()


def _is_catalog_rate(value: object) -> bool:
    """Return whether *value* is a finite, non-negative USD-per-1M rate."""
    # Compare before any float conversion, so 10**400 and NaN are refused too.
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    return 0 <= value <= float_info.max


def _has_exact_window(model: str) -> bool:
    """Whether this is a GPT-5 or later model, with or without a provider prefix.

    Its window is never that of a name it only starts with.
    """
    return _EXACT_WINDOW_RE.match(model.strip().lower().split("/", 1)[-1]) is not None


def _utc_today() -> date:
    return datetime.now(timezone.utc).date()


def _snapshot_base(model: str) -> str:
    """Strip a valid calendar snapshot suffix from a model identifier."""
    match = _SNAPSHOT_SUFFIX_RE.search(model)
    if match is None:
        return model
    year, _separator, month, day = match.groups()
    try:
        date(int(year), int(month), int(day))
    except ValueError:
        return model
    return model[: match.start()]


def _is_lower_rate(candidate: float, current: float) -> bool:
    # Bound both rates via the larger rate before using floating-point arithmetic.
    return (
        type(candidate) in (int, float)
        and type(current) in (int, float)
        and 0 <= candidate < current <= float_info.max
    )


@dataclass(frozen=True)
class ModelInfo:
    """Everything any consumer needs to know about a model."""

    model_id: str
    provider: str  # "anthropic", "openai", "google", "ollama"
    tier: int  # 1=budget, 2=mid, 3=premium, 4=frontier
    input_per_mtok: float  # USD per 1M input tokens
    output_per_mtok: float  # USD per 1M output tokens
    cache_read_per_mtok: float | None = None
    cache_write_per_mtok: float | None = None
    translations: dict[str, str] = field(default_factory=dict)
    aliases: list[str] = field(default_factory=list)
    source: str = "seed"  # "seed", "discovered", "inferred"
    # Max input-context window in tokens (provider Models API
    # ``max_input_tokens``). None when unknown — consumers must fall back
    # to their configured static threshold rather than inventing a value.
    max_input_tokens: int | None = None
    rate_bands: tuple[RateBand, ...] = ()
    retired_on: date | None = None
    price_status: object = "official"
    _has_explicit_rates: bool = True
    _valid_retirement: bool = True
    # False for a catalog row whose tier is missing or invalid: ``tier`` then
    # holds the display default, which tier rankings never use.
    _has_explicit_tier: bool = True

    def _is_active_on(self, day: date) -> bool:
        return self._valid_retirement and (self.retired_on is None or self.retired_on > day)

    def _ranking_tier(self) -> int | None:
        """Return the stated tier that tier decisions may rank by, else ``None``."""
        return _catalog_tier(self.tier) if self._has_explicit_tier else None

    def rate_band_for(
        self,
        context: PricingContext | None,
        *,
        as_of: str | datetime | None = None,
    ) -> RateBand | None:
        """Return the context-specific rate band, or ``None`` for scalar rates."""
        return select_rate_band(self.rate_bands, context, as_of=as_of)

    def for_prompt(
        self,
        input_tokens: int | None,
        *,
        as_of: str | datetime | None = None,
    ) -> ModelInfo:
        """This model with its rates for a prompt of *input_tokens*, cached ones included.

        Some models cost more per token above a prompt size. Then all tokens of
        the request have the higher rate. The scalar rates are the ones below it.
        """
        if type(input_tokens) is not int or input_tokens <= 0:
            return self
        band = _long_prompt_band(self.rate_bands, PricingContext(input_tokens), as_of=as_of)
        if band is None:
            return self
        return replace(
            self,
            input_per_mtok=band.input_per_mtok,
            output_per_mtok=band.output_per_mtok,
            cache_read_per_mtok=band.cache_read_per_mtok,
            cache_write_per_mtok=band.cache_write_per_mtok,
        )


# Singleton default for completely unknown models
_UNKNOWN_DEFAULT = ModelInfo(
    model_id="unknown",
    provider="unknown",
    tier=2,
    input_per_mtok=3.0,
    output_per_mtok=15.0,
    cache_read_per_mtok=0.30,
    cache_write_per_mtok=3.75,
    source="inferred",
)


class ModelRegistry:
    """Thread-safe, hot-reloadable model registry."""

    def __init__(self) -> None:
        self._models: dict[str, ModelInfo] = {}
        self._aliases: dict[str, str] = {}  # alias -> canonical model_id
        self._families: list[FamilyRule] = get_sorted_families()
        self._shadow_targets: dict[str, dict[str, str]] = {}
        self._context_windows: dict[str, int] = {}
        # Context-window keys whose value could not be used: their window is unknown.
        self._invalid_windows: set[str] = set()
        self._provider_cache_multipliers: dict[str, dict[str, float]] = {}
        # Ids of catalog rows that could not be read.
        self._skipped: set[str] = set()
        self._lock = threading.RLock()
        self._loaded = False

    def _ensure_loaded(self) -> None:
        if not self._loaded:
            with self._lock:
                if not self._loaded:
                    self._load_seed_catalog()
                    self._loaded = True

    def _load_seed_catalog(self, path: Path | None = None) -> None:
        """Load the seed catalog JSON."""
        catalog_path = path or _SEED_CATALOG_PATH
        try:
            raw = json.loads(catalog_path.read_text(encoding="utf-8"))
        except (FileNotFoundError, json.JSONDecodeError) as exc:
            log.warning("Failed to load seed catalog from %s: %s", catalog_path, exc)
            return
        if not isinstance(raw, dict):
            log.warning("Seed catalog %s is not a JSON object", catalog_path)
            return

        # Provider cache multipliers
        self._provider_cache_multipliers = raw.get("provider_cache_multipliers", {})

        # Shadow targets
        self._shadow_targets = raw.get("shadow_targets", {})

        # Max input-context windows (tokens), keyed by dateless model id
        raw_windows = raw.get("context_windows", {})
        if not isinstance(raw_windows, dict):
            log.warning("Seed catalog %s: context_windows is not an object", catalog_path)
            raw_windows = {}
        self._context_windows = {}
        for mid, tokens in raw_windows.items():
            # Only a whole number of tokens from 1 to _MAX_CONTEXT_TOKENS is a
            # window; any other value leaves the model's window unknown.
            if type(tokens) is int and 0 < tokens <= _MAX_CONTEXT_TOKENS:
                self._context_windows[str(mid).lower()] = tokens
            else:
                log.warning("Model %s: invalid context window", mid)
                self._invalid_windows.add(str(mid).lower())

        # Models
        models_raw = raw.get("models", {})
        if not isinstance(models_raw, dict):
            log.warning("Seed catalog %s: models is not an object", catalog_path)
            models_raw = {}
        for model_id, data in models_raw.items():
            if not isinstance(data, dict):
                log.warning("Model %s: catalog row is not an object", model_id)
                self._skipped.add(model_id)
                continue
            tier = _catalog_tier(data.get("tier"))
            if tier is None and "tier" in data:
                log.warning("Model %s: invalid tier", model_id)
            raw_aliases = data.get("aliases", [])
            aliases = _catalog_aliases(raw_aliases)
            if aliases is None:
                log.warning("Model %s: aliases is not a list", model_id)
                aliases = []
            elif len(aliases) != len(raw_aliases):
                log.warning("Model %s: invalid alias", model_id)
            raw_retirement = data.get("retired_on")
            retired_on = None
            valid_retirement = True
            if raw_retirement is not None:
                try:
                    retired_on = date.fromisoformat(raw_retirement)
                except (TypeError, ValueError):
                    valid_retirement = False
                else:
                    # Keep the catalog's YYYY-MM-DD format consistent across Python versions.
                    valid_retirement = retired_on.isoformat() == raw_retirement
            if not valid_retirement:
                log.warning("Model %s: invalid retired_on", model_id)
            raw_price_status = data.get("price_status")
            if raw_price_status not in (None, "official", "historical", "estimate"):
                log.warning("Model %s: unsupported price_status", model_id)
            info = ModelInfo(
                model_id=model_id,
                provider=data.get("provider", "unknown"),
                tier=_DEFAULT_TIER if tier is None else tier,
                input_per_mtok=data.get("input", 3.0),
                output_per_mtok=data.get("output", 15.0),
                cache_read_per_mtok=data.get("cache_read"),
                cache_write_per_mtok=data.get("cache_write"),
                translations=data.get("translations", {}),
                aliases=aliases,
                source="seed",
                max_input_tokens=self._lookup_context_window(model_id.lower()),
                rate_bands=_catalog_bands(model_id, data.get("pricing_bands", [])),
                retired_on=retired_on,
                price_status="official" if raw_price_status is None else raw_price_status,
                _has_explicit_rates="input" in data and "output" in data,
                _valid_retirement=valid_retirement,
                _has_explicit_tier=tier is not None,
            )
            self._models[model_id] = info
            for alias in info.aliases:
                self._aliases[alias] = model_id

        log.debug("Loaded %d models from seed catalog", len(self._models))

    def resolve(self, model: str) -> ModelInfo:
        """Resolve a model ID to its ModelInfo.

        Resolution chain:
        1. Exact match in registry
        2. Alias match
        3. Strip date suffix and retry
        4. Longest prefix match in registry
        5. Family pattern match (inferred)
        6. Provider-aware default

        A match in steps 1-4 on a catalog row that could not be read goes on
        to step 5, so the model is never resolved to a neighbouring row.

        Google also writes its models as ``models/gemini-...`` and, for clients of
        the OpenAI API, ``google/gemini-...``.
        """
        if model:
            model = _GOOGLE_NAME_RE.sub("", model)
        return self._resolve(model, require_source_match=False)

    def _catalog_name(self, name: str) -> str:
        """*name* without a valid date at its end, if it is in the price catalog, or ``""``.

        A name that only starts like an entry is not in it. An alias stays as it
        is if it has a context window of its own; otherwise the id of its entry.
        """
        self._ensure_loaded()
        name = _GOOGLE_NAME_RE.sub("", name)
        with self._lock:
            for known in (name, _snapshot_base(name)):
                info = self._models.get(self._aliases.get(known, known))
                if info is not None:
                    priced = info.source == "seed" and info._has_explicit_rates
                    if priced and self._lookup_context_window(known.lower()) is None:
                        return info.model_id
                    return known if priced else ""
        return ""

    def _resolve(self, model: str, *, require_source_match: bool) -> ModelInfo:
        self._ensure_loaded()

        if not model:
            return _UNKNOWN_DEFAULT

        with self._lock:
            # 1. Exact match
            if model in self._models:
                return self._models[model]

            # 2. Alias match
            canonical = self._aliases.get(model)
            if canonical and canonical in self._models:
                return self._models[canonical]

            # 3. Strip date suffix
            stripped = (
                _snapshot_base(model) if require_source_match else _DATE_SUFFIX_RE.sub("", model)
            )
            if stripped != model and model not in self._skipped:
                if stripped in self._models:
                    return self._models[stripped]
                canonical = self._aliases.get(stripped)
                if canonical and canonical in self._models:
                    return self._models[canonical]

            # 4. Longest prefix match in seed catalog
            best_match: ModelInfo | None = None
            best_len = 0
            for mid, info in self._models.items():
                if model.startswith(mid) and len(mid) > best_len:
                    best_match = info
                    best_len = len(mid)
            # A longer match on a row that could not be read wins over them.
            if any(model.startswith(mid) and len(mid) > best_len for mid in self._skipped):
                best_match = None
            if best_match is not None and (
                not require_source_match or model[best_len:] == _LONG_CONTEXT_SUFFIX
            ):
                return best_match

        # 5. Family pattern match (no lock needed — families are immutable)
        for rule in self._families:
            if rule.matches(model):
                return ModelInfo(
                    model_id=model,
                    provider=rule.provider,
                    tier=rule.tier,
                    input_per_mtok=rule.input_per_mtok,
                    output_per_mtok=rule.output_per_mtok,
                    cache_read_per_mtok=rule.infer_cache_read(rule.input_per_mtok),
                    cache_write_per_mtok=rule.infer_cache_write(rule.input_per_mtok),
                    translations=rule.infer_translation(model),
                    source="inferred",
                )

        # 6. Provider-aware default
        return self._provider_aware_default(model)

    def _provider_aware_default(self, model: str) -> ModelInfo:
        """Last-resort default based on provider prefix detection."""
        provider = self.detect_provider(model)
        if provider == "openai":
            return ModelInfo(
                model_id=model,
                provider="openai",
                tier=2,
                input_per_mtok=2.50,
                output_per_mtok=10.0,
                source="inferred",
            )
        # Default to sonnet-class pricing
        return ModelInfo(
            model_id=model,
            provider=provider if provider != "unknown" else "anthropic",
            tier=2,
            input_per_mtok=3.0,
            output_per_mtok=15.0,
            cache_read_per_mtok=0.30,
            cache_write_per_mtok=3.75,
            source="inferred",
        )

    def _lookup_context_window(self, model: str) -> int | None:
        """Match a normalized (lowercase, trimmed) model id against the
        context-window table. Returns None when unknown.

        A match on a key whose value could not be used is unknown too, so the
        model never takes a shorter neighbouring key's window.
        """
        windows = self._context_windows
        invalid = self._invalid_windows

        # 1. Exact match.
        if model in windows:
            return windows[model]
        if model in invalid:
            return None

        # 2. Strip provider prefix ("anthropic/claude-…") and retry.
        if "/" in model:
            suffix = model.split("/", 1)[1]
            if suffix in windows:
                return windows[suffix]
            model = suffix

        # GPT-5 and later: besides the listed name, only its dated versions.
        if _has_exact_window(model):
            return windows.get(_snapshot_base(model))

        # 3. Strip trailing 8-digit date suffix and retry.
        stripped = _DATE_SUFFIX_RE.sub("", model)
        if stripped != model and stripped in windows:
            return windows[stripped]
        if stripped != model and stripped in invalid:
            return None

        # 4. Longest-prefix match.
        best_key: str | None = None
        best_len = 0
        for key in (*windows, *invalid):
            if (model.startswith(key) or stripped.startswith(key)) and len(key) > best_len:
                best_key = key
                best_len = len(key)
        if best_key is not None:
            return windows.get(best_key)

        return None

    def get_max_context(self, model: str | None) -> int | None:
        """Resolve the max input-context window in tokens for a model id.

        Values come from the seed catalog's ``context_windows`` section
        (verified against the provider's published Models API
        ``max_input_tokens``). Returns ``None`` when the model is unknown —
        the caller is responsible for falling back to its configured static
        threshold rather than silently assuming a default.

        A trailing ``[1m]`` marker selects the provider's 1M-input-token
        long-context tier of the base model: the base model must still be
        known (unknown bases stay ``None``), and the result is floored at
        1,000,000 tokens. GPT-5 and later models have no such tier, so a
        name of theirs with the marker is unknown.
        """
        self._ensure_loaded()

        if not model:
            return None

        m = model.lower().strip()
        if not m:
            return None

        long_context = m.endswith(_LONG_CONTEXT_SUFFIX)
        if long_context:
            m = m[: -len(_LONG_CONTEXT_SUFFIX)].strip()
            if not m or _has_exact_window(m):
                return None

        with self._lock:
            base = self._lookup_context_window(m)

        if base is None:
            return None
        if long_context:
            return max(base, _LONG_CONTEXT_TOKENS)
        return base

    def context_window_models(self) -> list[str]:
        """Return the context-window table's model-id keys (sorted)."""
        self._ensure_loaded()
        with self._lock:
            return sorted(self._context_windows.keys())

    def detect_provider(self, model: str) -> str:
        """Detect provider from model name using prefix matching."""
        lower = model.lower()
        for prefix, provider in PROVIDER_PREFIXES:
            if lower.startswith(prefix):
                return provider
        return "unknown"

    def translate_model(self, model_id: str, provider: str) -> str:
        """Translate Anthropic model ID to provider-specific ID.

        Returns original model_id if no translation exists (pass-through).
        """
        info = self.resolve(model_id)
        return info.translations.get(provider, model_id)

    def get_shadow_target(self, shadow_provider: str) -> tuple[str, str]:
        """Map shadow provider string to (upstream_url, model_name).

        Returns ("", "") if unknown (fail-open: shadow silently skipped).
        """
        self._ensure_loaded()
        key = shadow_provider.lower().strip()
        with self._lock:
            target = self._shadow_targets.get(key)
        if target:
            return (target.get("url", ""), target.get("model", ""))
        return ("", "")

    def get_cheaper_alternative(self, model: str) -> tuple[str, float] | None:
        """Find a cheaper model in the same provider, return (model_id, savings_fraction).

        Uses tier ordering: frontier→premium→mid→budget.
        Uses source rates from exact rows, aliases, or supported variants.
        Returns None if the source rates or a cheaper alternative are unavailable.
        """
        info = self._resolve(model, require_source_match=True)
        source_tier = info._ranking_tier()
        if (
            source_tier is None
            or source_tier <= 1
            or info.source == "inferred"
            or not info._has_explicit_rates
            or not info._valid_retirement
        ):
            return None

        self._ensure_loaded()
        # Step down one tier — find the best model at exactly (tier - 1)
        # If nothing at that tier, try lower tiers
        best: ModelInfo | None = None
        today = _utc_today()
        with self._lock:
            for search_tier in range(source_tier - 1, 0, -1):
                for mid, candidate in self._models.items():
                    if candidate.provider != info.provider:
                        continue
                    if candidate._ranking_tier() != search_tier:
                        continue
                    if candidate.source != "seed" or not candidate._has_explicit_rates:
                        continue
                    # Skip alias-style entries (e.g. "claude-opus" without version)
                    if not any(c.isdigit() for c in mid) and mid not in ("codex", "o3", "o1"):
                        continue
                    if not candidate._is_active_on(today) or candidate.price_status not in (
                        "official",
                        "historical",
                    ):
                        continue
                    if not (
                        _is_lower_rate(candidate.input_per_mtok, info.input_per_mtok)
                        and _is_lower_rate(candidate.output_per_mtok, info.output_per_mtok)
                    ):
                        continue
                    # Prefer models with higher input cost within the tier (more capable)
                    if best is None or candidate.input_per_mtok > best.input_per_mtok:
                        best = candidate
                if best is not None:
                    break

        if best is None:
            return None

        savings = 1.0 - (best.input_per_mtok / info.input_per_mtok)
        return (best.model_id, round(savings, 2))

    def get_all_tiers(self) -> dict[str, int]:
        """Return model_id → tier mapping for all known models.

        A catalog row whose tier is missing or invalid shows the display
        default 2; tier rankings read :meth:`get_ranking_tiers` instead.
        """
        self._ensure_loaded()
        with self._lock:
            result = {mid: info.tier for mid, info in self._models.items()}
            # Also add provider-prefixed versions for backward compat
            for mid, info in self._models.items():
                prefixed = f"{info.provider}/{mid}"
                result[prefixed] = info.tier
        return result

    def get_ranking_tiers(self) -> dict[str, int | None]:
        """Return model_id → tier mapping for tier rankings, such as the broker's.

        It has the names of :meth:`get_all_tiers`. A model whose catalog tier is
        missing or invalid maps to ``None``, under its id, its provider-prefixed
        id and its aliases; so does the id of a catalog row that could not be
        read. Such a model is listed, so a ranking can tell it from a name that
        is not listed, and it is never ranked. Other aliases stay unlisted.
        """
        self._ensure_loaded()
        with self._lock:
            result = {mid: info._ranking_tier() for mid, info in self._models.items()}
            for mid, info in self._models.items():
                result[f"{info.provider}/{mid}"] = info._ranking_tier()
            for alias, mid in self._aliases.items():
                named = self._models.get(mid)
                if named is not None and named._ranking_tier() is None:
                    result.setdefault(alias, None)
            for mid in self._skipped:
                result[mid] = None
                # Discovery may register the id later; it still never ranks.
                registered = self._models.get(mid)
                if registered is not None:
                    result[f"{registered.provider}/{mid}"] = None
        return result

    def get_default_routes(self) -> dict[str, str]:
        """Return model_id → provider mapping for all known models."""
        self._ensure_loaded()
        with self._lock:
            return {mid: info.provider for mid, info in self._models.items()}

    def all_models(self) -> list[ModelInfo]:
        """Return all registered models."""
        self._ensure_loaded()
        with self._lock:
            return list(self._models.values())

    def register(self, info: ModelInfo) -> None:
        """Register or update a model at runtime (e.g. from discovery)."""
        with self._lock:
            self._models[info.model_id] = info
            for alias in info.aliases:
                self._aliases[alias] = info.model_id

    def reload(self, path: Path | None = None) -> None:
        """Reload the seed catalog (hot-reload for config changes)."""
        with self._lock:
            self._models.clear()
            self._aliases.clear()
            self._shadow_targets.clear()
            self._context_windows.clear()
            self._invalid_windows.clear()
            self._provider_cache_multipliers.clear()
            self._skipped.clear()
            self._load_seed_catalog(path)

    @property
    def provider_cache_multipliers(self) -> dict[str, dict[str, float]]:
        self._ensure_loaded()
        with self._lock:
            return dict(self._provider_cache_multipliers)


# ---------------------------------------------------------------------------
# Singleton
# ---------------------------------------------------------------------------

_instance: ModelRegistry | None = None
_instance_lock = threading.Lock()


def get_registry() -> ModelRegistry:
    """Get the global ModelRegistry singleton (lazy-loaded)."""
    global _instance
    if _instance is None:
        with _instance_lock:
            if _instance is None:
                _instance = ModelRegistry()
    return _instance
