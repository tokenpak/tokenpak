# SPDX-License-Identifier: Apache-2.0
"""Offline MCP vault_search adapter coverage."""

from __future__ import annotations

import json
from typing import Any

from tokenpak.companion.mcp import tools


def test_vault_search_calls_proxy_search_endpoint(monkeypatch) -> None:
    """Red under handler-route mutation: the proxy path and params are exact."""
    calls: list[tuple[str, dict[str, Any] | None]] = []

    def fake_get(path: str, params: dict[str, Any] | None = None):
        calls.append((path, params))
        return 200, {
            "query": "cache policy",
            "count": 1,
            "results": [
                {
                    "block_id": "block-a",
                    "path": "docs/cache-policy.md",
                    "source_path": "docs/cache-policy.md",
                    "tokens": 17,
                    "score": 1.234,
                    "snippet": "cache policy details",
                }
            ],
        }

    monkeypatch.setattr(tools, "_proxy_get", fake_get)

    body = json.loads(tools._handle_vault_search(None, {"query": "cache policy", "limit": 3}))

    assert calls == [("/tpk/v1/vault/search", {"q": "cache policy", "limit": 3})]
    assert body["query"] == "cache policy"
    assert body["count"] == 1
    assert body["results"][0]["block_id"] == "block-a"
    assert body["results"][0]["tokens"] == 17


def test_vault_search_clamps_limit(monkeypatch) -> None:
    calls: list[tuple[str, dict[str, Any] | None]] = []

    def fake_get(path: str, params: dict[str, Any] | None = None):
        calls.append((path, params))
        return 200, {"query": "cache policy", "count": 0, "results": []}

    monkeypatch.setattr(tools, "_proxy_get", fake_get)

    body = json.loads(tools._handle_vault_search(None, {"query": "cache policy", "limit": 999}))

    assert calls == [("/tpk/v1/vault/search", {"q": "cache policy", "limit": 20})]
    assert body["results"] == []


def test_vault_search_requires_query_without_proxy_call(monkeypatch) -> None:
    def fail_get(path: str, params: dict[str, Any] | None = None):
        raise AssertionError("vault_search should not call proxy without query")

    monkeypatch.setattr(tools, "_proxy_get", fail_get)

    body = json.loads(tools._handle_vault_search(None, {"query": "  "}))

    assert body == {"error": "query is required"}


def test_vault_search_proxy_error_passes_through(monkeypatch) -> None:
    def fake_get(path: str, params: dict[str, Any] | None = None):
        return 503, {"error": "vault_unavailable", "detail": "index not loaded"}

    monkeypatch.setattr(tools, "_proxy_get", fake_get)

    body = json.loads(tools._handle_vault_search(None, {"query": "cache policy"}))

    assert body == {"error": "vault_unavailable", "detail": "index not loaded"}


def _proxy(rows: list[dict[str, Any]], status: int = 200):
    """The search gives *rows*. A block has its ID as its content."""

    def fake_get(path: str, params: dict[str, Any] | None = None):
        if path == "/tpk/v1/vault/search":
            assert params is not None and params["limit"] == 20
            return status, {"results": rows} if status == 200 else {"error": "vault_unavailable"}
        return 200, {"content": path.rpartition("/")[2]}

    return fake_get


def test_vault_retrieve_by_path_never_gives_another_file(monkeypatch) -> None:
    rows = [
        {"block_id": "other", "path": "docs/other.md"},
        {"block_id": "long", "path": "docs/old/Cache.md"},
        {"block_id": "short", "path": "docs\\cache.md"},
    ]
    monkeypatch.setattr(tools, "_proxy_get", _proxy(rows))
    for hint in ("cache.md", "docs/CACHE.md", "docs\\cache.md"):
        body = json.loads(tools._handle_vault_retrieve(None, {"path": hint}))
        assert body == {"content": "short"}, hint
    body = json.loads(tools._handle_vault_retrieve(None, {"path": "missing.md"}))
    assert body["error"] == "block_not_found"
    assert body["similar"] == ["docs/other.md", "docs/old/Cache.md", "docs\\cache.md"]


def test_vault_retrieve_by_path_says_that_there_is_no_index(monkeypatch) -> None:
    monkeypatch.setattr(tools, "_proxy_get", _proxy([], 503))
    body = json.loads(tools._handle_vault_retrieve(None, {"path": "a.md"}))
    assert body == {"error": "vault_unavailable"}
