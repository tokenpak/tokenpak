"""Contracts for the weekly seed pricing catalog warning."""

import json
import re
from datetime import date, timedelta

import pytest
import yaml

from scripts.ci import check_pricing_catalog_age as check
from tokenpak.telemetry.pricing import _STALENESS_DAYS, PricingCatalog

UPDATED = date(2026, 9, 4)
WORKFLOW = check.ROOT / ".github/workflows/pricing-catalog-age.yml"


@pytest.fixture
def catalog(tmp_path, monkeypatch):
    monkeypatch.setattr(check, "ROOT", tmp_path)
    path = tmp_path / "tokenpak/models/data/seed_catalog.json"
    path.parent.mkdir(parents=True)
    return path


def test_warning_threshold_tracks_pr_freshness_limit():
    assert check.WARNING_AGE_DAYS == _STALENESS_DAYS - 14


def test_age_check_reads_the_same_date_as_pricing_loader(catalog, capsys, monkeypatch):
    monkeypatch.setattr(PricingCatalog, "check_staleness", lambda self: None)
    catalog.write_text(
        '{"_meta":{"updated":"2026-01-01","updated":"2026-09-04","note":"é"},"models":{}}',
        encoding="utf-8",
    )
    assert PricingCatalog.load(catalog).updated == UPDATED.isoformat()
    assert check.main(UPDATED) == 0
    assert "age: 0 days" in capsys.readouterr().out


@pytest.mark.parametrize(("age", "status"), [(0, 0), (75, 0), (76, 1), (90, 1), (91, 1), (-1, 1)])
def test_catalog_age(catalog, capsys, age, status):
    catalog.write_text(json.dumps({"_meta": {"updated": UPDATED.isoformat()}}), encoding="utf-8")
    assert check.main(UPDATED + timedelta(days=age)) == status
    out, err = capsys.readouterr()
    message = err if status else out
    assert f"age: {age} days" in message
    assert "PR freshness CI first fails at age 91 on 2026-12-04" in message
    assert "tokenpak/models/data/seed_catalog.json" in message
    if age < 0:
        assert "in the future" in message
    elif status:
        assert "Refresh is due" in message


BAD_JSON_VALUES = [
    None,
    [],
    [0],
    {},
    {"date": "2026-09-04"},
    0,
    -1,
    0.5,
    10**400,
    float("nan"),
    float("inf"),
    True,
    "0",
    "unknown",
]


@pytest.mark.parametrize("shape", ["root", "_meta", "updated"])
@pytest.mark.parametrize("value", BAD_JSON_VALUES)
def test_unsupported_catalog_values_fail(catalog, capsys, shape, value):
    raw = {"root": value, "_meta": {"_meta": value}, "updated": {"_meta": {"updated": value}}}
    catalog.write_text(json.dumps(raw[shape]), encoding="utf-8")
    assert check.main(UPDATED) == 1
    assert "Cannot read _meta.updated" in capsys.readouterr().err


@pytest.mark.parametrize("payload", [None, b"{", b"\xff", b'{"_meta": {"updated": "2026-02-30"}}'])
def test_missing_or_unreadable_catalog_date_fails(catalog, capsys, payload):
    if payload is not None:
        catalog.write_bytes(payload)
    assert check.main(UPDATED) == 1
    message = capsys.readouterr().err
    assert "Cannot read _meta.updated" in message
    assert "tokenpak/models/data/seed_catalog.json" in message


def test_catalog_date_near_end_of_calendar(capsys):
    assert check.check_age(date.max, UPDATED) == 1
    assert "beyond 9999-12-31" in capsys.readouterr().err


def test_weekly_workflow_runs_only_the_catalog_check():
    workflow = yaml.load(WORKFLOW.read_text(encoding="utf-8"), Loader=yaml.BaseLoader)
    checkout = workflow["jobs"]["check"]["steps"][0]["uses"]
    assert re.fullmatch(r"actions/checkout@[0-9a-f]{40}", checkout)
    assert workflow == {
        "name": "Pricing catalog age",
        "on": {"schedule": [{"cron": "23 10 * * 1"}], "workflow_dispatch": ""},
        "permissions": {"contents": "read"},
        "jobs": {
            "check": {
                "runs-on": "ubuntu-latest",
                "timeout-minutes": "5",
                "steps": [
                    {"uses": checkout, "with": {"persist-credentials": "false"}},
                    {
                        "name": "Check seed pricing catalog age",
                        "run": "python3 -I scripts/ci/check_pricing_catalog_age.py",
                    },
                ],
            }
        },
    }
