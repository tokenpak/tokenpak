# SPDX-License-Identifier: Apache-2.0
"""Regression coverage for proxy-owned app endpoint dispatch failures."""

from __future__ import annotations

import io
import json
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from tokenpak.proxy import server as proxy_server


def _fake_handler(path: str):
    handler = object.__new__(proxy_server._ProxyHandler)
    handler.path = path
    # A local JSON client: state-changing /tpk/v1 POSTs need a loopback Host
    # and a JSON Content-Type.
    handler.headers = {"Host": "127.0.0.1:8766", "Content-Type": "application/json"}
    handler.rfile = io.BytesIO()
    handler.wfile = io.BytesIO()
    handler.client_address = ("127.0.0.1", 12345)
    handler._sent_headers = []
    handler.server = SimpleNamespace(
        proxy_server=SimpleNamespace(
            health=lambda deep=False: {"status": "ok", "deep": deep},
            shutdown=SimpleNamespace(is_shutting_down=False),
        )
    )

    handler._enforce_proxy_auth = lambda: True
    handler._proxy_to = lambda *a, **k: pytest.fail("fell through to proxying")
    handler.send_error = lambda *a, **k: pytest.fail("fell through to send_error")

    def send_response(code: int, *args, **kwargs) -> None:
        handler._status = code

    def send_header(name: str, value: str) -> None:
        handler._sent_headers.append((name, value))

    handler.send_response = send_response
    handler.send_header = send_header
    handler.end_headers = lambda: None
    return handler


@pytest.mark.parametrize(
    "path",
    [
        "/tpk/v1/journal/session-id/entry",
        "/pak/v1/promote",
    ],
)
def test_post_app_endpoint_dispatch_error_is_terminal(monkeypatch, path):
    def raise_dispatch_error(_handler):
        raise BrokenPipeError("simulated client disconnect")

    monkeypatch.setattr(
        "tokenpak.proxy.app_endpoints.try_handle_post",
        raise_dispatch_error,
    )

    handler = _fake_handler(path)
    proxy_server._ProxyHandler.do_POST(handler)

    assert handler._status == 500
    assert json.loads(handler.wfile.getvalue().decode()) == {
        "error": "app_endpoint_dispatch_failed",
        "detail": "BrokenPipeError",
    }


def test_get_app_endpoint_dispatch_error_is_terminal(monkeypatch):
    def raise_dispatch_error(_handler):
        raise RuntimeError("simulated app endpoint failure")

    monkeypatch.setattr(
        "tokenpak.proxy.app_endpoints.try_handle_get",
        raise_dispatch_error,
    )

    handler = _fake_handler("/tpk/v1/session/info")
    proxy_server._ProxyHandler.do_GET(handler)

    assert handler._status == 500
    assert json.loads(handler.wfile.getvalue().decode()) == {
        "error": "app_endpoint_dispatch_failed",
        "detail": "RuntimeError",
    }


def test_non_app_dispatch_error_still_allows_health_fallback(monkeypatch):
    def raise_dispatch_error(_handler):
        raise RuntimeError("simulated non-app failure")

    monkeypatch.setattr(
        "tokenpak.proxy.app_endpoints.try_handle_get",
        raise_dispatch_error,
    )

    handler = _fake_handler("/health")
    proxy_server._ProxyHandler.do_GET(handler)

    assert handler._status == 200
    assert json.loads(handler.wfile.getvalue().decode()) == {
        "status": "ok",
        "deep": False,
    }


def _post_compress(monkeypatch, body):
    monkeypatch.delenv("TOKENPAK_PROXY_KEY", raising=False)
    handler = _fake_handler("/tpk/v1/compress")
    encoded = json.dumps(body).encode()
    handler.headers["Content-Length"] = str(len(encoded))
    handler.rfile = io.BytesIO(encoded)
    proxy_server._ProxyHandler.do_POST(handler)
    return handler._status, json.loads(handler.wfile.getvalue())


@pytest.mark.parametrize(
    ("budget_fields", "expected"),
    [
        ({"max_tokens": 80}, 80),
        ({"max_tokens": 80.0}, 80),
        ({"max_tokens": 50}, 50),
        ({"max_tokens": 49}, 50),
        ({"max_tokens": 0}, 50),
        ({"max_tokens": -80}, 50),
        ({"max_tokens": " 80 "}, 80),
        ({}, 2000),
        ({"max_tokens": None}, 2000),
        ({"max_tokens": "bad"}, 2000),
        ({"max_tokens": ""}, 2000),
        ({"max_tokens": "80.75"}, 2000),
        ({"max_tokens": []}, 2000),
        ({"max_tokens": {}}, 2000),
        ({"max_tokens": 80.75}, 2000),
        ({"max_tokens": -80.75}, 2000),
        ({"max_tokens": True}, 2000),
        ({"max_tokens": False}, 2000),
        ({"max_tokens": float("nan")}, 2000),
        ({"max_tokens": float("inf")}, 2000),
        ({"max_tokens": float("-inf")}, 2000),
    ],
)
def test_compress_fallback_budget_and_session(monkeypatch, budget_fields, expected):
    journal = Mock()
    monkeypatch.setattr("tokenpak.proxy.app_endpoints._get_journal_store", lambda: journal)
    original = "a" * 6000 + "z" * 6000

    status, result = _post_compress(
        monkeypatch, {"text": original, "session_id": " request-session ", **budget_fields}
    )

    assert status == 200
    head = "a" * (expected * 24 // 10)
    tail = "z" * (expected * 12 // 10)
    elided = len(original) - len(head) - len(tail)
    pruned = f"{head}\n\n[... {elided:,} chars elided by TokenPak ...]\n\n{tail}"
    pruned_tokens = len(pruned) // 4
    avoided = 3000 - pruned_tokens
    cost = avoided * 3 / 1_000_000
    assert result == {
        "pruned_text": pruned,
        "original_tokens": 3000,
        "pruned_tokens": pruned_tokens,
        "tokens_avoided": avoided,
        "cost_avoided_usd": round(cost, 6),
        "reduction_pct": round(100 * (1 - pruned_tokens / 3000), 1),
    }
    journal.record_savings.assert_called_once_with(
        session_id="request-session",
        tool="prune_context",
        tokens_avoided=avoided,
        cost_avoided_usd=cost,
        extra={"max_tokens": expected},
    )


def test_compress_accepts_integer_beyond_float_range(monkeypatch):
    assert _post_compress(monkeypatch, {"text": "tiny", "max_tokens": 10**400}) == (
        200,
        {
            "pruned_text": "tiny",
            "original_tokens": 1,
            "pruned_tokens": 1,
            "tokens_avoided": 0,
            "cost_avoided_usd": 0.0,
            "reduction_pct": 0.0,
        },
    )


@pytest.mark.parametrize("body", [{}, {"text": ""}])
def test_compress_missing_text_is_bad_request(monkeypatch, body):
    assert _post_compress(monkeypatch, body) == (400, {"error": "missing_text", "detail": ""})
