# SPDX-License-Identifier: Apache-2.0
"""Regression coverage for the pricing catalog loader's UTC warning."""

import datetime as dt
import json
import logging

import pytest

from tokenpak.telemetry import pricing

_LOCAL_ZONE = dt.timezone(dt.timedelta(hours=-8))
_UTC_MIDNIGHT = dt.datetime(2026, 4, 2, tzinfo=dt.timezone.utc)
_ONE_SECOND = dt.timedelta(seconds=1)


@pytest.mark.parametrize(
    ("instant", "expected_age"),
    [
        (_UTC_MIDNIGHT - _ONE_SECOND, None),
        (_UTC_MIDNIGHT + _ONE_SECOND, 91),
    ],
    ids=["90-days-before-midnight", "91-days-after-midnight"],
)
def test_catalog_loader_warns_after_90_utc_days(
    tmp_path, monkeypatch, caplog, instant, expected_age
):
    catalog_path = tmp_path / "pricing_catalog.json"
    catalog_path.write_text(
        json.dumps({"_meta": {"version": "v1", "updated": "2026-01-01"}, "models": {}}),
        encoding="utf-8",
    )
    local_now = instant.astimezone(_LOCAL_ZONE)

    class FrozenDateTime(dt.datetime):
        @classmethod
        def now(cls, tz=None):
            if tz is None:
                return local_now.replace(tzinfo=None)
            return instant.astimezone(tz)

    class FrozenLocalDate(dt.date):
        @classmethod
        def today(cls):
            return local_now.date()

    with monkeypatch.context() as clock, caplog.at_level(logging.INFO, logger=pricing.__name__):
        clock.setattr(pricing, "datetime", FrozenDateTime, raising=False)
        clock.setattr(pricing, "date", FrozenLocalDate, raising=False)
        # The former loader imported date inside check_staleness.
        clock.setattr(dt, "date", FrozenLocalDate)
        pricing.PricingCatalog.load(catalog_path)

    warnings = [
        record
        for record in caplog.records
        if record.name == pricing.__name__
        and record.getMessage().startswith("Pricing catalog last updated")
    ]
    if expected_age is None:
        assert not warnings
    else:
        assert len(warnings) == 1
        assert warnings[0].levelno == logging.WARNING
        assert f"({expected_age} days ago)" in warnings[0].getMessage()
