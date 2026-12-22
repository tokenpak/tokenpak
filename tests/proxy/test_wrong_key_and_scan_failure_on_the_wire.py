# SPDX-License-Identifier: Apache-2.0
"""A key of another provider, and a request that could not be scanned, never leave the proxy.

A real proxy and a local upstream that counts each request. All provider addresses
point to that upstream, so a send to any provider is seen.
"""

from __future__ import annotations

import http.client
import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from tokenpak.proxy import server as proxy_server
from tokenpak.proxy.router import ProviderRouter

# Put together from parts, so that no secret scanner takes them for real keys.
GOOGLE = "AIza" + "A1b2C3d4E5" * 3 + "F6g7H"
GOOGLE_OAUTH = "ya29." + "example-not-real-" * 3
ANTHROPIC = "sk-ant-" + "api03-example-not-real-0000"
OPENAI = "sk-" + "proj-example-not-real-000000"

RESPONSES = ("/v1/responses", {"model": "gpt-5", "input": "hi"})
CHAT = (
    "/v1/chat/completions",
    {"model": "gpt-5", "messages": [{"role": "user", "content": "hi"}]},
)
MESSAGES = (
    "/v1/messages",
    {
        "model": "claude-sonnet-4-5",
        "max_tokens": 5,
        "messages": [{"role": "user", "content": "hi"}],
    },
)


@pytest.fixture
def proxy(tmp_path, monkeypatch):
    """Post to a real proxy: ``send(path, body, headers)``, and ``sent``, the upstream requests."""
    sent: list[dict[str, str]] = []

    class Upstream(BaseHTTPRequestHandler):
        def do_POST(self):
            self.rfile.read(int(self.headers.get("content-length", 0)))
            sent.append({name.lower(): value for name, value in self.headers.items()})
            answer = b"{}"
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(answer)))
            self.end_headers()
            self.wfile.write(answer)

        def log_message(self, *args):
            pass

    upstream = HTTPServer(("127.0.0.1", 0), Upstream)
    threading.Thread(target=upstream.serve_forever, daemon=True).start()
    address = f"http://127.0.0.1:{upstream.server_port}"
    monkeypatch.setenv("TOKENPAK_HOME", str(tmp_path / "tpk"))
    monkeypatch.setenv("TOKENPAK_SPEND_GUARD_ENABLED", "0")
    monkeypatch.delenv("TOKENPAK_PROXY_AUTH_TOKEN", raising=False)
    monkeypatch.setattr(proxy_server, "INTERCEPT_HOSTS", {"127.0.0.1"})
    server = proxy_server.ProxyServer(host="127.0.0.1", port=0, intercept_hosts={"127.0.0.1"})
    server.router = ProviderRouter(
        custom_urls=dict.fromkeys(("anthropic", "openai", "openai-codex", "google"), address)
    )
    server.start(blocking=False)

    def send(path, body, headers):
        connection = http.client.HTTPConnection("127.0.0.1", server.port, timeout=20)
        try:
            connection.request(
                "POST", path, json.dumps(body), {"Content-Type": "application/json", **headers}
            )
            answer = connection.getresponse()
            return answer.status, answer.read().decode()
        finally:
            connection.close()

    send.sent = sent
    try:
        yield send
    finally:
        server.stop()
        upstream.shutdown()
        upstream.server_close()


@pytest.mark.parametrize("stream", [False, True], ids=["whole", "stream"])
@pytest.mark.parametrize(
    "request_,headers",
    [
        pytest.param(RESPONSES, {"Authorization": f"Bearer {GOOGLE}"}, id="google-responses"),
        pytest.param(CHAT, {"Authorization": f"Bearer {GOOGLE}"}, id="google-chat"),
        pytest.param(MESSAGES, {"Authorization": f"Bearer {GOOGLE}"}, id="google-messages"),
        pytest.param(MESSAGES, {"x-api-key": GOOGLE}, id="google-messages-x-api-key"),
        pytest.param(
            RESPONSES, {"Authorization": f"Bearer {GOOGLE_OAUTH}"}, id="google-oauth-responses"
        ),
        pytest.param(RESPONSES, {"Authorization": f"Bearer {ANTHROPIC}"}, id="anthropic-responses"),
        pytest.param(CHAT, {"Authorization": f"Bearer {ANTHROPIC}"}, id="anthropic-chat"),
        pytest.param(MESSAGES, {"x-api-key": OPENAI}, id="openai-messages"),
    ],
)
def test_a_key_of_another_provider_is_refused_and_not_sent(proxy, request_, headers, stream):
    path, body = request_
    status, answer = proxy(path, {**body, "stream": stream}, headers)
    assert proxy.sent == []
    assert status == 400
    assert "mismatch" in answer
    assert not any(key in answer for key in (GOOGLE, GOOGLE_OAUTH, ANTHROPIC, OPENAI))


@pytest.mark.parametrize(
    "request_,headers",
    [
        pytest.param(CHAT, {"Authorization": f"Bearer {OPENAI}"}, id="openai"),
        pytest.param(MESSAGES, {"x-api-key": ANTHROPIC}, id="anthropic"),
    ],
)
def test_the_key_of_the_provider_is_sent_once(proxy, request_, headers):
    """The control: the local upstream sees what the proxy sends."""
    status, _ = proxy(*request_, headers)
    assert status == 200
    assert len(proxy.sent) == 1


def _broken(*args, **kwargs):
    raise RuntimeError("the scanner failed")


@pytest.mark.parametrize("mode", ["redact", "block"])
@pytest.mark.parametrize("part", ["__init__", "scan"])
@pytest.mark.parametrize(
    "request_,headers",
    [
        pytest.param(CHAT, {"Authorization": f"Bearer {OPENAI}"}, id="openai"),
        pytest.param(MESSAGES, {"x-api-key": ANTHROPIC}, id="anthropic-key"),
        pytest.param(
            MESSAGES,
            {"Authorization": "Bearer sk-ant-" + "oat01-example-not-real-0000"},
            id="anthropic-subscription",
        ),
    ],
)
def test_a_failed_scan_blocks_the_send(proxy, monkeypatch, request_, headers, part, mode):
    from tokenpak.security.dlp import DLPScanner

    monkeypatch.setenv("TOKENPAK_DLP_ENABLED", "1")
    monkeypatch.setenv("TOKENPAK_DLP_MODE", mode)
    monkeypatch.setattr(DLPScanner, part, _broken)
    if part == "scan":
        monkeypatch.setattr(DLPScanner, "_redact_request_text", _broken)
    status, answer = proxy(*request_, headers)
    assert proxy.sent == []
    assert status == 403
    assert json.loads(answer)["error"]["type"] == "dlp_scan_error"
