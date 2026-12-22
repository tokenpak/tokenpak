# SPDX-License-Identifier: Apache-2.0
"""A failed DLP scan does not write request text to the log.

An exception from the scanner can quote the text that it read. The log names
the exception class only.
"""

from __future__ import annotations

import dataclasses
import logging

import httpx
import pytest

from tokenpak.core.route_plan import Transform
from tokenpak.proxy import server as proxy_server
from tokenpak.security.dlp import DLPScanner

# A synthetic value, split so that static secret scanners do not match it.
_SECRET = "AKIA" + "IOSFODNN7EXAMPLE"
_BODY = {"model": "gpt-4o", "messages": [{"role": "user", "content": "clean"}]}
_CHANGED = {"model": "gpt-4o", "messages": [{"role": "user", "content": f"key={_SECRET}"}]}


@pytest.mark.parametrize("may_redact", [True, False])
@pytest.mark.parametrize("mode", ["block", "redact", "warn"])
@pytest.mark.parametrize("stage", ["first", "after-transform"])
def test_a_scan_error_is_logged_without_the_request_text(
    monkeypatch, recording_proxy, caplog, stage, mode, may_redact
):
    if not may_redact:
        original_plan = proxy_server.build_route_plan
        monkeypatch.setattr(
            proxy_server,
            "build_route_plan",
            lambda **kwargs: dataclasses.replace(
                original_plan(**kwargs), allowed_transforms=frozenset({Transform.CAPSULE})
            ),
        )
    changed = httpx.Request("POST", "http://127.0.0.1", json=_CHANGED).content
    if stage == "after-transform":
        recording_proxy.request_hook = lambda body, model, trace: (changed, 5, 5, 0)
    for name in ("scan_request_text", "_redact_request_text"):
        original = getattr(DLPScanner, name)

        def scan(self, text, _original=original):
            if _SECRET in text:
                raise RuntimeError("cannot read " + text)
            return _original(self, text)

        monkeypatch.setattr(DLPScanner, name, scan)
    monkeypatch.setenv("TOKENPAK_REROUTE_ENABLED", "0")
    monkeypatch.setenv("TOKENPAK_DLP_ENABLED", "1")
    monkeypatch.setenv("TOKENPAK_DLP_MODE", mode)
    with caplog.at_level(logging.DEBUG, logger="tokenpak.proxy.server"):
        response = recording_proxy.send(
            "POST",
            "https://api.openai.com/v1/chat/completions",
            _CHANGED if stage == "first" else _BODY,
            {"Authorization": "Bearer sk-" + "synthetic"},
        )
    assert response.status == (200 if mode == "warn" else 403)
    assert len(recording_proxy.received) == (1 if mode == "warn" else 0)
    assert _SECRET.encode() not in response.body
    assert _SECRET not in caplog.text
    if mode != "warn":
        assert "RuntimeError" in caplog.text
