import pytest

pytest.importorskip("fastapi", exc_type=ModuleNotFoundError)

from fastapi.exceptions import RequestValidationError
from fastapi.testclient import TestClient

from examples.api_server import server


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setattr(server, "cache", type(server.cache)())
    monkeypatch.setattr(server, "stats", dict.fromkeys(server.stats, 0))
    with TestClient(server.app, raise_server_exceptions=False) as client:
        yield client


@pytest.fixture(params=["/compress", "/compress/conversation"])
def endpoint(request):
    return request.param


@pytest.fixture
def payload(endpoint):
    if endpoint == "/compress":
        return {"text": "A short prompt."}
    return {"messages": [{"role": "user", "content": "A short prompt."}]}


def cyclic_input():
    value = []
    value.append(value)
    return value


@pytest.mark.parametrize(
    "make_input",
    [
        pytest.param(lambda: {"nested": [float("nan")]}, id="nan"),
        pytest.param(lambda: float("inf"), id="positive-infinity"),
        pytest.param(lambda: float("-inf"), id="negative-infinity"),
        pytest.param(lambda: "\ud800", id="lone-surrogate"),
        pytest.param(object, id="unsupported-object"),
        pytest.param(lambda: {("fixture",): 1}, id="tuple-key"),
        pytest.param(cyclic_input, id="cycle"),
    ],
)
def test_unrenderable_validation_returns_422(client, endpoint, payload, monkeypatch, make_input):
    route = next(route for route in server.app.routes if route.path == endpoint)

    def reject(**kwargs):
        raise RequestValidationError(
            [{"loc": ("body",), "msg": "Synthetic error", "type": "fixture", "input": make_input()}]
        )

    monkeypatch.setattr(route.dependant, "call", reject)
    response = client.post(endpoint, json=payload)

    assert response.status_code == 422
    assert response.json() == {
        "detail": [{"loc": ["body"], "msg": "Request validation failed", "type": "value_error"}]
    }


def test_ordinary_validation_preserves_fastapi_response(client, endpoint):
    field = "text" if endpoint == "/compress" else "messages"
    response = client.post(endpoint, json={})

    assert response.status_code == 422
    assert response.json() == {
        "detail": [
            {"type": "missing", "loc": ["body", field], "msg": "Field required", "input": {}}
        ]
    }


def test_success_preserves_response(client, endpoint, payload):
    response = client.post(endpoint, json=payload)
    assert response.status_code == 200
    body = response.json()
    if endpoint == "/compress":
        assert body.pop("elapsed_ms") >= 0
        assert body == {
            "original_text": payload["text"],
            "compressed_text": payload["text"],
            "original_tokens": 3,
            "compressed_tokens": 3,
            "savings_pct": 0.0,
            "cache_hit": False,
        }
        cached = client.post(endpoint, json=payload)
        assert cached.status_code == 200
        assert cached.json()["cache_hit"] is True
    else:
        assert body == {
            "messages": payload["messages"],
            "stats": {
                "original_tokens": 3,
                "compressed_tokens": 3,
                "savings_pct": 0.0,
                "turns_compressed": 0,
                "turns_kept_intact": 1,
            },
        }


def test_empty_content_preserves_route_error(client, endpoint):
    payload = {"text": " "} if endpoint == "/compress" else {"messages": []}
    response = client.post(endpoint, json=payload)

    assert response.status_code == 400
    field = next(iter(payload))
    assert response.json() == {"detail": f"{field} cannot be empty"}
