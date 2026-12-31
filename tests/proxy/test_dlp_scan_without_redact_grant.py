# SPDX-License-Identifier: Apache-2.0
"""The first DLP scan does not depend on the right to redact.

``Transform.DLP_REDACT`` decides whether the proxy may rewrite a body. It does
not decide whether the body is scanned. A route plan that permits some
transforms but not ``DLP_REDACT`` must refuse a request with a secret in
``redact`` mode, and must not forward it.
"""

from __future__ import annotations

import dataclasses
import http.client
import json
import time
from typing import Any

import httpx
import pytest

from tokenpak.core.route_plan import Transform
from tokenpak.proxy import server as proxy_server
from tokenpak.proxy import tokenpak_guard
from tokenpak.proxy.server import ProxyServer
from tokenpak.security.dlp import DLPScanner

# Synthetic value, split so that static secret scanners do not match it.
_SECRET = "AKIA" + "IOSFODNN7EXAMPLE"
_ESCAPED_SECRET = "\\u0041" + _SECRET[1:]


@pytest.fixture
def bodies() -> list[bytes]:
    """Bodies that reached the provider."""
    return []


@pytest.fixture
def proxy(monkeypatch, tmp_path, recording_proxy, bodies):
    """A proxy whose provider is in memory: no route it selects can open a connection."""

    def answer(request: httpx.Request) -> httpx.Response:
        bodies.append(request.content)
        return httpx.Response(
            200,
            json={
                "id": "r1",
                "choices": [{"message": {"role": "assistant", "content": "ok"}}],
                "usage": {"prompt_tokens": 5, "completion_tokens": 1},
            },
        )

    recording_proxy.answer = answer
    monkeypatch.setenv("TOKENPAK_GUARD_ENABLED", "1")
    monkeypatch.setenv("TOKENPAK_GUARD_AUDIT_DB", str(tmp_path / "guard.db"))
    monkeypatch.setenv("TOKENPAK_REROUTE_ENABLED", "0")
    monkeypatch.setenv("TOKENPAK_DLP_ENABLED", "1")
    monkeypatch.setenv("TOKENPAK_DLP_MODE", "redact")
    return recording_proxy


@pytest.fixture
def scans(monkeypatch) -> list[str]:
    """Names of the request scans that ran, in order."""
    calls: list[str] = []
    for name in ("scan_request_text", "_redact_request_text"):
        original = getattr(DLPScanner, name)

        def spy(self, text, _name=name, _original=original):
            calls.append(_name)
            return _original(self, text)

        monkeypatch.setattr(DLPScanner, name, spy)
    return calls


@pytest.fixture
def admissions(monkeypatch) -> list[bytes]:
    calls: list[bytes] = []
    original = tokenpak_guard.admit_final

    def spy(ctx, body, *args, **kwargs):
        calls.append(body)
        return original(ctx, body, *args, **kwargs)

    monkeypatch.setattr(tokenpak_guard, "admit_final", spy)
    return calls


def _grant(monkeypatch, *transforms: Transform) -> None:
    """Make every route plan normalized with exactly these transforms."""
    original = proxy_server.build_route_plan
    monkeypatch.setattr(
        proxy_server,
        "build_route_plan",
        lambda **kwargs: dataclasses.replace(
            original(**kwargs), allowed_transforms=frozenset(transforms)
        ),
    )


def _post(proxy: ProxyServer, path: str, body: bytes) -> tuple[int, dict[str, Any]]:
    conn = http.client.HTTPConnection("127.0.0.1", proxy.port, timeout=15)
    try:
        headers = {
            "Content-Type": "application/json",
            "X-TokenPak-Session": "scan-session",
        }
        if path == "/v1/messages":
            headers["x-api-key"] = "synthetic-" + "key-value"
        else:
            headers["Authorization"] = "Bearer sk-" + "synthetic-key-value"
        conn.request("POST", path, body=body, headers=headers)
        response = conn.getresponse()
        return response.status, json.loads(response.read())
    finally:
        conn.close()


def _chat(text: str) -> bytes:
    return b'{"model": "gpt-4o", "messages": [{"role": "user", "content": "%s"}]}' % text.encode()


@pytest.mark.parametrize("secret", [_SECRET, _ESCAPED_SECRET], ids=["raw", "json-escaped"])
@pytest.mark.parametrize(
    ("path", "template"),
    [
        ("/v1/chat/completions", '{"model":"gpt-4o","messages":[{"role":"user","content":"%s"}]}'),
        ("/v1/responses", '{"model":"gpt-4o","input":"%s"}'),
        (
            "/v1/messages",
            '{"model":"claude-sonnet-4-6","max_tokens":8,'
            '"messages":[{"role":"user","content":[{"type":"text","text":"%s"}]}]}',
        ),
    ],
)
def test_redact_mode_refuses_a_secret_when_the_plan_may_not_redact(
    monkeypatch, bodies, admissions, proxy, path, template, secret
):
    _grant(monkeypatch, Transform.CAPSULE)
    status, answer = _post(proxy, path, (template % f"key={secret}").encode())
    assert bodies == []
    assert status == 403
    assert answer["error"]["type"] == "dlp_block"
    assert answer["error"]["rule_ids"]
    assert _SECRET not in json.dumps(answer)
    assert admissions == []


def test_a_byte_exact_route_keeps_its_own_error_type(monkeypatch, bodies, proxy):
    _grant(monkeypatch)
    status, answer = _post(proxy, "/v1/chat/completions", _chat(_SECRET))
    assert (status, bodies) == (403, [])
    assert answer["error"]["type"] == "dlp_block_byte_exact"


def test_every_grant_except_redact_still_refuses(monkeypatch, bodies, proxy):
    _grant(monkeypatch, *(set(Transform) - {Transform.DLP_REDACT}))
    status, _answer = _post(proxy, "/v1/chat/completions", _chat(_SECRET))
    assert (status, bodies) == (403, [])


def test_a_clean_body_is_scanned_once_and_forwarded_unchanged(
    monkeypatch, bodies, scans, admissions, proxy
):
    _grant(monkeypatch, Transform.CAPSULE)
    body = _chat("no secret here")
    status, _answer = _post(proxy, "/v1/chat/completions", body)
    assert status == 200
    assert bodies == [body]
    assert scans == ["scan_request_text"]
    assert admissions == [body]
    deadline = time.monotonic() + 5
    while (receipt := proxy.get_session_receipt("scan-session")) is None:
        assert time.monotonic() < deadline
        time.sleep(0.02)
    assert (Transform.DLP_REDACT, "disallowed_by_route_plan") in receipt.skipped_transforms
    assert receipt.applied_transforms == ()


def test_a_scan_error_without_the_right_to_redact_fails_closed(monkeypatch, bodies, proxy):
    _grant(monkeypatch, Transform.CAPSULE)

    def fail(self, text):
        raise RuntimeError("scanner failed")

    monkeypatch.setattr(DLPScanner, "scan_request_text", fail)
    status, answer = _post(proxy, "/v1/chat/completions", _chat("clean"))
    assert (status, bodies) == (403, [])
    assert answer["error"]["type"] == "dlp_scan_error"


def test_the_right_to_redact_still_redacts(bodies, scans, admissions, proxy):
    status, _answer = _post(proxy, "/v1/chat/completions", _chat(f"key={_SECRET}"))
    assert status == 200
    assert len(bodies) == 1
    assert _SECRET.encode() not in bodies[0]
    assert b"[REDACTED:" in bodies[0]
    # The redacted body is a changed body, so the final outbound scan runs too. Each one
    # ends with the look of ``block-keys``.
    assert scans == ["_redact_request_text", "scan_request_text"] * 2
    assert len(admissions) == 1


@pytest.mark.parametrize(("enabled", "mode"), [("1", "warn"), ("0", "redact")])
def test_warn_and_disabled_scans_still_forward(monkeypatch, bodies, proxy, enabled, mode):
    _grant(monkeypatch, Transform.CAPSULE)
    monkeypatch.setenv("TOKENPAK_DLP_ENABLED", enabled)
    monkeypatch.setenv("TOKENPAK_DLP_MODE", mode)
    body = _chat(_SECRET)
    status, _answer = _post(proxy, "/v1/chat/completions", body)
    assert (status, bodies) == (200, [body])


def test_the_final_scan_reads_only_the_texts_that_changed(monkeypatch, recording_proxy, caplog):
    monkeypatch.setenv("TOKENPAK_REROUTE_ENABLED", "0")
    monkeypatch.setenv("TOKENPAK_DLP_ENABLED", "1")
    monkeypatch.setenv("TOKENPAK_DLP_MODE", "warn")
    # A synthetic value, split so that static secret scanners do not match it.
    secret = "AKIA" + "IOSFODNN7EXAMPLE"
    before = {"role": "user", "content": "the same\ntext"}
    after = [before, {"role": "user", "content": f"added\n{secret}"}]
    changed = json.dumps({"model": "gpt-4o", "messages": after}).encode()
    recording_proxy.request_hook = lambda body, model, trace: (changed, 5, 5, 0)
    texts: list[str] = []
    kept: list[set[str]] = []
    scan, scan_request = DLPScanner.scan, proxy_server._dlp_scan

    def spy(body, clean, **kwargs):
        kept.append(clean)
        return scan_request(body, clean, **kwargs)

    monkeypatch.setattr(proxy_server, "_dlp_scan", spy)
    monkeypatch.setattr(
        DLPScanner, "scan", lambda self, text: texts.append(text) or scan(self, text)
    )

    for _ in range(2):
        kept.clear()
        texts.clear()
        response = recording_proxy.send(
            "POST",
            "https://api.openai.com/v1/chat/completions",
            {"model": "gpt-4o", "messages": [before]},
            {"Authorization": "Bearer sk-" + "synthetic"},
        )
        assert response.status == 200
        assert recording_proxy.received[-1].content == changed
        assert texts.count("the same\ntext") == 1
        assert texts.count(f"added\n{secret}") == 1
        # One set for both scans of the request, and empty when it goes out.
        assert len(kept) == 2 and kept[0] is kept[1] and kept[0] == set()
