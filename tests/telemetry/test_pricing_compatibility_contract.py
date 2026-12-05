"""Focused compatibility tests for the versioned pricing store."""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import pytest

from tokenpak.telemetry import cost as cost_module
from tokenpak.telemetry.cost import (
    CURRENT_EFFECTIVE_DATE,
    CURRENT_PRICING_VERSION,
    PROVENANCE_CUSTOM,
    PROVENANCE_FALLBACK,
    PROVENANCE_SEED_REFRESH,
    UNIT_BASIS_USD_PER_1K,
    UNKNOWN_METADATA,
    CostEngine,
    Pricing,
    PricingRefreshCollisionError,
    PricingRefreshUnavailableError,
    StalePricingRefreshPlanError,
    UnknownPricingUnitError,
    calculate_baseline,
)

LEGACY_DDL = """
CREATE TABLE tp_pricing (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    version        TEXT    NOT NULL,
    effective_date DATE    NOT NULL,
    provider       TEXT    NOT NULL,
    model          TEXT    NOT NULL,
    input_rate     REAL    NOT NULL,
    output_rate    REAL    NOT NULL,
    currency       TEXT    NOT NULL DEFAULT 'USD',
    source         TEXT    NOT NULL DEFAULT 'official',
    created_at     DATETIME DEFAULT CURRENT_TIMESTAMP
)
"""


def _legacy_db(path: Path, rows: list[tuple[object, ...]]) -> None:
    with sqlite3.connect(path) as conn:
        conn.execute(LEGACY_DDL)
        conn.executemany(
            """INSERT INTO tp_pricing
               (version, effective_date, provider, model, input_rate, output_rate, source)
               VALUES (?, ?, ?, ?, ?, ?, ?)""",
            rows,
        )


def _row(
    *,
    version: str = "legacy-v1",
    effective_date: str = "2026-01-01",
    provider: str = "custom-provider",
    model: str = "custom-model",
    input_rate: float = 1.25,
    output_rate: float = 6.5,
    source: str = "operator-file",
) -> tuple[object, ...]:
    return (version, effective_date, provider, model, input_rate, output_rate, source)


def _plan_one(engine: CostEngine, key: str = "openai/gpt-4o-mini") -> dict[str, object]:
    return engine.plan_seed_refresh(selected_models=[key], overrides={key: True})


def test_pricing_positional_api_remains_usd_per_1k() -> None:
    pricing = Pricing("custom", "model", 1.5, 7.5, "v1", "2026-01-01")
    assert pricing.input_per_token == pytest.approx(0.0015)
    assert pricing.output_per_token == pytest.approx(0.0075)
    assert calculate_baseline(1_000, 0, pricing) == pytest.approx(1.5)
    assert pricing.provenance == UNKNOWN_METADATA
    assert pricing.unit_basis == UNKNOWN_METADATA


def test_fresh_database_seeds_through_receipted_per_million_normalization(tmp_path: Path) -> None:
    db = tmp_path / "fresh.db"
    engine = CostEngine(str(db))

    pricing = engine.get_pricing("gpt-4o-mini")
    result = engine.calculate("gpt-4o-mini", 1_000_000, 1_000_000, 0)
    assert pricing.input_rate == pytest.approx(0.00015)
    assert pricing.output_rate == pytest.approx(0.00060)
    assert result.actual_cost == pytest.approx(0.15)
    assert pricing.provenance == PROVENANCE_SEED_REFRESH
    assert pricing.unit_basis == UNIT_BASIS_USD_PER_1K

    with sqlite3.connect(db) as conn:
        stored = conn.execute(
            "SELECT input_rate, provenance, unit_basis FROM tp_pricing WHERE model='gpt-4o-mini'"
        ).fetchone()
        receipt_count = conn.execute("SELECT COUNT(*) FROM tp_pricing_refresh_receipts").fetchone()[
            0
        ]
        unique_indexes = [
            row[1] for row in conn.execute("PRAGMA index_list(tp_pricing)") if row[2] and not row[4]
        ]
        unique_columns = [
            tuple(column[2] for column in conn.execute(f"PRAGMA index_info('{name}')"))
            for name in unique_indexes
        ]
    assert stored is not None
    assert stored[0] == pytest.approx(0.00015)
    assert stored[1:] == (PROVENANCE_SEED_REFRESH, UNIT_BASIS_USD_PER_1K)
    assert receipt_count == 1
    assert ("version", "provider", "model") in unique_columns


def test_fresh_fallback_is_known_and_strict_safe(tmp_path: Path) -> None:
    engine = CostEngine(str(tmp_path / "fallback.db"), strict_unknown_units=True)
    pricing = engine.get_pricing("model-that-does-not-exist")
    assert pricing.input_rate == pytest.approx(0.003)
    assert pricing.output_rate == pytest.approx(0.015)
    assert pricing.provenance == PROVENANCE_FALLBACK
    assert pricing.unit_basis == UNIT_BASIS_USD_PER_1K


def test_populated_initialization_is_schema_only_and_preserves_history(tmp_path: Path) -> None:
    db = tmp_path / "populated.db"
    original = _row()
    _legacy_db(db, [original])

    CostEngine(str(db))

    with sqlite3.connect(db) as conn:
        rows = conn.execute(
            """SELECT version, effective_date, provider, model, input_rate,
                      output_rate, source, provenance, unit_basis
               FROM tp_pricing ORDER BY id"""
        ).fetchall()
        receipt_count = conn.execute("SELECT COUNT(*) FROM tp_pricing_refresh_receipts").fetchone()[
            0
        ]
    assert rows == [original + (None, None)]
    assert receipt_count == 0


def test_auto_seed_skips_when_another_writer_populates_the_init_gap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = tmp_path / "init-race.db"
    original_plan = CostEngine.plan_seed_refresh
    injected = False

    def populate_before_plan(
        self: CostEngine, *args: object, **kwargs: object
    ) -> dict[str, object]:
        nonlocal injected
        if kwargs.get("require_empty") and not injected:
            injected = True
            with sqlite3.connect(self.db_path) as conn:
                conn.execute(
                    """INSERT INTO tp_pricing
                       (version, effective_date, provider, model, input_rate, output_rate,
                        source, provenance, unit_basis)
                       VALUES ('custom-v1', '2026-09-06', 'custom', 'race-winner',
                               1.0, 2.0, 'operator', 'CUSTOM', 'USD_PER_1K')"""
                )
        return original_plan(self, *args, **kwargs)

    monkeypatch.setattr(CostEngine, "plan_seed_refresh", populate_before_plan)
    engine = CostEngine(str(db))
    assert engine.get_pricing("race-winner").input_rate == pytest.approx(1.0)
    with sqlite3.connect(db) as conn:
        rows = conn.execute("SELECT model FROM tp_pricing ORDER BY id").fetchall()
        receipts = conn.execute("SELECT COUNT(*) FROM tp_pricing_refresh_receipts").fetchone()[0]
    assert rows == [("race-winner",)]
    assert receipts == 0


def test_concurrent_empty_initializers_seed_once(tmp_path: Path) -> None:
    db = tmp_path / "concurrent-empty.db"
    with ThreadPoolExecutor(max_workers=2) as pool:
        engines = list(pool.map(lambda _unused: CostEngine(str(db)), range(2)))
    assert all(
        engine.get_pricing("gpt-4o-mini").input_rate == pytest.approx(0.00015) for engine in engines
    )
    with sqlite3.connect(db) as conn:
        row_count = conn.execute("SELECT COUNT(*) FROM tp_pricing").fetchone()[0]
        distinct_count = conn.execute(
            "SELECT COUNT(*) FROM (SELECT version, provider, model FROM tp_pricing GROUP BY 1,2,3)"
        ).fetchone()[0]
        receipt_count = conn.execute("SELECT COUNT(*) FROM tp_pricing_refresh_receipts").fetchone()[
            0
        ]
    assert row_count == distinct_count == len(cost_module.SEED_PRICING)
    assert receipt_count == 1


def test_legacy_units_stay_numeric_and_strict_mode_refuses_unknown(tmp_path: Path) -> None:
    db = tmp_path / "legacy.db"
    _legacy_db(
        db,
        [
            _row(
                provider="openai",
                model="gpt-4o-mini",
                input_rate=0.15,
                output_rate=0.60,
            )
        ],
    )
    legacy = CostEngine(str(db))
    pricing = legacy.get_pricing("gpt-4o-mini")
    assert pricing.input_rate == pytest.approx(0.15)
    assert pricing.unit_basis == UNKNOWN_METADATA
    assert legacy.calculate("gpt-4o-mini", 1_000_000, 1_000_000, 0).actual_cost == pytest.approx(
        150.0
    )

    strict = CostEngine(str(db), strict_unknown_units=True)
    with pytest.raises(UnknownPricingUnitError, match="unit basis is unknown"):
        strict.get_pricing("gpt-4o-mini")


def test_add_pricing_is_custom_usd_per_1k_regardless_of_labels(tmp_path: Path) -> None:
    engine = CostEngine(str(tmp_path / "custom.db"))
    engine.add_pricing(
        "odd-provider",
        "custom-priced-model",
        1.25,
        8.75,
        version="official-looking",
        source="seed-looking",
    )
    pricing = engine.get_pricing("custom-priced-model")
    assert pricing.input_per_token == pytest.approx(0.00125)
    assert pricing.provenance == PROVENANCE_CUSTOM
    assert pricing.unit_basis == UNIT_BASIS_USD_PER_1K


def test_duplicate_rows_open_without_deletion_and_refresh_refuses(tmp_path: Path) -> None:
    db = tmp_path / "duplicates.db"
    _legacy_db(db, [_row(input_rate=1.0), _row(input_rate=2.0)])
    engine = CostEngine(str(db))

    assert engine.get_pricing("custom-model").input_rate == pytest.approx(2.0)
    with sqlite3.connect(db) as conn:
        assert conn.execute("SELECT COUNT(*) FROM tp_pricing").fetchone()[0] == 2
    with pytest.raises(PricingRefreshUnavailableError, match="duplicate key preserved"):
        _plan_one(engine)


def test_partial_unique_index_does_not_authorize_refresh(tmp_path: Path) -> None:
    db = tmp_path / "partial-index.db"
    _legacy_db(db, [_row()])
    with sqlite3.connect(db) as conn:
        conn.execute(
            """CREATE UNIQUE INDEX idx_tp_pricing_unique
               ON tp_pricing(version, provider, model)
               WHERE provider <> ''"""
        )

    engine = CostEngine(str(db))
    assert engine.get_pricing("custom-model").input_rate == pytest.approx(1.25)
    with pytest.raises(PricingRefreshUnavailableError, match="correctly shaped unique index"):
        _plan_one(engine)
    with sqlite3.connect(db) as conn:
        index = conn.execute(
            "SELECT sql FROM sqlite_master WHERE name='idx_tp_pricing_unique'"
        ).fetchone()[0]
        assert "WHERE provider <> ''" in index
        assert conn.execute("SELECT COUNT(*) FROM tp_pricing").fetchone()[0] == 1


def test_expression_unique_index_does_not_authorize_refresh(tmp_path: Path) -> None:
    db = tmp_path / "expression-index.db"
    _legacy_db(db, [_row()])
    with sqlite3.connect(db) as conn:
        conn.execute(
            """CREATE UNIQUE INDEX idx_tp_pricing_unique
               ON tp_pricing(version, provider, model, lower(source))"""
        )
    engine = CostEngine(str(db))
    assert engine.get_pricing("custom-model").input_rate == pytest.approx(1.25)
    with pytest.raises(PricingRefreshUnavailableError, match="correctly shaped unique index"):
        _plan_one(engine)


def test_plan_requires_every_override_and_is_json_serializable(tmp_path: Path) -> None:
    db = tmp_path / "plan.db"
    _legacy_db(db, [_row()])
    engine = CostEngine(str(db))
    with pytest.raises(cost_module.PricingRefreshError, match="explicit apply/skip"):
        engine.plan_seed_refresh(selected_models=["openai/gpt-4o-mini"], overrides={})

    plan = _plan_one(engine)
    assert json.loads(json.dumps(plan, sort_keys=True))["plan_hash"] == plan["plan_hash"]
    assert plan["pricing_row_count"] == 1
    assert plan["schema_columns"]
    assert plan["indexes"]
    selected = plan["selected_rows"][0]
    assert selected["seed_unit_basis"] == "USD_PER_1M"
    assert selected["seed"]["input_rate"] == pytest.approx(0.15)
    assert selected["target"]["input_rate"] == pytest.approx(0.00015)
    assert selected["target"]["unit_basis"] == UNIT_BASIS_USD_PER_1K


def test_plan_exposes_selected_seed_fuzzy_shadowing(tmp_path: Path) -> None:
    db = tmp_path / "selected-shadowing.db"
    _legacy_db(db, [_row()])
    engine = CostEngine(str(db))
    keys = ["openai/gpt-5", "openai/gpt-5.6"]
    plan = engine.plan_seed_refresh(
        selected_models=keys,
        overrides={key: True for key in keys},
    )
    gpt5_shadowing = plan["shadowing"]["openai/gpt-5"]
    assert any(
        row["model"] == "gpt-5.6" and "selected_fuzzy_model" in row["relations"]
        for row in gpt5_shadowing
    )


def test_exact_key_collision_requires_skip_or_distinct_version(tmp_path: Path) -> None:
    db = tmp_path / "collision.db"
    _legacy_db(
        db,
        [
            _row(
                version=CURRENT_PRICING_VERSION,
                effective_date="2025-01-01",
                provider="openai",
                model="gpt-4o-mini",
                source="dev",
            )
        ],
    )
    engine = CostEngine(str(db))
    key = "openai/gpt-4o-mini"
    with pytest.raises(PricingRefreshCollisionError, match="distinct version"):
        engine.plan_seed_refresh(
            selected_models=[key],
            overrides={key: True},
            effective_date="2030-01-01",
        )

    skipped = engine.plan_seed_refresh(selected_models=[key], overrides={key: False})
    assert skipped["insert_keys"] == []
    distinct = engine.plan_seed_refresh(
        selected_models=[key],
        overrides={key: True},
        version="2026.09-revised",
        effective_date="2030-01-01",
    )
    assert distinct["insert_keys"] == [key]


def test_refresh_preserves_old_date_version_rows_and_surfaces_metadata(tmp_path: Path) -> None:
    db = tmp_path / "history.db"
    old = _row(
        version="legacy-v1",
        effective_date="2026-01-01",
        provider="openai",
        model="gpt-4o-mini",
        input_rate=0.15,
        output_rate=0.60,
    )
    _legacy_db(db, [old])
    engine = CostEngine(str(db))
    plan = _plan_one(engine)
    assert plan["shadowing"]["openai/gpt-4o-mini"]
    assert engine.apply_seed_refresh(plan)["status"] == "applied"

    historical = engine.get_pricing("gpt-4o-mini", "2026-01-02")
    current = engine.get_pricing("gpt-4o-mini", CURRENT_EFFECTIVE_DATE)
    assert historical.input_rate == pytest.approx(0.15)
    assert historical.unit_basis == UNKNOWN_METADATA
    assert current.input_rate == pytest.approx(0.00015)
    assert current.unit_basis == UNIT_BASIS_USD_PER_1K
    with engine._connect() as conn:
        by_version = engine._get_pricing_by_version(conn, "gpt-4o-mini", "legacy-v1")
    assert by_version is not None
    assert by_version.input_rate == pytest.approx(0.15)

    rows = engine.list_pricing()
    legacy_row = next(row for row in rows if row["version"] == "legacy-v1")
    fresh_row = next(row for row in rows if row["version"] == CURRENT_PRICING_VERSION)
    assert legacy_row["unit_basis"] == UNKNOWN_METADATA
    assert fresh_row["provenance"] == PROVENANCE_SEED_REFRESH


def test_stale_snapshot_refuses_without_partial_writes(tmp_path: Path) -> None:
    db = tmp_path / "stale.db"
    _legacy_db(db, [_row()])
    engine = CostEngine(str(db))
    plan = _plan_one(engine)
    before = engine.list_pricing()
    engine.add_pricing("custom", "later-model", 2.0, 9.0, version="later-v1")

    with pytest.raises(StalePricingRefreshPlanError, match="changed after planning"):
        engine.apply_seed_refresh(plan)
    after = engine.list_pricing()
    assert len(after) == len(before) + 1
    assert not any(row["model"] == "gpt-4o-mini" for row in after)


def test_failed_multirow_apply_rolls_back_rows_and_receipt(tmp_path: Path) -> None:
    db = tmp_path / "rollback.db"
    _legacy_db(db, [_row()])
    engine = CostEngine(str(db))
    keys = ["openai/gpt-4o-mini", "openai/gpt-5-nano"]
    plan = engine.plan_seed_refresh(
        selected_models=keys,
        overrides={key: True for key in keys},
    )
    with sqlite3.connect(db) as conn:
        conn.execute(
            """CREATE TRIGGER fail_second_seed BEFORE INSERT ON tp_pricing
               WHEN NEW.model = 'gpt-5-nano'
               BEGIN SELECT RAISE(ABORT, 'synthetic insert failure'); END"""
        )

    with pytest.raises(sqlite3.IntegrityError, match="synthetic insert failure"):
        engine.apply_seed_refresh(plan)
    with sqlite3.connect(db) as conn:
        inserted = conn.execute(
            "SELECT COUNT(*) FROM tp_pricing WHERE model IN ('gpt-4o-mini', 'gpt-5-nano')"
        ).fetchone()[0]
        receipts = conn.execute("SELECT COUNT(*) FROM tp_pricing_refresh_receipts").fetchone()[0]
    assert inserted == 0
    assert receipts == 0


def test_exact_double_apply_is_safe_and_index_drift_refuses(tmp_path: Path) -> None:
    db = tmp_path / "double.db"
    _legacy_db(db, [_row()])
    engine = CostEngine(str(db))
    plan = _plan_one(engine)
    first = engine.apply_seed_refresh(plan)
    second = engine.apply_seed_refresh(plan)
    assert first["status"] == "applied"
    assert second == {"status": "already_applied", "plan_hash": plan["plan_hash"], "inserted": 1}

    with sqlite3.connect(db) as conn:
        conn.execute("DROP INDEX idx_tp_pricing_unique")
        conn.execute(
            """CREATE UNIQUE INDEX idx_tp_pricing_unique
               ON tp_pricing(version, provider, model)
               WHERE provider <> ''"""
        )
    with pytest.raises(PricingRefreshUnavailableError, match="correctly shaped unique index"):
        engine.apply_seed_refresh(plan)


def test_double_apply_refuses_changed_catalog(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = tmp_path / "catalog-drift.db"
    _legacy_db(db, [_row()])
    engine = CostEngine(str(db))
    plan = _plan_one(engine)
    engine.apply_seed_refresh(plan)
    target = next(row for row in cost_module.SEED_PRICING if row["model"] == "gpt-4o-mini")
    monkeypatch.setitem(target, "input_rate", float(target["input_rate"]) + 0.01)
    with pytest.raises(StalePricingRefreshPlanError, match="seed catalog changed"):
        engine.apply_seed_refresh(plan)


def test_two_engines_observe_committed_custom_pricing_without_restart(tmp_path: Path) -> None:
    db = tmp_path / "visibility.db"
    first = CostEngine(str(db))
    second = CostEngine(str(db))
    assert first.get_pricing("cross-process-model").provenance == PROVENANCE_FALLBACK
    second.add_pricing("custom", "cross-process-model", 0.25, 1.5, version="custom-v1")
    observed = first.get_pricing("cross-process-model")
    assert observed.input_rate == pytest.approx(0.25)
    assert observed.provenance == PROVENANCE_CUSTOM


def test_deterministic_exact_fuzzy_version_and_list_ties(tmp_path: Path) -> None:
    db = tmp_path / "ties.db"
    _legacy_db(
        db,
        [
            _row(model="model-alpha", input_rate=1.0),
            _row(model="model-alpha", input_rate=2.0),
            _row(model="model-alpha-long", input_rate=3.0),
        ],
    )
    engine = CostEngine(str(db))
    assert engine.get_pricing("model-alpha").input_rate == pytest.approx(2.0)
    assert engine.get_pricing("prefix-model-alpha-long-suffix").input_rate == pytest.approx(3.0)
    with engine._connect() as conn:
        by_version = engine._get_pricing_by_version(conn, "model-alpha", "legacy-v1")
    assert by_version is not None
    assert by_version.input_rate == pytest.approx(2.0)
    ids = [row["id"] for row in engine.list_pricing("legacy-v1") if row["model"] == "model-alpha"]
    assert ids == sorted(ids, reverse=True)


def test_submicro_cost_metadata_preserves_nonzero_amounts(tmp_path: Path) -> None:
    db = tmp_path / "http.db"
    engine = CostEngine(str(db))
    result = engine.calculate("gpt-5-nano", 1, 1, 0)
    payload = result.to_dict()
    assert payload["actual_cost"] == pytest.approx(0.00000005)
    assert payload["actual_cost"] != 0
    assert payload["pricing_provenance"] == PROVENANCE_SEED_REFRESH
    assert payload["unit_basis"] == UNIT_BASIS_USD_PER_1K


def test_http_rates_surface_includes_pricing_metadata(tmp_path: Path) -> None:
    testclient = pytest.importorskip("fastapi.testclient", reason="requires the serve extra")
    from tokenpak.telemetry.server import create_app
    from tokenpak.telemetry.storage import TelemetryDB

    db = tmp_path / "http.db"
    CostEngine(str(db))
    storage = TelemetryDB(db)
    with testclient.TestClient(create_app(db_path=str(db), storage=storage)) as client:
        response = client.get("/v1/pricing/rates")
    assert response.status_code == 200
    body = response.json()
    assert body["pricing"]
    assert all("provenance" in row and "unit_basis" in row for row in body["pricing"])


def test_refresh_leaves_cost_history_and_old_column_reads_untouched(tmp_path: Path) -> None:
    db = tmp_path / "cost-history.db"
    _legacy_db(db, [_row()])
    with sqlite3.connect(db) as conn:
        conn.execute(
            "CREATE TABLE tp_costs (trace_id TEXT PRIMARY KEY, actual_cost REAL, cost_source TEXT)"
        )
        conn.execute("INSERT INTO tp_costs VALUES ('trace-1', 12.3456789, 'legacy')")
    engine = CostEngine(str(db))
    engine.apply_seed_refresh(_plan_one(engine))

    with sqlite3.connect(db) as conn:
        cost_row = conn.execute("SELECT * FROM tp_costs").fetchone()
        old_reader_rows = conn.execute(
            """SELECT version, effective_date, provider, model, input_rate,
                      output_rate, currency, source, created_at
               FROM tp_pricing ORDER BY id"""
        ).fetchall()
    assert cost_row == ("trace-1", 12.3456789, "legacy")
    assert len(old_reader_rows) == 2


def test_reprocess_honors_explicit_pricing_version(tmp_path: Path) -> None:
    db = tmp_path / "reprocess.db"
    engine = CostEngine(str(db))
    engine.add_pricing(
        "openai",
        "gpt-4o-mini",
        9.0,
        9.0,
        version="override-v1",
        effective_date="2025-01-01",
    )
    with sqlite3.connect(db) as conn:
        conn.execute("CREATE TABLE tp_events (trace_id TEXT, model TEXT, ts TEXT, status TEXT)")
        conn.execute(
            "CREATE TABLE tp_usage (trace_id TEXT, input_billed INTEGER, input_est INTEGER, output_billed INTEGER)"
        )
        conn.execute(
            """CREATE TABLE tp_costs (
                   trace_id TEXT PRIMARY KEY, baseline_cost REAL, actual_cost REAL,
                   savings_total REAL, pricing_version TEXT, cost_source TEXT)"""
        )
        conn.execute("INSERT INTO tp_events VALUES ('trace-1', 'gpt-4o-mini', '2026-09-05', 'ok')")
        conn.execute("INSERT INTO tp_usage VALUES ('trace-1', 1000, 1000, 0)")
        conn.execute("INSERT INTO tp_costs VALUES ('trace-1', 0, 0, 0, 'old', 'old')")
    engine.reprocess_costs("2026-09-05", "2026-09-05", "override-v1")
    with sqlite3.connect(db) as conn:
        version = conn.execute(
            "SELECT pricing_version FROM tp_costs WHERE trace_id='trace-1'"
        ).fetchone()[0]
    assert version == "override-v1"


# ---------------------------------------------------------------------------
# Malformed seed catalog parts: every reader keeps the valid rows
# ---------------------------------------------------------------------------

_BAND = {
    "id": "standard-text",
    "selectors": {"min_input_tokens": 0, "max_input_tokens": 1000001},
    "rates": {"input": 9, "output": 18},
    "provenance": {"source": "official", "source_url": "https://example.com/pricing"},
}
_BAD_RATES = [None, "8", "", True, False, -1, -0.5, float("nan"), float("inf"), 10**400, [], {}]
_BAD_RATE_IDS = [
    "null",
    "text",
    "empty-text",
    "true",
    "false",
    "negative",
    "negative-fraction",
    "nan",
    "inf",
    "oversized",
    "list",
    "object",
]


def _catalog_models() -> dict[str, dict[str, object]]:
    return {
        "gpt-source-1": {"provider": "openai", "tier": 3, "input": 10, "output": 20},
        "gpt-eligible-1": {
            "provider": "openai",
            "tier": 2,
            "input": 5,
            "output": 10,
            "cache_read": 0.5,
            "cache_write": None,
            "aliases": ["gpt-eligible-alias"],
        },
        "gpt-banded-1": {
            "provider": "openai",
            "tier": 4,
            "input": 9,
            "output": 18,
            "pricing_bands": [_BAND],
        },
        "gpt-tested-1": {
            "provider": "openai",
            "tier": 2,
            "input": 8,
            "output": 16,
            "aliases": ["gpt-tested-alias"],
        },
    }


# Rows and aliases each reader keeps when the tested part is valid.
_VALID_ROWS = {"gpt-source-1": 10, "gpt-eligible-1": 5, "gpt-banded-1": 9, "gpt-tested-1": 8}
_VALID_ALIASES = {"gpt-eligible-alias": "gpt-eligible-1", "gpt-tested-alias": "gpt-tested-1"}


def _readers(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, payload: object):
    """Load *payload* through the registry and both telemetry readers."""
    from tokenpak.models import _registry
    from tokenpak.telemetry.cost import _bundled_models_by_name
    from tokenpak.telemetry.pricing import PricingCatalog

    path = tmp_path / "seed_catalog.json"
    path.write_text(json.dumps(payload), encoding="utf-8")
    monkeypatch.setattr(_registry, "_SEED_CATALOG_PATH", path)
    registry = _registry.ModelRegistry()
    registry.resolve("gpt-source-1")
    return registry, path, PricingCatalog, _bundled_models_by_name(path)


@pytest.mark.parametrize(
    ("case", "value", "warning"),
    [
        *(
            ("row", v, "Model gpt-tested-1: catalog row is not an object")
            for v in (None, 5, 1.5, True, "gpt-eligible-1", [], [{"tier": 2}])
        ),
        *(
            ("aliases", v, "Model gpt-tested-1: aliases is not a list")
            for v in (None, 5, 1.5, True, False, "abc", {}, {"gpt-tested-alias": 1})
        ),
        *(
            ("alias", v, "Model gpt-tested-1: invalid alias")
            for v in (None, 5, 1.5, float("nan"), float("inf"), True, "", [], ["x"], {}, {"a": 1})
        ),
    ],
)
@pytest.mark.parametrize("reload", [False, True], ids=["lazy-load", "reload"])
def test_rows_and_aliases_are_read_alike_by_every_reader(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    case: str,
    value: object,
    warning: str,
    reload: bool,
) -> None:
    models: dict[str, object] = dict(_catalog_models())
    tested = models["gpt-tested-1"]
    assert isinstance(tested, dict)
    rows, aliases = dict(_VALID_ROWS), dict(_VALID_ALIASES)
    if case == "row":
        models["gpt-tested-1"] = value
        del rows["gpt-tested-1"], aliases["gpt-tested-alias"]
    elif case == "aliases":
        tested["aliases"] = value
        del aliases["gpt-tested-alias"]
    else:
        tested["aliases"] = ["gpt-tested-alias", value, "gpt-tested-other"]
        aliases["gpt-tested-other"] = "gpt-tested-1"
    payload = {"models": models}
    registry, path, catalog_type, bundled = _readers(tmp_path, monkeypatch, payload)
    if reload:
        caplog.clear()
        registry.reload(path)
        bundled = cost_module._bundled_models_by_name(path)

    # Registry: suggestions, aliases and prices of valid rows survive.
    suggestion = ("gpt-tested-1", 0.2) if "gpt-tested-1" in rows else ("gpt-eligible-1", 0.5)
    assert registry.get_cheaper_alternative("gpt-source-1") == suggestion
    assert {m.model_id: m.input_per_mtok for m in registry.all_models()} == rows
    for alias, model in aliases.items():
        assert registry.resolve(alias).model_id == model
    for info in registry.all_models():
        assert all(type(alias) is str and alias for alias in info.aliases)

    # Both telemetry readers accept the same rows and aliases as the registry.
    for catalog in (catalog_type.load(path), catalog_type.from_dict(json.loads(path.read_text()))):
        prices = {m: p.input_per_token * 1e6 for m, p in catalog.models.items()}
        assert prices == pytest.approx(rows)
        assert catalog.aliases == aliases
        for alias, model in aliases.items():
            assert catalog.get_model(alias) is catalog.models[model]
    assert {m: row["input"] for m, row in bundled.items() if m in rows} == rows
    assert set(bundled) == set(rows) | set(aliases)
    for alias, model in aliases.items():
        assert bundled[alias] is bundled[model]

    messages = [record.getMessage() for record in caplog.records]
    # The registry, PricingCatalog.load, PricingCatalog.from_dict and cost report it once each.
    assert messages.count(warning) == 4
    assert [m for m in messages if m.startswith("Model ") and m != warning] == []


# Bad rates that the cost ledger's seeding converts with float() and stores, as
# before this change; the ledger refuses the infinite and negative ones on lookup.
_SEEDED_BAD_RATE_IDS = {"text", "true", "false", "negative", "negative-fraction", "inf"}


@pytest.mark.parametrize(
    ("field", "value", "seeded"),
    [
        (field, value, value_id in _SEEDED_BAD_RATE_IDS)
        for field in ("input", "output", "cache_read", "cache_write")
        # null is a valid cache rate: the provider does not cache.
        for value, value_id in zip(_BAD_RATES, _BAD_RATE_IDS)
        if not (field.startswith("cache_") and value is None)
    ],
    ids=[
        f"{field}-{value_id}"
        for field in ("input", "output", "cache_read", "cache_write")
        for value_id in _BAD_RATE_IDS
        if not (field.startswith("cache_") and value_id == "null")
    ],
)
def test_invalid_rate_skips_only_its_row_in_the_telemetry_readers(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    field: str,
    value: object,
    seeded: bool,
) -> None:
    models = _catalog_models()
    models["gpt-tested-1"][field] = value
    registry, path, catalog_type, bundled = _readers(tmp_path, monkeypatch, {"models": models})
    rows = {m: p for m, p in _VALID_ROWS.items() if m != "gpt-tested-1"}
    for catalog in (catalog_type.load(path), catalog_type.from_dict(json.loads(path.read_text()))):
        assert {m: p.input_per_token * 1e6 for m, p in catalog.models.items()} == pytest.approx(
            rows
        )
        assert "gpt-tested-alias" not in catalog.aliases
        # The row and its alias have no price, not a neighbour's.
        for request in ("gpt-tested-1", "gpt-tested-alias", "gpt-tested-alias-20250101"):
            assert catalog.get_model(request) is None
        assert catalog.get_model("gpt-eligible-alias") is catalog.models["gpt-eligible-1"]
    # The cost seed leaves out only a row that its seeding cannot store.
    tested = {"gpt-tested-1", "gpt-tested-alias"} if seeded else set()
    assert set(bundled) == set(rows) | {"gpt-eligible-alias"} | tested
    # The registry keeps the row as written; its suggestions compare only input and
    # output rates, and refuse invalid ones.
    assert registry.resolve("gpt-tested-1").model_id == "gpt-tested-1"
    suggestion = ("gpt-tested-1", 0.2) if field.startswith("cache_") else ("gpt-eligible-1", 0.5)
    assert registry.get_cheaper_alternative("gpt-source-1") == suggestion
    messages = [record.getMessage() for record in caplog.records]
    assert messages.count("Model gpt-tested-1: invalid rate") == 2
    assert messages.count("Model gpt-tested-1: catalog row cannot be seeded") == (
        0 if seeded else 1
    )


@pytest.mark.parametrize("value", _BAD_RATES, ids=_BAD_RATE_IDS)
def test_alias_of_a_row_with_an_invalid_rate_is_not_priced_as_a_neighbour(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, value: object
) -> None:
    models: dict[str, object] = {
        "gpt-5.6-sol": {
            "provider": "openai",
            "input": value,
            "output": 16,
            "aliases": ["gpt-5.6", "gpt-sol-latest"],
        },
        "gpt-5.6-terra": {"provider": "openai", "input": 2, "output": 8, "aliases": ["terra"]},
    }
    _registry_obj, path, catalog_type, _bundled = _readers(
        tmp_path, monkeypatch, {"models": models}
    )
    for catalog in (catalog_type.load(path), catalog_type.from_dict({"models": models})):
        # "gpt-5.6" would otherwise match the longer gpt-5.6-terra by its first two parts.
        for request in ("gpt-5.6", "gpt-5.6-20250101", "gpt-sol-latest", "gpt-5.6-sol"):
            assert catalog.get_model(request) is None, request
            assert catalog.compute_cost(request, 1000, 1000, 0).pricing_version == "unknown"
        assert catalog.get_model("terra") is catalog.models["gpt-5.6-terra"]
        assert catalog.get_model("gpt-5.6-terra-20250101") is catalog.models["gpt-5.6-terra"]


@pytest.mark.parametrize(
    ("later_input", "priced", "seeded"),
    [(2, True, True), (-1, False, True), (True, False, True), (None, False, False)],
    ids=["valid", "negative", "true", "null"],
)
def test_a_later_row_takes_a_shared_alias_in_every_reader(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    later_input: object,
    priced: bool,
    seeded: bool,
) -> None:
    models: dict[str, object] = {
        "gpt-a-1": {"provider": "openai", "input": 1, "output": 2, "aliases": ["shared-x"]},
        "gpt-b-1": {
            "provider": "openai",
            "input": later_input,
            "output": 4,
            "aliases": ["shared-x", "b-only"],
        },
    }
    registry, path, catalog_type, bundled = _readers(tmp_path, monkeypatch, {"models": models})
    assert registry.resolve("shared-x").model_id == "gpt-b-1"
    for catalog in (catalog_type.load(path), catalog_type.from_dict({"models": models})):
        expected = catalog.models["gpt-b-1"] if priced else None
        for request in ("shared-x", "shared-x-20250101", "b-only"):
            assert catalog.get_model(request) is expected, request
        assert catalog.get_model("gpt-a-1") is catalog.models["gpt-a-1"]
    if seeded:
        assert bundled["shared-x"] is bundled["gpt-b-1"]
    else:
        assert "shared-x" not in bundled and "b-only" not in bundled
    assert bundled["gpt-a-1"]["input"] == 1


def test_zero_rates_are_valid_prices(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    models = _catalog_models()
    models["gpt-tested-1"].update({"input": 0, "output": 0.0, "cache_read": 0, "cache_write": 0})
    _registry_obj, path, catalog_type, bundled = _readers(tmp_path, monkeypatch, {"models": models})
    for catalog in (catalog_type.load(path), catalog_type.from_dict({"models": models})):
        tested = catalog.get_model("gpt-tested-alias")
        assert tested is catalog.models["gpt-tested-1"]
        assert (tested.input_per_token, tested.cache_read_per_token) == (0.0, 0.0)
        assert catalog.compute_cost("gpt-tested-1", 1000, 1000, 1000).actual_cost == 0.0
    assert bundled["gpt-tested-1"]["input"] == 0


@pytest.mark.parametrize("field", ["input", "output", "provider"])
def test_seed_rows_without_a_provider_or_rate_are_left_out(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    field: str,
) -> None:
    models = _catalog_models()
    del models["gpt-tested-1"][field]
    registry, path, catalog_type, bundled = _readers(tmp_path, monkeypatch, {"models": models})
    # Seeding such a row stopped the cost import, so the row is left out there ...
    assert set(bundled) == set(_VALID_ROWS) - {"gpt-tested-1"} | {"gpt-eligible-alias"}
    assert [r.getMessage() for r in caplog.records].count(
        "Model gpt-tested-1: catalog row cannot be seeded"
    ) == 1
    # ... while the registry and the pricing catalog keep their existing defaults.
    assert registry.resolve("gpt-tested-1").model_id == "gpt-tested-1"
    catalog = catalog_type.load(path)
    assert set(catalog.models) == set(_VALID_ROWS)
    if field == "input":
        assert catalog.models["gpt-tested-1"].input_per_token == 0.0


@pytest.mark.parametrize("provider", [None, "", 5, True, [], {"name": "openai"}])
def test_seed_rows_keep_a_provider_of_another_type_as_before(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    provider: object,
) -> None:
    models = _catalog_models()
    models["gpt-tested-1"]["provider"] = provider
    _registry_obj, _path, _catalog, bundled = _readers(tmp_path, monkeypatch, {"models": models})
    # Seeding stores the provider as text, as before this change.
    assert set(bundled) == set(_VALID_ROWS) | set(_VALID_ALIASES)
    assert bundled["gpt-tested-1"]["provider"] == provider
    assert not [r for r in caplog.records if "cannot be seeded" in r.getMessage()]


@pytest.mark.parametrize(
    "windows",
    [
        None,
        [],
        "gpt-tested-1",
        5,
        *(
            {"gpt-tested": 64000, "gpt-tested-1": v, "gpt-eligible-1": 128000}
            for v in (None, "200000", "", 1.5, 200000.0, 0, -1, True, 2**63, 10**400, [], {})
        ),
    ],
)
def test_invalid_context_windows_stay_unknown(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    windows: object,
) -> None:
    from tokenpak.models import _registry
    from tokenpak.proxy.spend_guard._context_window import get_model_max_context

    payload = {"context_windows": windows, "models": _catalog_models()}
    registry, _path, _catalog, _bundled = _readers(tmp_path, monkeypatch, payload)
    monkeypatch.setattr(_registry, "_instance", registry)
    # Not the window of the shorter neighbouring key "gpt-tested" either.
    for request in (
        "gpt-tested-1",
        "openai/gpt-tested-1",
        "gpt-tested-1-20250101",
        "gpt-tested-1-high",
        "gpt-tested-1[1m]",
    ):
        assert get_model_max_context(request) is None, request
    assert registry.resolve("gpt-tested-1").max_input_tokens is None
    expected = 128000 if isinstance(windows, dict) else None
    assert get_model_max_context("gpt-eligible-1") == expected
    # A name whose longest key is valid keeps that key's window, as before.
    neighbour = 64000 if isinstance(windows, dict) else None
    assert get_model_max_context("gpt-tested-2") == neighbour
    assert get_model_max_context("gpt-tested") == neighbour
    assert registry.get_cheaper_alternative("gpt-source-1") == ("gpt-tested-1", 0.2)
    messages = [r.getMessage() for r in caplog.records if "context window" in r.getMessage()]
    if isinstance(windows, dict):
        assert messages == ["Model gpt-tested-1: invalid context window"]
    else:
        assert (
            sum(r.getMessage().endswith("context_windows is not an object") for r in caplog.records)
            == 1
        )


def test_invalid_context_window_decides_where_a_valid_one_would(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    windows = {
        # An exact key with a provider prefix decides before the key without it.
        "openai/gpt-tested-1": None,
        "gpt-tested-1": 64000,
        # A dated name's undated key decides before a longer key that prefixes it.
        "gpt-eligible-1": "200000",
        "gpt-eligible-1-2025": 32000,
    }
    payload = {"context_windows": windows, "models": _catalog_models()}
    registry, *_ = _readers(tmp_path, monkeypatch, payload)
    assert registry.get_max_context("openai/gpt-tested-1") is None
    assert registry.get_max_context("anthropic/gpt-tested-1") == 64000
    assert registry.get_max_context("gpt-eligible-1-20250101") is None
    assert registry.get_max_context("gpt-eligible-1-2025-x") == 32000


def test_reload_forgets_invalid_context_windows_of_the_previous_catalog(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    payload = {"context_windows": {"gpt-tested": 64000, "gpt-tested-1": None}}
    registry, path, *_ = _readers(tmp_path, monkeypatch, {**payload, "models": _catalog_models()})
    assert registry.get_max_context("gpt-tested-1") is None
    del payload["context_windows"]["gpt-tested-1"]
    path.write_text(json.dumps({**payload, "models": _catalog_models()}), encoding="utf-8")
    registry.reload(path)
    # Without the entry, the id takes the window of its longest key, as before.
    assert registry.get_max_context("gpt-tested-1") == 64000


def test_valid_context_window_bounds_are_kept(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    payload = {"context_windows": {"gpt-tested-1": 1, "gpt-eligible-1": 2**63 - 1}}
    registry, *_ = _readers(tmp_path, monkeypatch, {**payload, "models": _catalog_models()})
    assert registry.get_max_context("gpt-tested-1") == 1
    assert registry.get_max_context("gpt-eligible-1") == 2**63 - 1


@pytest.mark.parametrize("meta", [None, [], "v9", 5, True])
def test_meta_that_is_not_an_object_keeps_the_prices(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    meta: object,
) -> None:
    payload = {"_meta": meta, "models": _catalog_models()}
    _registry_obj, path, catalog_type, _bundled = _readers(tmp_path, monkeypatch, payload)
    for catalog in (catalog_type.load(path), catalog_type.from_dict(payload)):
        assert (catalog.version, catalog.updated) == ("v1", None)
        assert set(catalog.models) == set(_VALID_ROWS)
    assert sum(r.getMessage().endswith("_meta is not an object") for r in caplog.records) == 2


@pytest.mark.parametrize("field", ["version", "updated"])
@pytest.mark.parametrize("value", [None, 5, 1.5, True, [], {}, ["v9"]])
def test_meta_fields_of_another_type_take_their_defaults(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    field: str,
    value: object,
) -> None:
    meta = {"version": "v9", "updated": "2026-12-01", field: value}
    payload = {"_meta": meta, "models": _catalog_models()}
    _registry_obj, path, catalog_type, _bundled = _readers(tmp_path, monkeypatch, payload)
    # Each field takes its default; a null update date is valid and means none.
    expected = {"version": "v9", "updated": "2026-12-01"}
    expected[field] = "v1" if field == "version" else None
    for catalog in (catalog_type.load(path), catalog_type.from_dict(payload)):
        assert (catalog.version, catalog.updated) == (expected["version"], expected["updated"])
        assert (
            catalog.compute_cost("gpt-eligible-1", 10, 10, 0).pricing_version
            == (expected["version"])
        )
        assert set(catalog.models) == set(_VALID_ROWS)
    warned = sum(r.getMessage().endswith(f"_meta.{field} is not a string") for r in caplog.records)
    assert warned == (0 if field == "updated" and value is None else 2)


_BAD_CONTAINERS = [None, [], [{"gpt-eligible-1": {"tier": 2}}], "models", 5, 1.5, True]


@pytest.mark.parametrize(
    ("payload", "message"),
    [
        *(({"models": v}, "models is not an object") for v in _BAD_CONTAINERS),
        *((v, "is not a JSON object") for v in (None, [], "catalog", 5)),
    ],
)
def test_malformed_catalog_containers_are_reported(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    payload: object,
    message: str,
) -> None:
    registry, path, catalog_type, bundled = _readers(tmp_path, monkeypatch, payload)
    assert registry.all_models() == []
    assert registry.get_all_tiers() == {}
    assert registry.get_ranking_tiers() == {}
    assert registry.get_cheaper_alternative("gpt-eligible-1") is None
    # The pricing catalog keeps refusing a catalog without a models object.
    with pytest.raises(ValueError):
        catalog_type.load(path)
    with pytest.raises(ValueError):
        catalog_type.from_dict(payload)
    assert bundled == {}
    assert sum(record.getMessage().endswith(message) for record in caplog.records) == 2


def test_missing_models_container_keeps_each_reader_default(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    payload = {"_meta": {"version": "v9"}}
    registry, path, catalog_type, bundled = _readers(tmp_path, monkeypatch, payload)
    assert registry.all_models() == []
    with pytest.raises(ValueError, match="missing a 'models' key"):
        catalog_type.load(path)
    assert catalog_type.from_dict(payload).models == {}
    assert bundled == {}


@pytest.mark.parametrize("bad_row", [None, [{"tier": 2}], {"provider": "openai", "input": "1"}])
def test_skipped_row_is_not_priced_as_a_neighbour(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, bad_row: object
) -> None:
    models: dict[str, object] = {
        "gpt-4o": {"provider": "openai", "tier": 3, "input": 2.5, "output": 10},
        "gpt-4o-mini": bad_row,
        "gpt-3.5-turbo": {"provider": "openai", "tier": 1, "input": 0.5, "output": 1.5},
    }
    registry, path, catalog_type, bundled = _readers(tmp_path, monkeypatch, {"models": models})
    requests = ["gpt-4o-mini", "gpt-4o-mini-20240718", "gpt-4o-mini-high"]
    for catalog in (catalog_type.load(path), catalog_type.from_dict({"models": models})):
        for request in requests:
            assert catalog.get_model(request) is None, request
            assert catalog.compute_cost(request, 1000, 1000, 10).pricing_version == "unknown"
        # Requests the readable rows answer keep their prices.
        assert catalog.get_model("gpt-4o-20240513").model == "gpt-4o"
        assert catalog.get_model("gpt-3.5-turbo-0125").model == "gpt-3.5-turbo"
    assert "gpt-4o-mini" not in bundled
    # The broker's tier map lists the row as unranked, so it is not taken for an unlisted id.
    assert registry.get_ranking_tiers()["gpt-4o-mini"] is None
    assert registry.get_ranking_tiers()["gpt-4o"] == 3
    for request in requests:
        info = registry.resolve(request)
        if isinstance(bad_row, dict):
            # The registry keeps a row whose rates it cannot use, as written.
            assert info.model_id == "gpt-4o-mini"
            continue
        assert (info.source, info.model_id) == ("inferred", request)
        assert registry.get_cheaper_alternative(request) is None
    assert registry.resolve("gpt-4o-2024-05-13").model_id == "gpt-4o"
    assert registry.get_cheaper_alternative("gpt-4o") == ("gpt-3.5-turbo", 0.8)


def test_reload_forgets_rows_skipped_by_the_previous_catalog(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    models: dict[str, object] = {
        "gpt-4o": {"provider": "openai", "tier": 3, "input": 2.5, "output": 10},
        "gpt-4o-mini": None,
    }
    registry, path, *_ = _readers(tmp_path, monkeypatch, {"models": models})
    assert registry.resolve("gpt-4o-mini").source == "inferred"
    assert registry.get_ranking_tiers()["gpt-4o-mini"] is None
    models["gpt-4o-mini"] = {"provider": "openai", "tier": 1, "input": 0.15, "output": 0.6}
    path.write_text(json.dumps({"models": models}), encoding="utf-8")
    registry.reload(path)
    assert (registry.resolve("gpt-4o-mini").source, registry.get_all_tiers()["gpt-4o-mini"]) == (
        "seed",
        1,
    )
    assert registry.get_ranking_tiers()["gpt-4o-mini"] == 1
    # Without the row, the id resolves as any id the catalog does not list.
    del models["gpt-4o-mini"]
    path.write_text(json.dumps({"models": models}), encoding="utf-8")
    registry.reload(path)
    assert registry.resolve("gpt-4o-mini").model_id == "gpt-4o"
    assert "gpt-4o-mini" not in registry.get_ranking_tiers()


def test_skipped_dated_row_is_not_priced_as_its_undated_neighbour(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    models: dict[str, object] = {
        "gpt-4o": {"provider": "openai", "tier": 3, "input": 2.5, "output": 10},
        "gpt-4o-20240513": [{"input": 5}],
    }
    registry, path, catalog_type, bundled = _readers(tmp_path, monkeypatch, {"models": models})
    info = registry.resolve("gpt-4o-20240513")
    assert (info.model_id, info.source) == ("gpt-4o-20240513", "inferred")
    assert catalog_type.load(path).get_model("gpt-4o-20240513") is None
    assert registry.resolve("gpt-4o-20240806").model_id == "gpt-4o"
    assert catalog_type.load(path).get_model("gpt-4o-20240806").model == "gpt-4o"
    assert set(bundled) == {"gpt-4o"}


def test_dated_request_for_a_skipped_row_is_not_priced_as_a_longer_neighbour(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    models: dict[str, object] = {
        "gpt-4o": None,
        "gpt-4o-mini": {"provider": "openai", "tier": 1, "input": 0.15, "output": 0.6},
    }
    registry, path, catalog_type, bundled = _readers(tmp_path, monkeypatch, {"models": models})
    for catalog in (catalog_type.load(path), catalog_type.from_dict({"models": models})):
        assert catalog.get_model("gpt-4o-20240513") is None
        assert catalog.get_model("gpt-4o-mini-20240718").model == "gpt-4o-mini"
    assert registry.resolve("gpt-4o-20240513").source == "inferred"
    assert registry.resolve("gpt-4o-mini-20240718").model_id == "gpt-4o-mini"
    assert set(bundled) == {"gpt-4o-mini"}


def _mixed_pricing_catalog(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, meta: object = None
) -> None:
    """Point the bundled pricing catalog at one with malformed and valid rows."""
    from tokenpak.telemetry import pricing as pricing_module

    models: dict[str, object] = dict(_catalog_models())
    models["gpt-bad-row-1"] = [{"tier": 2}]
    models["gpt-bad-rate-1"] = {"provider": "openai", "input": "8", "output": 16}
    models["gpt-bad-alias-1"] = {"provider": "openai", "input": 7, "output": 14, "aliases": 5}
    path = tmp_path / "pricing_catalog.json"
    meta = {"version": "v9", "updated": "2026-12-01"} if meta is None else meta
    path.write_text(json.dumps({"_meta": meta, "models": models}), encoding="utf-8")
    monkeypatch.setattr(pricing_module, "_CATALOG_PATH", path)
    monkeypatch.setattr(pricing_module, "_default_catalog", None)


def test_baseline_cost_uses_valid_rows_of_a_mixed_catalog(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tokenpak.telemetry.pricing import compute_baseline_cost

    _mixed_pricing_catalog(tmp_path, monkeypatch)
    assert compute_baseline_cost("gpt-eligible-1", 1_000_000) == pytest.approx(5.0)
    assert compute_baseline_cost("gpt-eligible-alias", 1_000_000) == pytest.approx(5.0)
    assert compute_baseline_cost("gpt-bad-alias-1", 1_000_000) == pytest.approx(7.0)


def test_pricing_endpoint_lists_valid_rows_of_a_mixed_catalog(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    testclient = pytest.importorskip("fastapi.testclient", reason="requires the serve extra")
    from tokenpak.telemetry.server import create_app
    from tokenpak.telemetry.storage import TelemetryDB

    _mixed_pricing_catalog(tmp_path, monkeypatch)
    db = tmp_path / "http.db"
    CostEngine(str(db))
    with testclient.TestClient(create_app(db_path=str(db), storage=TelemetryDB(db))) as client:
        response = client.get("/v1/pricing")
    assert response.status_code == 200
    body = response.json()
    assert body["version"] == "v9"
    assert body["models"] == sorted([*_VALID_ROWS, "gpt-bad-alias-1"])


@pytest.mark.parametrize(
    "meta",
    [
        {"version": 5, "updated": "2026-12-01"},
        {"version": None},
        {"version": ["v9"], "updated": {}},
        {"version": "v9", "updated": 20261201},
        {"version": True, "updated": True},
        5,
    ],
)
def test_pricing_endpoint_serves_a_catalog_whose_meta_fields_have_another_type(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, meta: object
) -> None:
    testclient = pytest.importorskip("fastapi.testclient", reason="requires the serve extra")
    from tokenpak.telemetry.server import create_app
    from tokenpak.telemetry.storage import TelemetryDB

    _mixed_pricing_catalog(tmp_path, monkeypatch, meta)
    db = tmp_path / "http.db"
    CostEngine(str(db))
    with testclient.TestClient(create_app(db_path=str(db), storage=TelemetryDB(db))) as client:
        response = client.get("/v1/pricing")
    assert response.status_code == 200
    body = response.json()
    expected = meta.get("version") if isinstance(meta, dict) else None
    assert body["version"] == (expected if isinstance(expected, str) else "v1")
    assert body["models"] == sorted([*_VALID_ROWS, "gpt-bad-alias-1"])


def test_forecast_provenance_uses_valid_rows_of_a_mixed_catalog(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from datetime import datetime, timezone
    from types import SimpleNamespace

    from tokenpak.proxy.session_forecast import PriceFreshness, _catalog_provenance

    _mixed_pricing_catalog(tmp_path, monkeypatch)
    as_of = datetime(2026, 12, 4, tzinfo=timezone.utc)

    def turns(*models: str) -> list[SimpleNamespace]:
        return [
            SimpleNamespace(row=SimpleNamespace(pricing_source="seed", model=m)) for m in models
        ]

    known = _catalog_provenance(turns("gpt-eligible-1", "gpt-eligible-alias"), as_of)
    assert (known.catalog_version, known.freshness) == ("v9", PriceFreshness.FRESH)
    unknown = _catalog_provenance(turns("gpt-eligible-1", "gpt-bad-rate-1"), as_of)
    assert unknown.freshness == PriceFreshness.UNKNOWN


# ---------------------------------------------------------------------------
# A skipped row that claims a name a readable row holds
# ---------------------------------------------------------------------------

# Rates that make PricingCatalog skip a row (null is a valid cache rate).
_SKIPPING_RATES = [
    pytest.param(field, value, id=f"{field}-{value_id}")
    for field in ("input", "cache_read")
    for value, value_id in zip(_BAD_RATES, _BAD_RATE_IDS)
    if not (field == "cache_read" and value is None)
]
# The rates the formal review named, for the slower production-caller tests.
_NAMED_SKIPPING_RATES = [
    pytest.param("input", -1, id="input-negative"),
    pytest.param("input", float("inf"), id="input-inf"),
    pytest.param("input", float("nan"), id="input-nan"),
    pytest.param("cache_read", -0.5, id="cache_read-negative-fraction"),
]
_GPT_4O = {"provider": "openai", "tier": 3, "input": 2.5, "output": 10}
_GPT_5 = {"provider": "openai", "tier": 3, "input": 1.25, "output": 10, "aliases": ["gpt-5-latest"]}
_TURBO = {"provider": "openai", "tier": 1, "input": 0.5, "output": 1.5}
# Requests that base prices as gpt-4o, and as gpt-5, in the catalogs below.
_GPT_4O_REQUESTS = [
    "gpt-4o",
    "gpt-4o-20240806",
    "gpt-4o-2024-08-06",
    "gpt-4o-audio-preview",
    "gpt-4o-search",
    "gpt-4o-search-preview",
]
_GPT_5_REQUESTS = [
    "gpt-5",
    "gpt-5-latest",
    "gpt-5-latest-20250101",
    "gpt-5-latest-preview",
    "gpt-5-2025-08-07",
]


def _skipped_row(field: str, value: object, aliases: list[str]) -> dict[str, object]:
    """Return a row that PricingCatalog skips for its *field* rate."""
    # Tier 4 keeps the row out of the registry's cheaper-model search on base too.
    row: dict[str, object] = {
        "provider": "openai",
        "tier": 4,
        "input": 5,
        "output": 15,
        "aliases": aliases,
    }
    row[field] = value
    return row


def _collision_catalog(
    field: str, value: object, valid_alias_holder: str = "gpt-5"
) -> dict[str, object]:
    """Return a catalog where skipped rows claim names that readable rows hold.

    ``chatgpt-4o-latest`` is skipped and lists the model id ``gpt-4o`` as an
    alias. ``openai-next`` is skipped and lists ``gpt-5-latest``. When
    *valid_alias_holder* is ``"gpt-5"``, the later row ``gpt-5`` takes that alias
    back; when it is ``"skipped-row"``, the skipped row takes it from ``gpt-5``.
    """
    models: dict[str, object] = {
        "chatgpt-4o-latest": _skipped_row(field, value, ["gpt-4o", "chatgpt-4o-alias"]),
        "gpt-4o": _GPT_4O,
        "gpt-3.5-turbo": _TURBO,
    }
    skipped_next = _skipped_row(field, value, ["gpt-5-latest", "next-only"])
    if valid_alias_holder == "gpt-5":
        models.update({"openai-next": skipped_next, "gpt-5": _GPT_5})
    else:
        models.update({"gpt-5": _GPT_5, "openai-next": skipped_next})
    return models


def _collision_readers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, models: dict[str, object]
) -> tuple[Any, list[Any]]:
    """Load *models* through the registry, ``PricingCatalog.load`` and ``from_dict``."""
    from tokenpak.models import _registry
    from tokenpak.telemetry.pricing import PricingCatalog

    path = tmp_path / "seed_catalog.json"
    payload = {"_meta": {"version": "v-collision"}, "models": models}
    path.write_text(json.dumps(payload), encoding="utf-8")
    monkeypatch.setattr(_registry, "_SEED_CATALOG_PATH", path)
    data = json.loads(path.read_text(encoding="utf-8"))
    return _registry.ModelRegistry(), [PricingCatalog.load(path), PricingCatalog.from_dict(data)]


@pytest.mark.parametrize("order", ["skipped-row-first", "skipped-row-last"])
@pytest.mark.parametrize(("field", "value"), _SKIPPING_RATES)
def test_model_id_keeps_its_price_when_a_skipped_row_lists_it_as_an_alias(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, field: str, value: object, order: str
) -> None:
    skipped = _skipped_row(field, value, ["gpt-4o", "chatgpt-4o-alias"])
    rows = {"gpt-4o": _GPT_4O, "gpt-3.5-turbo": _TURBO}
    if order == "skipped-row-first":
        models = {"chatgpt-4o-latest": skipped, **rows}
    else:
        models = {**rows, "chatgpt-4o-latest": skipped}
    registry, catalogs = _collision_readers(tmp_path, monkeypatch, models)
    for catalog in catalogs:
        for request in _GPT_4O_REQUESTS:
            assert catalog.get_model(request) is catalog.models["gpt-4o"], request
            assert catalog.compute_cost(request, 1000, 1000, 0).pricing_version == "v-collision"
        assert catalog.get_model("gpt-3.5-turbo-0125") is catalog.models["gpt-3.5-turbo"]
    for request in _GPT_4O_REQUESTS:
        assert registry.resolve(request).model_id == "gpt-4o", request
    assert registry.get_cheaper_alternative("gpt-4o-audio-preview") == ("gpt-3.5-turbo", 0.8)


@pytest.mark.parametrize(("field", "value"), _SKIPPING_RATES)
def test_alias_keeps_its_price_when_a_later_row_takes_it_from_a_skipped_row(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, field: str, value: object
) -> None:
    models = {
        "openai-next": _skipped_row(field, value, ["gpt-5-latest", "next-only"]),
        "gpt-5": _GPT_5,
        "gpt-3.5-turbo": _TURBO,
    }
    registry, catalogs = _collision_readers(tmp_path, monkeypatch, models)
    for catalog in catalogs:
        assert catalog.aliases["gpt-5-latest"] == "gpt-5"
        for request in _GPT_5_REQUESTS:
            assert catalog.get_model(request) is catalog.models["gpt-5"], request
            assert catalog.compute_cost(request, 1000, 1000, 0).pricing_version == "v-collision"
        assert catalog.get_model("gpt-3.5-turbo-0125") is catalog.models["gpt-3.5-turbo"]
    for request in _GPT_5_REQUESTS:
        assert registry.resolve(request).model_id == "gpt-5", request
    assert registry.get_cheaper_alternative("gpt-5-latest") == ("gpt-3.5-turbo", 0.6)


@pytest.mark.parametrize("holder", ["skipped-row-only", "taken-from-gpt-5"])
@pytest.mark.parametrize(("field", "value"), _SKIPPING_RATES)
def test_alias_of_a_skipped_row_takes_no_part_in_the_prefix_match(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    field: str,
    value: object,
    holder: str,
) -> None:
    gpt_5 = dict(_GPT_5)
    if holder == "skipped-row-only":
        del gpt_5["aliases"]
    models = {
        "gpt-5": gpt_5,
        "gpt-4o": _GPT_4O,
        "openai-next": _skipped_row(field, value, ["gpt-5-latest", "gpt-4o-mini"]),
    }
    _registry_obj, catalogs = _collision_readers(tmp_path, monkeypatch, models)
    for catalog in catalogs:
        # As on base, only catalog ids take part in the prefix match, so the
        # longer aliases of the skipped row do not hide gpt-5 or gpt-4o.
        for request in ("gpt-5-2025-08-07", "gpt-5-latest-preview"):
            assert catalog.get_model(request) is catalog.models["gpt-5"], request
        assert catalog.get_model("gpt-4o-2024-08-06") is catalog.models["gpt-4o"]


@pytest.mark.parametrize("holder", ["gpt-5", "skipped-row"])
@pytest.mark.parametrize(("field", "value"), _SKIPPING_RATES)
def test_names_that_only_a_skipped_row_holds_have_no_price(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    field: str,
    value: object,
    holder: str,
) -> None:
    models = _collision_catalog(field, value, valid_alias_holder=holder)
    _registry_obj, catalogs = _collision_readers(tmp_path, monkeypatch, models)
    requests = [
        "chatgpt-4o-latest",
        "chatgpt-4o-latest-20250101",
        "chatgpt-4o-latest-preview",
        "chatgpt-4o-alias",
        "chatgpt-4o-alias-20250101",
        "openai-next",
        "openai-next-20250101",
        "openai-next-preview",
        "next-only",
        "next-only-20250101",
    ]
    if holder == "skipped-row":
        # The later skipped row took the alias from gpt-5, as in the registry.
        requests += ["gpt-5-latest", "gpt-5-latest-20250101"]
    for catalog in catalogs:
        for request in requests:
            assert catalog.get_model(request) is None, request
            assert catalog.compute_cost(request, 1000, 1000, 0).pricing_version == "unknown"
        # The readable rows keep their own names.
        for request in ("gpt-4o", "gpt-4o-2024-08-06", "gpt-4o-audio-preview"):
            assert catalog.get_model(request) is catalog.models["gpt-4o"], request
        for request in ("gpt-5", "gpt-5-2025-08-07", "gpt-5-latest-preview"):
            assert catalog.get_model(request) is catalog.models["gpt-5"], request


@pytest.mark.parametrize(("field", "value"), _SKIPPING_RATES)
def test_dated_alias_of_a_skipped_row_is_not_priced_as_its_undated_neighbour(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, field: str, value: object
) -> None:
    models = {
        "gpt-4o": _GPT_4O,
        "gpt-4o-snapshot": _skipped_row(field, value, ["gpt-4o-20240513"]),
    }
    _registry_obj, catalogs = _collision_readers(tmp_path, monkeypatch, models)
    for catalog in catalogs:
        # Without the date the name is gpt-4o, but the exact name decides first.
        assert catalog.get_model("gpt-4o-20240513") is None
        assert catalog.compute_cost("gpt-4o-20240513", 1000, 1000, 0).pricing_version == "unknown"


@pytest.mark.parametrize("order", ["readable-row-first", "skipped-row-first"])
@pytest.mark.parametrize(("field", "value"), _SKIPPING_RATES)
def test_longest_prefix_tie_goes_to_the_earlier_row_as_on_base(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, field: str, value: object, order: str
) -> None:
    readable = {"provider": "anthropic", "tier": 3, "input": 5, "output": 25}
    skipped = _skipped_row(field, value, [])
    if order == "readable-row-first":
        models = {"claude-opus-4-5": readable, "claude-opus-4-1": skipped}
    else:
        models = {"claude-opus-4-1": skipped, "claude-opus-4-5": readable}
    # A later skipped row that does not match keeps the skipped rows in file order.
    models["gpt-4o-old"] = _skipped_row(field, value, [])
    _registry_obj, catalogs = _collision_readers(tmp_path, monkeypatch, models)
    for catalog in catalogs:
        # Both ids are 15 characters long and start with "claude-opus", so the
        # earlier row decides; a skipped row gives no price.
        expected = catalog.models["claude-opus-4-5"] if order == "readable-row-first" else None
        for request in ("claude-opus-4", "claude-opus-latest"):
            assert catalog.get_model(request) is expected, request
        assert catalog.get_model("claude-opus-4-5-20251101") is catalog.models["claude-opus-4-5"]


@pytest.mark.parametrize("order", ["readable-row-first", "skipped-row-first"])
@pytest.mark.parametrize(("field", "value"), _SKIPPING_RATES)
def test_alias_keeps_its_price_when_a_skipped_row_has_it_as_its_id(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, field: str, value: object, order: str
) -> None:
    readable = {**_GPT_4O, "aliases": ["gpt-4o-latest"]}
    skipped = _skipped_row(field, value, [])
    if order == "readable-row-first":
        models = {"gpt-4o": readable, "gpt-4o-latest": skipped}
    else:
        models = {"gpt-4o-latest": skipped, "gpt-4o": readable}
    _registry_obj, catalogs = _collision_readers(tmp_path, monkeypatch, models)
    for catalog in catalogs:
        for request in ("gpt-4o-latest", "gpt-4o-latest-20250101"):
            assert catalog.get_model(request) is catalog.models["gpt-4o"], request
        # A longer name matches ids only, and the skipped row's id is the longest.
        assert catalog.get_model("gpt-4o-latest-preview") is None
        assert catalog.get_model("gpt-4o-20240806") is catalog.models["gpt-4o"]


@pytest.mark.parametrize(
    ("aliases", "taken"),
    [
        (None, False),
        (5, False),
        (1.5, False),
        (True, False),
        ("gpt-5-latest", False),
        ({"gpt-5-latest": 1}, False),
        ({}, False),
        ([], False),
        ([None, 5, "", ["gpt-5-latest"], {"gpt-5-latest": 1}], False),
        ([5, "gpt-5-latest"], True),
    ],
    ids=[
        "null",
        "int",
        "float",
        "bool",
        "text",
        "object",
        "empty-object",
        "empty-list",
        "invalid-entries",
        "mixed",
    ],
)
def test_aliases_of_a_skipped_row_are_read_as_in_the_registry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, aliases: object, taken: bool
) -> None:
    models: dict[str, object] = {
        "gpt-5": _GPT_5,
        "openai-next": {
            "provider": "openai",
            "tier": 4,
            "input": -1,
            "output": 15,
            "aliases": aliases,
        },
    }
    registry, catalogs = _collision_readers(tmp_path, monkeypatch, models)
    # The registry keeps the row as written and reads only its usable aliases.
    assert registry.resolve("gpt-5-latest").model_id == ("openai-next" if taken else "gpt-5")
    for catalog in catalogs:
        expected = None if taken else catalog.models["gpt-5"]
        for request in ("gpt-5-latest", "gpt-5-latest-20250101"):
            assert catalog.get_model(request) is expected, request
        assert catalog.aliases == ({} if taken else {"gpt-5-latest": "gpt-5"})
        assert catalog.get_model("gpt-5-2025-08-07") is catalog.models["gpt-5"]


def test_string_alias_keeps_its_price_beside_a_numeric_alias_on_a_skipped_row(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    models = {
        "gpt-5": {**_GPT_5, "aliases": ["5"]},
        "openai-next": {
            "provider": "openai",
            "tier": 4,
            "input": float("nan"),
            "output": 15,
            "aliases": [5],
        },
    }
    registry, path, catalog_type, bundled = _readers(tmp_path, monkeypatch, {"models": models})

    assert registry.resolve("5").model_id == "gpt-5"
    assert bundled["5"]["input"] == 1.25
    assert bundled["5"]["output"] == 10
    for catalog in (catalog_type.load(path), catalog_type.from_dict({"models": models})):
        assert catalog.get_model("5") is catalog.models["gpt-5"]
        assert catalog.compute_cost("5", 1000, 1000, 1000).actual_cost == pytest.approx(0.01125)


@pytest.mark.parametrize(
    ("change", "request_name", "expected"),
    [
        ("built-from-records", "gpt-4o-2024-08-06", "record"),
        ("record-added", "gpt-4o-audio-preview", "record"),
        ("row-deleted", "gpt-4o-mini-2024-07-18", "gpt-4o"),
        ("models-replaced", "gpt-4o-mini-2024-07-18", "record"),
        ("record-added-in-a-tie", "claude-opus-4", "claude-opus-4-5"),
        ("record-added-under-a-skipped-id", "gpt-4o-mini-2024-07-18", "record"),
        ("record-added-under-a-skipped-id-in-a-tie", "claude-opus-4", "record"),
        ("models-replaced-in-another-order", "claude-opus-4", "claude-opus-4-5"),
        ("record-added-in-a-tie-with-a-skipped-row", "claude-opus-4", None),
    ],
)
def test_records_changed_after_loading_are_matched_by_prefix_as_on_base(
    change: str, request_name: str, expected: str | None
) -> None:
    from tokenpak.telemetry.pricing import ModelPricing, PricingCatalog

    record = ModelPricing("added", "openai", 1.5e-5, 7.5e-5, None, None)
    claude = {"provider": "anthropic", "input": 5, "output": 25}
    if change == "built-from-records":
        catalog = PricingCatalog("v1", {"gpt-4o": record})
    elif change == "record-added":
        catalog = PricingCatalog.from_dict({"models": {"gpt-3.5-turbo": _TURBO}})
        catalog.models["gpt-4o"] = record
    elif change == "row-deleted":
        mini = {"provider": "openai", "input": 0.15, "output": 0.6}
        catalog = PricingCatalog.from_dict({"models": {"gpt-4o": _GPT_4O, "gpt-4o-mini": mini}})
        del catalog.models["gpt-4o-mini"]
    elif change == "models-replaced":
        catalog = PricingCatalog.from_dict({"models": {"gpt-4o": _GPT_4O, "gpt-4o-mini": _TURBO}})
        catalog.models = {"gpt-4o": record}
    elif change == "record-added-in-a-tie":
        # The file's row comes before the record, so it wins the tie in length.
        catalog = PricingCatalog.from_dict({"models": {"claude-opus-4-5": claude}})
        catalog.models["claude-opus-4-1"] = record
    elif change == "record-added-under-a-skipped-id":
        skipped = _skipped_row("input", -1, [])
        catalog = PricingCatalog.from_dict({"models": {"gpt-4o": _GPT_4O, "gpt-4o-mini": skipped}})
        catalog.models["gpt-4o-mini"] = record
    elif change == "record-added-under-a-skipped-id-in-a-tie":
        # The record takes the skipped row's place in the file, before claude-opus-4-5.
        skipped = _skipped_row("input", -1, [])
        rows = {"claude-opus-4-1": skipped, "claude-opus-4-5": claude}
        catalog = PricingCatalog.from_dict({"models": rows})
        catalog.models["claude-opus-4-1"] = record
    elif change == "models-replaced-in-another-order":
        rows = {"claude-opus-4-1": claude, "claude-opus-4-5": claude}
        catalog = PricingCatalog.from_dict({"models": rows})
        catalog.models = {"claude-opus-4-5": record, "claude-opus-4-1": record}
    else:
        skipped = _skipped_row("input", -1, [])
        catalog = PricingCatalog.from_dict({"models": {"claude-opus-4-1": skipped}})
        catalog.models["claude-opus-4-5"] = record
    priced = catalog.get_model(request_name)
    if expected is None:
        assert priced is None
    else:
        assert priced is (record if expected == "record" else catalog.models[expected])
    cost = catalog.compute_cost(request_name, 1000, 1000, 0)
    assert cost.pricing_version == ("unknown" if expected is None else catalog.version)


def _collision_pricing_module(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, field: str, value: object
) -> None:
    """Point the bundled pricing catalog at :func:`_collision_catalog`."""
    from tokenpak.telemetry import pricing as pricing_module

    path = tmp_path / "pricing_catalog.json"
    payload = {
        "_meta": {"version": "v9", "updated": "2026-12-01"},
        "models": _collision_catalog(field, value),
    }
    path.write_text(json.dumps(payload), encoding="utf-8")
    monkeypatch.setattr(pricing_module, "_CATALOG_PATH", path)
    monkeypatch.setattr(pricing_module, "_default_catalog", None)


def _seed_turns(*models: str) -> list[object]:
    from types import SimpleNamespace

    return [SimpleNamespace(row=SimpleNamespace(pricing_source="seed", model=m)) for m in models]


@pytest.mark.parametrize(("field", "value"), _NAMED_SKIPPING_RATES)
def test_pricing_callers_keep_valid_prices_beside_a_skipped_row_that_claims_their_names(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, field: str, value: object
) -> None:
    from datetime import datetime, timezone

    from tokenpak.proxy.session_forecast import PriceFreshness, _catalog_provenance
    from tokenpak.telemetry.pricing import compute_baseline_cost

    _collision_pricing_module(tmp_path, monkeypatch, field, value)
    for request in _GPT_4O_REQUESTS:
        assert compute_baseline_cost(request, 1_000_000) == pytest.approx(2.5), request
    for request in _GPT_5_REQUESTS:
        assert compute_baseline_cost(request, 1_000_000) == pytest.approx(1.25), request
    as_of = datetime(2026, 12, 4, tzinfo=timezone.utc)
    known = _catalog_provenance(_seed_turns(*_GPT_4O_REQUESTS, *_GPT_5_REQUESTS), as_of)
    assert (known.catalog_version, known.freshness) == ("v9", PriceFreshness.FRESH)


@pytest.mark.parametrize(("field", "value"), _NAMED_SKIPPING_RATES)
def test_pricing_callers_give_no_price_to_names_that_only_a_skipped_row_holds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, field: str, value: object
) -> None:
    from datetime import datetime, timezone

    from tokenpak.proxy.session_forecast import PriceFreshness, _catalog_provenance
    from tokenpak.telemetry.pricing import compute_baseline_cost

    _collision_pricing_module(tmp_path, monkeypatch, field, value)
    as_of = datetime(2026, 12, 4, tzinfo=timezone.utc)
    for request in ("chatgpt-4o-latest", "chatgpt-4o-alias", "openai-next", "next-only-20250101"):
        assert compute_baseline_cost(request, 1_000_000) == 0.0, request
        provenance = _catalog_provenance(_seed_turns("gpt-4o", request), as_of)
        assert provenance.freshness == PriceFreshness.UNKNOWN, request


def _backfill_baseline_costs(
    tmp_path: Path, requests: list[str]
) -> tuple[dict[str, int], dict[str, float]]:
    """Backfill one trace of 1M input tokens per request through ``TelemetryDB``."""
    from tokenpak.telemetry.storage import TelemetryDB

    db = TelemetryDB(tmp_path / "backfill.db")
    conn = db._conn
    for index, model in enumerate(requests):
        trace = f"trace-{index}"
        conn.execute("INSERT INTO tp_costs (trace_id, cost_total) VALUES (?, 0.0)", (trace,))
        conn.execute("INSERT INTO tp_events (trace_id, model) VALUES (?, ?)", (trace, model))
        conn.execute("INSERT INTO tp_usage (trace_id, input_billed) VALUES (?, 1000000)", (trace,))
    conn.commit()
    counts = db.backfill_baseline_costs()
    costs = {
        model: conn.execute(
            "SELECT baseline_cost FROM tp_costs WHERE trace_id = ?", (f"trace-{index}",)
        ).fetchone()[0]
        for index, model in enumerate(requests)
    }
    return counts, costs


@pytest.mark.parametrize(("field", "value"), _NAMED_SKIPPING_RATES)
def test_baseline_backfill_keeps_valid_prices_beside_a_skipped_row_that_claims_their_names(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, field: str, value: object
) -> None:
    _collision_pricing_module(tmp_path, monkeypatch, field, value)
    requests = [*_GPT_4O_REQUESTS, *_GPT_5_REQUESTS]
    counts, costs = _backfill_baseline_costs(tmp_path, requests)
    assert counts == {"eligible": len(requests), "updated": len(requests), "skipped": 0}
    assert costs == pytest.approx(
        {**dict.fromkeys(_GPT_4O_REQUESTS, 2.5), **dict.fromkeys(_GPT_5_REQUESTS, 1.25)}
    )


@pytest.mark.parametrize(("field", "value"), _NAMED_SKIPPING_RATES)
def test_baseline_backfill_skips_names_that_only_a_skipped_row_holds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, field: str, value: object
) -> None:
    _collision_pricing_module(tmp_path, monkeypatch, field, value)
    requests = ["chatgpt-4o-latest", "chatgpt-4o-alias", "openai-next", "next-only-20250101"]
    counts, costs = _backfill_baseline_costs(tmp_path, requests)
    assert counts == {"eligible": 4, "updated": 0, "skipped": 4}
    assert costs == dict.fromkeys(requests, 0.0)


def _collision_pricing_endpoint_models(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, field: str, value: object
) -> list[str]:
    """Return the models that ``/v1/pricing`` lists for :func:`_collision_catalog`."""
    testclient = pytest.importorskip("fastapi.testclient", reason="requires the serve extra")
    from tokenpak.telemetry.server import create_app
    from tokenpak.telemetry.storage import TelemetryDB

    _collision_pricing_module(tmp_path, monkeypatch, field, value)
    db = tmp_path / "http.db"
    CostEngine(str(db))
    with testclient.TestClient(create_app(db_path=str(db), storage=TelemetryDB(db))) as client:
        response = client.get("/v1/pricing")
    assert response.status_code == 200
    body = response.json()
    assert body["version"] == "v9"
    return body["models"]


@pytest.mark.parametrize(("field", "value"), _NAMED_SKIPPING_RATES)
def test_pricing_endpoint_lists_readable_rows_beside_a_skipped_row_that_claims_their_names(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, field: str, value: object
) -> None:
    models = _collision_pricing_endpoint_models(tmp_path, monkeypatch, field, value)
    assert {"gpt-3.5-turbo", "gpt-4o", "gpt-5"} <= set(models)


@pytest.mark.parametrize(("field", "value"), _NAMED_SKIPPING_RATES)
def test_pricing_endpoint_leaves_out_a_skipped_row_that_claims_a_readable_row_name(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, field: str, value: object
) -> None:
    models = _collision_pricing_endpoint_models(tmp_path, monkeypatch, field, value)
    assert models == ["gpt-3.5-turbo", "gpt-4o", "gpt-5"]


# Imports the cost module with a replacement seed catalog, then reads the seed
# rows through a fresh-database seed and through a seed refresh plan.
_SEED_IMPORT_PROBE = r"""
import json
import logging
import pathlib
import sys

catalog, fresh_db, legacy_db = (pathlib.Path(arg) for arg in sys.argv[1:4])
read_text = pathlib.Path.read_text


def replacement(self, *args, **kwargs):
    if self.name == "seed_catalog.json":
        return read_text(catalog, *args, **kwargs)
    return read_text(self, *args, **kwargs)


pathlib.Path.read_text = replacement
warnings = []
handler = logging.Handler()
handler.emit = lambda record: warnings.append(record.getMessage())
logging.getLogger("tokenpak.telemetry.cost").addHandler(handler)

from tokenpak.telemetry import cost

engine = cost.CostEngine(str(fresh_db))
fresh = {
    row["model"]: [row["input_rate"], row["rate_bands_json"]]
    for row in engine.list_pricing()
    if str(row["model"]).startswith("gpt-")
}
keys = [f"openai/{model}" for model in sys.argv[4:]]
plan = cost.CostEngine(str(legacy_db)).plan_seed_refresh(
    selected_models=keys, overrides={key: True for key in keys}
)
planned = {row["target"]["model"]: row["target"]["input_rate"] for row in plan["selected_rows"]}
seed_warnings = list(warnings)
lookups = {}
for model in ("gpt-tested-1", "gpt-tested-alias"):
    try:
        found = engine.get_pricing(model)
    except ValueError:
        lookups[model] = "refused"
    else:
        lookups[model] = [found.input_rate, found.provenance]
print(json.dumps({"fresh": fresh, "planned": planned, "warnings": seed_warnings, "lookups": lookups}))
"""


def _import_cost_with_catalog(tmp_path: Path, payload: object, planned: list[str]) -> dict:
    catalog = tmp_path / "seed_catalog.json"
    catalog.write_text(json.dumps(payload), encoding="utf-8")
    legacy = tmp_path / "legacy.db"
    _legacy_db(legacy, [_row()])
    repo = Path(__file__).resolve().parents[2]
    pythonpath = os.pathsep.join([str(repo), os.environ.get("PYTHONPATH", "")])
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            _SEED_IMPORT_PROBE,
            str(catalog),
            str(tmp_path / "fresh.db"),
            str(legacy),
            *planned,
        ],
        capture_output=True,
        text=True,
        env={**os.environ, "PYTHONPATH": pythonpath},
        cwd=repo,
        timeout=120,
    )
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout.strip().splitlines()[-1])


_SEED_ROWS_WARNING = "Model gpt-tested-1: catalog row cannot be seeded"
_ROW_WARNING = "Model gpt-tested-1: catalog row is not an object"
# The ledger prices a model that has no stored row with its fallback rate.
_FALLBACK = [0.003, "FALLBACK"]
_SEEDED = [0.008, "SEED_REFRESH_V1"]


@pytest.mark.parametrize(
    ("field", "value", "warning", "rate", "lookup"),
    [
        ("row", [{"tier": 2}], _ROW_WARNING, None, _FALLBACK),
        ("row", None, _ROW_WARNING, None, _FALLBACK),
        ("aliases", 5, "Model gpt-tested-1: aliases is not a list", 0.008, _SEEDED),
        ("aliases", "abc", "Model gpt-tested-1: aliases is not a list", 0.008, _SEEDED),
        ("alias", ["x"], "Model gpt-tested-1: invalid alias", 0.008, _SEEDED),
        ("alias", float("nan"), "Model gpt-tested-1: invalid alias", 0.008, _SEEDED),
        # Rates that seeding stores, as before this change.
        ("input", "8", None, 0.008, _SEEDED),
        ("input", "0.15", None, 0.00015, [0.00015, "SEED_REFRESH_V1"]),
        ("input", True, None, 0.001, [0.001, "SEED_REFRESH_V1"]),
        ("input", 0, None, 0.0, [0.0, "SEED_REFRESH_V1"]),
        ("cache_write", True, None, 0.008, _SEEDED),
        ("provider", 5, None, 0.008, _SEEDED),
        # The ledger keeps refusing an infinite or negative stored rate on lookup.
        ("input", -1, None, -0.001, "refused"),
        ("output", float("inf"), None, 0.008, "refused"),
        ("output", -1, None, 0.008, "refused"),
        ("cache_read", -1, None, 0.008, "refused"),
        # Values that stopped the seed for every row leave out only this row.
        ("input", 10**400, _SEED_ROWS_WARNING, None, _FALLBACK),
        ("input", float("nan"), _SEED_ROWS_WARNING, None, _FALLBACK),
        ("input", "nan", _SEED_ROWS_WARNING, None, _FALLBACK),
        ("input", None, _SEED_ROWS_WARNING, None, _FALLBACK),
        ("input", "abc", _SEED_ROWS_WARNING, None, _FALLBACK),
        ("output", [], _SEED_ROWS_WARNING, None, _FALLBACK),
        ("cache_read", "x", _SEED_ROWS_WARNING, None, _FALLBACK),
        ("cache_write", float("nan"), _SEED_ROWS_WARNING, None, _FALLBACK),
        ("missing", "provider", _SEED_ROWS_WARNING, None, _FALLBACK),
        ("missing", "input", _SEED_ROWS_WARNING, None, _FALLBACK),
        ("missing", "output", _SEED_ROWS_WARNING, None, _FALLBACK),
    ],
)
def test_seed_import_keeps_valid_catalog_rows(
    tmp_path: Path, field: str, value: object, warning: str | None, rate: float | None, lookup
) -> None:
    models: dict[str, object] = dict(_catalog_models())
    tested = models["gpt-tested-1"]
    assert isinstance(tested, dict)
    expected = {"gpt-eligible-1": 0.005, "gpt-eligible-alias": 0.005, "gpt-banded-1": 0.009}
    expected["gpt-source-1"] = 0.01
    if field == "row":
        models["gpt-tested-1"] = value
    elif field == "aliases":
        tested["aliases"] = value
    elif field == "alias":
        tested["aliases"].append(value)
    elif field == "missing":
        del tested[str(value)]
    else:
        tested[field] = value
    if rate is not None:
        expected["gpt-tested-1"] = rate
        if field != "aliases":
            expected["gpt-tested-alias"] = rate
    planned = ["gpt-eligible-1", "gpt-eligible-alias", "gpt-banded-1"]
    result = _import_cost_with_catalog(tmp_path, {"models": models}, planned)
    assert {m: rate for m, (rate, _bands) in result["fresh"].items()} == pytest.approx(expected)
    assert json.loads(result["fresh"]["gpt-banded-1"][1])[0]["id"] == "standard-text"
    assert result["planned"] == pytest.approx(
        {"gpt-eligible-1": 0.005, "gpt-eligible-alias": 0.005, "gpt-banded-1": 0.009}
    )
    assert result["warnings"] == ([] if warning is None else [warning])
    found = result["lookups"]["gpt-tested-1"]
    if lookup == "refused":
        assert found == "refused"
    else:
        assert (found[0], found[1]) == (pytest.approx(lookup[0]), lookup[1])


@pytest.mark.parametrize(
    ("payload", "warning"),
    [
        *(({"models": v}, "models is not an object") for v in (None, [], "x", 5, 1.5, True)),
        *((v, "is not a JSON object") for v in (None, [], "x", 5)),
        ({}, None),
    ],
)
def test_seed_import_survives_malformed_catalog_containers(
    tmp_path: Path, payload: object, warning: str | None
) -> None:
    result = _import_cost_with_catalog(tmp_path, payload, [])
    assert result["fresh"] == {}
    assert result["planned"] == {}
    if warning is None:
        assert result["warnings"] == []
    else:
        assert len(result["warnings"]) == 1 and result["warnings"][0].endswith(warning)
