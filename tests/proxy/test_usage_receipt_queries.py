# SPDX-License-Identifier: Apache-2.0
"""Check recorded usage with the optional FastAPI endpoints enabled."""

import csv
import io
import json
import os
import time
from datetime import datetime, timezone

import pytest

pytest.importorskip("fastapi")

from fastapi.testclient import TestClient

from tokenpak.telemetry.query import api as query
from tokenpak.vault import _entries, indexer
from tokenpak.vault.ingest import api

DAY = "2026-03-04"
EVENT = {
    "model": "demo-東京",
    "agent": "Ada",
    "tokens": 25,
    "cost": 0.125,
    "timestamp": DAY + "T18:11:09Z",
    "extra": {"cache_tokens": 10, "compression_pct": 30, "compression_ratio": 1.5},
}


def test_switch_profile_after_app_creation_and_read_confirmed_receipts(tmp_path, monkeypatch):
    first, second = tmp_path / "first", tmp_path / "second"
    pinned = query.EntryStore(first / "entries")
    dates = {"start_date": DAY, "end_date": DAY}
    monkeypatch.delenv("TOKENPAK_ENTRIES_DIR", raising=False)
    with TestClient(api.create_ingest_app()) as client:
        monkeypatch.setenv("TOKENPAK_HOME", str(first))
        assert client.get("/query/entries", params=dates).json()["entries"] == []
        assert not first.exists()
        single = client.post("/ingest", json=EVENT).json()["ids"]
        batch = client.post("/ingest/batch", json=[EVENT, EVENT]).json()["ids"]
        legacy = indexer._ingest_write_entry(EVENT)
        saved = single + batch + [legacy]
        rows = client.get("/query/entries", params=dates).json()["entries"]
        assert [entry["id"] for entry in rows] == saved
        assert len(set(saved)) == 4
        stats = client.get("/query/stats", params={"date": DAY}).json()["stats"]
        assert stats == {
            "date": DAY,
            "request_count": 4,
            "token_count": 100,
            "cache_hit_pct": 40,
            "compression_pct": 30,
            "total_cost": 0.5,
        }
        assert (
            client.get("/query/usage-summary", params={"date": DAY}).json()["summary"][
                "total_tokens"
            ]
            == 100
        )
        assert client.get("/query/rollups", params=dates).json()["rollups"][0]["request_count"] == 4
        assert (
            client.get("/query/cache-trends", params=dates).json()["trends"][0]["hit_rate"] == 0.4
        )
        assert (
            client.get("/query/top-users", params={"date": DAY}).json()["users"][0]["agent_id"]
            == "Ada"
        )
        assert (
            client.get("/query/compression-ratio", params={"date": DAY}).json()["compression"][0][
                "avg_compression_ratio"
            ]
            == 1.5
        )
        csv_data = client.post("/query/export", json=dates).text
        assert [row["id"] for row in csv.DictReader(io.StringIO(csv_data))] == saved

        monkeypatch.setenv("TOKENPAK_HOME", str(second))
        assert client.get("/query/entries", params=dates).json()["entries"] == []
        assert client.post("/ingest", json=dict(EVENT, id="second")).status_code == 200
        assert query.EntryStore().read_entries(DAY, DAY)[0]["id"] == "second"
        monkeypatch.setenv("TOKENPAK_ENTRIES_DIR", "  " + str(first / "entries") + "  ")
        assert client.get("/query/entries", params=dates).json()["count"] == 4
        assert client.post("/ingest", json=dict(EVENT, id="fifth")).status_code == 200
        monkeypatch.setenv("TOKENPAK_ENTRIES_DIR", " ")
        assert client.get("/query/entries", params=dates).json()["count"] == 1
        assert [row["id"] for row in pinned.read_entries(DAY, DAY)] == [*saved, "fifth"]


@pytest.mark.parametrize(
    "change",
    [
        {"model": " "},
        {"id": None},
        {"id": 12},
        {"tokens": 1.5},
        {"tokens": "two"},
        {"extra": {"cache_tokens": 1.5}},
        {"extra": {"compression_pct": []}},
        {"extra": {"cache_tokens": -1}},
    ],
)
def test_invalid_batch_never_confirms_an_entry(tmp_path, monkeypatch, change):
    monkeypatch.setenv("TOKENPAK_ENTRIES_DIR", str(tmp_path / "out"))
    with TestClient(api.create_ingest_app()) as client:
        result = client.post("/ingest/batch", json=[EVENT, dict(EVENT, **change)])
        assert result.status_code == 422
        assert not (tmp_path / "out").exists()


def test_the_app_still_takes_numbers_in_other_forms(tmp_path, monkeypatch):
    """Clients of the app could send these before, and a batch must not fail for one of them."""
    monkeypatch.setenv("TOKENPAK_ENTRIES_DIR", str(tmp_path / "out"))
    forms = [
        {"tokens": 25.0},
        {"tokens": "25"},
        {"tokens": True},
        {"cost": "0.125"},
        {"cost": True},
        {"extra": {"cache_tokens": 10.0}},
    ]
    with TestClient(api.create_ingest_app()) as client:
        sent = client.post("/ingest/batch", json=[dict(EVENT, **form) for form in forms])
        assert sent.status_code == 200 and len(sent.json()["ids"]) == len(forms)
        rows = client.get("/query/entries", params={"start_date": DAY, "end_date": DAY}).json()
        stats = client.get("/query/stats", params={"date": DAY}).json()["stats"]
    tokens = [row["tokens"] for row in rows["entries"]]
    assert tokens == [25, 25, 1, 25, 25, 25] and all(type(value) is int for value in tokens)
    assert (stats["request_count"], stats["token_count"]) == (6, 126)


def test_costs_that_no_float_can_hold_have_an_answer(tmp_path, monkeypatch):
    monkeypatch.setenv("TOKENPAK_ENTRIES_DIR", str(tmp_path / "out"))
    for cost in (10**308, 10**308, 1.5):
        _entries.append(dict(EVENT, cost=cost), _entries.directory())
    with TestClient(api.create_ingest_app()) as client:
        answer = client.get("/query/stats", params={"date": DAY})
    assert (answer.status_code, answer.json()) == (
        500,
        {"detail": "Usage totals are out of range"},
    )


def test_optional_api_identifies_unconfirmed_write_without_leaking_details(tmp_path, monkeypatch):
    monkeypatch.setenv("TOKENPAK_ENTRIES_DIR", str(tmp_path / "out"))
    write = api._write_entry

    def intermittent(entry, stream):
        if entry["id"] == "bad":
            raise OSError("private storage path")
        return write(entry, stream)

    monkeypatch.setattr(api, "_write_entry", intermittent)
    with TestClient(api.create_ingest_app()) as client:
        result = client.post(
            "/ingest/batch", json=[dict(EVENT, id=i) for i in ("ok", "bad", "later")]
        )
        assert result.status_code == 500
        assert "private" not in result.text
        detail = result.json()["detail"]
        assert (
            detail["status"] == "partial"
            and detail["ids"] == ["ok"]
            and detail["failed_index"] == 1
        )
        result = client.post("/ingest", json=dict(EVENT, id="bad"))
        assert result.status_code == 500 and result.json()["detail"]["ids"] == []
        data = (tmp_path / "out" / f"{DAY}.jsonl").read_text(encoding="utf-8")
        assert json.loads(data)["id"] == "ok"


def test_recover_after_interrupted_multibyte_line_and_stop_at_limit(tmp_path, monkeypatch):
    monkeypatch.setenv("TOKENPAK_ENTRIES_DIR", str(tmp_path))
    file = tmp_path / f"{DAY}.jsonl"
    file.write_bytes(b'{"id":"old"}\nnull\n{"model":"\xe2\x82')
    with TestClient(api.create_ingest_app()) as client:
        assert client.post("/ingest", json=dict(EVENT, id="new")).status_code == 200
        params = {"start_date": DAY, "end_date": DAY}
        response = client.get("/query/entries", params=params)
        assert [e["id"] for e in response.json()["entries"]] == ["old", "new"]
        # The next file is unreadable. Only an unlimited query should open it.
        (tmp_path / "2026-03-05.jsonl").mkdir()
        params["end_date"] = "2026-03-05"
        result = client.get("/query/entries", params=dict(params, limit=1))
        assert result.json()["entries"] == [{"id": "old"}]
        result = client.get("/query/entries", params=params)
        assert result.status_code == 500 and str(tmp_path) not in result.text
        assert client.get("/query/stats", params={"date": "9999-12-31"}).status_code == 200


def _depth(levels):
    value = 1
    for _ in range(levels):
        value = [value]
    return value


def test_bare_carriage_returns_separate_records_as_before(tmp_path, monkeypatch):
    monkeypatch.setenv("TOKENPAK_ENTRIES_DIR", str(tmp_path))
    file = tmp_path / f"{DAY}.jsonl"
    # Older writers and editors may end lines with \r or \r\n.
    file.write_bytes(b'{"id":"a"}\r{"id":"b"}\r\n{"id":"c"}\n{"model":"\xe2\x82\r{"id":"d"}\r')
    params = {"start_date": DAY, "end_date": DAY}
    with TestClient(api.create_ingest_app()) as client:
        rows = client.get("/query/entries", params=params).json()["entries"]
        assert [row["id"] for row in rows] == ["a", "b", "c", "d"]
        assert client.post("/ingest", json=dict(EVENT, id="e")).status_code == 200
        rows = client.get("/query/entries", params=params).json()["entries"]
        assert [row["id"] for row in rows] == ["a", "b", "c", "d", "e"]
        limited = client.get("/query/entries", params=dict(params, limit=2)).json()
        assert [row["id"] for row in limited["entries"]] == ["a", "b"]
        csv_data = client.post("/query/export", json=params).text
        assert [row["id"] for row in csv.DictReader(io.StringIO(csv_data))] == list("abcde")


def test_nesting_limit_on_ingest_and_deep_existing_records(tmp_path, monkeypatch):

    monkeypatch.setenv("TOKENPAK_ENTRIES_DIR", str(tmp_path))
    params = {"start_date": DAY, "end_date": DAY}
    allowed = dict(EVENT, id="deepest", extra={"labels": _depth(_entries.MAX_DEPTH - 2)})
    with TestClient(api.create_ingest_app()) as client:
        for levels in (_entries.MAX_DEPTH - 1, 100, 300):
            deep = dict(EVENT, extra={"labels": _depth(levels)})
            assert client.post("/ingest", json=deep).status_code == 422, levels
            assert client.post("/ingest/batch", json=[EVENT, deep]).status_code == 422
        deep_unknown = dict(EVENT, more={"a": _depth(_entries.MAX_DEPTH)})
        assert client.post("/ingest", json=deep_unknown).status_code == 422
        assert not (tmp_path / f"{DAY}.jsonl").exists()
        assert client.post("/ingest", json=dict(EVENT, id="first")).status_code == 200
        assert client.post("/ingest", json=allowed).status_code == 200
        # Records written before the limit existed stay on disk; the day still renders.
        with (tmp_path / f"{DAY}.jsonl").open("ab") as stream:
            for levels in (_entries.MAX_DEPTH, 100, 2000):
                # Written by hand: the json module cannot encode the deepest one.
                labels = b"[" * levels + b"1" + b"]" * levels
                stream.write(b'{"model":"m","tokens":1,"cost":0,"extra":{"labels":%s}}\n' % labels)
        assert client.post("/ingest", json=dict(EVENT, id="last")).status_code == 200
        response = client.get("/query/entries", params=params)
        assert response.status_code == 200
        rows = response.json()["entries"]
        assert [row["id"] for row in rows] == ["first", "deepest", "last"]
        assert rows[1]["extra"] == allowed["extra"]
        stats = client.get("/query/stats", params={"date": DAY}).json()["stats"]
        assert stats["request_count"] == 3
        csv_data = client.post("/query/export", json=params).text
        assert len(list(csv.DictReader(io.StringIO(csv_data)))) == 3


_HUGE_CACHE = [
    {"tokens": 1, "extra": {"cache_tokens": 10**308}},
    {"tokens": 0, "extra": {"cache_tokens": 10**308}},
]
_HUGE_FLOATS = [{"extra": {"cache_tokens": 1e308}}] * 2


@pytest.mark.parametrize(
    ("route", "params", "fields"),
    [
        ("/query/stats", {"date": DAY}, [{"cost": 1e308}] * 2),
        ("/query/stats", {"date": DAY}, [{"extra": {"compression_pct": 1e308}}] * 2),
        ("/query/stats", {"date": DAY}, _HUGE_CACHE),
        ("/query/stats", {"date": DAY}, _HUGE_FLOATS),
        ("/query/usage-summary", {"date": DAY}, [{"extra": {"compression_ratio": 1e308}}] * 2),
        ("/query/compression-ratio", {"date": DAY}, [{"extra": {"compression_ratio": 1e308}}] * 2),
        ("/query/cache-trends", {"start_date": DAY, "end_date": DAY}, _HUGE_CACHE),
    ],
)
def test_aggregates_that_overflow_are_reported_not_rendered_as_null(
    tmp_path, monkeypatch, route, params, fields
):
    monkeypatch.setenv("TOKENPAK_ENTRIES_DIR", str(tmp_path))
    with TestClient(api.create_ingest_app(), raise_server_exceptions=False) as client:
        for field in fields:
            assert client.post("/ingest", json=dict(EVENT, **field)).status_code == 200
        response = client.get(route, params=params)
        assert response.status_code == 500
        assert response.json() == {"detail": "Usage totals are out of range"}


def _main_bucket(stamp, window_sec=300):
    """origin/main's rollup bucket, kept as the reference for years it could read."""
    epoch = datetime.fromisoformat(stamp.replace("Z", "+00:00")).timestamp()
    return datetime.fromtimestamp(
        int(epoch // window_sec) * window_sec, tz=timezone.utc
    ).isoformat()


@pytest.fixture
def pacific_time():
    """Use a zone with daylight saving time where the platform can set one."""
    if not hasattr(time, "tzset"):
        yield  # Windows reads the machine's own zone.
        return
    before = os.environ.get("TZ")
    os.environ["TZ"] = "PST8PDT,M3.2.0,M11.1.0"
    time.tzset()
    try:
        yield
    finally:
        if before is None:
            os.environ.pop("TZ", None)
        else:
            os.environ["TZ"] = before
        time.tzset()


NAIVE_STAMPS = [
    DAY + "T18:11:09",
    DAY + "T23:59:59.999999",
    "2026-03-05T00:00:00",
    "2026-03-08T02:30:00",  # skipped by a spring change
    "2026-07-04T18:11:09",
    "2026-11-01T01:30:00",  # repeated by an autumn change
    "2026-12-31T23:58:00",
]


def test_naive_rollup_timestamps_are_local_time_as_on_main(tmp_path, monkeypatch, pacific_time):
    monkeypatch.setenv("TOKENPAK_ENTRIES_DIR", str(tmp_path))
    offset = [DAY + "T18:11:09-08:00", "2026-07-04T18:11:09Z", "2026-11-01T01:30:00.500000+05:30"]
    stamps = NAIVE_STAMPS + offset
    dates = {"start_date": DAY, "end_date": "2026-12-31"}
    with TestClient(api.create_ingest_app()) as client:
        for index, stamp in enumerate(stamps):
            event = dict(EVENT, timestamp=stamp, tokens=index + 1)
            assert client.post("/ingest", json=event).status_code == 200
        for window in (5, 60, 1440):
            expected: dict[str, int] = {}
            for index, stamp in enumerate(stamps):
                bucket = _main_bucket(stamp, window * 60)
                expected[bucket] = expected.get(bucket, 0) + index + 1
            response = client.get("/query/rollups", params=dict(dates, window_minutes=window))
            assert response.status_code == 200
            rollups = response.json()["rollups"]
            assert {b["timestamp"]: b["total_tokens"] for b in rollups} == expected, window


def test_same_instant_with_and_without_an_offset_shares_a_bucket(
    tmp_path, monkeypatch, pacific_time
):
    monkeypatch.setenv("TOKENPAK_ENTRIES_DIR", str(tmp_path))
    local = datetime(2026, 3, 4, 18, 11, 9).astimezone()
    with TestClient(api.create_ingest_app()) as client:
        for stamp in (local.replace(tzinfo=None).isoformat(), local.isoformat()):
            assert client.post("/ingest", json=dict(EVENT, timestamp=stamp)).status_code == 200
        params = {"start_date": DAY, "end_date": DAY, "window_minutes": 1440}
        rollups = client.get("/query/rollups", params=params).json()["rollups"]
    day = local.astimezone(timezone.utc).date().isoformat()
    assert rollups == [
        {
            "timestamp": day + "T00:00:00+00:00",
            "total_tokens": 50,
            "cache_tokens": 20,
            "request_count": 2,
        }
    ]


def _main_or_utc_bucket(stamp):
    try:
        return _main_bucket(stamp)
    except (OverflowError, OSError, ValueError):
        moment = datetime.fromisoformat(stamp).replace(tzinfo=timezone.utc)
        minute = moment.minute - moment.minute % 5
        return moment.replace(minute=minute, second=0, microsecond=0).isoformat()


@pytest.mark.parametrize(
    "stamp",
    ["0001-01-01T12:00:00", "1960-01-01T00:03:00", "9999-12-31T12:00:00", "9999-12-31T23:59:59"],
)
def test_naive_timestamps_at_calendar_extremes_never_fail_rollups(
    tmp_path, monkeypatch, pacific_time, stamp
):
    # origin/main returned HTTP 500 for each on Windows, which cannot convert
    # them, and for the last on POSIX west of UTC, where it falls in year 10000.
    monkeypatch.setenv("TOKENPAK_ENTRIES_DIR", str(tmp_path))
    day = stamp[:10]
    with TestClient(api.create_ingest_app()) as client:
        assert client.post("/ingest", json=dict(EVENT, timestamp=stamp)).status_code == 200
        response = client.get("/query/rollups", params={"start_date": day, "end_date": day})
    assert response.status_code == 200
    assert [b["timestamp"] for b in response.json()["rollups"]] == [_main_or_utc_bucket(stamp)]


@pytest.mark.parametrize("route", ["/ingest", "/ingest/batch"])
def test_null_compression_ratio_is_accepted_and_left_out_as_on_main(tmp_path, monkeypatch, route):
    monkeypatch.setenv("TOKENPAK_ENTRIES_DIR", str(tmp_path))
    unmeasured = dict(EVENT, agent="Bo", extra={"cache_tokens": 10, "compression_ratio": None})
    with TestClient(api.create_ingest_app()) as client:
        if route == "/ingest":
            for event in (EVENT, unmeasured):
                assert client.post(route, json=event).status_code == 200
        else:
            assert client.post(route, json=[EVENT, unmeasured]).status_code == 200
        ratios = client.get("/query/compression-ratio", params={"date": DAY}).json()
        summary = client.get("/query/usage-summary", params={"date": DAY}).json()["summary"]
        rows = client.get("/query/entries", params={"start_date": DAY, "end_date": DAY}).json()
    # origin/main skipped null ratios in both aggregates.
    assert ratios["compression"] == [
        {"agent_id": "Ada", "avg_compression_ratio": 1.5, "sample_count": 1}
    ]
    assert summary["avg_compression"] == 1.5 and summary["total_requests"] == 2
    assert [row["extra"]["compression_ratio"] for row in rows["entries"]] == [1.5, None]


@pytest.mark.parametrize(
    "extra",
    [
        {"compression_ratio": "2"},
        {"compression_ratio": True},
        {"compression_ratio": []},
        {"compression_ratio": 10**400},
        # origin/main's daily stats failed on a null compression_pct.
        {"compression_pct": None},
    ],
)
def test_supplied_compression_values_stay_finite_numbers(tmp_path, monkeypatch, extra):
    monkeypatch.setenv("TOKENPAK_ENTRIES_DIR", str(tmp_path / "out"))
    with TestClient(api.create_ingest_app()) as client:
        response = client.post("/ingest/batch", json=[EVENT, dict(EVENT, extra=extra)])
    assert response.status_code == 422
    assert not (tmp_path / "out").exists()


def test_rollups_use_utc_arithmetic_for_any_accepted_year(tmp_path, monkeypatch):
    monkeypatch.setenv("TOKENPAK_ENTRIES_DIR", str(tmp_path))
    stamps = {
        "1960-01-01": "1960-01-01T00:03:00Z",
        "9999-12-31": "9999-12-31T23:59:59.999999+00:00",
        "0001-01-01": "0001-01-01T00:00:00+01:00",
        DAY: DAY + "T18:11:09",
    }
    with TestClient(api.create_ingest_app()) as client:
        for stamp in stamps.values():
            assert client.post("/ingest", json=dict(EVENT, timestamp=stamp)).status_code == 200
        for day, expected in (
            ("1960-01-01", "1960-01-01T00:00:00+00:00"),
            ("9999-12-31", "9999-12-31T23:55:00+00:00"),
            # A naive timestamp is local time, as on origin/main.
            (DAY, _main_bucket(DAY + "T18:11:09")),
        ):
            response = client.get("/query/rollups", params={"start_date": day, "end_date": day})
            assert response.status_code == 200, day
            assert [b["timestamp"] for b in response.json()["rollups"]] == [expected]
        # The bucket of 0001-01-01T00:00+01:00 starts before the first datetime.
        response = client.get(
            "/query/rollups", params={"start_date": "0001-01-01", "end_date": "0001-01-01"}
        )
        assert response.status_code == 200 and response.json()["rollups"] == []


def test_cache_trends_read_one_directory_for_the_whole_range(tmp_path, monkeypatch):
    first, second = tmp_path / "first", tmp_path / "second"
    for folder in (first, second):
        folder.mkdir()
        for day in (DAY, "2026-03-05"):
            stamp = day + "T01:00:00Z"
            row = dict(EVENT, timestamp=stamp, extra={"cache_tokens": 5 if folder == first else 0})
            (folder / f"{day}.jsonl").write_text(json.dumps(row) + "\n", encoding="utf-8")
    folders = iter([first, second, second])
    monkeypatch.setattr(query, "_directory", lambda: next(folders))
    trends = query.EntryStore().cache_trends(DAY, "2026-03-05")
    assert [point["hit_rate"] for point in trends] == [0.2, 0.2]


def test_entries_directory_that_is_a_file_is_not_empty_history(tmp_path, monkeypatch):
    params = {"start_date": DAY, "end_date": DAY}
    monkeypatch.setenv("TOKENPAK_ENTRIES_DIR", str(tmp_path / "absent"))
    with TestClient(api.create_ingest_app()) as client:
        assert client.get("/query/entries", params=params).json()["entries"] == []
        blocked = tmp_path / "file"
        blocked.write_text("not a folder", encoding="utf-8")
        monkeypatch.setenv("TOKENPAK_ENTRIES_DIR", str(blocked))
        assert client.post("/ingest", json=EVENT).status_code == 500
        for route, query_params in (
            ("/query/entries", params),
            ("/query/stats", {"date": DAY}),
            ("/query/cache-trends", params),
        ):
            response = client.get(route, params=query_params)
            assert response.status_code == 500, route
            assert response.json() == {"detail": "Cannot read usage entries"}
            assert str(tmp_path) not in response.text
