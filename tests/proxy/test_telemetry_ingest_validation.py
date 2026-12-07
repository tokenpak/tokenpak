"""Validate telemetry batches before passing any event to the pipeline."""

import json

import pytest

pytest.importorskip("fastapi", exc_type=ModuleNotFoundError)

from fastapi.testclient import TestClient

from tokenpak.telemetry.pipeline import PipelineResult, TelemetryPipeline
from tokenpak.telemetry.server import create_app
from tokenpak.telemetry.storage import TelemetryDB


@pytest.fixture(params=[False, True], ids=["telemetry", "with_vault_router"])
def ingest_client(request, monkeypatch, tmp_path):
    monkeypatch.setenv("TOKENPAK_HOME", str(tmp_path))
    monkeypatch.setenv("TOKENPAK_ENTRIES_DIR", str(tmp_path / "entries"))
    monkeypatch.setenv("TOKENPAK_VAULT_INDEX", str(tmp_path / "index.json"))
    monkeypatch.setenv("TOKENPAK_VAULT_INDEX_PATH", str(tmp_path / "index.json"))
    monkeypatch.setenv("TOKENPAK_COMPANION_JOURNAL_DIR", str(tmp_path / "journal"))
    monkeypatch.delenv("TOKENPAK_COMPANION_MEMORY_DIRS", raising=False)
    calls = []

    def process(self, event):
        calls.append(event)
        return PipelineResult(success=True, event_id=str(len(calls)))

    monkeypatch.setattr(TelemetryPipeline, "process", process)
    storage = TelemetryDB(":memory:")
    app = create_app(storage=storage)
    if request.param:
        from tokenpak.vault.ingest.api import router

        app.include_router(router)
    try:
        with TestClient(app, raise_server_exceptions=False) as client:
            yield client, calls
    finally:
        storage.close()


def _post(client, body):
    return client.post(
        "/v1/telemetry/ingest", content=body, headers={"Content-Type": "application/json"}
    )


@pytest.mark.parametrize(
    "events",
    [
        pytest.param(rb'{"provider":"\ud800"}', id="provider_surrogate"),
        pytest.param(rb'{"model":"\udfff"}', id="model_surrogate"),
        pytest.param(rb'{"session_id":"\ud800"}', id="session_surrogate"),
        pytest.param(b'{"timestamp":NaN}', id="timestamp_nan"),
        pytest.param(b'{"timestamp":Infinity}', id="timestamp_infinity"),
        pytest.param(b'{"timestamp":-Infinity}', id="timestamp_negative_infinity"),
        pytest.param(b'{"timestamp":1e999}', id="timestamp_exponent_overflow"),
        pytest.param(b'{"timestamp":1' + b"0" * 400 + b"}", id="timestamp_integer_overflow"),
        pytest.param(b'{"timestamp":"NaN"}', id="timestamp_coerced_nan"),
        pytest.param(b'{"usage":{"input_tokens":NaN}}', id="usage_nan"),
        pytest.param(rb'{"messages":[{"role":"user","content":"\ud800"}]}', id="message_surrogate"),
        pytest.param(rb'{"raw":{"\ud800":1}}', id="raw_surrogate_key"),
        pytest.param(b'{"response":{"x":[Infinity]}}', id="response_infinity"),
        pytest.param(rb'{"note":"\ud800"}', id="extra_surrogate"),
        pytest.param(b'{"n":NaN}', id="extra_nan"),
        pytest.param(b'{"provider":"valid"},{"timestamp":NaN}', id="valid_then_invalid"),
    ],
)
def test_invalid_batch_never_reaches_pipeline(ingest_client, events):
    client, calls = ingest_client
    response = _post(client, b'{"events":[' + events + b"]}")
    assert response.status_code == 422, response.text
    assert response.headers["content-type"] == "application/json"
    assert "detail" in response.json()
    assert calls == []


def test_valid_event_preserves_raw_merge(ingest_client):
    client, calls = ingest_client
    event = {
        "provider": "openai",
        "model": "example",
        "timestamp": 123.5,
        "usage": {"input_tokens": 2},
        "messages": [{"role": "user", "content": "café 漢字 😀"}],
        "raw": {"model": "override", "nested": {"items": [True, None, 10**400, -1.5]}},
    }
    response = _post(client, json.dumps({"events": [event]}, ensure_ascii=False).encode("utf-8"))
    assert response.status_code == 200, response.text
    assert calls == [event | event["raw"]]
    result = response.json()["results"][0]
    assert (result["success"], result["event_id"]) == (True, "1")


def test_valid_batch_preserves_defaults_and_coercions(ingest_client):
    client, calls = ingest_client
    response = _post(
        client,
        b'{"events":[{},{"provider":null,"model":null,"session_id":null,"timestamp":null,'
        b'"usage":null,"response":null,"messages":null,"raw":null},'
        b'{"timestamp":"-0.5","usage":{},"response":{},"messages":[],"raw":{},"extra":[]}]}',
    )
    assert response.status_code == 200, response.text
    data = response.json()
    assert (data["total"], data["processed"], data["failed"]) == (3, 3, 0)
    assert calls == [
        {},
        {},
        {"timestamp": -0.5, "usage": {}, "response": {}, "messages": [], "raw": {}, "extra": []},
    ]
