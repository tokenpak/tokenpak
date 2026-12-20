# SPDX-License-Identifier: Apache-2.0
"""`tokenpak debug on` makes a running proxy print one line for each request."""

from __future__ import annotations

import json
import urllib.request

import pytest

from tokenpak.core import config


def _ask(proxy):
    body = {
        "model": "claude-opus-5-5",
        "max_tokens": 5,
        "messages": [{"role": "user", "content": "a private question"}],
    }
    request = urllib.request.Request(
        f"http://127.0.0.1:{proxy.port}/v1/messages",
        json.dumps(body).encode(),
        {"x-api-key": "a-private-key", "content-type": "application/json"},
    )
    with urllib.request.urlopen(request, timeout=20) as answer:
        answer.read()


@pytest.mark.parametrize("word", ["", "\n"])
def test_the_switch_works_without_a_restart(recording_proxy, tmp_path, monkeypatch, capsys, word):
    monkeypatch.delenv("TOKENPAK_DEBUG", raising=False)
    monkeypatch.setenv("TOKENPAK_CONFIG", str(tmp_path / "config.yaml"))
    for enabled in (True, False):
        config.set_debug_enabled(enabled)
        _ask(recording_proxy)
        _ask(recording_proxy)
        lines = [x for x in capsys.readouterr().err.splitlines() if x.startswith("[DEBUG")]
        assert len(lines) == (2 if enabled else 0)
        for line in lines:
            assert "model=claude-opus-5-5" in line and "latency_ms=" in line
            assert "private" not in line
