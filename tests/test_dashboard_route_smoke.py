"""tests/test_dashboard_route_smoke.py

CI smoke test: AC-1.3 — dashboard routes return 200 with HTML body.

Verifies that `create_combined_app()` mounts the dashboard router on the
same FastAPI instance as the ingest router, so all 5 documented dashboard
routes return 200 with an HTML body.

Routes tested:
  GET /dashboard
  GET /dashboard/time-series
  GET /dashboard/agents
  GET /dashboard/audit
  GET /dashboard/timeline

Uses FastAPI TestClient (starlette) — no subprocess, no port binding needed,
CI-safe.

Note: current dashboard templates are stub placeholders (no <title> tag on
most routes). The smoke test checks for valid HTML response (200 + DOCTYPE).
The <title> check applies only to /dashboard/timeline which has a full template.
This discrepancy is noted for follow-up (template work
is out of scope per task constraints).
"""

from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

# fastapi/starlette are in the optional `[serve]` / `[telemetry]`
# extras (see pyproject.toml). Slim install does not pull them. Without
# these guards, the test module raises ModuleNotFoundError 13 times at
# collection-time (one per parametrized case + class-level helpers), each
# becoming a pytest ERROR status that blocks the release.yml auto-publish
# gate. Canonical guard pattern matches tests/test_phase5b_query_api.py,
# tests/test_telemetry_server.py, tests/dashboard/test_per_mode_panels.py,
# tests/dashboard/test_settings_page.py.
pytest.importorskip(
    "fastapi",
    reason="fastapi is optional (install [serve] or [telemetry] extra)",
)
pytest.importorskip(
    "starlette",
    reason="starlette is a fastapi dep; same optional-extra guard",
)

from starlette.testclient import TestClient  # noqa: E402

# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module")
def client():
    """Create a TestClient against create_combined_app() once per test module."""
    from tokenpak.dashboard.app import create_combined_app

    app = create_combined_app()
    with TestClient(app, raise_server_exceptions=False) as c:
        yield c


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------

DASHBOARD_ROUTES = [
    "/dashboard",
    "/dashboard/time-series",
    "/dashboard/agents",
    "/dashboard/audit",
    "/dashboard/timeline",
]


class TestDashboardRouteSmoke:
    """AC-1.3: Dashboard routes reachable on proxy port after combined-app mount."""

    @pytest.mark.parametrize("path", DASHBOARD_ROUTES)
    def test_dashboard_route_returns_200(self, client, path):
        """Each dashboard route must return HTTP 200."""
        resp = client.get(path)
        assert resp.status_code == 200, (
            f"Expected 200 for {path}, got {resp.status_code}: {resp.text[:200]}"
        )

    @pytest.mark.parametrize("path", DASHBOARD_ROUTES)
    def test_dashboard_route_returns_html(self, client, path):
        """Each dashboard route must return an HTML body (DOCTYPE present)."""
        resp = client.get(path)
        assert resp.status_code == 200
        body = resp.text
        assert "<!DOCTYPE html>" in body or "<html" in body, (
            f"Expected HTML body for {path}; got {body[:200]!r}"
        )

    def test_dashboard_overview_has_title(self, client):
        """/dashboard/timeline has a full template with <title>."""
        resp = client.get("/dashboard/timeline")
        assert resp.status_code == 200
        assert "<title>" in resp.text, (
            f"/dashboard/timeline must contain <title>; got {resp.text[:300]!r}"
        )

    def test_health_still_works(self, client):
        """Regression: /health must still respond on combined app."""
        resp = client.get("/health")
        assert resp.status_code == 200
        assert "ok" in resp.text

    def test_ingest_endpoint_still_present(self, client):
        """Regression: /ingest must still be mounted (combined app, not dashboard-only)."""
        payload = json.dumps({"agent_id": "smoke-test", "tokens": 1}).encode()
        resp = client.post(
            "/ingest",
            content=payload,
            headers={"Content-Type": "application/json"},
        )
        # 200/201 = success, 422 = schema validation rejection — all mean endpoint is mounted
        assert resp.status_code in (200, 201, 422), (
            f"Expected /ingest to be mounted, got {resp.status_code}: {resp.text[:200]}"
        )


@pytest.fixture(params=["standalone", "dashboard", "telemetry"])
def vault_client(request, monkeypatch, tmp_path):
    from tokenpak.vault.ingest import api

    entries_dir = tmp_path / "entries"
    monkeypatch.setattr(api, "VAULT_ENTRIES_DIR", entries_dir)
    assert api.VAULT_ENTRIES_DIR == entries_dir and not entries_dir.exists()

    path = "/ingest"
    if request.param == "standalone":
        app = api.create_ingest_app(prefix="/vault")
        path = "/vault/ingest"
    elif request.param == "dashboard":
        from tokenpak.dashboard.app import create_combined_app

        app = create_combined_app()
    else:
        uvicorn = pytest.importorskip("uvicorn", reason="CLI serving requires the [serve] extra")
        from tokenpak._cli_core import cmd_serve

        launch = Mock()
        monkeypatch.setenv("TOKENPAK_HOME", str(tmp_path))
        monkeypatch.setenv("TOKENPAK_TELEMETRY_DB", ":memory:")
        monkeypatch.setattr(uvicorn, "run", launch)
        cmd_serve(SimpleNamespace(port=8766, telemetry=True, workers=1))
        launch.assert_called_once()
        app = launch.call_args.args[0]

    with TestClient(app, raise_server_exceptions=False) as client:
        yield client, path


@pytest.fixture(params=["single", "batch"])
def post_vault_entry(vault_client, request):
    client, path = vault_client
    loc = ["body"]
    if request.param == "batch":
        path += "/batch"
        loc.append(0)

    def post(entry):
        body = b"[" + entry + b"]" if request.param == "batch" else entry
        return client.post(path, content=body, headers={"Content-Type": "application/json"})

    return post, loc


@pytest.mark.parametrize(
    ("entry", "field", "error_type"),
    [
        (b'{"model":"synthetic","tokens":NaN,"cost":0}', "tokens", "finite_number"),
        (b'{"model":"synthetic","tokens":Infinity,"cost":0}', "tokens", "finite_number"),
        (b'{"model":"synthetic","tokens":0,"cost":-Infinity}', "cost", "greater_than_equal"),
        (
            rb'{"model":"synthetic","tokens":0,"cost":0,"timestamp":"\ud800"}',
            "timestamp",
            "value_error",
        ),
        (rb'{"model":"synthetic","tokens":0,"cost":0,"extra":["\ud800"]}', "extra", "dict_type"),
        (b'{"tokens":0,"cost":0,"extra":{"nested":[NaN]}}', "model", "missing"),
    ],
)
def test_vault_ingest_unrenderable_validation(post_vault_entry, tmp_path, entry, field, error_type):
    post, loc = post_vault_entry
    response = post(entry)

    assert response.status_code == 422
    assert response.headers["content-type"] == "application/json"
    (error,) = response.json()["detail"]
    assert error["type"] == error_type
    assert error["loc"] == [*loc, field]
    assert error["msg"]
    assert set(error) == {"type", "loc", "msg"}
    assert not (tmp_path / "entries").exists()


@pytest.mark.parametrize("failure", ["surrogate", "non-finite", "invalid-key", "cycle", "missing"])
def test_vault_ingest_unrenderable_metadata(vault_client, monkeypatch, failure):
    from fastapi import routing
    from fastapi.exceptions import RequestValidationError

    from tokenpak.vault.ingest.api import ingest_single

    client, path = vault_client

    error = {
        "type": "value_error",
        "loc": ("body", "model"),
        "msg": "Synthetic error",
        "input": float("nan"),
    }
    if failure == "surrogate":
        error["msg"] = "\ud800"
    elif failure == "non-finite":
        error["loc"] = ("body", float("inf"))
    elif failure == "invalid-key":
        error["ctx"] = {("key",): 1}
    elif failure == "cycle":
        error["ctx"] = cycle = {}
        cycle["self"] = cycle
    else:
        del error["msg"]

    # Inject after routing so this also works with lazily included routers.
    reject_request = AsyncMock(side_effect=RequestValidationError([error]))
    monkeypatch.setattr(routing, "solve_dependencies", reject_request)
    response = client.post(path, json={"model": "synthetic", "tokens": 0, "cost": 0})

    reject_request.assert_awaited_once()
    assert reject_request.await_args.kwargs["dependant"].call is ingest_single
    assert response.status_code == 422, response.text
    assert response.json() == {
        "detail": [{"loc": [], "type": "value_error", "msg": "Invalid request"}]
    }


def test_vault_ingest_ordinary_validation(post_vault_entry, tmp_path):
    post, loc = post_vault_entry
    response = post(b'{"model":"synthetic","tokens":-1,"cost":0}')

    assert response.status_code == 422
    assert response.json() == {
        "detail": [
            {
                "type": "greater_than_equal",
                "loc": [*loc, "tokens"],
                "msg": "Input should be greater than or equal to 0",
                "input": -1,
                "ctx": {"ge": 0},
            }
        ]
    }
    assert not (tmp_path / "entries").exists()


def test_vault_ingest_success(post_vault_entry, tmp_path):
    post, _ = post_vault_entry
    entry = {
        "id": "synthetic-id",
        "model": "synthetic",
        "tokens": 0,
        "cost": 0,
        "timestamp": "2026-01-01T00:00:00Z",
    }
    response = post(json.dumps(entry).encode())

    assert response.status_code == 200
    assert response.json() == {"status": "ok", "ids": ["synthetic-id"]}
    (record,) = (tmp_path / "entries" / "2026-01-01.jsonl").read_text(encoding="utf-8").splitlines()
    assert json.loads(record) == {
        **entry,
        "agent": None,
        "provider": None,
        "session_id": None,
        "extra": None,
    }


if __name__ == "__main__":
    pytest.main([__file__, "-v", "--tb=short"])
