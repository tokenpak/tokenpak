# SPDX-License-Identifier: Apache-2.0
"""A request through a real proxy is in its ``GET /metrics``."""

from __future__ import annotations

import httpx

BODY = {"model": "claude-opus-5-5", "max_tokens": 5, "messages": [{"role": "user", "content": "x"}]}


def test_metrics_of_a_real_request(recording_proxy, tmp_path):
    usage = {"input_tokens": 12, "output_tokens": 3, "cache_read_input_tokens": 5_000}
    recording_proxy.answer = lambda request: httpx.Response(
        200, json={"type": "message", "model": BODY["model"], "content": [], "usage": usage}
    )
    for _ in range(2):
        assert recording_proxy.send("POST", "/v1/messages", BODY, {"x-api-key": "k"}).status == 200
    assert recording_proxy.monitor.flush(timeout=5)

    answer = recording_proxy.send("GET", "/metrics")
    lines = answer.body.decode().splitlines()
    labels = 'provider="anthropic",model="claude-opus-5-5"'
    assert answer.status == 200
    assert f"tokenpak_requests_total{{{labels}}} 2" in lines
    assert 'tokenpak_tokens_saved_total{provider="anthropic"} 0' in lines
    assert 'tokenpak_proxy_latency_ms_count{provider="anthropic"} 2' in lines
    assert 'tokenpak_proxy_latency_ms_bucket{provider="anthropic",le="+Inf"} 2' in lines
    assert not list(tmp_path.rglob("telemetry.db"))
