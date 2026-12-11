"""Exercise vault ingest validation through every app that serves the router."""

import json
from contextlib import ExitStack
from unittest.mock import Mock

import pytest

pytest.importorskip("fastapi", reason="fastapi optional extra required")

from fastapi.testclient import TestClient  # noqa: E402

BASE_ENTRY = b'{"model":"m","tokens":1,"cost":0.5}'


@pytest.fixture(params=["standalone", "dashboard", "telemetry"])
def ingest_client(request, monkeypatch, tmp_path):
    monkeypatch.setenv("TOKENPAK_HOME", str(tmp_path))
    entries = tmp_path / "entries"
    monkeypatch.setenv("TOKENPAK_ENTRIES_DIR", str(entries))

    from tokenpak.vault.ingest import api

    monkeypatch.setattr(api, "VAULT_ENTRIES_DIR", entries)
    write = Mock(wraps=api._write_entry)
    monkeypatch.setattr(api, "_write_entry", write)

    with ExitStack() as stack:
        if request.param == "standalone":
            app = api.create_ingest_app()
        elif request.param == "dashboard":
            from tokenpak.dashboard.app import create_combined_app

            app = create_combined_app()
        else:
            from tokenpak.telemetry.server import create_app
            from tokenpak.telemetry.storage import TelemetryDB

            storage = TelemetryDB(":memory:")
            stack.callback(storage.close)
            app = create_app(storage=storage)
            app.include_router(api.router)
        client = stack.enter_context(TestClient(app, raise_server_exceptions=False))
        yield client, write, entries


def _post(client, path, body):
    return client.post(path, content=body, headers={"Content-Type": "application/json"})


@pytest.mark.parametrize(
    ("path", "body", "status"),
    [
        pytest.param("/ingest", rb'{"model":"\ud800","tokens":1,"cost":0.5}', 422, id="model"),
        pytest.param("/ingest", BASE_ENTRY[:-1] + rb',"agent":"\udfff"}', 422, id="agent"),
        pytest.param("/ingest", BASE_ENTRY[:-1] + rb',"provider":"\ud800"}', 422, id="provider"),
        pytest.param(
            "/ingest", BASE_ENTRY[:-1] + rb',"session_id":"\ud800"}', 422, id="session_id"
        ),
        pytest.param("/ingest", BASE_ENTRY[:-1] + rb',"timestamp":"\ud800"}', 422, id="timestamp"),
        pytest.param("/ingest", BASE_ENTRY.replace(b"0.5", b"NaN"), 422, id="cost_nan"),
        pytest.param("/ingest", BASE_ENTRY.replace(b"0.5", b"Infinity"), 422, id="cost_infinity"),
        pytest.param(
            "/ingest", BASE_ENTRY.replace(b"0.5", b"-Infinity"), 422, id="cost_negative_infinity"
        ),
        pytest.param(
            "/ingest", BASE_ENTRY.replace(b"0.5", b"1e999"), 422, id="cost_exponent_overflow"
        ),
        pytest.param(
            "/ingest",
            BASE_ENTRY.replace(b"0.5", b"1" + b"0" * 400),
            422,
            id="cost_integer_overflow",
        ),
        pytest.param("/ingest", BASE_ENTRY[:-1] + b',"extra":{"score":NaN}}', 422, id="extra_nan"),
        pytest.param("/ingest", BASE_ENTRY[:-1] + rb',"extra":{"\ud800":1}}', 422, id="extra_key"),
        pytest.param(
            "/ingest",
            BASE_ENTRY[:-1] + rb',"extra":{"a":[{"b":"\ud800"}]}}',
            422,
            id="extra_nested_text",
        ),
        pytest.param(
            "/ingest", BASE_ENTRY[:-1] + rb',"note":"\ud800"}', 422, id="extra_field_text"
        ),
        pytest.param("/ingest", BASE_ENTRY[:-1] + rb',"\ud800":1}', 422, id="extra_field_key"),
        pytest.param("/ingest", BASE_ENTRY[:-1] + b',"n":-Infinity}', 422, id="extra_field_number"),
        pytest.param(
            "/ingest/batch", rb'[{"model":"\ud800","tokens":1,"cost":0.5}]', 422, id="batch_model"
        ),
        pytest.param(
            "/ingest/batch",
            b"[" + BASE_ENTRY + b"," + BASE_ENTRY.replace(b"0.5", b"NaN") + b"]",
            422,
            id="batch_valid_then_nan",
        ),
        pytest.param(
            "/ingest/batch",
            b"[" + BASE_ENTRY + b"," + BASE_ENTRY.replace(b"0.5", b"Infinity") + b"]",
            422,
            id="batch_valid_then_infinity",
        ),
        pytest.param("/ingest", b'{"model":"m","tokens":NaN,"cost":0.5}', 422, id="tokens_nan"),
        pytest.param(
            "/ingest", b'{"model":"m","tokens":1.5,"cost":0.5}', 422, id="tokens_fraction"
        ),
        pytest.param(
            "/ingest", BASE_ENTRY[:-1] + b',"timestamp":"invalid"}', 422, id="bad_timestamp"
        ),
        pytest.param("/ingest/batch", b"[]", 400, id="empty_batch"),
        pytest.param(
            "/ingest/batch", b"[" + b",".join([BASE_ENTRY] * 1001) + b"]", 400, id="oversized_batch"
        ),
    ],
)
def test_rejected_request_writes_nothing(ingest_client, path, body, status):
    client, write, entries = ingest_client
    response = _post(client, path, body)
    assert response.status_code == status, response.text
    assert response.headers["content-type"] == "application/json"
    assert "detail" in response.json()
    write.assert_not_called()
    assert not list(entries.rglob("*"))


def test_valid_entry_preserves_unicode_and_metadata(ingest_client):
    client, write, entries = ingest_client
    entry = {
        "model": "café 漢字 😀",
        "tokens": 1,
        "cost": 0.5,
        "timestamp": "2026-01-01T00:00:00Z",
        "agent": None,
        "provider": "δοκιμή",
        "extra": {"項目": [{"score": 1.5}, None, True, []]},
        "note": ["😀", {"value": 0}],
    }
    response = _post(client, "/ingest", json.dumps(entry, ensure_ascii=False).encode("utf-8"))
    assert response.status_code == 200, response.text
    write.assert_called_once()
    [line] = (entries / "2026-01-01.jsonl").read_text(encoding="utf-8").splitlines()
    stored = json.loads(line)
    assert response.json() == {"status": "ok", "ids": [stored["id"]]}
    assert {key: stored[key] for key in entry} == entry


def test_valid_batch_writes_every_entry(ingest_client):
    client, write, entries = ingest_client
    body = b"[" + b",".join([BASE_ENTRY] * 3) + b"]"
    response = _post(client, "/ingest/batch", body)
    assert response.status_code == 200, response.text
    assert write.call_count == 3
    [file] = entries.glob("*.jsonl")
    ids = [json.loads(line)["id"] for line in file.read_text(encoding="utf-8").splitlines()]
    assert len(ids) == 3
    assert response.json() == {"status": "ok", "ids": ids}
