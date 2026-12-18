# SPDX-License-Identifier: Apache-2.0
"""`tokenpak savings --json` must emit a machine-readable document.

Sibling reporting commands (`recommendations`, `status`, `report`) accept
`--json`; `savings` previously rejected the flag at the parser (exit 2).
These tests pin the aligned contract:

* `--json` with recorded traffic emits one well-formed JSON document.
* `--json` on a fresh install emits a well-formed empty-state document and
  exits 0 — absence of data is not an error.
* The human-readable output is unchanged when the flag is absent.
* `--help` advertises the flag.
"""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from tokenpak import __version__

REPO_ROOT = Path(__file__).resolve().parents[2]


def _strict_json(text):
    def reject_constant(value):
        raise ValueError(f"Nonstandard JSON number: {value}")

    return json.loads(text, parse_constant=reject_constant)


@pytest.fixture
def dispatch_savings(monkeypatch, tmp_path, capsys):
    from tokenpak import _cli_core, cli
    from tokenpak.telemetry import query_dsl

    home = _fresh_home(tmp_path)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("TOKENPAK_HOME", str(home / ".tpk"))
    monkeypatch.setattr(_cli_core, "_maybe_prompt_for_update", lambda *a, **kw: None)
    fallback = Mock(return_value=SimpleNamespace(total_cost=3.0, savings_amount=0.0))
    monkeypatch.setattr(query_dsl, "get_savings_report", fallback)

    def run(row, *argv, verification=None, reader=None):
        reader = reader if reader is not None else Mock(return_value=row)
        monkeypatch.setattr(_cli_core, "_monitor_db_savings", reader)
        if verification is not None:
            monkeypatch.setattr(_cli_core, "_savings_verification_payload", lambda: verification)
        if argv and argv[0] == "raw":
            # No public raw flag is registered for savings. Exercise the
            # existing namespace selector through the registered CLI handler.
            argv = argv[1:]
            parser = _cli_core.build_parser()
            parser.set_defaults(output="raw")
            monkeypatch.setattr(_cli_core, "build_parser", lambda: parser)
        monkeypatch.setattr(sys, "argv", ["tokenpak", "savings", *argv])
        cli.main()
        reader.assert_called_once_with(days=7 if "7" in argv else 30)
        return _strict_json(capsys.readouterr().out), fallback

    return run


def _live_row(**overrides):
    return {
        "actual_cost": 2.0,
        "cache_hit_rate": 0.0,
        "compressed_tokens": 1,
        "cache_read": 0,
        "total_input": 1,
        "total_output": 0,
        **overrides,
    }


def test_live_positive_infinite_cost_is_strict_json(dispatch_savings):
    """Regression: live savings emitted Infinity and NaN (2026-12-09)."""
    payload, fallback = dispatch_savings(_live_row(actual_cost=float("inf")), "--json")
    assert payload == {
        "section": "savings",
        "days": 30,
        "actual_cost": None,
        "savings_amount": None,
        "savings_pct": None,
        "cache_hit_rate": 0.0,
        "estimated_without_compression": None,
    }
    fallback.assert_not_called()


def _live_payload(**overrides):
    return {
        "section": "savings",
        "days": 30,
        "actual_cost": 2.0,
        "savings_amount": 2.0,
        "savings_pct": 50.0,
        "cache_hit_rate": 0.0,
        "estimated_without_compression": 4.0,
        **overrides,
    }


@pytest.mark.parametrize("selector", [("--json",), ("raw",)])
@pytest.mark.parametrize(
    "row, expected",
    [
        (_live_row(), _live_payload()),
        (
            _live_row(compressed_tokens=0),
            _live_payload(savings_amount=0.0, savings_pct=0.0, estimated_without_compression=2.0),
        ),
        (
            _live_row(total_input=0),
            _live_payload(savings_amount=0, savings_pct=0.0, estimated_without_compression=2.0),
        ),
        (
            _live_row(compressed_tokens=-1),
            _live_payload(savings_amount=-2.0, savings_pct=0, estimated_without_compression=0.0),
        ),
        (
            _live_row(
                actual_cost=2,
                cache_hit_rate=-0.25,
                compressed_tokens=0.5,
                cache_read=0.5,
                total_input=0.5,
                total_output=0.5,
            ),
            _live_payload(actual_cost=2, cache_hit_rate=-0.25),
        ),
        (_live_row(cache_hit_rate=10**400), _live_payload(cache_hit_rate=10**400)),
    ],
)
def test_live_finite_values_and_types(dispatch_savings, selector, row, expected):
    payload, fallback = dispatch_savings(row, *selector, "--days", "7")
    assert payload == {**expected, "days": 7}
    for field, value in expected.items():
        if field != "days":
            assert type(payload[field]) is type(value)
    fallback.assert_not_called()


@pytest.mark.parametrize("selector", [("--json",), ("raw",)])
@pytest.mark.parametrize("nonfinite", [float("nan"), float("inf"), -float("inf")])
def test_live_nested_verification_values(dispatch_savings, selector, nonfinite):
    verification = {
        "integer": 10**400,
        "boolean": True,
        "text": "counts",
        "null": None,
        "list": [0, False, "", {}, [], None, {"value": nonfinite}],
        "tuple": (1.25, nonfinite),
        "value": nonfinite,
    }
    payload, fallback = dispatch_savings(
        _live_row(cache_hit_rate=nonfinite), *selector, "--verify", verification=verification
    )
    assert payload == _live_payload(
        cache_hit_rate=None,
        verification={
            "integer": 10**400,
            "boolean": True,
            "text": "counts",
            "null": None,
            "list": [0, False, "", {}, [], None, {"value": None}],
            "tuple": [1.25, None],
            "value": None,
        },
    )
    assert type(payload["verification"]["integer"]) is int
    assert payload["verification"]["boolean"] is True
    assert verification["value"] is nonfinite  # output normalization never mutates the source
    fallback.assert_not_called()


@pytest.mark.parametrize("selector", [("--json",), ("raw",)])
@pytest.mark.parametrize(
    "overrides, expected",
    [
        (
            {"actual_cost": float("inf")},
            {
                "actual_cost": None,
                "savings_amount": None,
                "estimated_without_compression": None,
                "savings_pct": None,
            },
        ),
        (
            {"compressed_tokens": float("nan")},
            {"savings_amount": None, "estimated_without_compression": None, "savings_pct": 0},
        ),
        (
            {"compressed_tokens": float("inf")},
            {"savings_amount": None, "estimated_without_compression": None, "savings_pct": None},
        ),
        (
            {"compressed_tokens": -float("inf")},
            {"savings_amount": None, "estimated_without_compression": None, "savings_pct": 0},
        ),
        (
            {"cache_read": float("nan")},
            {"savings_amount": None, "estimated_without_compression": None, "savings_pct": 0},
        ),
        (
            {"cache_read": float("inf")},
            {"savings_amount": None, "estimated_without_compression": None, "savings_pct": None},
        ),
        (
            {"cache_read": -float("inf")},
            {"savings_amount": None, "estimated_without_compression": None, "savings_pct": 0},
        ),
        *[
            (
                {field: value},
                {"savings_amount": 0.0, "estimated_without_compression": 2.0, "savings_pct": 0.0},
            )
            for field in ("total_input", "total_output")
            for value in (float("nan"), float("inf"), -float("inf"))
        ],
        (
            {"actual_cost": 1e308, "compressed_tokens": 2},
            {
                "actual_cost": 1e308,
                "savings_amount": None,
                "estimated_without_compression": None,
                "savings_pct": None,
            },
        ),
        (
            {"actual_cost": 1e308},
            {
                "actual_cost": 1e308,
                "savings_amount": 1e308,
                "estimated_without_compression": None,
                "savings_pct": 0.0,
            },
        ),
        (
            {"total_input": 1e-308},
            {"savings_amount": None, "estimated_without_compression": None, "savings_pct": None},
        ),
        (
            {"total_input": 1e308, "total_output": 1e308},
            {"savings_amount": 0.0, "estimated_without_compression": 2.0, "savings_pct": 0.0},
        ),
    ],
)
def test_live_nonfinite_sources_and_calculations(dispatch_savings, selector, overrides, expected):
    payload, fallback = dispatch_savings(_live_row(**overrides), *selector)
    assert payload == _live_payload(**expected)
    fallback.assert_not_called()


def _assert_fallback(payload, fallback):
    assert payload == {"section": "savings", "days": 30, "total_cost": 3.0, "savings_amount": 0.0}
    fallback.assert_called_once_with(days=30)


@pytest.mark.parametrize(
    "row",
    [
        None,
        {},
        [],
        [1],
        "unknown",
        1,
        True,
        *[_live_row(actual_cost=value) for value in (0, -1, float("nan"), -float("inf"))],
    ],
)
def test_unavailable_monitor_falls_back(dispatch_savings, row):
    _assert_fallback(*dispatch_savings(row, "--json"))


@pytest.mark.parametrize("field", tuple(_live_row()))
@pytest.mark.parametrize("value", [None, [], {}, [1], "1", "unknown", True, False, object()])
def test_unusable_monitor_fields_fall_back(dispatch_savings, field, value):
    _assert_fallback(*dispatch_savings(_live_row(**{field: value}), "--json"))


@pytest.mark.parametrize("field", tuple(_live_row()))
def test_missing_monitor_fields_fall_back(dispatch_savings, field):
    row = _live_row()
    del row[field]
    _assert_fallback(*dispatch_savings(row, "--json"))


@pytest.mark.parametrize(
    "field", ["actual_cost", "compressed_tokens", "cache_read", "total_input", "total_output"]
)
def test_unavailable_monitor_arithmetic_falls_back(dispatch_savings, field):
    _assert_fallback(*dispatch_savings(_live_row(**{field: 10**400}), "--json"))


@pytest.mark.parametrize(
    "error", [OSError, sqlite3.OperationalError, ValueError, TypeError, OverflowError]
)
def test_monitor_read_failures_fall_back(dispatch_savings, error):
    _assert_fallback(
        *dispatch_savings(None, "--json", reader=Mock(side_effect=error("unavailable")))
    )


@pytest.fixture
def monitor_query(monkeypatch):
    from tokenpak import _cli_core

    reader = Mock(wraps=_cli_core._monitor_db_savings)
    connection = Mock()
    connection.execute.return_value.fetchone.return_value = None  # pre-attribution schema
    cursor = connection.cursor.return_value
    monkeypatch.setattr(_cli_core, "_get_monitor_db_path", lambda: Path("fixture.db"))
    monkeypatch.setattr(sqlite3, "connect", Mock(return_value=connection))
    cursor.fetchone.return_value = {
        "actual_cost": "2",
        "cache_read": "0",
        "cache_hit_rate": "0",
        "total_input": "1",
        "compressed": "1",
        "total_output": "0",
    }
    return reader, cursor


def test_monitor_reader_preserves_successful_coercions(dispatch_savings, monitor_query):
    reader, cursor = monitor_query
    payload, fallback = dispatch_savings(None, "--json", reader=reader)
    assert payload == _live_payload(cache_hit_rate=0)
    cursor.execute.assert_called_once()
    fallback.assert_not_called()


@pytest.mark.parametrize("field", ["cache_read", "total_input", "compressed", "total_output"])
@pytest.mark.parametrize("value, coerced", [(1.75, 1), (True, 0), (None, 0), ("bad", 0)])
def test_monitor_reader_retains_defaults_and_truncation(
    dispatch_savings, monitor_query, field, value, coerced
):
    reader, cursor = monitor_query
    cursor.fetchone.return_value[field] = value
    cursor.fetchone.return_value["cache_hit_rate"] = 0.25
    payload, fallback = dispatch_savings(None, "--json", reader=reader)
    fallback.assert_not_called()
    inputs = {
        "actual_cost": 2.0,
        "cache_read": 0,
        "total_input": 1,
        "compressed": 1,
        "total_output": 0,
        field: coerced,
    }
    total = inputs["total_input"] + inputs["total_output"]
    saved = (inputs["cache_read"] + inputs["compressed"]) * (2.0 / total if total > 0 else 0)
    assert payload == _live_payload(
        savings_amount=saved,
        savings_pct=saved / (2.0 + saved) * 100,
        estimated_without_compression=2.0 + saved,
        cache_hit_rate=0.25,  # request frequency is independent of summed token volumes
    )


@pytest.mark.parametrize("failure", ["query", "row", "missing", "integer", "float"])
def test_monitor_query_conversion_failures_fall_back(dispatch_savings, monitor_query, failure):
    reader, cursor = monitor_query
    if failure == "query":
        cursor.execute.side_effect = sqlite3.OperationalError("query unavailable")
    elif failure == "row":
        cursor.fetchone.return_value = None
    elif failure == "missing":
        del cursor.fetchone.return_value["actual_cost"]
    elif failure == "integer":
        cursor.fetchone.return_value["total_input"] = float("inf")
    else:
        cursor.fetchone.return_value["actual_cost"] = 10**400
    _assert_fallback(*dispatch_savings(None, "--json", reader=reader))


def _run_savings(home: Path, *argv: str, encoding: str = "utf-8") -> subprocess.CompletedProcess:
    env = dict(os.environ)
    env["HOME"] = str(home)
    env["TOKENPAK_HOME"] = str(home / ".tpk")
    for name in (
        "TOKENPAK_ENTRIES_DIR",
        "TOKENPAK_VAULT_INDEX",
        "TOKENPAK_VAULT_INDEX_PATH",
        "TOKENPAK_COMPANION_JOURNAL_DIR",
    ):
        env[name] = str(home / ".tpk" / name.lower())
    env.pop("TOKENPAK_COMPANION_MEMORY_DIRS", None)
    env.pop("TOKENPAK_DB", None)
    env.pop("TOKENPAK_MONITOR_DB", None)
    env["TOKENPAK_PORT"] = "8899"  # nothing listens here
    env["PYTHONIOENCODING"] = f"{encoding}:strict"
    fake_deps = home / "fake-deps"
    if fake_deps.exists():
        existing_pythonpath = env.get("PYTHONPATH")
        env["PYTHONPATH"] = (
            f"{fake_deps}{os.pathsep}{existing_pythonpath}"
            if existing_pythonpath
            else str(fake_deps)
        )
    return subprocess.run(
        [sys.executable, "-m", "tokenpak.cli", "savings", *argv],
        capture_output=True,
        encoding=encoding,
        cwd=str(REPO_ROOT),
        env=env,
        timeout=90,
    )


def _install_fake_tiktoken(home: Path) -> None:
    """Provide a deterministic tokenizer module to the subprocess."""
    module_dir = home / "fake-deps"
    module_dir.mkdir()
    (module_dir / "tiktoken.py").write_text(
        "class Encoder:\n"
        "    def encode(self, text):\n"
        "        return list(range(max(1, len(text) // 5)))\n"
        "def get_encoding(name):\n"
        "    assert name == 'cl100k_base'\n"
        "    return Encoder()\n",
        encoding="utf-8",
    )


def _install_unavailable_tiktoken(home: Path, failure_mode: str) -> None:
    """Exercise dependency failures independently of the installed tokenizer."""
    module_dir = home / "fake-deps"
    module_dir.mkdir()
    if failure_mode == "missing":
        source = "raise ModuleNotFoundError('private-tokenizer-detail')\n"
    else:
        assert failure_mode == "initialization"
        source = (
            "def get_encoding(name):\n"
            "    assert name == 'cl100k_base'\n"
            "    raise OSError('private-tokenizer-detail')\n"
        )
    (module_dir / "tiktoken.py").write_text(source, encoding="utf-8")


def _fresh_home(tmp_path: Path) -> Path:
    home = tmp_path / "home"
    (home / ".tpk").mkdir(parents=True)
    (home / ".tpk" / ".seen_intro").touch()  # suppress the first-run banner
    return home


def _seed_monitor_db(home: Path) -> None:
    """Create a monitor store with traffic that produces nonzero savings."""
    conn = sqlite3.connect(home / ".tpk" / "monitor.db")
    conn.execute(
        "CREATE TABLE requests ("
        "timestamp TEXT, model TEXT, status_code INT, estimated_cost REAL, "
        "input_tokens INT, output_tokens INT, cache_read_tokens INT, "
        "cache_creation_tokens INT, compressed_tokens INT, protected_tokens INT)"
    )
    now = datetime.now().isoformat()
    rows = [
        (now, "test-model", 200, 0.25, 1_000, 500, 2_000, 100, 300, 0),
        (now, "test-model", 200, 0.10, 400, 200, 800, 0, 150, 0),
        (now, "test-model", 500, 9.99, 9_999, 9_999, 0, 0, 0, 0),  # errored: excluded
    ]
    conn.executemany(
        "INSERT INTO requests VALUES (?,?,?,?,?,?,?,?,?,?)",
        rows,
    )
    conn.commit()
    conn.close()


# ---------------------------------------------------------------------------
# --json with recorded data
# ---------------------------------------------------------------------------


def test_json_with_data_emits_wellformed_document(tmp_path):
    home = _fresh_home(tmp_path)
    _seed_monitor_db(home)

    result = _run_savings(home, "--json")

    assert result.returncode == 0, result.stderr
    payload = _strict_json(result.stdout)
    assert payload["section"] == "savings"
    assert payload["days"] == 30
    assert payload["actual_cost"] > 0
    assert payload["cache_hit_rate"] == 1.0  # both successful requests hit the cache
    for key in (
        "savings_amount",
        "savings_pct",
        "cache_hit_rate",
        "estimated_without_compression",
    ):
        assert key in payload, f"missing key: {key}"


def test_hit_rate_counts_requests_even_when_their_sizes_differ(tmp_path):
    home = _fresh_home(tmp_path)
    _seed_monitor_db(home)
    database = home / ".tpk" / "monitor.db"
    with sqlite3.connect(database) as conn:
        conn.execute("UPDATE requests SET cache_read_tokens=0 WHERE input_tokens=400")
    payload = _strict_json(_run_savings(home, "--json").stdout)
    assert payload["cache_hit_rate"] == 0.5


def test_savings_agrees_with_telemetry_on_ownership_and_hit_frequency(tmp_path):
    from tokenpak.telemetry.pricing_rates import get_rates
    from tokenpak.telemetry.query_dsl import get_savings_report

    home = _fresh_home(tmp_path)
    _seed_monitor_db(home)
    database = home / ".tpk" / "monitor.db"
    with sqlite3.connect(database) as conn:
        conn.execute("ALTER TABLE requests ADD COLUMN cache_origin TEXT DEFAULT 'client'")
        conn.execute(
            "UPDATE requests SET cache_origin='unknown', cache_read_tokens=0 WHERE input_tokens=400"
        )
    # Neither a client's own cache nor an unknown origin can be claimed.
    client_only = _strict_json(_run_savings(home, "--json").stdout)
    assert client_only["cache_hit_rate"] == 0.5 and client_only["savings_amount"] == 0.0
    now = datetime.now()
    with sqlite3.connect(database) as conn:
        conn.executemany(
            "INSERT INTO requests VALUES (?, ?, ?, 0.005, 1000, 20, 500, 0, 100, 0, 'proxy')",
            [
                (now.isoformat(), "gpt-4o", 200),
                (now.isoformat(), "claude-sonnet-4-6", 201),
                (now.isoformat(), "gpt-4o", 302),
                (now.isoformat(), "gpt-4o", 503),
                ((now - timedelta(days=7)).isoformat(), "gpt-4o", 200),
            ],
        )
    data = _strict_json(_run_savings(home, "--json", "--days", "7").stdout)
    report = get_savings_report(database, days=7)
    assert report.observations == 4
    assert data["actual_cost"] == report.total_cost == pytest.approx(0.36)
    assert data["cache_hit_rate"] == report.cache_hit_rate == 0.75
    expected = 0.0
    for model in ("gpt-4o", "claude-sonnet-4-6"):
        rates = get_rates(model)
        expected += (100 * rates["input"] + 500 * (rates["input"] - rates["cached"])) / 1_000_000
    assert data["savings_amount"] == report.savings_amount == pytest.approx(expected)
    assert data["savings_pct"] == report.savings_pct


_ATTRIBUTION_COLUMNS = (
    "model",
    "status_code",
    "estimated_cost",
    "cost_basis",
    "input_tokens",
    "output_tokens",
    "cache_read_tokens",
    "provider_usage_source",
    "provider_cache_read_tokens",
    "cache_origin",
    "compressed_tokens",
)
_PRICED = ("provider_usage_rate_estimate", "mixed_usage_rate_estimate", "local_usage_rate_estimate")
_ATTRIBUTION_ROWS = [
    # The provider reported 850 cache-read tokens. The monitor's own count is 0.
    ("gpt-4o", 200, 0.01, _PRICED[0], 1000, 20, 0, "provider_usage_object", 850, "proxy", 100),
    # A provider zero outranks a local count.
    ("gpt-4o", 200, 0.02, _PRICED[1], 1000, 20, 5, "provider_usage_object", 0, "proxy", 0),
    # A provider that reported no cache field keeps the monitor's count.
    ("gpt-4o", 200, 0.03, "", 1000, 20, 7, "provider_usage_object", None, "proxy", 50),
    # Another usage source never supplies provider counts.
    ("gpt-4o", 200, 0.04, None, 1000, 20, 0, "unavailable", 900, "proxy", 0),
    # A malformed provider count is not a measurement.
    ("gpt-4o", 200, 0.05, _PRICED[2], 1000, 20, 3, "provider_usage_object", -1, "proxy", 0),
    ("gpt-4o", 200, 0.05, _PRICED[2], 1000, 20, 3, "provider_usage_object", "9", "proxy", 0),
    # Requests without an estimated price stay out of every dollar total.
    ("claude-sonnet-4-6", 200, 0.5, "subscription_billed_cost_unknown", 1000, 20, 0,
     "provider_usage_object", 600, "proxy", 400),
    ("claude-sonnet-4-6", 200, 0.7, "route_cost_unknown", 1000, 20, 300, "", None, "proxy", 0),
    ("claude-sonnet-4-6", 200, 0.9, "unknown_basis", 1000, 20, 1, "", None, "proxy", 0),
    ("claude-sonnet-4-6", 200, 0.9, 7, 1000, 20, 1, "", None, "proxy", 0),
    # Client, unknown and missing origins earn no product savings.
    ("gpt-4o", 200, 0.06, _PRICED[0], 1000, 20, 0, "provider_usage_object", 400, "client", 200),
    ("gpt-4o", 200, 0.07, _PRICED[0], 1000, 20, 0, "provider_usage_object", 400, "unknown", 0),
    ("gpt-4o", 200, 0.08, _PRICED[0], 1000, 20, 0, "provider_usage_object", 400, None, 0),
    ("gpt-4o", 500, 9.0, "non_success_cost_unmeasured", 1000, 20, 0, "provider_usage_object",
     999, "proxy", 999),
]  # fmt: skip


def _attribution_store(path: Path, dropped: str | None) -> list[dict]:
    columns = [c for c in _ATTRIBUTION_COLUMNS if c != dropped]
    rows = [
        {k: v for k, v in zip(_ATTRIBUTION_COLUMNS, spec) if k != dropped}
        for spec in _ATTRIBUTION_ROWS
    ]
    with sqlite3.connect(path) as conn:
        conn.execute(f"CREATE TABLE requests (timestamp TEXT, {', '.join(columns)})")
        conn.executemany(
            f"INSERT INTO requests VALUES (?, {', '.join('?' * len(columns))})",
            [(datetime.now().isoformat(), *row.values()) for row in rows],
        )
    return rows


def _attribution_expected(rows: list[dict], dropped: str | None) -> dict:
    """What the local receipts say, summed: the reference for every savings total."""
    from tokenpak.proxy._monitor_usage import estimated_cost, recorded_usage
    from tokenpak.telemetry.query_dsl import _bucket_savings_usd

    tracked = hits = observations = 0
    cost = 0.0
    attributed: dict[str, list[int]] = {}
    for row in rows:
        if not 200 <= row["status_code"] <= 299:
            continue
        observations += 1
        read = recorded_usage(row).cache_read_tokens
        tracked += read is not None
        hits += bool(read)
        price = estimated_cost(row)
        proxy = dropped == "cache_origin" or row["cache_origin"] == "proxy"
        if price is not None:
            cost += price
            if proxy:
                bucket = attributed.setdefault(row["model"], [0, 0])
                bucket[0] += row["compressed_tokens"]
                bucket[1] += read or 0
    savings = sum(_bucket_savings_usd(m, *bucket) for m, bucket in attributed.items())
    return {
        "observations": observations,
        "cost": cost,
        "savings": savings,
        "hit_rate": hits / tracked,
    }


@pytest.mark.parametrize(
    "dropped",
    [None, "cost_basis", "cache_origin", "provider_usage_source", "provider_cache_read_tokens"],
)
def test_savings_totals_follow_receipt_rules_on_each_schema(tmp_path, dropped):
    from tokenpak.telemetry.query_dsl import get_savings_report

    home = _fresh_home(tmp_path)
    database = home / ".tpk" / "monitor.db"
    expected = _attribution_expected(_attribution_store(database, dropped), dropped)
    assert expected["savings"] > 0 and 0 < expected["hit_rate"] < 1

    report = get_savings_report(database, days=1)
    assert report.available and report.observations == expected["observations"]
    assert report.total_cost == pytest.approx(expected["cost"])
    assert report.savings_amount == pytest.approx(expected["savings"])
    assert report.cache_hit_rate == pytest.approx(expected["hit_rate"])
    assert report.savings_pct == pytest.approx(
        expected["savings"] / (expected["cost"] + expected["savings"]) * 100
    )
    if dropped == "cache_origin":
        return  # a store without origins keeps its historical average-rate CLI estimate
    data = _strict_json(_run_savings(home, "--json", "--days", "1").stdout)
    assert data["actual_cost"] == pytest.approx(expected["cost"])
    assert data["savings_amount"] == pytest.approx(expected["savings"])
    assert data["cache_hit_rate"] == pytest.approx(expected["hit_rate"])


def test_provider_reported_cache_read_is_a_hit_through_the_monitor_writer(tmp_path):
    from tokenpak.proxy.monitor import Monitor
    from tokenpak.telemetry.pricing_rates import get_rates
    from tokenpak.telemetry.query_dsl import get_savings_report

    home = _fresh_home(tmp_path)
    database = home / ".tpk" / "monitor.db"
    monitor = Monitor(database)
    try:
        for basis, cost in (
            ("provider_usage_rate_estimate", 0.01),
            ("subscription_billed_cost_unknown", 0.5),
        ):
            monitor.log(
                model="gpt-4o",
                input_tokens=1000,
                output_tokens=20,
                cost=cost,
                latency_ms=100,
                status_code=200,
                endpoint="never-shown",
                cache_read_tokens=0,
                cache_origin="proxy",
                provider_usage_provider="openai",
                provider_usage_source="provider_usage_object",
                provider_input_tokens=1000,
                provider_output_tokens=20,
                provider_cache_read_tokens=850,
                provider_cache_creation_tokens=0,
                cost_basis=basis,
            )
        assert monitor.flush()
    finally:
        monitor.stop()
    rates = get_rates("gpt-4o")
    saved = 850 * (rates["input"] - rates["cached"]) / 1_000_000
    data = _strict_json(_run_savings(home, "--json").stdout)
    assert data["cache_hit_rate"] == 1.0
    assert data["actual_cost"] == pytest.approx(0.01)
    assert data["savings_amount"] == pytest.approx(saved)
    report = get_savings_report(database)
    assert report.cache_hit_rate == 1.0 and report.observations == 2
    assert report.total_cost == pytest.approx(0.01)
    assert report.savings_amount == pytest.approx(saved)


def test_json_with_infinite_monitor_cost_from_sqlite(tmp_path):
    home = _fresh_home(tmp_path)
    _seed_monitor_db(home)
    database = home / ".tpk" / "monitor.db"
    with sqlite3.connect(database) as conn:
        conn.execute(
            "UPDATE requests SET estimated_cost=?, input_tokens=1, output_tokens=0, "
            "cache_read_tokens=0, compressed_tokens=1 WHERE status_code < 400",
            (float("inf"),),
        )
    result = _run_savings(home, "--json")
    assert result.returncode == 0, result.stderr
    assert _strict_json(result.stdout) == _live_payload(
        actual_cost=None,
        savings_amount=None,
        savings_pct=None,
        estimated_without_compression=None,
    )
    with sqlite3.connect(database) as conn:
        assert conn.execute(
            "SELECT estimated_cost FROM requests WHERE status_code < 400"
        ).fetchone()[0] == float("inf")


def test_json_respects_days_flag(tmp_path):
    home = _fresh_home(tmp_path)
    _seed_monitor_db(home)

    result = _run_savings(home, "--json", "--days", "7")

    assert result.returncode == 0, result.stderr
    payload = _strict_json(result.stdout)
    assert payload["days"] == 7


def test_json_verify_emits_both_counts_and_divergence(tmp_path):
    home = _fresh_home(tmp_path)
    _seed_monitor_db(home)
    _install_fake_tiktoken(home)

    result = _run_savings(home, "--json", "--verify")

    assert result.returncode == 0, result.stderr
    payload = _strict_json(result.stdout)
    verification = payload["verification"]
    assert verification["available"] is True
    assert verification["scope"] == "packaged-fixture-corpus"
    assert verification["reported_count"] > 0
    assert verification["independent_count"] > 0
    assert verification["absolute_divergence"] >= 0
    assert verification["relative_divergence"] >= 0


# ---------------------------------------------------------------------------
# --json empty state (fresh install, no stores)
# ---------------------------------------------------------------------------


def test_json_empty_state_is_wellformed_and_exits_zero(tmp_path):
    home = _fresh_home(tmp_path)

    result = _run_savings(home, "--json")

    assert result.returncode == 0, result.stderr
    payload = _strict_json(result.stdout)
    assert payload["section"] == "savings"
    assert payload["days"] == 30
    assert payload["savings_amount"] == 0.0
    assert payload["observations"] == 0
    # No readable store on a fresh install: the document says so explicitly
    # instead of passing off zeros as measurements.
    assert payload["available"] is False


# ---------------------------------------------------------------------------
# human output unchanged without the flag
# ---------------------------------------------------------------------------


def _is_json(text: str) -> bool:
    try:
        json.loads(text)
    except json.JSONDecodeError:
        return False
    return True


def test_human_empty_state_output_unchanged(tmp_path):
    home = _fresh_home(tmp_path)

    result = _run_savings(home)

    assert result.returncode == 0, result.stderr
    assert "No savings data yet" in result.stdout
    assert not _is_json(result.stdout), "human-readable output must not be a JSON document"


@pytest.mark.parametrize("encoding, divider", [("cp1252", "-"), ("utf-8", "─")])
def test_human_output_with_data_unchanged(tmp_path, encoding, divider):
    home = _fresh_home(tmp_path)
    _seed_monitor_db(home)

    result = _run_savings(home, encoding=encoding)

    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines()[:2] == [f"TOKENPAK v{__version__}  |  Savings", divider * 40]
    assert "Actual Cost" in result.stdout
    assert "Est. Savings" in result.stdout


def test_human_verify_prints_scope_counts_and_divergence(tmp_path):
    home = _fresh_home(tmp_path)
    _seed_monitor_db(home)
    _install_fake_tiktoken(home)

    result = _run_savings(home, "--verify")

    assert result.returncode == 0, result.stderr
    assert "Independent token-count verification" in result.stdout
    assert "does not recount logged requests" in result.stdout
    assert "Reported (utf8-bytes-div-4)" in result.stdout
    assert "Independent (tiktoken:cl100k_base)" in result.stdout
    assert "Divergence:" in result.stdout


@pytest.mark.parametrize("failure_mode", ["missing", "initialization"])
@pytest.mark.parametrize("as_json", [False, True])
@pytest.mark.parametrize("has_data", [False, True])
def test_verify_unavailable_preserves_savings_output(
    tmp_path, failure_mode: str, as_json: bool, has_data: bool
):
    home = _fresh_home(tmp_path)
    if has_data:
        _seed_monitor_db(home)
    _install_unavailable_tiktoken(home, failure_mode)
    output_args = ("--json",) if as_json else ()

    baseline = _run_savings(home, *output_args)
    result = _run_savings(home, *output_args, "--verify")

    assert baseline.returncode == 0, baseline.stderr
    assert result.returncode == 0, result.stderr
    assert "private-tokenizer-detail" not in result.stdout + result.stderr
    assert "Traceback" not in result.stdout + result.stderr
    if as_json:
        payload = _strict_json(result.stdout)
        verification = payload.pop("verification")
        assert payload == _strict_json(baseline.stdout)
        assert verification["available"] is False
        assert verification["scope"] == "packaged-fixture-corpus"
        assert "does not recount logged requests" in verification["scope_note"]
        for field in (
            "reported_count",
            "independent_count",
            "absolute_divergence",
            "relative_divergence",
        ):
            assert field not in verification
        message = verification["message"]
    else:
        assert result.stdout.startswith(baseline.stdout)
        assert "Independent token-count verification" in result.stdout
        assert "does not recount logged requests" in result.stdout
        assert "Unavailable:" in result.stdout
        assert "Divergence:" not in result.stdout
        message = result.stdout
    assert "tokenpak[tokens]" in message
    if failure_mode == "missing":
        assert "requires tiktoken" in message
    else:
        assert "could not initialize cl100k_base" in message
        assert "readable cache" in message


# ---------------------------------------------------------------------------
# help surface
# ---------------------------------------------------------------------------


def test_help_advertises_json_flag(tmp_path):
    home = _fresh_home(tmp_path)

    result = _run_savings(home, "--help")

    assert result.returncode == 0, result.stderr
    assert "--json" in result.stdout
    assert "--verify" in result.stdout
