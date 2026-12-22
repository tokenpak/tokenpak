# SPDX-License-Identifier: Apache-2.0
"""Tests for OpenAI 12h and Gemini 4 dated 2027-01-12 cache pricing bands (PR-C4d)."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path

import pytest

from tokenpak.models import get_registry
from tokenpak.models._cache_pricing import model_rates
from tokenpak.models._pricing import PricingContext, select_rate_band
from tokenpak.proxy import prompt_builder

CATALOG_PATH = (
    Path(__file__).resolve().parents[2] / "tokenpak" / "models" / "data" / "seed_catalog.json"
)


def test_openai_gpt_5_6_and_6_have_12h_cache_write_band_with_source_url() -> None:
    data = json.loads(CATALOG_PATH.read_text(encoding="utf-8"))
    models = data["models"]
    checked = 0
    for mid, entry in models.items():
        if entry.get("provider") != "openai":
            continue
        if not (mid.startswith("gpt-5.6") or mid.startswith("gpt-6")):
            continue
        bands = entry.get("pricing_bands") or []
        if not bands:
            continue
        bands_12h = [
            b for b in bands if (b.get("selectors") or {}).get("cache_ttl_seconds") == 43200
        ]
        assert bands_12h, f"{mid} missing 43200s (12h) pricing band"
        for b in bands_12h:
            inp = b["rates"]["input"]
            assert b["rates"]["cache_write"] == round(inp * 2.5, 6)
            assert b["provenance"]["source_url"].startswith("https://")
        checked += 1
    assert checked >= 10

    # Verify model_rates exposes the 12h write rate on write_1h for gpt-6.3-astra
    info = get_registry().resolve("gpt-6.3-astra")
    rates = model_rates(info, 50_000)
    assert rates.write_5m == 10.0  # 30m 1.25x of $8
    assert rates.write_1h == 20.0  # 12h 2.5x of $8


def test_gemini_4_has_dated_2027_01_12_cache_band_and_source_url() -> None:
    reg = get_registry()
    for mid in ("gemini-4-carbon", "gemini-4-argon", "gemini-4-neon", "gemini-4-hydrogen"):
        info = reg.resolve(mid)
        assert info.rate_bands, f"{mid} missing pricing_bands"
        for band in info.rate_bands:
            assert band.source_url == "https://aistudio.google.com/docs/caching"

        before = select_rate_band(
            info.rate_bands,
            PricingContext(
                input_tokens=10_000,
                service_tier="standard",
            ),
            as_of=datetime(2026, 12, 21, tzinfo=timezone.utc),
        )
        assert before is not None
        assert (
            before.cache_write_per_mtok == info.input_per_mtok
        )  # 1.0x free write before 2027-01-12

        after = select_rate_band(
            info.rate_bands,
            PricingContext(
                input_tokens=10_000,
                service_tier="standard",
                cache_ttl_seconds=300,
            ),
            as_of=datetime(2027, 1, 12, 0, 0, 1, tzinfo=timezone.utc),
        )
        assert after is not None
        assert after.cache_ttl_seconds == 300
        assert after.cache_write_per_mtok == round(info.input_per_mtok * 1.25, 6)

        # Batch tier is excluded from the 2027-01-12 standard cache band.
        batch_after = select_rate_band(
            info.rate_bands,
            PricingContext(
                input_tokens=10_000,
                service_tier="batch",
                cache_ttl_seconds=300,
            ),
            as_of=datetime(2027, 1, 12, 0, 0, 1, tzinfo=timezone.utc),
        )
        assert batch_after is None


def test_prompt_builder_docstring_states_real_60_percent_1h_write_premium() -> None:
    doc = prompt_builder._cache_control_dict.__doc__ or ""
    assert "25% higher write cost" not in doc
    assert "60% higher write cost" in doc


def test_rate_band_positional_compatibility_and_dated_write_cost_propagation() -> None:
    from tokenpak.models._pricing import RateBand
    from tokenpak.telemetry.cost import CostEngine

    # Positional RateBand args remain backward-compatible (expires_at before effective_from).
    rb = RateBand(
        "pos-band",
        3.0,
        15.0,
        "official",
        "https://example.test/pricing",
        0.15,
        3.75,
        0,
        None,
        ("text",),
        ("text",),
        ("standard",),
        ("global",),
        300,
        "2026-12-21T00:00:00Z",
        "2027-12-31T00:00:00Z",
    )
    assert rb.expires_at == "2027-12-31T00:00:00Z"
    assert rb.effective_from is None

    # Ordinary Gemini 4 cache writes cost 1.0x before 2027-01-12 and 1.25x from 2027-01-12.
    info = get_registry().resolve("gemini-4-neon")
    pre_rates = model_rates(info, 10_000, as_of="2026-12-21T00:00:00Z")
    post_rates = model_rates(info, 10_000, as_of="2027-01-12T00:00:01Z")
    assert pre_rates.write == 3.0
    assert pre_rates.write_5m == 3.0
    assert post_rates.write == 3.75
    assert post_rates.write_5m == 3.75

    # CostEngine propagates event_ts explicitly as as_of so historical pricing
    # does not depend on wall-clock time.
    calc = CostEngine()
    pre_cost = calc.calculate(
        "gemini-4-neon",
        1_000_000,
        1_000_000,
        0,
        event_ts="2026-12-21T12:00:00Z",
        cache_write_tokens=1_000_000,
    )
    post_cost = calc.calculate(
        "gemini-4-neon",
        1_000_000,
        1_000_000,
        0,
        event_ts="2027-01-12T12:00:00Z",
        cache_write_tokens=1_000_000,
    )
    assert round(pre_cost.actual_cost, 4) == 3.0
    assert round(post_cost.actual_cost, 4) == 3.75

    # RateTable separates historical pre/post-cutoff Gemini 4 write rates by as_of
    # (including timezone-naive local ISO strings produced by monitor.db).
    from tokenpak.models._cache_pricing import RateTable

    table = RateTable()
    assert table.rates("gemini-4-neon", 10_000, as_of="2026-12-21T12:00:00Z").write == 3.0
    assert table.rates("gemini-4-neon", 10_000, as_of="2027-01-12T12:00:00Z").write == 3.75
    assert table.rates("gemini-4-neon", 10_000, as_of="2026-12-21T12:00:00").write == 3.0
    assert table.rates("gemini-4-neon", 10_000, as_of="2027-01-13T12:00:00").write == 3.75

    # PricingContext keeps the canonical workload field set (no as_of field) so
    # PricingQuote.sha256 fingerprints and **asdict(quote.context) unpacking remain stable.
    import hashlib
    from dataclasses import asdict

    from tokenpak.models._quote import quote_workload

    q = quote_workload(
        provider="openai",
        model="gpt-6.3-astra",
        input_tokens=50_000,
        input_modality="text",
        output_modality="text",
        service_tier="standard",
        region="global",
        cache_ttl_seconds=1800,
        as_of=datetime(2026, 12, 21, tzinfo=timezone.utc),
        max_age_seconds=86400 * 365,
    )
    assert "as_of" not in asdict(q.context)
    expected_payload = {
        "provider": q.provider,
        "model": q.model,
        "context": asdict(q.context),
        "band": q.band.to_mapping(),
        "as_of": q.as_of.isoformat(),
        "valid_until": q.valid_until.isoformat(),
        "unit_basis": "USD_PER_1M",
    }
    expected_sha = hashlib.sha256(
        json.dumps(
            expected_payload, sort_keys=True, separators=(",", ":"), allow_nan=False
        ).encode()
    ).hexdigest()
    assert q.sha256 == expected_sha

    # quote_workload selects dated bands using its own explicit as_of timestamp.
    from dataclasses import replace as dc_replace

    from tokenpak.models import ModelRegistry

    base_oai = get_registry().resolve("gpt-6.3-astra")
    base_band = base_oai.rate_bands[0]
    dated_model = dc_replace(
        base_oai,
        model_id="test-dated-model",
        rate_bands=(
            dc_replace(
                base_band,
                band_id="dated-pre",
                cache_ttl_seconds=300,
                cache_write_per_mtok=2.0,
                expires_at="2027-01-12T00:00:00Z",
                effective_from=None,
            ),
            dc_replace(
                base_band,
                band_id="dated-post",
                cache_ttl_seconds=300,
                cache_write_per_mtok=2.5,
                expires_at=None,
                effective_from="2027-01-12T00:00:00Z",
            ),
        ),
    )
    dated_reg = ModelRegistry()
    dated_reg._models["test-dated-model"] = dated_model

    q_pre = quote_workload(
        provider="openai",
        model="test-dated-model",
        input_tokens=50_000,
        input_modality="text",
        output_modality="text",
        service_tier="standard",
        region="global",
        cache_ttl_seconds=300,
        as_of=datetime(2027, 1, 11, 23, 59, tzinfo=timezone.utc),
        max_age_seconds=86400 * 365,
        registry=dated_reg,
    )
    q_post = quote_workload(
        provider="openai",
        model="test-dated-model",
        input_tokens=50_000,
        input_modality="text",
        output_modality="text",
        service_tier="standard",
        region="global",
        cache_ttl_seconds=300,
        as_of=datetime(2027, 1, 12, 0, 1, tzinfo=timezone.utc),
        max_age_seconds=86400 * 365,
        registry=dated_reg,
    )
    assert q_pre.band.band_id == "dated-pre"
    assert q_pre.band.cache_write_per_mtok == 2.0
    assert q_post.band.band_id == "dated-post"
    assert q_post.band.cache_write_per_mtok == 2.5


def test_r5_dated_pricing_callers_local_tz_boundary_and_malformed_timestamps(
    tmp_path: Path,
) -> None:
    """Covers Claude R4 P2-2 & P2-5:
    - _normalize_as_of safely returns None on out-of-range/malformed timestamps.
    - Naive timestamps near the 2027-01-12T00:00:00Z cutoff convert via local tz, not UTC.
    - Production callers run_cache_audit, optimize._add_ledger, and pricing_rates._ledger_costs
      propagate row timestamp as_of across the Gemini 4 cutoff without crashing on bad rows.
    """
    import sqlite3
    from datetime import timedelta

    from tokenpak.cli.commands import optimize as opt_cmd
    from tokenpak.models import _cache_pricing
    from tokenpak.proxy.cache_audit import run_cache_audit
    from tokenpak.telemetry import pricing_rates

    # 1. Malformed / out-of-range timestamps never raise (ValueError, OverflowError, OSError).
    for bad in ("0001-01-01T00:00:00+01:00", "9999-12-31T23:00:00-02:00", "not-a-timestamp", ""):
        assert _cache_pricing._normalize_as_of(bad) is None

    # 2. Naive local timestamp ±1 minute around exact UTC cutoff selects the right band!
    cutoff_utc = datetime(2027, 1, 12, 0, 0, tzinfo=timezone.utc)
    local_before = (cutoff_utc.astimezone() - timedelta(minutes=1)).replace(tzinfo=None).isoformat()
    local_after = (cutoff_utc.astimezone() + timedelta(minutes=1)).replace(tzinfo=None).isoformat()
    rt = _cache_pricing.RateTable()
    r_before = rt.rates("gemini-4-neon", 50_000, as_of=local_before)
    r_after = rt.rates("gemini-4-neon", 50_000, as_of=local_after)
    assert r_before.write == pytest.approx(r_before.input)
    assert r_after.write == pytest.approx(r_after.input * 1.25)

    # 3. Production ledger callers: run_cache_audit, pricing_rates._ledger_costs, optimize._add_ledger
    def _make_ledger(db_file: Path, ts_value: str) -> sqlite3.Connection:
        conn = sqlite3.connect(str(db_file))
        conn.row_factory = sqlite3.Row
        conn.execute(
            """
            CREATE TABLE requests (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                timestamp TEXT,
                status_code INTEGER,
                model TEXT,
                session_id TEXT,
                ttfb_ms REAL,
                stream_duration_ms REAL,
                input_tokens INTEGER,
                output_tokens INTEGER,
                provider_input_tokens INTEGER,
                provider_output_tokens INTEGER,
                cache_read_tokens INTEGER,
                cache_creation_tokens INTEGER,
                cache_creation_5m_tokens INTEGER,
                cache_creation_1h_tokens INTEGER,
                provider_cache_read_tokens INTEGER,
                provider_cache_creation_tokens INTEGER,
                provider_cache_creation_5m_tokens INTEGER,
                provider_cache_creation_1h_tokens INTEGER,
                cache_source TEXT,
                tokens_saved INTEGER
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                timestamp TEXT,
                event_type TEXT,
                estimated_lost_savings_usd REAL
            )
            """
        )
        conn.execute(
            """
            INSERT INTO requests (
                timestamp, status_code, model, session_id, ttfb_ms, stream_duration_ms,
                input_tokens, output_tokens, provider_input_tokens, provider_output_tokens,
                cache_read_tokens, cache_creation_tokens, cache_creation_5m_tokens,
                cache_creation_1h_tokens, provider_cache_read_tokens,
                provider_cache_creation_tokens, provider_cache_creation_5m_tokens,
                provider_cache_creation_1h_tokens, cache_source, tokens_saved
            ) VALUES (?, 200, 'gemini-4-neon', 's1', 10.0, 50.0,
                      10000, 1000, 10000, 1000,
                      0, 1000000, 0, 0,
                      0, 1000000, 0, 0, 'provider', 0)
            """,
            (ts_value,),
        )
        conn.commit()
        return conn

    db_pre = tmp_path / "ledger_pre.db"
    db_post = tmp_path / "ledger_post.db"
    db_bad = tmp_path / "ledger_bad.db"
    conn_pre = _make_ledger(db_pre, "2027-01-11T12:00:00Z")
    conn_post = _make_ledger(db_post, "2027-01-13T12:00:00Z")
    conn_bad = _make_ledger(db_bad, "0001-01-01T00:00:00+01:00")
    try:
        # 3a. run_cache_audit (hours=None reads all historical rows)
        audit_pre = run_cache_audit(db_pre, hours=None)
        audit_post = run_cache_audit(db_post, hours=None)
        audit_bad = run_cache_audit(db_bad, hours=None)
        assert audit_pre["summary"]["cache_write_overhead_usd"] == pytest.approx(0.0)
        assert audit_post["summary"]["cache_write_overhead_usd"] > 0.0
        assert audit_bad["summary"]["requests"] == 1

        # 3b. pricing_rates._ledger_costs (windows=[None] reads all rows)
        lc_pre = pricing_rates._ledger_costs(conn_pre, [None])[0]["gemini-4-neon"]
        lc_post = pricing_rates._ledger_costs(conn_post, [None])[0]["gemini-4-neon"]
        lc_bad = pricing_rates._ledger_costs(conn_bad, [None])[0]["gemini-4-neon"]
        assert lc_post.cost > lc_pre.cost
        assert lc_bad.requests == 1

        # 3c. optimize._add_ledger (patch requests_since so historical test rows match)
        orig_since = opt_cmd.requests_since
        opt_cmd.requests_since = lambda _secs: ("1", [])
        try:
            found_pre: dict = {"current_model": None}
            found_post: dict = {"current_model": None}
            found_bad: dict = {"current_model": None}
            opt_cmd._add_ledger(conn_pre, found_pre)
            opt_cmd._add_ledger(conn_post, found_post)
            opt_cmd._add_ledger(conn_bad, found_bad)
            assert found_post["cost_per_request"] > found_pre["cost_per_request"]
            assert found_bad["current_model"] == "gemini-4-neon"
        finally:
            opt_cmd.requests_since = orig_since
    finally:
        conn_pre.close()
        conn_post.close()
        conn_bad.close()


def test_pricing_context_omits_as_of_and_supports_asdict_requoting_with_dated_bands() -> None:
    """PricingContext stays free of as_of so **asdict(quote.context) composes with as_of."""
    from dataclasses import asdict
    from dataclasses import replace as dc_replace

    from tokenpak.models import ModelRegistry, estimate_cost
    from tokenpak.models._quote import quote_workload

    # (a) PricingContext and PricingQuote.context expose only the canonical workload fields.
    default_ctx_dict = asdict(PricingContext())
    assert "as_of" not in default_ctx_dict
    assert set(default_ctx_dict) == {
        "input_tokens",
        "input_modality",
        "output_modality",
        "service_tier",
        "region",
        "cache_ttl_seconds",
    }

    initial_quote = quote_workload(
        provider="openai",
        model="gpt-6.3-astra",
        input_tokens=50_000,
        input_modality="text",
        output_modality="text",
        service_tier="standard",
        region="global",
        cache_ttl_seconds=1800,
        as_of=datetime(2026, 12, 21, tzinfo=timezone.utc),
        max_age_seconds=86400 * 365,
    )
    assert "as_of" not in asdict(initial_quote.context)

    # (b) Re-quoting via **asdict(quote.context) plus an explicit as_of succeeds without
    # TypeError and selects pre-2027-01-12 (1.0x) vs post-2027-01-12 (1.25x) dated bands.
    requoted = quote_workload(
        provider=initial_quote.provider,
        model=initial_quote.model,
        **asdict(initial_quote.context),
        as_of=datetime(2026, 12, 22, tzinfo=timezone.utc),
        max_age_seconds=86400 * 365,
    )
    assert requoted.band == initial_quote.band

    base_oai = get_registry().resolve("gpt-6.3-astra")
    base_band = base_oai.rate_bands[0]
    dated_model = dc_replace(
        base_oai,
        model_id="test-dated-requote-model",
        rate_bands=(
            dc_replace(
                base_band,
                band_id="dated-pre-2027-01-12",
                input_per_mtok=3.0,
                cache_ttl_seconds=300,
                cache_write_per_mtok=3.0,
                expires_at="2027-01-12T00:00:00Z",
                effective_from=None,
            ),
            dc_replace(
                base_band,
                band_id="dated-post-2027-01-12",
                input_per_mtok=3.0,
                cache_ttl_seconds=300,
                cache_write_per_mtok=3.75,
                expires_at=None,
                effective_from="2027-01-12T00:00:00Z",
            ),
        ),
    )
    dated_reg = ModelRegistry()
    dated_reg._models["test-dated-requote-model"] = dated_model

    pre_quote = quote_workload(
        provider="openai",
        model="test-dated-requote-model",
        input_tokens=50_000,
        input_modality="text",
        output_modality="text",
        service_tier="standard",
        region="global",
        cache_ttl_seconds=300,
        as_of=datetime(2027, 1, 11, 23, 59, tzinfo=timezone.utc),
        max_age_seconds=86400 * 365,
        registry=dated_reg,
    )
    assert "as_of" not in asdict(pre_quote.context)
    assert pre_quote.band.cache_write_per_mtok == 3.0  # 1.0x before 2027-01-12

    post_quote = quote_workload(
        provider=pre_quote.provider,
        model=pre_quote.model,
        **asdict(pre_quote.context),
        as_of=datetime(2027, 1, 12, 0, 1, tzinfo=timezone.utc),
        max_age_seconds=86400 * 365,
        registry=dated_reg,
    )
    assert post_quote.band.cache_write_per_mtok == 3.75  # 1.25x from 2027-01-12

    # Gemini 4 dated 2027-01-12 cache write transition remains 1.0x -> 1.25x across
    # rate_band_for, model_rates, and estimate_cost with explicit as_of.
    gem_info = get_registry().resolve("gemini-4-neon")
    pre_ts = datetime(2027, 1, 11, 23, 59, tzinfo=timezone.utc)
    post_ts = datetime(2027, 1, 12, 0, 1, tzinfo=timezone.utc)
    pre_band = gem_info.rate_band_for(
        PricingContext(input_tokens=10_000, service_tier="standard"),
        as_of=pre_ts,
    )
    post_band = gem_info.rate_band_for(
        PricingContext(input_tokens=10_000, service_tier="standard", cache_ttl_seconds=300),
        as_of=post_ts,
    )
    assert pre_band is not None and pre_band.cache_write_per_mtok == 3.0
    assert post_band is not None and post_band.cache_write_per_mtok == 3.75
    assert model_rates(gem_info, 10_000, as_of=pre_ts).write == 3.0
    assert model_rates(gem_info, 10_000, as_of=post_ts).write == 3.75
    assert estimate_cost(
        "gemini-4-neon",
        1_000_000,
        0,
        cache_creation_tokens=1_000_000,
        as_of=pre_ts,
    ) == pytest.approx(3.0)
    assert estimate_cost(
        "gemini-4-neon",
        1_000_000,
        0,
        cache_creation_tokens=1_000_000,
        as_of=post_ts,
    ) == pytest.approx(3.75)

    # Custom duck-typed registries whose model stub implements the legacy 1-arg
    # rate_band_for(context) signature continue to work cleanly with quote_workload.
    class _LegacyModelStub:
        model_id = "gpt-6.3-astra"
        provider = "openai"
        source = "seed"

        def __init__(self, band):
            self._band = band

        def rate_band_for(self, context: PricingContext):
            return self._band if self._band.matches(context) else None

    class _LegacyRegistryStub:
        def __init__(self, stub):
            self._stub = stub

        def resolve(self, model: str):
            return self._stub

    legacy_quote = quote_workload(
        provider=initial_quote.provider,
        model=initial_quote.model,
        **asdict(initial_quote.context),
        as_of=initial_quote.as_of,
        max_age_seconds=86400 * 365,
        registry=_LegacyRegistryStub(_LegacyModelStub(initial_quote.band)),
    )
    assert legacy_quote.sha256 == initial_quote.sha256
