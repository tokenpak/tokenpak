"""Contracts for the weekly seed pricing catalog warning."""

import json
import re
import shutil
import subprocess
import sys
from datetime import date, datetime, timedelta, timezone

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


@pytest.fixture
def script_repo(tmp_path, catalog):
    script = tmp_path / "scripts/ci/check_pricing_catalog_age.py"
    script.parent.mkdir(parents=True)
    shutil.copyfile(check.__file__, script)
    return tmp_path, script.relative_to(tmp_path)


def test_script_exits_with_warning_at_age_76(script_repo, catalog):
    root, script = script_repo
    today = datetime.now(timezone.utc).date()
    updated = today - timedelta(days=76)
    catalog.write_text(json.dumps({"_meta": {"updated": updated.isoformat()}}), encoding="utf-8")

    result = subprocess.run(
        [sys.executable, "-I", str(script)], cwd=root, capture_output=True, text=True, timeout=10
    )

    assert result.returncode == 1, result
    assert not result.stdout
    # The real clock can cross UTC midnight while the child starts.
    latest_age = (datetime.now(timezone.utc).date() - updated).days
    assert any(f"age: {age} days" in result.stderr for age in (76, latest_age))
    assert "Refresh is due." in result.stderr


def test_script_uses_utc_date_at_midnight(script_repo, catalog):
    root, script = script_repo
    catalog.write_text(json.dumps({"_meta": {"updated": UPDATED.isoformat()}}), encoding="utf-8")
    # Install the clock inside the isolated child. A fixed local offset works
    # on Windows as well as POSIX, without environment or system clock changes.
    bootstrap = """
import datetime
import runpy
import sys

instant = datetime.datetime.fromisoformat("2026-11-19T00:30:00+00:00")
local = datetime.timezone(datetime.timedelta(hours=-8))

class FixedDateTime(datetime.datetime):
    @classmethod
    def now(cls, tz=None):
        if tz is None:
            return instant.astimezone(local).replace(tzinfo=None)
        return instant.astimezone(tz)

class FixedDate(datetime.date):
    @classmethod
    def today(cls):
        return instant.astimezone(local).date()

datetime.datetime = FixedDateTime
datetime.date = FixedDate
assert sys.flags.isolated
assert datetime.date.today().isoformat() == "2026-11-18"
assert datetime.datetime.now(datetime.timezone.utc).date().isoformat() == "2026-11-19"
runpy.run_path(sys.argv[1], run_name="__main__")
"""
    result = subprocess.run(
        [sys.executable, "-I", "-c", bootstrap, str(script)],
        cwd=root,
        capture_output=True,
        text=True,
        timeout=10,
    )

    assert result.returncode == 1, result
    assert not result.stdout
    assert "age: 76 days" in result.stderr


def test_script_rejects_invalid_utf8_outside_date_metadata(script_repo, catalog):
    root, script = script_repo
    updated = datetime.now(timezone.utc).date()
    payload = json.dumps({"_meta": {"updated": updated.isoformat()}, "models": {}, "note": "x"})
    catalog.write_bytes(payload.encode("utf-8").replace(b'"x"', b'"\xff"'))

    result = subprocess.run(
        [sys.executable, "-I", str(script)], cwd=root, capture_output=True, text=True, timeout=10
    )

    assert result.returncode == 1, result
    assert not result.stdout
    assert "Cannot read _meta.updated" in result.stderr
    assert "UnicodeDecodeError" in result.stderr
    with pytest.raises(UnicodeDecodeError):
        PricingCatalog.load(catalog)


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


@pytest.mark.parametrize(("age", "status"), [(0, 0), (75, 0), (76, 1), (90, 1), (91, 1)])
def test_catalog_age(catalog, capsys, age, status):
    catalog.write_text(json.dumps({"_meta": {"updated": UPDATED.isoformat()}}), encoding="utf-8")
    assert check.main(UPDATED + timedelta(days=age)) == status
    out, err = capsys.readouterr()
    message = err if status else out
    assert f"age: {age} days" in message
    assert "PR freshness CI first fails at age 91 on 2026-12-04" in message
    assert "tokenpak/models/data/seed_catalog.json" in message
    if status:
        assert "Refresh is due" in message


def test_future_catalog_date_requires_correction(catalog, capsys):
    catalog.write_text('{"_meta": {"updated": "2026-09-05"}}', encoding="utf-8")
    assert check.main(UPDATED) == 1
    out, err = capsys.readouterr()
    assert not out
    assert (
        "PR freshness CI already fails because the update date (2026-09-05) is in the future."
        in err
    )
    assert (
        "Correct _meta.updated in tokenpak/models/data/seed_catalog.json to the actual update date."
        in err
    )
    assert "first fails" not in err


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


def test_an_error_does_not_show_the_value(catalog, capsys):
    catalog.write_text('{"_meta": {"updated": "on zorbnode"}}', encoding="utf-8")
    assert check.main(UPDATED) == 1
    assert capsys.readouterr().err.rstrip().endswith("seed_catalog.json: ValueError")


@pytest.mark.parametrize("payload", [None, b"{", b"\xff", b'{"_meta": {"updated": "2026-02-30"}}'])
def test_missing_or_unreadable_catalog_date_fails(catalog, capsys, payload):
    if payload is not None:
        catalog.write_bytes(payload)
    assert check.main(UPDATED) == 1
    message = capsys.readouterr().err
    assert "Cannot read _meta.updated" in message
    assert "tokenpak/models/data/seed_catalog.json" in message


def test_catalog_date_near_end_of_calendar(capsys):
    assert check.check_age(date.max, date.max) == 0
    assert "beyond 9999-12-31" in capsys.readouterr().out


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
