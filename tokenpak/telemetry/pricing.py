"""Versioned pricing catalog and cost computation for TokenPak telemetry.

The default catalog is shared with the model registry in
``tokenpak/models/data/seed_catalog.json``. All pricing is expressed in USD
per 1,000,000 tokens.

Usage::

    from tokenpak.telemetry.pricing import PricingCatalog
    from tokenpak.telemetry.models import Cost

    catalog = PricingCatalog.load()
    cost = catalog.compute_cost(
        trace_id="abc-123",
        model="claude-sonnet-4-6",
        baseline_input_tokens=50_000,
        actual_input_tokens=32_000,
        output_tokens=2_000,
        cache_read=15_000,
    )
    # cost.actual_cost, cost.savings_total

A cache write for one hour has its own price, in the ``pricing_bands`` of the model.
Anthropic models without bands have twice the input price. Some models also cost more
per token above a prompt size.
"""

from __future__ import annotations

import json
import logging
import os
import re
from datetime import date, datetime, timezone
from os.path import commonprefix
from pathlib import Path
from typing import Any, Iterator, Optional

from tokenpak.models import _cache_pricing, _pricing
from tokenpak.models._registry import _catalog_aliases, _catalog_bands, _is_catalog_rate
from tokenpak.telemetry.models import Cost

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Default Anthropic cache multipliers
# ---------------------------------------------------------------------------

_ANTHROPIC_CACHE_READ_MULT: float = 0.10
_ANTHROPIC_CACHE_WRITE_MULT: float = 1.25

# Some Windows checkouts and Git archives store the legacy telemetry
# symlink as text. Read the canonical catalog for default lookups.
_CATALOG_PATH = Path(__file__).parent.parent / "models" / "data" / "seed_catalog.json"
_STALENESS_DAYS = 90  # warn if catalog is older than this


def _per_token(per_million: float) -> float:
    """Convert a per-1M price to a per-token price."""
    return per_million / 1_000_000.0


def _catalog_meta(meta: object, source: object) -> tuple[str, Optional[str]]:
    """Return the catalog version and update date from ``_meta``.

    The version is a string (default ``"v1"``) and the update date a string or
    ``None``. A ``_meta`` that is not an object, or a field of another type, is
    reported and takes its default.
    """
    if not isinstance(meta, dict):
        logger.warning("Pricing catalog at %s: _meta is not an object", source)
        meta = {}
    version = meta.get("version", "v1")
    if not isinstance(version, str):
        logger.warning("Pricing catalog at %s: _meta.version is not a string", source)
        version = "v1"
    updated = meta.get("updated")
    if updated is not None and not isinstance(updated, str):
        logger.warning("Pricing catalog at %s: _meta.updated is not a string", source)
        updated = None
    return version, updated


def _parse_models(
    models_raw: object, source: object
) -> tuple[dict[str, "ModelPricing"], dict[str, str], set[str], set[str], dict[str, int]]:
    """Parse the catalog ``models`` object into pricing records and aliases.

    A row that is not an object is skipped, and only non-empty string entries
    of an ``aliases`` list are used, as in the model registry's seed loader.
    A row whose ``input``, ``output``, ``cache_read`` or ``cache_write`` value
    is present but is not a finite, non-negative number (``null`` for the cache
    rates) is skipped too, so the other rows keep their prices. As in the
    registry, a later row takes an alias from an earlier one, also when the
    later row is skipped.

    Returns the pricing records, the aliases of readable rows, the ids and the
    aliases of skipped rows, and the place of every row id in the catalog.
    Lookups give the ids and aliases of skipped rows no price, not a
    neighbour's. They match the ids and aliases of readable rows first, so a
    name that a readable row also holds keeps that row's price (see
    :meth:`PricingCatalog._resolve_model`).
    """
    if not isinstance(models_raw, dict):
        raise ValueError(f"Pricing catalog at {source}: 'models' is not an object.")
    models: dict[str, ModelPricing] = {}
    aliases: dict[str, str] = {}
    skipped: set[str] = set()
    skipped_aliases: set[str] = set()
    for model_id, entry in models_raw.items():
        if not isinstance(entry, dict):
            logger.warning("Model %s: catalog row is not an object", model_id)
            skipped.add(model_id)
            continue
        if not all(
            _is_catalog_rate(entry[field]) or (field.startswith("cache_") and entry[field] is None)
            for field in ("input", "output", "cache_read", "cache_write")
            if field in entry
        ):
            logger.warning("Model %s: invalid rate", model_id)
            skipped.add(model_id)
            # Its aliases name the same model, so they get no price either.
            # As above, it takes a shared alias from an earlier row, and a later
            # readable row takes it back.
            for alias in _catalog_aliases(entry.get("aliases", [])) or ():
                aliases.pop(alias, None)
                skipped_aliases.add(alias)
            continue
        models[model_id] = ModelPricing.from_dict(model_id, entry)
        raw_aliases = entry.get("aliases", [])
        row_aliases = _catalog_aliases(raw_aliases)
        if row_aliases is None:
            logger.warning("Model %s: aliases is not a list", model_id)
            continue
        if len(row_aliases) != len(raw_aliases):
            logger.warning("Model %s: invalid alias", model_id)
        for alias in row_aliases:
            aliases[alias] = model_id
    return models, aliases, skipped, skipped_aliases, {mid: i for i, mid in enumerate(models_raw)}


class ModelPricing:
    """Pricing record for a single model.

    Parameters
    ----------
    model:
        Model identifier (as it appears in the catalog).
    provider:
        Provider name (``"anthropic"``, ``"openai"``, ``"gemini"``).
    input_per_token:
        USD cost per input token.
    output_per_token:
        USD cost per output token.
    cache_read_per_token:
        USD cost per cache-read token (``None`` if caching not supported).
    cache_write_per_token:
        USD cost per cache-write token (``None`` if caching not supported).
    rate_bands:
        Prices for a cache lifetime or a prompt size, in USD per 1M tokens.
    """

    def __init__(
        self,
        model: str,
        provider: str,
        input_per_token: float,
        output_per_token: float,
        cache_read_per_token: Optional[float],
        cache_write_per_token: Optional[float],
        rate_bands: tuple[_pricing.RateBand, ...] = (),
    ) -> None:
        self.model = model
        self.provider = provider
        self.input_per_token = input_per_token
        self.output_per_token = output_per_token
        self.cache_read_per_token = cache_read_per_token
        self.cache_write_per_token = cache_write_per_token
        self.rate_bands = rate_bands

    @classmethod
    def from_dict(cls, model: str, data: dict[str, Any]) -> "ModelPricing":
        """Construct from a catalog ``models`` entry dict.

        ``cache_read`` / ``cache_write`` may be ``None`` (not supported) or
        a float value in USD per 1M tokens.
        """
        provider = data.get("provider", "unknown")
        input_pm = float(data.get("input", 0.0))
        output_pm = float(data.get("output", 0.0))

        cr_pm = data.get("cache_read")
        cw_pm = data.get("cache_write")

        cache_read = _per_token(float(cr_pm)) if cr_pm is not None else None
        cache_write = _per_token(float(cw_pm)) if cw_pm is not None else None

        return cls(
            model=model,
            provider=provider,
            input_per_token=_per_token(input_pm),
            output_per_token=_per_token(output_pm),
            cache_read_per_token=cache_read,
            cache_write_per_token=cache_write,
            rate_bands=_catalog_bands(model, data.get("pricing_bands", [])),
        )

    def _rates_for(self, prompt_tokens: int) -> _cache_pricing.RequestRates:
        """The prices per token for one prompt of this size, cached tokens included."""
        return _cache_pricing.request_rates(
            self.rate_bands,
            _pricing.PricingContext(max(0, int(prompt_tokens))),
            provider=self.provider,
            input_rate=self.input_per_token,
            output_rate=self.output_per_token,
            read_rate=self.cache_read_per_token,
            write_rate=self.cache_write_per_token,
            unit=1_000_000.0,
        )

    def __repr__(self) -> str:
        return (
            f"ModelPricing(model={self.model!r}, provider={self.provider!r}, "
            f"input={self.input_per_token * 1e6:.4f}/1M, "
            f"output={self.output_per_token * 1e6:.4f}/1M)"
        )


class PricingCatalog:
    """Versioned pricing catalog loaded from ``pricing_catalog.json``.

    Attributes
    ----------
    version:
        Catalog version string (from ``_meta.version``).
    models:
        Dict mapping model identifiers to :class:`ModelPricing` records.

    Examples
    --------
    >>> catalog = PricingCatalog.load()
    >>> cost = catalog.compute_cost(
    ...     trace_id="t1",
    ...     model="claude-sonnet-4-6",
    ...     baseline_input_tokens=100_000,
    ...     actual_input_tokens=60_000,
    ...     output_tokens=5_000,
    ...     cache_read=20_000,
    ... )
    """

    def __init__(
        self,
        version: str,
        models: dict[str, ModelPricing],
        updated: Optional[str] = None,
        aliases: Optional[dict[str, str]] = None,
    ) -> None:
        self.version = version
        self.models: dict[str, ModelPricing] = models
        self.updated = updated  # ISO date string from _meta.updated
        self.aliases = aliases or {}
        # Ids (``_skipped``) and aliases (``_skipped_aliases``) of catalog rows
        # that could not be read; they have no price unless a readable row also
        # holds them (see :func:`_parse_models`).
        self._skipped: set[str] = set()
        self._skipped_aliases: set[str] = set()
        # The place of every row id in the catalog file, readable or skipped.
        self._row_index: dict[str, int] = {}

    # ------------------------------------------------------------------
    # Constructors
    # ------------------------------------------------------------------

    @classmethod
    def load(cls, path: Optional[os.PathLike[str]] = None) -> "PricingCatalog":
        """Load and parse the pricing catalog from *path*.

        If *path* is ``None``, use the bundled model registry catalog.

        Raises
        ------
        FileNotFoundError:
            If the catalog file cannot be found.
        ValueError:
            If the catalog JSON is malformed.
        """
        catalog_path = Path(path) if path is not None else _CATALOG_PATH
        if not catalog_path.exists():
            raise FileNotFoundError(f"Pricing catalog not found: {catalog_path}")
        with catalog_path.open("r", encoding="utf-8") as fh:
            raw: dict[str, Any] = json.load(fh)

        if not isinstance(raw, dict):
            raise ValueError(f"Pricing catalog at {catalog_path} is not a JSON object.")
        if "models" not in raw:
            raise ValueError(f"Pricing catalog at {catalog_path} is missing a 'models' key.")

        version, updated = _catalog_meta(raw.get("_meta", {}), catalog_path)
        catalog = cls._from_rows(version, updated, raw["models"], catalog_path)
        catalog.check_staleness()
        return catalog

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "PricingCatalog":
        """Construct a catalog from an already-parsed dict (useful in tests)."""
        if not isinstance(data, dict):
            raise ValueError("Pricing catalog data is not an object.")
        version, updated = _catalog_meta(data.get("_meta", {}), "<dict>")
        return cls._from_rows(version, updated, data.get("models", {}), "<dict>")

    @classmethod
    def _from_rows(
        cls, version: str, updated: Optional[str], models_raw: object, source: object
    ) -> "PricingCatalog":
        """Build a catalog from its ``models`` object (see :func:`_parse_models`)."""
        models, aliases, skipped, skipped_aliases, row_index = _parse_models(models_raw, source)
        catalog = cls(version=version, models=models, updated=updated, aliases=aliases)
        catalog._skipped, catalog._skipped_aliases = skipped, skipped_aliases
        catalog._row_index = row_index
        return catalog

    def check_staleness(self) -> None:
        """Warn if catalog pricing data is older than _STALENESS_DAYS UTC calendar days."""
        if not self.updated:
            return
        try:
            updated_date = date.fromisoformat(self.updated)
            age_days = (datetime.now(timezone.utc).date() - updated_date).days
            if age_days > _STALENESS_DAYS:
                logger.warning(
                    "Pricing catalog last updated %s (%d days ago). "
                    "Cost estimates may be inaccurate. Update "
                    "tokenpak/models/data/seed_catalog.json and bump "
                    "_meta.updated.",
                    self.updated,
                    age_days,
                )
        except (ValueError, TypeError):
            pass

    # ------------------------------------------------------------------
    # Lookups
    # ------------------------------------------------------------------

    def get_model(self, model: str) -> Optional[ModelPricing]:
        """Return pricing for *model*, or ``None`` if not in catalog.

        Uses fuzzy matching: tries exact match first, then strips date
        suffixes, then finds longest prefix match.
        """
        resolved = self._resolve_model(model)
        if resolved is None:
            return None
        return self.models.get(resolved)

    def known_models(self) -> list[str]:
        """Return a sorted list of all model identifiers in the catalog."""
        return sorted(self.models.keys())

    def _resolve_model(self, model: str) -> Optional[str]:
        """Resolve model name with fuzzy matching.

        Resolution order:
        1. Exact match in catalog
        2. Strip date suffix (e.g. ``-20250514``) and retry
        3. Longest catalog key that starts the name, else the one that shares
           most of its start, and at least its first two parts

        Aliases match in steps 1 and 2 only; step 3 compares the ids of
        ``models`` and of rows that could not be read, and the first of the
        longest matches wins (see :meth:`_prefix_keys` for the order). In steps
        1 and 2 the id of a readable row comes first, then its alias, then the
        id or alias of a row that could not be read (see :func:`_parse_models`).
        When the match that decides is such a row (its id in any step, or its
        alias in steps 1 and 2), the model has no price, not a neighbour's.

        Parameters
        ----------
        model:
            Model identifier to resolve.

        Returns
        -------
        str or None
            Resolved model identifier, or ``None`` if no match found.
        """
        # 1. Exact match
        if model in self.models:
            return model
        if model in self.aliases:
            return self.aliases[model]
        if model in self._skipped or model in self._skipped_aliases:
            return self._unpriced(model)

        # 2. Strip date suffix (e.g. claude-opus-4-6-20250514 -> claude-opus-4-6)
        base = re.sub(r"-\d{8}$", "", model)
        if base in self.models:
            logger.debug("Fuzzy match: %s -> %s (stripped date suffix)", model, base)
            return base
        if base in self.aliases:
            resolved = self.aliases[base]
            logger.debug("Alias match: %s -> %s", model, resolved)
            return resolved
        if base in self._skipped or base in self._skipped_aliases:
            return self._unpriced(model)

        # 3. Longest prefix match
        # Try models where either model starts with catalog key
        # or catalog key starts with model's base prefix. Only ids take part,
        # also those of skipped rows; aliases never do.
        prefixes: list[str] = []
        matches: list[str] = []
        model_parts = model.split("-")
        for key in self._prefix_keys():
            # catalog key is prefix of model
            if model.startswith(key):
                prefixes.append(key)
            # model base (first 2 parts) is prefix of catalog key
            elif len(model_parts) >= 2:
                base_prefix = "-".join(model_parts[:2])
                if key.startswith(base_prefix):
                    matches.append(key)

        # A key that starts the name is the model itself, with a date or another
        # suffix. A key that only shares its first two parts is a neighbour.
        if prefixes or matches:
            if prefixes:
                resolved = max(prefixes, key=len)
            else:
                resolved = max(matches, key=lambda key: len(commonprefix((key, model))))
            if resolved not in self.models:
                return self._unpriced(model)
            logger.debug("Fuzzy match: %s -> %s (prefix match)", model, resolved)
            return resolved

        logger.warning("Unknown model: %s (no pricing available)", model)
        return None

    def _prefix_keys(self) -> Iterator[str]:
        """Yield the ids for the prefix match, in the order the first match wins.

        These are the ids of ``models`` in their order, with the id of each row
        skipped when the catalog was read placed before the first later row of
        the catalog file and before any record that is not a file row. For a
        catalog that is read and not changed, that is the order of the file, as
        base walked it. The rows skipped when the catalog was read stay skipped
        if ``models`` is changed later; a record set under a skipped id is a
        readable row at that id's place.
        """
        pending = sorted(self._skipped, key=self._row_index.__getitem__)
        next_skipped = 0
        for key in self.models:
            place = self._row_index.get(key)
            while next_skipped < len(pending) and (
                place is None or self._row_index[pending[next_skipped]] < place
            ):
                yield pending[next_skipped]
                next_skipped += 1
            yield key
        yield from pending[next_skipped:]

    @staticmethod
    def _unpriced(model: str) -> None:
        logger.warning("Model %s matches an invalid catalog row (no pricing available)", model)
        return None

    # ------------------------------------------------------------------
    # Cost computation
    # ------------------------------------------------------------------

    def compute_cost(
        self,
        model: str,
        baseline_input_tokens: int,
        actual_input_tokens: int,
        output_tokens: int,
        cache_read: int = 0,
        cache_write: int = 0,
        trace_id: str = "",
        savings_qmd: float = 0.0,
        savings_tp: float = 0.0,
        *,
        cache_write_5m: int = 0,
        cache_write_1h: int = 0,
    ) -> Cost:
        """Compute cost and compression savings for a single LLM call.

        Parameters
        ----------
        model:
            Model identifier.  If unknown, costs are returned as zero with
            ``pricing_version="unknown"``.
        baseline_input_tokens:
            Token count *before* any compression (for savings calculation).
        actual_input_tokens:
            Token count *after* compression, actually sent to the model,
            with the tokens read from and written to the cache.
        output_tokens:
            Output tokens billed by the provider.
        cache_read:
            Tokens served from the provider cache (read hit).
        cache_write:
            Tokens written to the provider cache.
        trace_id:
            Parent trace identifier copied into the returned :class:`Cost`.
        savings_qmd:
            Savings (USD) to attribute to QMD compression pass.
        savings_tp:
            Savings (USD) to attribute to TokenPak compression pass.
        cache_write_5m, cache_write_1h:
            How many of the *cache_write* tokens the provider keeps for five
            minutes and for one hour. The others get the standard write price.

        Returns
        -------
        Cost
            Populated :class:`~tokenpak.telemetry.models.Cost` instance.
        """
        resolved = self._resolve_model(model)
        if resolved is None:
            # Unknown model — return zero-cost record
            return Cost(
                trace_id=trace_id,
                pricing_version="unknown",
                baseline_input_tokens=baseline_input_tokens,
                actual_input_tokens=actual_input_tokens,
                output_tokens=output_tokens,
            )
        pricing = self.models[resolved]

        # --- baseline cost (no compression, no cache) -------------------
        baseline_cost = pricing._rates_for(baseline_input_tokens).cost(
            baseline_input_tokens, output=output_tokens
        )

        # --- actual cost ------------------------------------------------
        # Each token counts once: read from the cache, written to it, or neither.
        actual_cost = pricing._rates_for(actual_input_tokens).cost(
            max(0, actual_input_tokens - cache_read - cache_write),
            cache_read,
            cache_write,
            output_tokens,
            written_5m=cache_write_5m,
            written_1h=cache_write_1h,
        )

        savings_total = max(0.0, baseline_cost - actual_cost)

        return Cost(
            trace_id=trace_id,
            pricing_version=self.version,
            baseline_input_tokens=baseline_input_tokens,
            actual_input_tokens=actual_input_tokens,
            output_tokens=output_tokens,
            baseline_cost=baseline_cost,
            actual_cost=actual_cost,
            savings_total=savings_total,
            savings_qmd=savings_qmd,
            savings_tp=savings_tp,
        )


# ---------------------------------------------------------------------------
# Module-level convenience helpers
# ---------------------------------------------------------------------------

_default_catalog: Optional["PricingCatalog"] = None


def _get_default_catalog() -> "PricingCatalog":
    """Return the bundled pricing catalog (cached singleton)."""
    global _default_catalog
    if _default_catalog is None:
        _default_catalog = PricingCatalog.load()
    return _default_catalog


def compute_baseline_cost(model: str, raw_input_tokens: int) -> float:
    """Compute the hypothetical (no-compression) input cost for a model.

    This is the **"what would naive RAG have cost?"** number — the raw
    input-token count of one prompt, priced at the model's input rate for a
    prompt of this size, with no cache or compression discounts applied.

    Parameters
    ----------
    model:
        Model identifier (fuzzy-matched against the pricing catalog).
    raw_input_tokens:
        Token count *before* any compression / cache discounts.

    Returns
    -------
    float
        Hypothetical cost in USD.  Returns ``0.0`` if the model is not in
        the pricing catalog (with a warning logged).

    Examples
    --------
    >>> cost = compute_baseline_cost("claude-opus-4-6", 50_000)
    >>> print(f"${cost:.4f}")   # ~ $0.25 at $5/1M
    """
    if raw_input_tokens <= 0:
        return 0.0

    catalog = _get_default_catalog()
    pricing = catalog.get_model(model)

    if pricing is None:
        logger.warning("compute_baseline_cost: unknown model %r — returning 0.0", model)
        return 0.0

    return raw_input_tokens * pricing._rates_for(raw_input_tokens).input


# ---------------------------------------------------------------------------
# Backward-compatible re-exports from pricing_rates.py
# Tests and some consumers import MODEL_RATES, DEFAULT_RATE, get_rates etc.
# from this module.  Delegate to the pricing_rates module (which in turn
# delegates to the dynamic model registry).
# ---------------------------------------------------------------------------

from tokenpak.telemetry.pricing_rates import (  # noqa: E402, F401
    DEFAULT_RATE,
    MODEL_RATES,
    calculate_request_cost,
    calculate_request_cost_baseline,
    estimate_savings,
    get_price,
    get_rates,
)
