# SPDX-License-Identifier: Apache-2.0
"""Integrity tests for the model pricing / context-window catalog.

These tests are deliberately model-name-agnostic: they walk the loaded
registry/catalog data structures rather than enumerating specific model
ids, so a future catalog refresh that adds or drops a model can't
silently fall outside what these checks cover. They exist to make catalog
staleness (a new model generation shipping without a priced seed row, or
an unwindowed shadow target) CI-detectable instead of a silent gap that
only surfaces as a wrong or missing cost number downstream.

Not attempted here: a hard reverse-direction gate (every context_windows
entry must have a matching explicit ``models`` row). Several pre-existing,
intentional entries rely on family-rule inference rather than an explicit
seed row (e.g. generic Anthropic aliases like ``claude-opus-4``,
``claude-sonnet-4``) — that's how the registry's family-inference design
is meant to work, so enforcing the reverse direction would false-positive
on working-as-intended data.
"""

from __future__ import annotations

import json
import re
from datetime import date, datetime, timezone
from pathlib import Path

from tokenpak.models import get_registry
from tokenpak.telemetry.pricing import _STALENESS_DAYS

_DATE_SUFFIX_RE = re.compile(r"-\d{8}$")
_SEED_CATALOG_PATH = Path(__file__).parent.parent / "models" / "data" / "seed_catalog.json"


def _seed_catalog_raw() -> dict:
    """Load the raw seed catalog JSON directly (not via the cached registry
    singleton), so these tests see exactly what's committed on disk."""
    return json.loads(_SEED_CATALOG_PATH.read_text(encoding="utf-8"))


class TestCatalogFreshness:
    def test_catalog_freshness(self):
        """_meta.updated must be a real ISO date within the staleness window
        that tokenpak.telemetry.pricing already warns on."""
        raw = _seed_catalog_raw()
        updated = raw.get("_meta", {}).get("updated")
        assert updated, "_meta.updated is missing from the seed catalog"
        updated_date = date.fromisoformat(updated)
        age_days = (datetime.now(timezone.utc).date() - updated_date).days
        assert 0 <= age_days <= _STALENESS_DAYS, (
            f"_meta.updated ({updated}) is {age_days} days old — refresh the "
            f"catalog and bump _meta.updated (staleness window is "
            f"{_STALENESS_DAYS} days)"
        )


class TestShadowTargetsFullyPriced:
    def test_shadow_targets_are_fully_priced_and_windowed(self):
        """Every shadow-mode target model must resolve to an explicit seed
        pricing row AND a known context window. Shadow requests silently
        compare live traffic against these models — an unpriced or
        unwindowed shadow target would corrupt that comparison without
        raising anywhere."""
        raw = _seed_catalog_raw()
        registry = get_registry()
        shadow_targets = raw.get("shadow_targets", {})
        assert shadow_targets, "seed catalog has no shadow_targets to check"
        for shadow_key, target in shadow_targets.items():
            model = target.get("model", "")
            info = registry.resolve(model)
            assert info.source == "seed", (
                f"shadow target {shadow_key!r} -> {model!r} does not resolve to an "
                f"explicit seed pricing row (source={info.source!r})"
            )
            assert registry.get_max_context(model) is not None, (
                f"shadow target {shadow_key!r} -> {model!r} has no context window"
            )


class TestAllServedModelsPriced:
    def test_all_served_models_have_positive_pricing(self):
        """Every model the registry serves must have a positive input and
        output rate — a zero or missing rate would silently zero out cost
        telemetry for that model."""
        registry = get_registry()
        models = registry.all_models()
        assert models, "registry returned no models"
        for info in models:
            assert info.input_per_mtok > 0, f"{info.model_id}: input_per_mtok must be > 0"
            assert info.output_per_mtok > 0, f"{info.model_id}: output_per_mtok must be > 0"


class TestRatesByPromptSize:
    def test_the_first_band_has_the_scalar_rates(self):
        """Callers without a prompt size must get the price of a short prompt."""
        checked = 0
        for info in get_registry().all_models():
            first = [band for band in info.rate_bands if band.min_input_tokens == 0]
            if not first:
                continue
            band = min(first, key=lambda b: b.cache_ttl_seconds or 0)
            checked += 1
            assert (
                band.input_per_mtok,
                band.output_per_mtok,
                band.cache_read_per_mtok,
                band.cache_write_per_mtok,
            ) == (
                info.input_per_mtok,
                info.output_per_mtok,
                info.cache_read_per_mtok,
                info.cache_write_per_mtok,
            ), info.model_id
        assert checked

    def test_a_longer_prompt_never_costs_less_per_token(self):
        longer = 0
        for info in get_registry().all_models():
            sizes = sorted({band.min_input_tokens for band in info.rate_bands} | {0})
            for size, following in zip(sizes, sizes[1:]):
                low, high = info.for_prompt(size), info.for_prompt(following)
                longer += 1
                assert high.input_per_mtok > low.input_per_mtok, info.model_id
                assert high.output_per_mtok > low.output_per_mtok, info.model_id
                for rate in ("cache_read_per_mtok", "cache_write_per_mtok"):
                    below, above = getattr(low, rate), getattr(high, rate)
                    assert (above is None) is (below is None), info.model_id
                    assert below is None or above > below, info.model_id
        assert longer


class TestAnthropicSeedModelsHaveContextWindows:
    def test_anthropic_dateless_seed_models_have_context_windows(self):
        """Every dateless, explicit Anthropic seed row must resolve a
        context window. Scoped to Anthropic only, and to non-date-suffixed
        ids: TestPricedModelsHaveContextWindows covers every provider, and legacy
        date-suffixed snapshot rows are intentionally not enumerated in
        context_windows (their dateless family alias carries the window
        instead)."""
        raw = _seed_catalog_raw()
        registry = get_registry()
        models_raw = raw.get("models", {})
        checked = 0
        for model_id, data in models_raw.items():
            if data.get("provider") != "anthropic":
                continue
            if _DATE_SUFFIX_RE.search(model_id):
                continue
            checked += 1
            assert registry.get_max_context(model_id) is not None, (
                f"{model_id}: dateless Anthropic seed row has no context window"
            )
        assert checked > 0, "no dateless Anthropic seed rows found to check"


#: Priced models without a context window, and why. Every other priced model
#: needs its own ``context_windows`` entry: without one, TokenPakGuard cannot
#: apply its percentage limits to the model.
_NO_WINDOW = {
    "codex": "not a provider model id; its alias codex-mini-latest retired on 2026-02-12",
    "gemini-2-flash": "not a provider model id; its alias gemini-2.0-flash has the window",
    "gemini-3-pro": "not a provider model id; its alias gemini-3-pro-preview retired on 2026-03-09",
}


class TestPricedModelsHaveContextWindows:
    def test_each_priced_model_has_its_own_window_or_a_reason(self):
        """An entry under the model's own id (a date at its end aside) is needed.
        A window from the longest-prefix rule can be that of another model."""
        raw = _seed_catalog_raw()
        windows = raw["context_windows"]
        missing = [
            model_id
            for model_id in raw["models"]
            if model_id not in windows and _DATE_SUFFIX_RE.sub("", model_id) not in windows
        ]
        assert sorted(missing) == sorted(_NO_WINDOW), (
            "add the maximum input tokens that the provider publishes to context_windows, "
            "or add the model to _NO_WINDOW with the reason"
        )

    def test_a_model_without_a_window_does_not_get_that_of_another_model(self):
        registry = get_registry()
        for model_id in _NO_WINDOW:
            assert registry.get_max_context(model_id) is None, model_id

    def test_current_openai_windows_are_the_published_input_limits(self):
        """From developers.openai.com/api/docs/models/<model> on 2026-12-29. The
        names in the last rows have no price; a prefix would give them the
        window of another model."""
        registry = get_registry()
        for window, names in {
            922_000: "gpt-6.3-astra gpt-6.2-astra gpt-6-astra gpt-6.2-sol gpt-6.1-sol gpt-6-sol "
            "gpt-6.1-terra gpt-6-luna gpt-5.6 gpt-5.6-sol gpt-5.6-terra gpt-5.6-luna",
            1_050_000: "gpt-5.5 gpt-5.5-pro gpt-5.4 gpt-5.4-pro",
            400_000: "gpt-5.2 gpt-5.2-pro gpt-5.1 gpt-5.1-codex gpt-5-pro",
            272_000: "gpt-5.4-mini gpt-5.4-nano gpt-5.3-codex gpt-5.2-codex gpt-5 gpt-5-mini "
            "gpt-5-nano gpt-5-codex gpt-5.6-cyber",
            128_000: "gpt-5.3 gpt-5.3-codex-spark gpt-5.3-chat-latest gpt-5.2-chat-latest "
            "gpt-5.1-chat-latest gpt-5-chat-latest",
        }.items():
            for name in names.split():
                assert registry.get_max_context(name) == window, name
                assert registry.get_max_context(f"openai/{name}") == window, name
