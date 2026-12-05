# SPDX-License-Identifier: Apache-2.0

import json
import os
from decimal import localcontext
from pathlib import Path
from types import SimpleNamespace

import pytest

from tests.cli.test_home_migrate import _boundary_row, _doctor_row, _old_receipt, _split_fixture
from tests.cli.test_home_migrate import homes as homes
from tokenpak import _paths
from tokenpak.core import config_loader


@pytest.mark.parametrize("opener,closer", [("[", "]"), ('{"extra":', "}")])
@pytest.mark.parametrize("inject_decoder_failure", [False, True], ids=["native", "injected"])
def test_doctor_warns_for_deeply_nested_migration_receipt(
    homes, capsys, monkeypatch, opener, closer, inject_decoder_failure
):
    legacy, canonical = homes
    _split_fixture(legacy, canonical)
    # Since Python 3.12, the C decoder's limit is independent of
    # sys.getrecursionlimit(). Check that the native input actually overflows,
    # and inject the same failure to pin the contract independently of that limit.
    nested = opener * 10_000 + "0" + closer * 10_000
    receipt = '{"status":"complete","summary":{},"extra":' + nested + "}"
    _paths.migration_receipt_path().write_text(receipt, encoding="utf-8")
    if inject_decoder_failure:
        loads = json.loads

        def decode(text, **kwargs):
            if text == receipt:
                raise RecursionError("receipt exceeds decoder recursion limit")
            return loads(text, **kwargs)

        monkeypatch.setattr(json, "loads", decode)

    for preserve_decimal_text in (False, True):
        with pytest.raises(RecursionError):
            json.loads(receipt, parse_float=str if preserve_decimal_text else None)
        assert _paths.read_migration_receipt(preserve_decimal_text=preserve_decimal_text) is None

    row = _boundary_row(capsys)
    assert row["status"] == "warn"
    assert "split home: both homes hold state" in row["message"]
    assert not _paths.is_migrated_home()
    assert _paths.legacy_written_since_migration() is None


@pytest.fixture
def config_homes(homes, monkeypatch):
    """Resolve the sandbox config even if another test already loaded one."""
    monkeypatch.delenv("TOKENPAK_CONFIG", raising=False)
    monkeypatch.setattr(config_loader, "_config", None)
    monkeypatch.setattr(config_loader, "_load_error", None)
    return homes


@pytest.mark.parametrize(
    ("count", "config_newer"),
    [(4, True), (5, True), (6, True), (999, True), (1000, True), (1001, True), (1001, False)],
)
def test_doctor_checks_config_independently_of_legacy_scan_limit(
    config_homes, capsys, monkeypatch, count, config_newer
):
    legacy, canonical = config_homes
    _split_fixture(legacy, canonical)
    config = legacy / "config.yaml"
    config.write_text("a: 9\nb: 2\n", encoding="utf-8")
    receipt_ns = 1_700_000_000_000_000_000
    later_ns = receipt_ns + 2_000_000_000
    config_ns = later_ns if config_newer else receipt_ns - 2_000_000_000
    os.utime(config, ns=(config_ns, config_ns))
    artifacts = legacy / "artifacts"
    artifacts.mkdir()
    for number in range(count):
        sibling = artifacts / f"{number:04}.json"
        sibling.touch()
        os.utime(sibling, ns=(later_ns, later_ns))
    _paths.migration_receipt_path().write_text(
        '{"summary": {}, "epoch": 1700000000}', encoding="utf-8"
    )

    expected = [f"artifacts/{number:04}.json" for number in range(count)]
    if config_newer:
        expected.append("config.yaml")
    assert _paths.legacy_written_since_migration() == expected[:5]
    assert _paths.legacy_written_since_migration(limit=1000) == expected[:1000]
    assert config_loader.load_config() == {"a": 1}
    iterdir = Path.iterdir
    scans = 0

    def count_artifact_scans(path):
        nonlocal scans
        if path == artifacts:
            scans += 1
        return iterdir(path)

    monkeypatch.setattr(Path, "iterdir", count_artifact_scans)
    row = _doctor_row(capsys, "home_config")
    if config_newer:
        assert row and row["status"] == "warn"
        assert "Legacy-only settings: b." in row["detail"]
    else:
        assert row is None
    assert scans == 1


@pytest.mark.parametrize(
    ("legacy_yaml", "receipt", "warn"),
    [
        (None, '{"summary": {}, "epoch": 0}', False),
        ("a: 9\n", '{"summary": {}, "epoch": 0}', False),
        ("a: 9\nb: 2\n", '{"summary": {}, "epoch": 4102444800}', False),
        ("a: 9\nb: 2\n", None, True),
        ("a: 9\nb: 2\n", "", True),
        ("a: 9\nb: 2\n", "\ufeff", True),
        ("a: 9\nb: 2\n", "[]", True),
        ("a: 9\nb: 2\n", '{"summary": {}, "status": []}', True),
    ],
)
def test_doctor_preserves_legacy_settings_warning_conditions(
    config_homes, capsys, legacy_yaml, receipt, warn
):
    legacy, canonical = config_homes
    _split_fixture(legacy, canonical)
    config = legacy / "config.yaml"
    if legacy_yaml is None:
        config.unlink()
        (legacy / "budget.db").touch()
    else:
        config.write_text(legacy_yaml, encoding="utf-8")
    if receipt is not None:
        _paths.migration_receipt_path().write_text(receipt, encoding="utf-8")

    assert config_loader.load_config() == {"a": 1}
    assert (_doctor_row(capsys, "home_config") is not None) == warn


@pytest.mark.parametrize("precision", [28, 6])
@pytest.mark.parametrize(
    ("stored_ns", "epoch", "newer"),
    [
        (-1, "1700000000", False),
        (0, "1700000000", False),
        (1, "1700000000", True),
        (100, '"1700000000.000000100"', False),
        (100, '"1700000000.000000101"', False),
        (100, "1700000000.000000099", True),
        (0, "1700000000.000000001", False),
        (0, "1699999999.999999999", True),
        (-2_000_000_000, "1700000000", False),
        (2_000_000_000, "1700000000", True),
        (500_000_000, "1700000000", True),
        (750_000_000, "1700000000.25", True),
        (750_000_000, '"1700000000.25"', True),
    ],
)
def test_doctor_compares_observed_mtime_without_float_rounding(
    homes, capsys, monkeypatch, stored_ns, epoch, newer, precision
):
    legacy, canonical = homes
    _split_fixture(legacy, canonical)
    config = legacy / "config.yaml"
    config.write_text("a: 1\nb: 2\n", encoding="utf-8")
    _paths.migration_receipt_path().write_text(
        '{"summary": {}, "epoch": ' + epoch + "}", encoding="utf-8"
    )
    stat = Path.stat
    mtime_ns = 1_700_000_000_000_000_000 + stored_ns

    def config_stat(path, **kwargs):
        actual = stat(path, **kwargs)
        if path == config:
            return SimpleNamespace(
                st_mode=actual.st_mode,
                st_nlink=actual.st_nlink,
                st_mtime_ns=mtime_ns,
                st_mtime=mtime_ns / 1_000_000_000,
            )
        return actual

    monkeypatch.setattr(Path, "stat", config_stat)
    with localcontext() as context:
        context.prec = precision
        boundary = _boundary_row(capsys)
        assert ("legacy home written after migration" in boundary["message"]) == newer
        assert (_doctor_row(capsys, "home_config") is not None) == newer


@pytest.mark.parametrize(
    ("count", "expected"),
    [
        pytest.param("invalid", 1, id="malformed"),
        pytest.param(float("inf"), 1, id="positive-infinity"),
        pytest.param(float("-inf"), 1, id="negative-infinity"),
        pytest.param(float("nan"), 1, id="nan"),
        pytest.param(0, 1, id="listed-work-outranks-zero"),
        pytest.param(2, 2, id="finite"),
    ],
)
def test_doctor_reports_unresolved_migration_receipt_counts(homes, capsys, count, expected):
    legacy, canonical = homes
    _split_fixture(legacy, canonical)
    body = {"summary": {"CONFLICT": count}, "unresolved": [{"path": "config.yaml"}]}
    _paths.migration_receipt_path().write_text(json.dumps(body), encoding="utf-8")

    row = _boundary_row(capsys)

    assert row["status"] == "warn"
    assert f"migration incomplete: {expected} unresolved" in row["message"]
    assert str(legacy) in row["detail"]
    assert "Keep it." in row["detail"]
    assert "`tokenpak home migrate`" in row["detail"]
    assert "`tokenpak home migrate --apply`" in row["detail"]


@pytest.mark.parametrize(
    "count",
    [
        pytest.param(float("inf"), id="positive-infinity"),
        pytest.param(float("-inf"), id="negative-infinity"),
        pytest.param(float("nan"), id="nan"),
        pytest.param(-1, id="negative-number"),
        pytest.param("-3", id="negative-text"),
        pytest.param(0.5, id="fractional-number"),
        pytest.param(False, id="boolean"),
        pytest.param("0.5", id="fractional-text"),
        pytest.param(None, id="null-count"),
    ],
)
def test_doctor_keeps_legacy_home_with_unverified_receipt_count(homes, capsys, count):
    legacy, canonical = homes
    _split_fixture(legacy, canonical)
    _old_receipt(legacy, canonical, {"CONFLICT": count})

    row = _boundary_row(capsys)

    assert row["status"] == "warn"
    assert "migration incomplete: items unresolved" in row["message"]
    assert str(legacy) in row["detail"]
    assert "Keep it." in row["detail"]
    assert "`tokenpak home migrate`" in row["detail"]


@pytest.mark.parametrize(
    "body",
    [
        pytest.param({}, id="missing-summary-and-list"),
        pytest.param({"summary": None}, id="null-summary"),
        pytest.param({"summary": []}, id="wrong-type-summary"),
        pytest.param({"unresolved": None}, id="null-list"),
        pytest.param({"unresolved": {}}, id="wrong-type-list"),
    ],
)
def test_doctor_keeps_legacy_home_without_count_evidence(homes, capsys, body):
    legacy, canonical = homes
    _split_fixture(legacy, canonical)
    _paths.migration_receipt_path().write_text(json.dumps(body), encoding="utf-8")

    row = _boundary_row(capsys)

    assert row["status"] == "warn"
    assert str(legacy) in row["detail"]
    assert "Keep it." in row["detail"]


@pytest.mark.parametrize("count", [0, 0.0, "0"])
def test_doctor_accepts_a_finite_zero_in_summary_only_receipt(homes, capsys, count):
    legacy, canonical = homes
    _split_fixture(legacy, canonical)
    _old_receipt(legacy, canonical, {"CONFLICT": count})

    row = _boundary_row(capsys)

    assert row["status"] == "pass"
    assert "migrated on" in row["message"]


@pytest.mark.parametrize(
    ("count", "expected"),
    [
        (2, 2),
        (2.0, 2),
        ("2", 2),
        pytest.param(" \t+002\n", 2, id="signed-padded-integer-text"),
        pytest.param("1_000", 1000, id="underscores-in-integer-text"),
        pytest.param("\u0662", 2, id="unicode-decimal-digit"),
        pytest.param(10**400, 10**400, id="integer-beyond-float-range"),
        pytest.param(str(10**400), 10**400, id="integer-text-beyond-float-range"),
    ],
)
def test_doctor_counts_summary_only_conflicts(homes, capsys, count, expected):
    legacy, canonical = homes
    _split_fixture(legacy, canonical)
    _old_receipt(legacy, canonical, {"CONFLICT": count})

    row = _boundary_row(capsys)

    assert row["status"] == "warn"
    assert f"migration incomplete: {expected} unresolved" in row["message"]


@pytest.mark.parametrize(
    ("summary_fields", "status"),
    [
        pytest.param({}, "pass", id="empty-list-without-summary"),
        pytest.param({"summary": None}, "pass", id="empty-list-fallback-for-null-summary"),
        pytest.param(
            {"summary": {"CONFLICT": None}}, "pass", id="empty-list-fallback-for-null-count"
        ),
        pytest.param({"summary": {}}, "pass", id="missing-conflict-key-means-zero"),
        pytest.param({"summary": {"CONFLICT": 2}}, "warn", id="empty-list-keeps-summary-conflicts"),
    ],
)
def test_doctor_interprets_explicit_empty_list(homes, capsys, summary_fields, status):
    legacy, canonical = homes
    _split_fixture(legacy, canonical)
    body = {"status": "complete", "unresolved": [], "epoch": 4102444800, **summary_fields}
    _paths.migration_receipt_path().write_text(json.dumps(body), encoding="utf-8")

    row = _boundary_row(capsys)
    assert row["status"] == status
    if status == "warn":
        assert "2 unresolved" in row["message"]


@pytest.mark.parametrize(
    ("epoch_json", "expected"),
    [
        pytest.param(None, "unknown", id="missing"),
        pytest.param('"invalid"', "unknown", id="malformed"),
        pytest.param('"_1"', "unknown", id="misplaced-underscore"),
        pytest.param("null", "unknown", id="null"),
        pytest.param("[]", "unknown", id="list"),
        pytest.param("true", "unknown", id="boolean"),
        pytest.param(r'"\ud800"', "unknown", id="lone-surrogate"),
        pytest.param("-1", "unknown", id="negative"),
        pytest.param("NaN", "unknown", id="nan"),
        pytest.param("Infinity", "unknown", id="infinity"),
        pytest.param("-Infinity", "unknown", id="negative-infinity"),
        pytest.param('"NaN"', "unknown", id="nan-text"),
        pytest.param('"Infinity"', "unknown", id="infinity-text"),
        pytest.param('"-Infinity"', "unknown", id="negative-infinity-text"),
        pytest.param(str(10**400), "unknown", id="overflow"),
        pytest.param('"1e400"', "unknown", id="text-overflow"),
        pytest.param("1e20", "unknown", id="future-float"),
        pytest.param('"1e20"', "unknown", id="future-text"),
        pytest.param(str(10**100), "unknown", id="huge-integer"),
        pytest.param("1e308", "unknown", id="huge-finite-float"),
        pytest.param("253402300800", "unknown", id="year-10000"),
        pytest.param('"253402300800"', "unknown", id="year-10000-text"),
        pytest.param("253402300800.000001", "unknown", id="just-above-bound"),
        pytest.param('"-1e-9999"', "unknown", id="negative-text-underflow"),
        pytest.param("-1e-9999", "unknown", id="negative-number-underflow"),
        pytest.param("253402300799.999999", "quiet", id="just-below-bound"),
        pytest.param('"253402300799.999999"', "quiet", id="just-below-bound-text"),
        pytest.param("1700000000", "quiet", id="equal-mtime"),
        pytest.param('"  +1_700_000_000.5  "', "quiet", id="later-numeric-text"),
        pytest.param("1699999999.5", "newer", id="earlier-fractional-epoch"),
        pytest.param("1699999999.999999999", "newer", id="epoch-rounds-to-mtime"),
        pytest.param("0", "newer", id="zero"),
    ],
)
def test_doctor_checks_receipt_epoch_for_legacy_writes(homes, capsys, epoch_json, expected):
    legacy, canonical = homes
    _split_fixture(legacy, canonical)
    legacy_config = legacy / "config.yaml"
    legacy_config.write_text("a: 1\nb: 2\n", encoding="utf-8")
    os.utime(legacy_config, (1700000000, 1700000000))
    # Keep the original JSON number so the test fixture does not round it.
    epoch_field = "" if epoch_json is None else f', "epoch": {epoch_json}'
    _paths.migration_receipt_path().write_text(
        '{"summary": {}' + epoch_field + "}", encoding="utf-8"
    )

    boundary = _boundary_row(capsys)
    config = _doctor_row(capsys, "home_config")
    if expected == "quiet":
        assert boundary["status"] == "pass"
        assert "can be removed" in boundary["detail"]
        assert config is None
    else:
        assert boundary["status"] == "warn", boundary
        assert "can be removed" not in boundary["detail"]
        assert config and config["status"] == "warn"
        if expected == "unknown":
            assert "could not check for later legacy writes" in boundary["message"]
            assert "Keep it." in boundary["detail"]
        else:
            assert "legacy home written after migration" in boundary["message"]
            assert "config.yaml" in boundary["detail"]


@pytest.mark.parametrize("state", ["complete", "legacy-written", "incomplete"])
@pytest.mark.parametrize(
    ("date_fields", "expected"),
    [
        pytest.param({}, "an earlier run", id="missing"),
        pytest.param({"migrated_at_utc": None}, "an earlier run", id="null"),
        pytest.param(
            {"migrated_at_utc": "2026-10-01T00:00:00Z"}, "2026-10-01T00:00:00Z", id="valid"
        ),
        pytest.param(
            {"migrated_at_utc": "2024-02-29T12:34:56Z"}, "2024-02-29T12:34:56Z", id="leap-day"
        ),
        *[
            pytest.param({"migrated_at_utc": value}, "an earlier run", id=case)
            for case, value in [
                ("empty-text", ""),
                ("whitespace", " \t"),
                ("numeric-text", "0"),
                ("other-text", "legacy display date"),
                ("zero", 0),
                ("negative", -1),
                ("fractional", 0.5),
                ("false", False),
                ("true", True),
                ("empty-list", []),
                ("nonempty-list", ["2026-10-01T00:00:00Z"]),
                ("empty-object", {}),
                ("object", {"date": "2026-10-01T00:00:00Z"}),
                ("nan", float("nan")),
                ("infinity", float("inf")),
                ("negative-infinity", float("-inf")),
                ("large-integer", 10**400),
                ("invalid-day", "2026-02-29T12:34:56Z"),
                ("invalid-time", "2026-10-01T24:00:00Z"),
                ("date-only", "2026-10-01"),
                ("offset", "2026-10-01T00:00:00+00:00"),
                ("fractional-seconds", "2026-10-01T00:00:00.123Z"),
                ("unpadded", "2026-1-01T00:00:00Z"),
                ("space-separator", "2026-10-01 00:00:00Z"),
                ("lowercase", "2026-10-01t00:00:00z"),
                ("lowercase-t", "2026-10-01t00:00:00Z"),
                ("lowercase-z", "2026-10-01T00:00:00z"),
                ("non-ascii-year", "202\u0666-10-01T00:00:00Z"),
                ("non-ascii-day", "2026-10-1\u0661T00:00:00Z"),
                ("non-ascii-hour", "2026-10-01T0\u0660:00:00Z"),
                ("non-ascii-minute", "2026-10-01T00:0\u0660:00Z"),
                ("non-ascii-second", "2026-10-01T00:00:0\u0660Z"),
                ("trailing-newline", "2026-10-01T00:00:00Z\n"),
            ]
        ],
    ],
)
def test_doctor_displays_migration_receipt_date(homes, capsys, state, date_fields, expected):
    legacy, canonical = homes
    _split_fixture(legacy, canonical)
    body = {"summary": {}, "epoch": 4102444800, **date_fields}
    if state == "legacy-written":
        body["epoch"] = 0
    elif state == "incomplete":
        body["summary"] = {"CONFLICT": 1}
    _paths.migration_receipt_path().write_text(json.dumps(body), encoding="utf-8")

    row = _boundary_row(capsys)

    if state == "complete":
        assert row["status"] == "pass"
        assert row["message"] == f"~/.tpk/ boundary    migrated on {expected}"
    elif state == "legacy-written":
        assert row["status"] == "warn"
        assert "legacy home written after migration" in row["message"]
        assert f"after the migration on {expected} (for example" in row["detail"]
    else:
        assert row["status"] == "warn"
        assert "migration incomplete: 1 unresolved" in row["message"]
        assert row["detail"].startswith(f"The migration on {expected} left items unresolved")


@pytest.mark.parametrize(
    "fields",
    [
        pytest.param({}, id="legacy-summary"),
        *[
            pytest.param({"unresolved": value}, id=f"container-{case}")
            for case, value in [
                ("null", None),
                ("empty-list", []),
                ("text", "config.yaml"),
                ("object", {"path": "config.yaml"}),
                ("number", 1),
                ("bool", True),
            ]
        ],
        *[
            pytest.param({"unresolved": [value]}, id=f"entry-{case}")
            for case, value in [
                ("null", None),
                ("empty-object", {}),
                ("text", "config.yaml"),
                ("list", [{"path": "config.yaml"}]),
                ("number", 1),
                ("bool", True),
            ]
        ],
        *[
            pytest.param({"unresolved": [{"path": value}]}, id=f"path-{case}")
            for case, value in [
                ("null", None),
                ("empty", ""),
                ("zero", 0),
                ("negative", -1),
                ("fractional", 0.5),
                ("large-integer", 10**400),
                ("nan", float("nan")),
                ("infinity", float("inf")),
                ("negative-infinity", float("-inf")),
                ("false", False),
                ("true", True),
                ("empty-list", []),
                ("list", ["config.yaml"]),
                ("empty-object", {}),
                ("object", {"name": "config.yaml"}),
                ("nul", "config\0.yaml"),
                ("surrogate", "config\ud800.yaml"),
            ]
        ],
    ],
)
def test_doctor_omits_invalid_unresolved_path_examples(homes, capsys, fields):
    legacy, canonical = homes
    _split_fixture(legacy, canonical)
    body = {"summary": {"CONFLICT": 1}, **fields}
    _paths.migration_receipt_path().write_text(json.dumps(body), encoding="utf-8")

    row = _boundary_row(capsys)
    assert row["status"] == "warn"
    assert "migration incomplete: 1 unresolved" in row["message"]
    assert "left items unresolved, so" in row["detail"]


def test_doctor_displays_first_three_valid_unresolved_paths(homes, capsys):
    legacy, canonical = homes
    _split_fixture(legacy, canonical)
    body = {
        "status": "incomplete",
        "unresolved": [
            {"path": "data/caf\u00e9.db"},
            {"path": False},
            {"path": "0"},
            {},
            {"path": " state.json "},
            {"path": "fourth.db"},
        ],
    }
    _paths.migration_receipt_path().write_text(json.dumps(body), encoding="utf-8")

    row = _boundary_row(capsys)
    assert row["status"] == "warn"
    assert "migration incomplete: 6 unresolved" in row["message"]
    assert (
        "left items unresolved (for example data/caf\u00e9.db, 0,  state.json ), so"
        in row["detail"]
    )
