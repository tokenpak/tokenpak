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


def test_doctor_accepts_a_finite_zero_in_summary_only_receipt(homes, capsys):
    legacy, canonical = homes
    _split_fixture(legacy, canonical)
    _old_receipt(legacy, canonical, {"CONFLICT": 0})

    row = _boundary_row(capsys)

    assert row["status"] == "pass"
    assert "migrated on" in row["message"]
