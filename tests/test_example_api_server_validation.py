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


def test_cache_keys_include_output_settings(client):
    body = {"text": "word " * 200}
    first = client.post("/compress", json=body).json()
    small = client.post("/compress", json={**body, "target_tokens": 4}).json()
    assert not small["cache_hit"] and small["compressed_tokens"] <= 4
    assert first["compressed_tokens"] > small["compressed_tokens"]
    for option in (
        {"preserve_code": False},
        {"preserve_structure": False},
        {"strategy": "aggressive"},
    ):
        assert not client.post("/compress", json={**body, **option}).json()["cache_hit"]
    assert client.post("/compress", json=body).json()["cache_hit"]
    assert not client.post("/compress", json={**body, "cache": False}).json()["cache_hit"]


@pytest.mark.parametrize("target", [0, -1, 1.2, True, 2**53])
def test_bad_budget(client, endpoint, payload, target):
    assert client.post(endpoint, json={**payload, "target_tokens": target}).status_code == 422


def test_unsupported_strategy_is_not_silently_ignored(client):
    assert client.post("/compress", json={"text": "abc", "strategy": "semantic"}).status_code == 422


def test_code_is_intact_or_caller_gets_an_actionable_error(client):
    body = {"text": "```py\ndef answer():\n    return 42\n```", "target_tokens": 3}
    response = client.post("/compress", json=body)
    assert response.status_code == 422 and "target_tokens" in response.json()["detail"]
    permitted = client.post("/compress", json={**body, "preserve_code": False})
    assert permitted.status_code == 200 and permitted.json()["compressed_tokens"] <= 3


def test_history_preserves_positions_and_respects_zero_recent_turns(client):
    messages = [
        {"role": "user", "content": "trace " * 100, "name": "reviewer"},
        {"role": "system", "content": "Preserve tests."},
        {"role": "assistant", "content": "prior summary " * 50},
    ]
    body = {"messages": messages, "keep_recent": 0, "target_tokens": 20}
    response = client.post("/compress/conversation", json=body)
    assert response.status_code == 200
    result = response.json()
    assert result["stats"]["compressed_tokens"] <= 20
    assert result["stats"]["turns_kept_intact"] == 0
    assert result["messages"][0]["name"] == "reviewer"
    assert result["messages"][1] == messages[1]
    assert result["messages"][2]["role"] == "assistant"


def test_pinned_turns_must_fit(client):
    messages = [
        {"role": "user", "content": "logs " * 60},
        {"role": "assistant", "content": "OK"},
        {"role": "user", "content": "Write a test."},
    ]
    body = {"messages": messages, "keep_recent": 1, "target_tokens": 8}
    response = client.post("/compress/conversation", json=body)
    assert response.status_code == 200
    result = response.json()
    assert result["messages"][-2:] == messages[-2:]
    assert result["stats"]["compressed_tokens"] <= 8
    response = client.post("/compress/conversation", json={**body, "target_tokens": 1})
    assert response.status_code == 422 and "target_tokens" in response.json()["detail"]


@pytest.mark.parametrize(
    "message", [{}, {"role": "user", "content": []}, {"role": "user", "content": None}]
)
def test_conversation_requires_text_messages(client, message):
    assert client.post("/compress/conversation", json={"messages": [message]}).status_code == 422
