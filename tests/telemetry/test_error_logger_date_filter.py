# SPDX-License-Identifier: Apache-2.0
"""The flat error log uses UTC for timestamps without an explicit offset."""

import json
from datetime import datetime, timezone

import pytest

from tokenpak.telemetry import error_logger


@pytest.fixture
def log_file(tmp_path, monkeypatch):
    class FixedClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2024, 1, 8, tzinfo=timezone.utc).astimezone(tz)

    monkeypatch.setattr(error_logger, "datetime", FixedClock)
    monkeypatch.setattr(error_logger, "_error_logger", error_logger.ErrorLogger(str(tmp_path)))
    return tmp_path / "errors.jsonl"


@pytest.mark.parametrize(
    "timestamp",
    [
        "2020-01-01T00:00:00Z",
        "2023-12-31T23:59:59.9Z",
        "2023-12-31 23:59:59.999Z",
        "2023-12-31T23:59:59.999999Z",
        "2023-12-31T23:59:59.9+00:00",
        "2023-12-31T23:59:59.123456789+00:00",
        "2024-01-01T00:30:00+01:00",
        "2024-01-01T00:30:00+01",
        "2024-01-01T00:30:00+0100",
        "2024-01-01T00:30:00.5+0100",
        "2024-01-01T00:00:00+01:00:30.5",
        "2023-12-31T23:59:59,5Z",
        "2023-12-31T23:59Z",
        "2024-01-01T00:00:00+00:00:00.5",
        "2023-12-31T23:59:59",
    ],
)
def test_get_error_logs_excludes_before_cutoff(log_file, timestamp):
    log_file.write_text(json.dumps({"timestamp": timestamp}), encoding="utf-8")
    assert error_logger.get_error_logs(days=7) == []


def test_get_error_logs_includes_cutoff_and_keeps_original_timestamps(log_file):
    stamps = [
        "2024-01-01T00:00:00Z",
        "2024-01-01T00:00:00.000001Z",
        "2024-01-01T00:00:00.123456789Z",
        "2024-01-01T00:00:00.5+00:00",
        "2024-01-01T00:00:00.123456789+00:00",
        "2023-12-31T19:00:00.5-05:00",
        "2023-12-31T19:00:00-05:00",
        "2024-01-01T01:00:00+01",
        "2024-01-01T01:00:00+0100",
        "2024-01-01T01:00:00.5+0100",
        "2024-01-01T01:00:30.5+01:00:30.5",
        "2024-01-01T00:00:00,5Z",
        "2024-01-01T00:00Z",
        "2023-12-31T23:59:59.75-00:00:00.5",
        "2024-01-01T00:00:00",
    ]
    log_file.write_text(
        "\n".join(json.dumps({"timestamp": stamp}) for stamp in stamps), encoding="utf-8"
    )
    assert [record.timestamp for record in error_logger.get_error_logs(days=7)] == stamps
    assert error_logger.get_error_logs(days=6) == []


def test_get_error_logs_keeps_unknown_dates_but_filters_error_type(log_file):
    stamps = [
        None,
        0,
        "invalidZ",
        "2020-01-01Z",
        "2020-01-01T00:00:00ZZ",
        "2020-13-01T00:00:00Z",
        "2020-01-01T00:30:00+00:60",
        "2020-01-01T00:30:00+0060",
        "2020-01-01T00:30:00+00:00:60",
        "2020-01-01T00:00:00+24:00",
        "2020-01-01T24:00:00Z",
        "2020-01-01T24:00:00",
        "2020-01-01X00:00:00+00:00",
        "2020-01-01\ud80000:00:00+00:00",
    ]
    rows = [{"error_type": "ValueError", "timestamp": stamp} for stamp in stamps]
    rows.extend([{"error_type": "ValueError"}, {"error_type": "KeyError"}])
    log_file.write_text(
        "bad json\n\n" + "\n".join(json.dumps(r, ensure_ascii=True) for r in rows),
        encoding="utf-8",
    )

    records = error_logger.get_error_logs(days=7, error_type="ValueError")
    assert [record.timestamp for record in records] == [*stamps, ""]
    assert all(record.error_type == "ValueError" for record in records)
