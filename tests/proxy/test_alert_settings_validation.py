"""Alert settings reject invalid JSON values before changing persistent state."""

import json

import pytest

pytest.importorskip("fastapi", exc_type=ModuleNotFoundError)

from fastapi.testclient import TestClient

from tokenpak.telemetry.server import create_app
from tokenpak.telemetry.settings import DEFAULT_ALERT_CONFIG, AlertSettings
from tokenpak.telemetry.storage import TelemetryDB


@pytest.fixture(scope="module", params=[False, True], ids=["telemetry", "telemetry_ingest"])
def _alert_app(request, tmp_path_factory):
    tmp_path = tmp_path_factory.mktemp("alert-settings")
    monkeypatch = pytest.MonkeyPatch()
    monkeypatch.setenv("TOKENPAK_HOME", str(tmp_path))
    monkeypatch.setenv("TOKENPAK_ENTRIES_DIR", str(tmp_path / "entries"))
    monkeypatch.setenv("TOKENPAK_VAULT_INDEX", str(tmp_path / "index.json"))
    monkeypatch.setenv("TOKENPAK_VAULT_INDEX_PATH", str(tmp_path / "index.json"))
    monkeypatch.setenv("TOKENPAK_COMPANION_JOURNAL_DIR", str(tmp_path / "journal"))
    monkeypatch.delenv("TOKENPAK_COMPANION_MEMORY_DIRS", raising=False)
    app = create_app(storage=TelemetryDB(":memory:"))
    if request.param:
        from tokenpak.vault.ingest.api import router as ingest_router

        app.include_router(ingest_router)
    settings_path = tmp_path / "alert_settings.json"
    store = AlertSettings(settings_path)
    client = TestClient(app, raise_server_exceptions=False)
    try:
        yield client, settings_path, store
    finally:
        client.close()
        app.state.storage.close()
        monkeypatch.undo()


@pytest.fixture
def alert_client(_alert_app):
    client, path, store = _alert_app
    store.save({"cost_spike": {"threshold_abs": 25}})
    yield client, path, store
    path.with_suffix(".tmp").unlink(missing_ok=True)


@pytest.mark.parametrize(
    "body",
    [
        pytest.param(rb'{"channels":{"email":{"address":"\ud800"}}}', id="email_surrogate"),
        pytest.param(rb'"\ud800"', id="body_surrogate"),
        pytest.param(b"NaN", id="body_nan"),
        pytest.param(rb'{"cost_spike":"\ud800"}', id="section_surrogate"),
        pytest.param(b'{"cost_spike":NaN}', id="section_nan"),
        pytest.param(b'{"cost_spike":{"threshold_abs":NaN}}', id="threshold_nan"),
    ],
)
def test_invalid_body_leaves_settings_unchanged(alert_client, body):
    client, path, _ = alert_client
    before = path.read_bytes()
    response = client.put(
        "/v1/settings/alerts", content=body, headers={"Content-Type": "application/json"}
    )
    assert response.status_code == 422, response.text
    assert response.headers["content-type"] == "application/json"
    assert isinstance(response.json()["detail"], str)
    assert path.read_bytes() == before
    assert client.get("/v1/settings/alerts").status_code == 200


def test_valid_partial_body_is_saved(alert_client):
    client, path, store = alert_client
    response = client.put(
        "/v1/settings/alerts",
        content=b'{"cost_spike":{"threshold_abs":50}}',
        headers={"Content-Type": "application/json"},
    )
    assert response.status_code == 200
    saved = store.load()
    assert saved == response.json()["config"] == json.loads(path.read_bytes())
    assert saved["cost_spike"]["threshold_abs"] == 50
    assert saved["cost_spike"]["threshold_pct"] == 50
    assert saved["latency"]["threshold_ms"] == 2000


def _body_at(path, value):
    for key in reversed(path.split(".")):
        value = {key: value}
    return value


def _assert_rejected(alert_client, body, field):
    client, path, _ = alert_client
    before = path.read_bytes()
    response = client.put(
        "/v1/settings/alerts",
        content=json.dumps(body).encode("utf-8"),
        headers={"Content-Type": "application/json"},
    )
    assert response.status_code == 422, response.text
    detail = response.json()["detail"]
    assert field in detail
    assert "unknown" not in detail
    detail.encode("utf-8")
    assert path.read_bytes() == before
    assert not path.with_suffix(".tmp").exists()
    assert client.get("/v1/settings/alerts").status_code == 200


@pytest.mark.parametrize("field", ["body", *DEFAULT_ALERT_CONFIG, "channels.email"])
@pytest.mark.parametrize("value", [None, [], "unknown", 0, -1, 1.5, True])
def test_object_shapes(alert_client, field, value):
    body = value if field == "body" else _body_at(field, value)
    _assert_rejected(alert_client, body, field)


@pytest.mark.parametrize("value", [float("nan"), float("inf"), -float("inf"), "\ud800"])
@pytest.mark.parametrize("field", ["cost_spike.enabled", "channels.webhook.url", "extra"])
def test_unrenderable_values_at_any_depth(alert_client, field, value):
    _assert_rejected(alert_client, _body_at(field, {"nested": [value]}), field + ".nested[0]")


@pytest.mark.parametrize(
    "body, field", [({"\ud800": 1}, "body"), ({"extra": {"\ud800": 1}}, "extra")]
)
def test_surrogate_object_key_has_renderable_error(alert_client, body, field):
    _assert_rejected(alert_client, body, field)


_NUMERIC_FIELDS = [
    "cost_spike.threshold_pct",
    "cost_spike.threshold_abs",
    "savings_drop.threshold_pct",
    "retry_spike.threshold_pct",
    "latency.threshold_ms",
    "error_rate.threshold_pct",
]


@pytest.mark.parametrize("field", _NUMERIC_FIELDS)
@pytest.mark.parametrize(
    "value",
    [
        [],
        {},
        "unknown",
        "NaN",
        "Infinity",
        "-Infinity",
        10**400,
        -1,
        float("nan"),
        float("inf"),
        -float("inf"),
        "\ud800",
    ],
    ids=[
        "list",
        "object",
        "text",
        "nan_text",
        "inf_text",
        "negative_inf_text",
        "huge",
        "negative",
        "nan",
        "inf",
        "negative_inf",
        "surrogate",
    ],
)
def test_invalid_numeric_fields(alert_client, field, value):
    _assert_rejected(alert_client, _body_at(field, value), field)


@pytest.mark.parametrize("field", [f for f in _NUMERIC_FIELDS if not f.endswith("threshold_abs")])
def test_required_numeric_fields_refuse_null(alert_client, field):
    _assert_rejected(alert_client, _body_at(field, None), field)


@pytest.mark.parametrize("value", [[1], {"value": 1}, 1, True])
def test_enabled_email_requires_text_address(alert_client, value):
    _assert_rejected(
        alert_client,
        {"channels": {"email": {"enabled": True, "address": value}}},
        "channels.email.address",
    )


@pytest.mark.parametrize("field", _NUMERIC_FIELDS)
@pytest.mark.parametrize("value", [0, 1.25, True, False, "0", "-0", " 0 ", "12"])
def test_accepted_numeric_inputs_keep_normalization(alert_client, field, value):
    client, path, store = alert_client
    response = client.put("/v1/settings/alerts", json=_body_at(field, value))
    assert response.status_code == 200, response.text
    saved = store.load()
    assert saved == response.json()["config"] == json.loads(path.read_bytes())
    section, key = field.split(".")
    expected = int(value) if key == "threshold_ms" else round(float(value), 2)
    assert saved[section][key] == expected


@pytest.mark.parametrize(
    "body",
    [
        {},
        {"cost_spike": {"threshold_abs": None}},
        {"channels": {"email": {"min_severity": "unknown", "address": "bad"}}},
        {"channels": {"email": {"enabled": True, "address": " user@example.com "}}},
        {"extra": [None, [], {}, True, -1, 1.25, 10**400, "😀"]},
        {"channels": {"webhook": "custom"}},
    ],
    ids=["defaults", "null_absolute", "email_fallback", "email_trim", "extension", "webhook"],
)
def test_accepted_partial_merges(alert_client, body):
    client, path, store = alert_client
    response = client.put("/v1/settings/alerts", json=body)
    assert response.status_code == 200, response.text
    saved = store.load()
    assert saved == response.json()["config"] == json.loads(path.read_bytes())
    assert saved["cost_spike"]["threshold_abs"] is None
    assert saved["latency"]["threshold_ms"] == 2000
    if "extra" in body:
        assert saved["extra"] == body["extra"]
    if body.get("channels", {}).get("email", {}).get("enabled"):
        assert saved["channels"]["email"]["address"] == "user@example.com"
    assert saved["channels"]["email"]["min_severity"] == "warning"


@pytest.mark.parametrize("value", [None, [], {}, False, 0, "unknown"])
def test_email_min_severity_fallback_is_preserved(alert_client, value):
    client, _, store = alert_client
    response = client.put(
        "/v1/settings/alerts", json={"channels": {"email": {"min_severity": value}}}
    )
    assert response.status_code == 200
    assert store.load()["channels"]["email"]["min_severity"] == "warning"


@pytest.mark.parametrize("value", [None, [], {}, False, 0, ""])
def test_empty_email_address_is_preserved(alert_client, value):
    client, _, store = alert_client
    response = client.put(
        "/v1/settings/alerts", json={"channels": {"email": {"enabled": True, "address": value}}}
    )
    assert response.status_code == 200
    assert store.load()["channels"]["email"]["address"] == value


@pytest.mark.parametrize("field", ["cost_spike.severity", "latency.metric"])
@pytest.mark.parametrize("value", [None, [], {}, False, 0, "unknown"])
def test_existing_enum_refusals_are_preserved(alert_client, field, value):
    _assert_rejected(alert_client, _body_at(field, value), field)


@pytest.mark.parametrize("body", [{"extra": object()}, {"extra": {1: "value"}}])
def test_store_refuses_non_json_objects(tmp_path, body):
    path = tmp_path / "alert_settings.json"
    store = AlertSettings(path)
    store.save({})
    before = path.read_bytes()
    with pytest.raises(ValueError, match="extra"):
        store.save(body)
    assert path.read_bytes() == before
