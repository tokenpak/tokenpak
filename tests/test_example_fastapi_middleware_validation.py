import pytest

pytest.importorskip("fastapi", exc_type=ModuleNotFoundError)

from fastapi.exceptions import RequestValidationError
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient

from examples.fastapi_middleware.app import app

ROUTES = [
    (
        "/v1/completions",
        "prompt",
        {
            "received_prompt_tokens": 1,
            "prompt_preview": "demo",
            "model": "gpt-4o",
            "note": "Prompt was compressed by TokenPak middleware. Check X-TokenPak-* headers.",
        },
    ),
    ("/v1/search", "query", {"received_query_tokens": 1, "query_preview": "demo", "top_k": 10}),
    (
        "/demo/compress",
        "text",
        {"original_tokens": 1, "compressed_tokens": 1, "savings_pct": 0, "compressed": "demo"},
    ),
]

CYCLIC_LIST = []
CYCLIC_LIST.append(CYCLIC_LIST)


@pytest.mark.parametrize(("path", "field", "_expected"), ROUTES)
@pytest.mark.parametrize(
    "value",
    [
        pytest.param(float("nan"), id="nan"),
        pytest.param(float("inf"), id="positive-infinity"),
        pytest.param(float("-inf"), id="negative-infinity"),
        pytest.param("\ud800", id="surrogate"),
        pytest.param(object(), id="unsupported-object"),
        pytest.param({("demo",): "value"}, id="tuple-key"),
        pytest.param(CYCLIC_LIST, id="cyclic-list"),
    ],
)
def test_unrenderable_validation_error(monkeypatch, path, field, _expected, value):
    route = next(
        route for route in app.routes if isinstance(route, APIRoute) and route.path == path
    )

    async def reject(**kwargs):
        raise RequestValidationError(
            [
                {
                    "loc": ("body", field),
                    "msg": "Synthetic error",
                    "type": "value_error",
                    "input": {"fixture": value},
                }
            ]
        )

    monkeypatch.setattr(route.dependant, "call", reject)
    with TestClient(app, raise_server_exceptions=False) as client:
        response = client.post(path, json={field: "demo"})

    assert response.status_code == 422
    assert response.json() == {
        "detail": [{"loc": ["body"], "msg": "Request validation failed", "type": "value_error"}]
    }


@pytest.mark.parametrize(("path", "field", "expected"), ROUTES)
def test_ordinary_validation_and_success(path, field, expected):
    with TestClient(app) as client:
        invalid = client.post(path, json={})
        valid = client.post(path, json={field: "demo"})

    assert invalid.status_code == 422
    assert invalid.json() == {
        "detail": [
            {"type": "missing", "loc": ["body", field], "msg": "Field required", "input": {}}
        ]
    }
    assert valid.status_code == 200
    assert valid.json() == expected
    assert valid.headers["x-tokenpak-original-tokens"] == "1"
    assert valid.headers["x-tokenpak-compressed-tokens"] == "1"
    assert valid.headers["x-tokenpak-savings-pct"] == "0"
