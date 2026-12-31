# SPDX-License-Identifier: Apache-2.0
"""The alert rules, with the answers that a running proxy really gives."""

from __future__ import annotations

import json
import threading
import urllib.request
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from tokenpak import alerts
from tokenpak.cache.telemetry import CacheTelemetryCollector
from tokenpak.proxy.circuit_breaker import CircuitBreakerConfig, CircuitBreakerRegistry
from tokenpak.proxy.server import _new_session


@pytest.fixture
def proxy(monkeypatch, tmp_path):
    """A local server with the answers of a proxy. The tests change the counters."""
    answers = {
        "/health": {"status": "ok"},
        "/stats": {"session": _new_session(), "compilation_mode": "hybrid"},
        "/cache-stats": CacheTelemetryCollector().summary(),
    }

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            body = json.dumps(answers[self.path]).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True)
    thread.start()
    monkeypatch.setenv("TOKENPAK_HOME", str(tmp_path))
    monkeypatch.delenv("TOKENPAK_CONFIG", raising=False)
    monkeypatch.setattr(alerts, "proxy_base_url", lambda: f"http://127.0.0.1:{server.server_port}")
    # A slow computer may need more than the two seconds that the rules wait for an answer.
    ask = urllib.request.urlopen
    monkeypatch.setattr(urllib.request, "urlopen", lambda url, timeout: ask(url, timeout=60))
    yield answers
    server.shutdown()
    server.server_close()
    thread.join()


def fired():
    return {rule.name: value for rule, value in alerts.check_alerts()}


def test_a_proxy_without_requests_gives_no_alert(proxy):
    """The default rules: there is no cache hit and no error before the first request."""
    assert fired() == {}


@pytest.mark.parametrize(
    ("requests", "errors", "value"),
    [
        (19, 0, None),
        (10, 9, None),  # 9 of 19 requests failed, but 19 are too few
        (19, 1, None),  # exactly 5 %
        (18, 2, 10.0),
        (95, 5, None),
        (94, 6, 6.0),
        (0, 20, 100.0),  # no request got an answer, so none is in "requests"
    ],
)
def test_the_error_rate(proxy, requests, errors, value):
    proxy["/stats"]["session"].update(requests=requests, errors=errors)
    # The provider answered these, so the proxy works.
    proxy["/stats"]["session"]["refused_requests"] = requests
    proxy["/cache-stats"].update(cache_hits=100)
    assert fired() == ({} if value is None else {"error_spike": value})


@pytest.mark.parametrize(
    ("hits", "misses", "value"), [(0, 19, None), (15, 5, 75.0), (16, 4, None), (0, 20, 0.0)]
)
def test_the_cache_hit_rate(proxy, hits, misses, value):
    proxy["/cache-stats"].update(cache_hits=hits, cache_misses=misses)
    assert fired() == ({} if value is None else {"cache_drop": value})


@pytest.mark.parametrize("bad", [None, "many", -50, True, [], {}, float("inf")])
def test_a_damaged_counter_gives_no_alert(proxy, bad):
    proxy["/stats"]["session"].update(requests=100, errors=bad)
    proxy["/cache-stats"].update(cache_hits=bad, cache_misses=bad)
    assert fired() == {}
    proxy["/stats"]["session"] = bad
    assert fired() == {}


@pytest.mark.parametrize(("wait", "expected"), [(60.0, {"provider_down": None}), (0.0, {})])
def test_a_provider_that_the_proxy_does_not_ask_any_more(proxy, wait, expected):
    """The refused requests are in no counter, so the error rate stays at 5 requests."""
    breakers = CircuitBreakerRegistry(CircuitBreakerConfig(recovery_timeout=wait))
    while breakers.get_state("anthropic").value == "closed":
        breakers.record_failure("anthropic")
    breakers.record_success("openai")
    proxy["/stats"]["session"]["errors"] = 5
    statuses = breakers.all_statuses()
    proxy["/health"]["circuit_breakers"] = {"any_open": True, "providers": statuses}
    # After the wait the breaker is still open, but the next request goes to the provider.
    proxy["/health"]["circuit_breakers"]["enabled"] = False  # It opens, but refuses nothing.
    assert fired() == {}
    proxy["/health"]["circuit_breakers"]["enabled"] = True
    assert (statuses["anthropic"]["state"], fired()) == ("open", expected)


@pytest.mark.parametrize("bad", [None, "many", [1], {"providers": 3}, {"providers": {"a": "open"}}])
def test_a_damaged_health_answer_gives_no_alert(proxy, bad):
    proxy["/health"]["circuit_breakers"] = bad
    assert fired() == {}


def test_an_old_flat_answer_still_works(proxy):
    proxy["/stats"] = {"requests": 100, "errors": 10}
    assert fired() == {"error_spike": 10.0}
    # The cooldown of 15 minutes.
    assert fired() == {}


def test_a_proxy_that_does_not_answer_is_the_only_alert(proxy, monkeypatch):
    def refuse(*_args, **_options):
        raise ConnectionRefusedError

    monkeypatch.setattr(urllib.request, "urlopen", refuse)
    assert fired() == {"proxy_down": None}
