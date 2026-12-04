# SPDX-License-Identifier: Apache-2.0

import json

import pytest

from tests.cli.test_home_migrate import _boundary_row, _old_receipt, _split_fixture
from tests.cli.test_home_migrate import homes as homes
from tokenpak import _paths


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


@pytest.mark.parametrize("count", [2, 2.0, "2"])
def test_doctor_counts_summary_only_conflicts(homes, capsys, count):
    legacy, canonical = homes
    _split_fixture(legacy, canonical)
    _old_receipt(legacy, canonical, {"CONFLICT": count})

    row = _boundary_row(capsys)

    assert row["status"] == "warn"
    assert "migration incomplete: 2 unresolved" in row["message"]


def test_doctor_accepts_empty_list_when_summary_is_null(homes, capsys):
    legacy, canonical = homes
    _split_fixture(legacy, canonical)
    body = {"status": "complete", "summary": None, "unresolved": [], "epoch": 1e12}
    _paths.migration_receipt_path().write_text(json.dumps(body), encoding="utf-8")

    assert _boundary_row(capsys)["status"] == "pass"
