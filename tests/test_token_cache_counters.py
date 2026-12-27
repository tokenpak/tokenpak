# SPDX-License-Identifier: Apache-2.0
"""Exercise the real local tokenizer cache and reporting routes."""

import sys
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from tokenpak.proxy import token_cache as counter


@pytest.fixture(autouse=True)
def cold(monkeypatch):
    monkeypatch.setattr(counter, "_TOKEN_CACHE_HITS", 0)
    monkeypatch.setattr(counter, "_TOKEN_CACHE_MISSES", 0)
    monkeypatch.setattr(counter, "_TOKEN_COUNT_CACHE", {})
    monkeypatch.setattr(counter, "_LOADED", False)
    monkeypatch.setattr(counter, "_ENC", None)
    monkeypatch.setitem(sys.modules, "tiktoken", None)


def test_real_cache_and_counts():
    assert counter.counter_name() == "chars/4"
    assert counter.count_tokens("") == 0
    assert counter.count_tokens("a") == 1
    assert counter.cache_stats() == {"token_cache_hits": 0, "token_cache_misses": 1}
    for _ in range(5):
        assert counter.count_tokens("a") == 1
    assert counter.count_tokens("different") == 2
    assert counter.cache_stats() == {"token_cache_hits": 5, "token_cache_misses": 2}
    assert all(type(v) is int for key in counter._TOKEN_COUNT_CACHE for v in key)


def test_optional_encoder_receives_literal_text_once(monkeypatch):
    encode = Mock(return_value=[1, 2, 3])
    loader = Mock(return_value=SimpleNamespace(encode_ordinary=encode))
    monkeypatch.setitem(sys.modules, "tiktoken", SimpleNamespace(get_encoding=loader))
    marker = "abc <|endoftext|>"
    assert counter.count_tokens(marker) == counter.count_tokens(marker) == 3
    assert counter.counter_name() == "cl100k_base"
    loader.assert_called_once_with("cl100k_base")
    encode.assert_called_once_with(marker)
    assert counter.cache_stats() == {"token_cache_hits": 1, "token_cache_misses": 1}


@pytest.mark.parametrize("exc", [OSError("offline"), ValueError("missing vocabulary")])
def test_broken_optional_install_uses_estimator_once(monkeypatch, exc):
    loader = Mock(side_effect=exc)
    monkeypatch.setitem(sys.modules, "tiktoken", SimpleNamespace(get_encoding=loader))
    assert [counter.count_tokens(s) for s in ("A", "eight123", "")] == [1, 2, 0]
    assert counter.counter_name() == "chars/4"
    loader.assert_called_once_with("cl100k_base")


def test_concurrent_eviction_is_bounded(monkeypatch):
    monkeypatch.setattr(counter, "_TOKEN_COUNT_CACHE_MAX", 8)
    texts = [f"part {i % 40}" * (i % 7 + 1) for i in range(1000)]
    with ThreadPoolExecutor(max_workers=8) as workers:
        counts = list(workers.map(counter.count_tokens, texts))
    assert sum(counter.cache_stats().values()) == len(texts)
    assert counts == [max(1, len(s) // 4) for s in texts]
    assert len(counter._TOKEN_COUNT_CACHE) == 8


def test_cache_stats_distinguish_local_and_provider_hits(monkeypatch):
    from tokenpak.proxy import cache_stats, server
    from tokenpak.proxy.routes import ProxyRoutesMixin

    counter.count_tokens("same")
    counter.count_tokens("same")
    counter.count_tokens("other")
    captured = []
    proxy = SimpleNamespace(
        monitor=None, session={"cache_hits": 19}, shutdown=SimpleNamespace(is_shutting_down=False)
    )
    handler = SimpleNamespace(
        _ps=proxy,
        _send_json=captured.append,
        path="/cache-stats",
        _named_route=None,
        headers={},
        _check_auth=lambda: True,
        _enforce_proxy_auth=lambda: True,
        _admit_request=lambda: True,
    )
    monkeypatch.setattr(
        server, "_get_cache_collector", lambda: SimpleNamespace(summary=lambda: {"cache_hits": 19})
    )
    monkeypatch.setattr(cache_stats, "_get_cache_stats_by_window", lambda **kw: {})
    monkeypatch.setattr(server, "_get_cache_stats_by_window", lambda **kw: {})
    server.ForwardProxyHandler.do_GET(handler)
    ProxyRoutesMixin.do_GET(handler)
    assert len(captured) == 2
    for value in captured:
        assert value["token_cache_hits"] == 1
        assert value["token_cache_misses"] == 2
        assert value["cache_hits"] == 19
