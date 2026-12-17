# SPDX-License-Identifier: Apache-2.0
"""Check recorded usage with the optional FastAPI endpoints enabled."""

import csv
import io
import json

import pytest

pytest.importorskip("fastapi")

from fastapi.testclient import TestClient

from tokenpak.telemetry.query import api as query
from tokenpak.vault import indexer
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
        {"tokens": True},
        {"tokens": 1.0},
        {"tokens": "2"},
        {"cost": False},
        {"cost": "0.5"},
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
