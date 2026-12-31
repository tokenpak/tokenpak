"""Loopback checks for the proxy audit fixes TPK-001, TPK-003, TPK-009, TPK-012 and TPK-022.

Each proxy test starts a real in-process ``ProxyServer`` on loopback in front
of a recording sink. Nothing leaves the machine: forward-proxy and CONNECT
targets outside the allowlist are refused before any connection is opened,
and the tunnel itself is replaced by a recorder.
"""

from __future__ import annotations

import base64
import http.client
import json
import os
import random
import re
import socket
import sqlite3
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from http.server import BaseHTTPRequestHandler, HTTPServer
from typing import Iterator

import pytest

from tokenpak.core import _machine_name

pytestmark = pytest.mark.timeout(240)

_POLICY_ENV = (
    "TOKENPAK_FORWARD_PROXY_ALLOW_HOSTS",
    "TOKENPAK_ALLOWED_HOSTS",
    "TOKENPAK_CLAUDE_CODE_BACKEND",
    "TOKENPAK_PROXY_AUTH_TOKEN",
    "TOKENPAK_CREDS_ROUTER_ENABLED",
    "TOKENPAK_DLP_MODE",
    "TOKENPAK_DLP_PII_EMAIL",
)


# ---------------------------------------------------------------------------
# Recording sink and proxy
# ---------------------------------------------------------------------------


class _SinkHandler(BaseHTTPRequestHandler):
    def log_message(self, fmt: str, *args: object) -> None:
        pass

    def _record(self) -> None:
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length) if length else b""
        self.server.requests.append(  # type: ignore[attr-defined]
            (self.command, self.path, {k.lower(): v for k, v in self.headers.items()}, body)
        )
        payload = json.dumps(
            {
                "id": "msg_sink",
                "type": "message",
                "role": "assistant",
                "model": "claude-sonnet-4-6",
                "content": [{"type": "text", "text": "ok"}],
                "stop_reason": "end_turn",
                "usage": {"input_tokens": 1, "output_tokens": 1},
            }
        ).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    do_GET = do_POST = do_PUT = _record


@pytest.fixture
def sink() -> Iterator[HTTPServer]:
    server = HTTPServer(("127.0.0.1", 0), _SinkHandler)
    server.requests = []  # type: ignore[attr-defined]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


@contextmanager
def _running_proxy(
    tmp_path, monkeypatch, sink, *, dlp_mode: str | None = None, log_sink: bool = False
):
    """Yield ``(port, proxy)`` for a loopback proxy whose Anthropic route is *sink*.

    With *log_sink*, the sink is handled like a provider host, so DLP and the
    cache invalidator run on requests routed to it. That also lets absolute
    URLs reach the sink, so the forward-proxy tests leave it off.
    """
    from tokenpak.proxy import cache_invalidator, circuit_breaker, degradation, router
    from tokenpak.proxy import config as proxy_config
    from tokenpak.proxy import server as server_module
    from tokenpak.proxy.monitor import Monitor

    for name in _POLICY_ENV:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(degradation, "_tracker", degradation.DegradationTracker())
    monkeypatch.setattr(circuit_breaker, "_registry", circuit_breaker.CircuitBreakerRegistry())
    monkeypatch.setattr(
        circuit_breaker, "_rl_registry", circuit_breaker.RateLimitCircuitBreakerRegistry()
    )
    db = tmp_path / "monitor.db"
    Monitor(str(db))
    monkeypatch.setenv("TOKENPAK_DB", str(db))
    monkeypatch.setitem(vars(proxy_config), "MONITOR_DB", str(db))
    monkeypatch.setenv("TOKENPAK_CAPSULE_BUILDER", "0")
    monkeypatch.setenv("TOKENPAK_SPEND_GUARD_ENABLED", "0")
    if dlp_mode is None:
        monkeypatch.setenv("TOKENPAK_DLP_ENABLED", "0")
    else:
        monkeypatch.setenv("TOKENPAK_DLP_ENABLED", "1")
        monkeypatch.setenv("TOKENPAK_DLP_MODE", dlp_mode)
    monkeypatch.setitem(router.PROVIDER_URLS, "anthropic", f"http://127.0.0.1:{sink.server_port}")
    monkeypatch.setattr(cache_invalidator, "_SESSION_CACHE", None)
    http_server_type = server_module._ThreadedHTTPServer
    monkeypatch.setattr(
        server_module,
        "_ThreadedHTTPServer",
        lambda address, handler: http_server_type((address[0], 0), handler),
    )
    proxy = server_module.ProxyServer(host="127.0.0.1", port=0)
    if log_sink:
        proxy._intercept_hosts = set(router.INTERCEPT_HOSTS) | {"127.0.0.1"}
    proxy.start(blocking=False)
    try:
        assert proxy._server is not None
        yield int(proxy._server.server_address[1]), proxy
    finally:
        proxy.stop()


# A model request routed to the sink. The key is a placeholder the sink ignores.
_MODEL_HEADERS = {
    "Content-Type": "application/json",
    "x-api-key": "test-key",
    "anthropic-version": "2023-06-01",
}


def _request(
    port: int,
    method: str,
    target: str,
    *,
    body: bytes | None = None,
    headers: dict[str, str] | None = None,
) -> tuple[int, dict[str, str], bytes]:
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=60)
    try:
        conn.request(method, target, body=body, headers=headers or {})
        response = conn.getresponse()
        return (
            response.status,
            {k.lower(): v for k, v in response.getheaders()},
            response.read(),
        )
    finally:
        conn.close()


def _raw(port: int, head: bytes) -> bytes:
    """Send raw request bytes and return the status line."""
    with socket.create_connection(("127.0.0.1", port), timeout=60) as conn:
        conn.sendall(head)
        data = b""
        while b"\r\n" not in data:
            chunk = conn.recv(4096)
            if not chunk:
                break
            data += chunk
    return data.split(b"\r\n", 1)[0]


def _status(line: bytes) -> int:
    return int(line.split()[1])


def _error_type(raw: bytes) -> str:
    return json.loads(raw)["error"]["type"]


def _messages_body(**extra: object) -> bytes:
    request: dict[str, object] = {
        "model": "claude-sonnet-4-6",
        "max_tokens": 16,
        "messages": [{"role": "user", "content": "hello"}],
    }
    request.update(extra)
    return json.dumps(request).encode()


# ---------------------------------------------------------------------------
# TPK-001: forward-proxy targets and credential injection
# ---------------------------------------------------------------------------


@pytest.fixture
def codex_loader(monkeypatch):
    from tokenpak.proxy import server as server_module

    calls: list[int] = []

    def load() -> tuple[str, str]:
        calls.append(1)
        return "codex-access-token", "account-123"

    monkeypatch.setattr(server_module, "_load_codex_credentials", load)
    return calls


@pytest.mark.parametrize(
    "path",
    [
        "/chatgpt.com/backend-api/codex/responses",
        "/chatgpt.com/backend-api",
        "/v1/responses?host=chatgpt.com",
    ],
)
def test_forward_to_an_unlisted_loopback_sink_is_refused_before_credentials(
    tmp_path, monkeypatch, sink, codex_loader, path
):
    with _running_proxy(tmp_path, monkeypatch, sink) as (port, _):
        status, _, raw = _request(
            port,
            "POST",
            f"http://127.0.0.1:{sink.server_port}{path}",
            body=json.dumps({"model": "gpt-5-codex", "input": "hi"}).encode(),
            headers={"Content-Type": "application/json", "OpenAI-Beta": "responses=experimental"},
        )
    assert status == 403
    assert _error_type(raw) == "forward_target_not_allowed"
    assert sink.requests == []
    assert codex_loader == []


def test_an_allowlisted_plain_http_sink_never_receives_codex_or_router_credentials(
    tmp_path, monkeypatch, sink, codex_loader
):
    """Even a sink the operator allowlists gets no Codex token: it is not HTTPS chatgpt.com."""
    from tokenpak.proxy import server as server_module

    router_calls: list[str] = []
    monkeypatch.setattr(
        server_module,
        "_creds_router_inject",
        lambda headers, url, *a, **k: router_calls.append(url) or False,
    )
    with _running_proxy(tmp_path, monkeypatch, sink) as (port, _):
        monkeypatch.setenv("TOKENPAK_FORWARD_PROXY_ALLOW_HOSTS", "127.0.0.1")
        monkeypatch.setenv("TOKENPAK_CREDS_ROUTER_ENABLED", "1")
        status, _, _ = _request(
            port,
            "POST",
            f"http://127.0.0.1:{sink.server_port}/chatgpt.com/backend-api/codex/responses",
            body=json.dumps({"model": "gpt-5-codex", "input": "hi"}).encode(),
            headers={"Content-Type": "application/json", "OpenAI-Beta": "responses=experimental"},
        )
    assert status == 200
    assert len(sink.requests) == 1
    headers = sink.requests[0][2]
    assert "authorization" not in headers
    assert "chatgpt-account-id" not in headers
    assert codex_loader == []
    assert router_calls == []


@pytest.mark.parametrize(
    "target",
    [
        "169.254.169.254:80",
        "169.254.169.254:443",
        "[::ffff:169.254.169.254]:80",
        "[fd00:ec2::254]:80",
        "metadata.google.internal:80",
        "100.100.100.200:80",
        "127.0.0.1:22",
        "localhost:6379",
        "10.0.0.1:443",
        "192.168.1.1:443",
        "[::1]:443",
        "api.anthropic.com.example.net:443",
        "chatgpt.com.example.net:443",
        # A provider host on a port other than 80 or 443.
        "api.anthropic.com:22",
        "chatgpt.com:8443",
        # Other spellings of metadata and link-local addresses.
        "2852039166:80",
        "0xa9fea9fe:80",
        "0251.0376.0251.0376:80",
        "[64:ff9b::a9fe:a9fe]:80",
        "[2002:a9fe:a9fe::1]:80",
        "[fd00:ec2:0:0::254]:80",
        "[fe80::1]:80",
        "169.254.1.1:80",
        "instance-data:80",
        "metadata.goog:80",
    ],
)
def test_connect_to_a_metadata_private_or_look_alike_target_is_refused(
    tmp_path, monkeypatch, sink, target
):
    from tokenpak.proxy import server as server_module

    tunnels: list[tuple[str, int]] = []
    monkeypatch.setattr(
        server_module._ProxyHandler, "_tunnel", lambda self, h, p: tunnels.append((h, p))
    )
    with _running_proxy(tmp_path, monkeypatch, sink) as (port, _):
        line = _raw(port, f"CONNECT {target} HTTP/1.1\r\nHost: {target}\r\n\r\n".encode())
    assert _status(line) == 403
    assert tunnels == []


def test_metadata_connect_stays_refused_when_the_operator_allowlists_it(
    tmp_path, monkeypatch, sink
):
    from tokenpak.proxy import server as server_module

    tunnels: list[tuple[str, int]] = []
    monkeypatch.setattr(
        server_module._ProxyHandler, "_tunnel", lambda self, h, p: tunnels.append((h, p))
    )
    with _running_proxy(tmp_path, monkeypatch, sink) as (port, _):
        listed = (
            "169.254.169.254",
            "metadata.google.internal",
            "2852039166",
            "fd00:ec2:0:0::254",
            "64:ff9b::a9fe:a9fe",
            "instance-data",
            "169.254.1.1",
            "fe80::1",
        )
        monkeypatch.setenv("TOKENPAK_FORWARD_PROXY_ALLOW_HOSTS", " ".join(listed))
        for host in listed:
            target = f"[{host}]:80" if ":" in host else f"{host}:80"
            line = _raw(port, f"CONNECT {target} HTTP/1.1\r\nHost: {target}\r\n\r\n".encode())
            assert _status(line) == 403
    assert tunnels == []


@pytest.mark.parametrize(
    "target",
    ["api.anthropic.com:0", "api.anthropic.com:99999", "user@api.anthropic.com:443", ":443"],
)
def test_connect_with_an_invalid_target_is_a_client_error(tmp_path, monkeypatch, sink, target):
    from tokenpak.proxy import server as server_module

    tunnels: list[tuple[str, int]] = []
    monkeypatch.setattr(
        server_module._ProxyHandler, "_tunnel", lambda self, h, p: tunnels.append((h, p))
    )
    with _running_proxy(tmp_path, monkeypatch, sink) as (port, _):
        line = _raw(port, f"CONNECT {target} HTTP/1.1\r\nHost: x\r\n\r\n".encode())
    assert 400 <= _status(line) < 500
    assert tunnels == []


def test_connect_to_a_provider_host_reaches_the_tunnel(tmp_path, monkeypatch, sink):
    from tokenpak.proxy import server as server_module

    tunnels: list[tuple[str, int]] = []

    def tunnel(self, host, port):
        tunnels.append((host, port))
        self.send_response(200, "Connection Established")
        self.end_headers()

    monkeypatch.setattr(server_module._ProxyHandler, "_tunnel", tunnel)
    with _running_proxy(tmp_path, monkeypatch, sink) as (port, _):
        line = _raw(port, b"CONNECT api.anthropic.com:443 HTTP/1.1\r\nHost: x\r\n\r\n")
        line2 = _raw(port, b"CONNECT API.Anthropic.COM.:443 HTTP/1.1\r\nHost: x\r\n\r\n")
    assert _status(line) == 200 and _status(line2) == 200
    assert tunnels == [("api.anthropic.com", 443), ("api.anthropic.com", 443)]


@pytest.mark.parametrize(
    ("host", "allowed"),
    [
        ("api.anthropic.com", True),
        ("API.ANTHROPIC.COM.", True),
        ("eu.api.anthropic.com", True),
        ("chatgpt.com", True),
        ("api.x.ai", True),
        ("api.anthropic.com.example.net", False),
        ("evilanthropic.com", False),
        ("chatgpt.com.example.net", False),
        ("127.0.0.1", False),
        ("localhost", False),
        ("0.0.0.0", False),
        ("10.1.2.3", False),
        ("172.16.0.1", False),
        ("192.168.0.1", False),
        ("169.254.169.254", False),
        ("::1", False),
        ("::ffff:169.254.169.254", False),
        ("fe80::1", False),
        ("metadata.google.internal", False),
        ("", False),
        (None, False),
        (443, False),
        (["api.anthropic.com"], False),
        pytest.param("\ud800.anthropic.com", False, id="surrogate-label"),
        pytest.param("api.anthropic.com\ud800", False, id="surrogate-suffix"),
    ],
)
def test_forward_target_policy(host, allowed, monkeypatch):
    from tokenpak.proxy.server import _forward_target_allowed

    monkeypatch.delenv("TOKENPAK_FORWARD_PROXY_ALLOW_HOSTS", raising=False)
    assert _forward_target_allowed(host) is allowed


@pytest.mark.parametrize(
    ("host", "port", "allowed"),
    [
        ("api.anthropic.com", 443, True),
        ("api.anthropic.com", 80, True),
        ("api.anthropic.com", 22, False),
        ("api.anthropic.com", 8443, False),
        ("eu.api.anthropic.com", 443, True),
        ("eu.api.anthropic.com", 6379, False),
        ("api.x.ai", 443, True),
        ("api.x.ai", 80, False),
        ("api.anthropic.com", 0, False),
        ("api.anthropic.com", 65536, False),
        ("api.anthropic.com", -1, False),
        ("api.anthropic.com", True, False),
        ("api.anthropic.com", 443.0, False),
        ("api.anthropic.com", "443", False),
        ("api.anthropic.com", None, False),
        ("api.anthropic.com", 10**400, False),
    ],
)
def test_forward_target_policy_checks_the_port(host, port, allowed, monkeypatch):
    from tokenpak.proxy.server import _forward_target_allowed

    monkeypatch.delenv("TOKENPAK_FORWARD_PROXY_ALLOW_HOSTS", raising=False)
    assert _forward_target_allowed(host, None, port) is allowed


def test_forward_allowlist_env_and_custom_providers(monkeypatch):
    from tokenpak.proxy import config as proxy_config
    from tokenpak.proxy import server as server_module
    from tokenpak.proxy.server import _forward_target_allowed

    monkeypatch.setenv(
        "TOKENPAK_FORWARD_PROXY_ALLOW_HOSTS",
        "llm.internal, .corp.example 127.0.0.1 10.0.0.7:8000 10.0.0.8:abc a@b:c",
    )
    assert _forward_target_allowed("llm.internal")
    assert _forward_target_allowed("llm.internal", None, 6379)  # a bare host allows any port
    assert not _forward_target_allowed("x.llm.internal")
    assert _forward_target_allowed("a.corp.example")
    assert not _forward_target_allowed("a.corp.example", None, 22)
    assert not _forward_target_allowed("corp.example.net")
    assert _forward_target_allowed("127.0.0.1")
    assert not _forward_target_allowed("127.0.0.2")
    assert _forward_target_allowed("10.0.0.7", None, 8000)
    assert not _forward_target_allowed("10.0.0.7", None, 8001)
    assert not _forward_target_allowed("10.0.0.8", None, 80)  # invalid entry is ignored
    assert not _forward_target_allowed("169.254.169.254")

    class _Provider:
        hostname = "api.deepseek.com"
        effective_port = 443

    class _LocalProvider:
        hostname = "localhost"
        effective_port = 8000

    class _BadPort:
        hostname = "bad.example"
        effective_port = True

    monkeypatch.delenv("TOKENPAK_FORWARD_PROXY_ALLOW_HOSTS")
    monkeypatch.setattr(
        proxy_config,
        "REGISTERED_CUSTOM_PROVIDERS",
        [_Provider(), _LocalProvider(), _BadPort()],
    )
    assert _forward_target_allowed("api.deepseek.com")
    assert not _forward_target_allowed("api.deepseek.com", None, 80)
    assert not _forward_target_allowed("x.api.deepseek.com")
    # A custom provider on loopback opens only its own port.
    assert _forward_target_allowed("localhost", None, 8000)
    assert not _forward_target_allowed("localhost", None, 6379)
    assert not _forward_target_allowed("127.0.0.1", None, 8000)
    assert not _forward_target_allowed("bad.example", None, 443)
    # Configuration also adds custom provider hosts to INTERCEPT_HOSTS; that
    # must not widen them past their own port.
    monkeypatch.setattr(
        server_module, "INTERCEPT_HOSTS", set(server_module.INTERCEPT_HOSTS) | {"localhost"}
    )
    assert _forward_target_allowed("localhost", None, 8000)
    assert not _forward_target_allowed("localhost", None, 6379)


@pytest.mark.parametrize(
    ("added", "host", "port", "allowed"),
    [
        # An embedder or test that adds a host on purpose may use any port.
        pytest.param("127.0.0.1", "127.0.0.1", 47697, True, id="added-loopback"),
        pytest.param("llm.internal", "llm.internal", 8000, True, id="added-name"),
        pytest.param("127.0.0.1", "127.0.0.2", 47697, False, id="other-loopback"),
        # Built-in provider domains stay on the standard ports.
        pytest.param("api.anthropic.com", "api.anthropic.com", 22, False, id="provider-22"),
        pytest.param("eu.api.openai.com", "eu.api.openai.com", 8443, False, id="provider-sub"),
        pytest.param("eu.api.openai.com", "eu.api.openai.com", 443, True, id="provider-443"),
        # Metadata and link-local are refused even when added.
        pytest.param("169.254.169.254", "169.254.169.254", 80, False, id="metadata"),
        pytest.param("metadata.google.internal", "metadata.google.internal", 80, False, id="gce"),
        pytest.param("fe80::1", "fe80::1", 80, False, id="link-local"),
        pytest.param("\ud800", "\ud800", 80, False, id="surrogate"),
        pytest.param(7, "7", 80, False, id="non-text-entry"),
    ],
)
def test_added_intercept_hosts_follow_the_port_rules(monkeypatch, added, host, port, allowed):
    from tokenpak.proxy import server as server_module

    monkeypatch.delenv("TOKENPAK_FORWARD_PROXY_ALLOW_HOSTS", raising=False)
    # Through the module set that embedders patch ...
    monkeypatch.setattr(
        server_module, "INTERCEPT_HOSTS", set(server_module.INTERCEPT_HOSTS) | {added}
    )
    assert server_module._forward_target_allowed(host, None, port) is allowed
    # ... and through the server's own intercept_hosts argument.
    monkeypatch.setattr(server_module, "INTERCEPT_HOSTS", set())
    assert server_module._forward_target_allowed(host, {added}, port) is allowed


def test_forward_to_a_provider_on_another_port_is_refused(tmp_path, monkeypatch, sink):
    with _running_proxy(tmp_path, monkeypatch, sink) as (port, _):
        statuses = [
            _request(port, "POST", url, body=b"{}", headers={"Content-Type": "application/json"})
            for url in (
                "http://api.anthropic.com:22/v1/messages",
                "https://chatgpt.com:8443/backend-api",
                "http://api.anthropic.com:0/v1/messages",
                "http://2852039166/latest/meta-data/",
            )
        ]
    assert [status for status, _, _ in statuses] == [403, 403, 403, 403]
    assert all(_error_type(raw) == "forward_target_not_allowed" for _, _, raw in statuses)
    assert sink.requests == []


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("https://chatgpt.com/backend-api/codex/responses", True),
        ("https://CHATGPT.COM./backend-api", True),
        ("https://api.openai.com/v1/responses", True),
        ("http://chatgpt.com/backend-api", False),
        ("http://127.0.0.1:9/chatgpt.com/backend-api", False),
        ("https://chatgpt.com.example.net/backend-api", False),
        ("https://evil.example/?next=https://chatgpt.com", False),
        ("https://chatgpt.com@evil.example/", False),
        ("https://[::1]/chatgpt.com", False),
        ("https://[bad/", False),
        ("", False),
        (None, False),
        (b"https://chatgpt.com/", False),
    ],
)
def test_codex_credentials_only_go_to_https_openai_hosts(url, expected):
    from tokenpak.proxy.server import _is_codex_credential_target

    assert _is_codex_credential_target(url) is expected


@pytest.mark.parametrize(
    ("url", "provider"),
    [
        ("https://api.anthropic.com/v1/messages", "anthropic"),
        ("https://API.Anthropic.com./v1/messages", "anthropic"),
        ("https://chatgpt.com/backend-api", "openai"),
        ("https://api.openai.com/v1", "openai"),
        ("https://generativelanguage.googleapis.com/v1", "google"),
        ("http://127.0.0.1:9/chatgpt.com/backend-api", "127.0.0.1"),
        ("https://chatgpt.com.example.net/x", "chatgpt.com.example.net"),
        ("https://evil.example/?u=api.anthropic.com", "evil.example"),
        ("https://api.anthropic.com@evil.example/", "evil.example"),
        ("http://ollama.local:11434/api", "ollama"),
        ("http://generativelanguage.internal/v1", "google"),
        ("not a url", "unknown"),
        ("", "unknown"),
        ("https://[bad/", "unknown"),
        (None, "unknown"),
        (42, "unknown"),
        pytest.param("https://\ud800/", "unknown", id="surrogate-host"),
        # The configured Ollama upstream is matched by host and port.
        ("http://localhost:11434/api/generate", "ollama"),
        ("http://LOCALHOST.:11434/api/chat", "ollama"),
        ("http://localhost:9/api/generate?ollama=1", "localhost"),
        ("http://127.0.0.1:9/ollama/api/generate", "127.0.0.1"),
        ("http://localhost:99999/", "localhost"),
        ("http://localhost/", "localhost"),
    ],
)
def test_provider_from_url_reads_only_the_hostname(url, provider):
    from tokenpak.proxy.circuit_breaker import provider_from_url

    assert provider_from_url(url) == provider


@pytest.mark.parametrize(
    ("url", "provider"),
    [
        ("https://api.anthropic.com/v1/messages", "anthropic"),
        ("https://API.OPENAI.COM./v1", "openai"),
        ("https://generativelanguage.googleapis.com/v1", "google"),
        ("https://evil.example/?u=openai.com", ""),
        ("http://127.0.0.1:9/api.anthropic.com/v1", ""),
        ("https://anthropic.com.example.net/", ""),
        ("https://[bad/", ""),
        ("", ""),
        (None, ""),
        (42, ""),
        pytest.param("https://\ud800/", "", id="surrogate-host"),
    ],
)
def test_circuit_provider_reads_only_the_hostname(url, provider):
    from tokenpak.proxy.circuit_breaker import _provider_for_url

    assert _provider_for_url(url) == provider


# ---------------------------------------------------------------------------
# TPK-001: Host header on local endpoints, and no wildcard CORS
# ---------------------------------------------------------------------------


def test_local_endpoints_accept_local_host_names_and_refuse_others(tmp_path, monkeypatch, sink):
    with _running_proxy(tmp_path, monkeypatch, sink) as (port, _):
        accepted = [
            _request(port, "GET", "/health", headers={"Host": host})
            for host in (f"127.0.0.1:{port}", f"localhost:{port}", "LOCALHOST", "[::1]:1")
        ]
        refused = [
            _request(port, "GET", "/health", headers={"Host": host})
            for host in ("rebind.example", f"rebind.example:{port}", "localhost.example", "a b")
        ]
        empty = _status(_raw(port, b"GET /health HTTP/1.1\r\nHost: \r\n\r\n"))
        twice = _status(
            _raw(port, b"GET /health HTTP/1.1\r\nHost: 127.0.0.1\r\nHost: rebind.example\r\n\r\n")
        )
        encoded = _status(_raw(port, b"GET /health HTTP/1.1\r\nHost: \xed\xa0\x80\r\n\r\n"))
        monkeypatch.setenv("TOKENPAK_ALLOWED_HOSTS", "proxy.internal .lan.example")
        listed = [
            _request(port, "GET", "/health", headers={"Host": host})[0]
            for host in ("proxy.internal", "box.lan.example:8766")
        ]
    assert [status for status, _, _ in accepted] == [200, 200, 200, 200]
    assert [status for status, _, _ in refused] == [403, 403, 403, 403]
    assert all(_error_type(raw) == "host_not_allowed" for _, _, raw in refused)
    assert (empty, twice, encoded) == (403, 403, 403)
    assert listed == [200, 200]
    for _, headers, _ in accepted + refused:
        assert "access-control-allow-origin" not in headers


def test_the_proxy_asks_for_its_name_only_when_a_request_needs_it(tmp_path, monkeypatch, sink):
    """Neither the start nor a ``Host`` that is known without it asks the resolver.

    Another name asks once per process, also when the lookup fails.
    """
    from tokenpak.proxy import server as server_module

    calls: list[str] = []

    def refuse(name):
        def lookup(*_args):
            calls.append(name)
            raise OSError(f"{name} failed")

        return lookup

    names = _machine_name._MachineNames()
    monkeypatch.setattr(_machine_name, "_names", names)
    monkeypatch.setattr(server_module.socket, "getfqdn", refuse("getfqdn"))
    monkeypatch.setattr(server_module.socket, "gethostbyaddr", refuse("gethostbyaddr"))
    with _running_proxy(tmp_path, monkeypatch, sink) as (port, _):
        monkeypatch.setattr(server_module.socket, "gethostname", refuse("gethostname"))
        local = [
            _request(port, "GET", "/health", headers={"Host": host})[0]
            for host in ("localhost", f"127.0.0.1:{port}", "app.localhost", "api.anthropic.com")
        ]
        assert calls == [] and names._deadline is None
        other = [
            _request(port, "GET", "/health", headers={"Host": "rebind.example"})[0]
            for _ in range(4)
        ]
    assert local == [200, 200, 200, 200]
    assert other == [403, 403, 403, 403]
    assert calls == ["gethostname", "getfqdn"]


def test_a_request_waits_a_short_time_for_the_name_of_this_machine(tmp_path, monkeypatch, sink):
    """The lookup took 35 seconds on a Mac without name resolution."""
    from tokenpak.proxy import server as server_module

    answer, asked = threading.Event(), []

    def slow(*_args):
        asked.append(1)
        answer.wait(30)
        return "build-box.corp.example"

    monkeypatch.setattr(server_module.socket, "gethostname", lambda: "Build-Box")
    monkeypatch.setattr(server_module.socket, "getfqdn", slow)
    names = _machine_name._MachineNames()
    assert names._MAX_WAIT_SECONDS <= 2
    monkeypatch.setattr(_machine_name, "_names", names)

    def status(host):
        return _request(port, "GET", "/health", headers={"Host": host})[0]

    try:
        with _running_proxy(tmp_path, monkeypatch, sink) as (port, _):
            assert [status(host) for host in ("build-box", "localhost")] == [200, 200]
            assert asked == []
            started = time.monotonic()
            with ThreadPoolExecutor(1) as pool:
                # Its own full name waits as long as the resolver needs.
                own = pool.submit(status, "build-box.corp.example")
                assert [status(host) for host in ("rebind.example", "box.example") * 5] == [
                    403
                ] * 10
                # All other requests together wait once.
                assert 1 < time.monotonic() - started < 10
                assert not own.done()
                answer.set()
                assert own.result(10) == 200
            hosts = ("rebind.example", "build-box.corp.example", "build-box.example") * 3
            assert [status(host) for host in hosts] == [403, 200, 403] * 3
    finally:
        answer.set()
    assert asked == [1]


def test_the_request_that_asks_gets_a_quick_answer(tmp_path, monkeypatch, sink):
    from tokenpak.proxy import server as server_module

    def quick(*_args):
        time.sleep(0.2)
        return "build-box.corp.example"

    monkeypatch.setattr(server_module.socket, "getfqdn", quick)
    monkeypatch.setattr(_machine_name, "_names", _machine_name._MachineNames())
    with _running_proxy(tmp_path, monkeypatch, sink) as (port, _):
        assert [
            _request(port, "GET", "/health", headers={"Host": host})[0]
            for host in ("build-box.corp.example", "rebind.example")
        ] == [200, 403]


def test_bind_host_and_machine_names_are_local(monkeypatch):
    from tokenpak.proxy import server as server_module

    monkeypatch.delenv("TOKENPAK_ALLOWED_HOSTS", raising=False)
    monkeypatch.setattr(server_module.socket, "gethostname", lambda: "Build-Box")
    monkeypatch.setattr(server_module.socket, "getfqdn", lambda *_a: "build-box.corp.example.")
    monkeypatch.setattr(_machine_name, "_names", _machine_name._MachineNames())
    allowed = server_module._local_host_header_allowed
    assert allowed("proxy.lan:8766", bind_host="Proxy.LAN")
    assert allowed("build-box", bind_host="")
    assert allowed("build-box.corp.example:8766", bind_host="")
    assert not allowed("other.corp.example", bind_host="")
    assert not allowed("proxy.lan", bind_host="")
    assert not allowed("proxy.lan", bind_host=None)


def test_many_requests_ask_for_the_name_once(monkeypatch):
    calls: list[int] = []

    def lookup(*_args):
        calls.append(1)
        time.sleep(0.1)
        return "build-box.corp.example"

    monkeypatch.setattr(socket, "getfqdn", lookup)
    names = _machine_name._MachineNames()
    with ThreadPoolExecutor(8) as pool:
        found = list(pool.map(lambda _: names.full(wait=True), range(16)))
    assert found == ["build-box.corp.example"] * 16
    assert calls == [1]


@pytest.mark.parametrize(
    ("value", "allowed"),
    [
        ("127.0.0.1:8766", True),
        ("localhost", True),
        ("app.localhost", True),
        ("[::1]:8766", True),
        ("api.anthropic.com", True),
        # Provider subdomains and metadata names are not names of this proxy.
        ("eu.api.anthropic.com", False),
        ("storage.googleapis.com", False),
        ("attacker.openai.com:8766", False),
        ("metadata.google.internal", False),
        ("rebind.example", False),
        ("localhost.rebind.example", False),
        ("", False),
        ("user@localhost", False),
        pytest.param("\ud800", False, id="surrogate"),
        (None, False),
        (8766, False),
        (b"localhost", False),
    ],
)
def test_local_host_header_policy(value, allowed, monkeypatch):
    from tokenpak.proxy.server import _local_host_header_allowed

    monkeypatch.delenv("TOKENPAK_ALLOWED_HOSTS", raising=False)
    monkeypatch.delenv("TOKENPAK_FORWARD_PROXY_ALLOW_HOSTS", raising=False)
    assert _local_host_header_allowed(value, bind_host="127.0.0.1") is allowed


def test_proxy_source_has_no_wildcard_cors_header():
    import inspect

    from tokenpak.proxy import server as server_module

    source = inspect.getsource(server_module)
    assert not re.search(r"Access-Control-Allow-Origin[\"']\s*,\s*[\"']\*", source)


# ---------------------------------------------------------------------------
# TPK-001: creds router scope_hosts on layers 1 and 2
# ---------------------------------------------------------------------------


def _cred(cred_id: str, platform: str, scope: tuple = ()):  # type: ignore[type-arg]
    from tokenpak.creds.model import Credential

    return Credential(
        id=cred_id,
        platform=platform,
        kind="api_key",
        source="test",
        provider="test",
        scope_hosts=scope,
    )


@pytest.mark.parametrize("layer", ["explicit", "rule"])
@pytest.mark.parametrize(
    ("scope", "platform", "host", "ok"),
    [
        (("api.openai.com",), "openai", "api.openai.com", True),
        (("api.openai.com",), "openai", "API.OPENAI.COM.", True),
        (("api.openai.com",), "openai", "api.openai.com:443", True),
        ((".openai.com",), "openai", "eu.api.openai.com", True),
        (("api.openai.com",), "openai", "evil.example", False),
        (("api.openai.com",), "openai", "api.openai.com.evil.example", False),
        (("api.openai.com",), "openai", "127.0.0.1", False),
        (("api.openai.com",), "openai", "", False),
        pytest.param(("api.openai.com",), "openai", "\ud800", False, id="surrogate-host"),
        ((), "openai", "chatgpt.com", True),
        ((), "anthropic", "api.anthropic.com", True),
        ((), "anthropic", "api.openai.com", False),
        ((), "unknown-platform", "api.openai.com", False),
        (("", "  "), "unknown-platform", "api.openai.com", False),
    ],
)
def test_creds_router_explicit_and_rule_layers_respect_scope_hosts(
    layer, scope, platform, host, ok
):
    from tokenpak.creds.router import NoRoute, RouteContext, Rule, select

    cred = _cred("cred-a", platform, scope)
    if layer == "explicit":
        ctx = RouteContext(destination_host=host, explicit_tag="cred-a")
        rules: list = []
    else:
        ctx = RouteContext(destination_host=host)
        rules = [Rule(cred_id="cred-a")]
    if ok:
        assert select(ctx, creds=[cred], rules=rules, now=0).credential is cred
    else:
        with pytest.raises(NoRoute):
            select(ctx, creds=[cred], rules=rules, now=0)


# ---------------------------------------------------------------------------
# TPK-003: X-TokenPak-Backend: claude-code
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("value", ["claude-code", "Claude-Code", " claude-code "])
@pytest.mark.parametrize("old_settings", [False, True])
def test_the_claude_code_backend_is_gone(tmp_path, monkeypatch, sink, value, old_settings):
    """Up to 1.36.1 the variable and the proxy token started a local program."""
    headers = {"Content-Type": "application/json", "x-tokenpak-backend": value}
    monkeypatch.setattr(subprocess, "Popen", lambda *_args, **_options: pytest.fail("started"))
    with _running_proxy(tmp_path, monkeypatch, sink) as (port, _):
        if old_settings:  # _running_proxy deletes both variables.
            monkeypatch.setenv("TOKENPAK_CLAUDE_CODE_BACKEND", "1")
            monkeypatch.setenv("TOKENPAK_PROXY_AUTH_TOKEN", "proxy-token")
            headers["Authorization"] = "Bearer proxy-token"
        status, _, raw = _request(
            port, "POST", "/v1/messages", body=_messages_body(), headers=headers
        )
    assert (status, _error_type(raw)) == (410, "backend_gone")
    assert "Send the request without X-TokenPak-Backend." in str(raw)
    assert sink.requests == []


@pytest.mark.parametrize(
    ("variable", "header", "sent"),
    [
        ("bedrock", None, False),
        ("azure-us-east", None, False),
        (None, "bedrock", False),
        (None, " Bedrock ", False),
        ("direct", "bedrock", False),
        ("bedrock", "direct", True),
        ("", None, True),
        (" off ", None, True),
        (None, "", True),
    ],
)
def test_a_request_for_a_compliance_route_is_not_sent(
    tmp_path, monkeypatch, sink, variable, header, sent
):
    headers = {"Content-Type": "application/json"}
    if header is not None:
        headers["x-tokenpak-compliance"] = header
    if variable is None:
        monkeypatch.delenv("TOKENPAK_COMPLIANCE_PROVIDER", raising=False)
    else:
        monkeypatch.setenv("TOKENPAK_COMPLIANCE_PROVIDER", variable)
    with _running_proxy(tmp_path, monkeypatch, sink) as (port, _):
        status, _, raw = _request(
            port, "POST", "/v1/messages", body=_messages_body(), headers=headers
        )
        assert _request(port, "GET", "/health")[0] == 200
    if sent:
        assert status != 400 and len(sink.requests) == 1
    else:
        assert (status, _error_type(raw)) == (400, "compliance_route_unavailable")
        assert sink.requests == []


def test_no_way_through_the_proxy_ignores_a_compliance_provider(tmp_path, monkeypatch, sink):
    from tokenpak.proxy import server as server_module

    bedrock = "bedrock-runtime.us-east-1.amazonaws.com"
    tunnels: list[tuple[str, int]] = []

    def tunnel(self, host, port):
        tunnels.append((host, port))
        self.send_response(200, "Connection Established")
        self.end_headers()

    monkeypatch.setattr(server_module._ProxyHandler, "_tunnel", tunnel)
    monkeypatch.setenv("TOKENPAK_COMPLIANCE_PROVIDER", "bedrock")
    with _running_proxy(tmp_path, monkeypatch, sink) as (port, _):
        monkeypatch.setenv("TOKENPAK_FORWARD_PROXY_ALLOW_HOSTS", bedrock)
        for method, path in (
            ("GET", "/v1/models"),
            ("DELETE", "/v1beta/files/a"),
            ("POST", "/v1/responses"),
            ("POST", "/codex/responses"),
            ("POST", "/v1beta/models/gemini-3-pro:generateContent"),
            ("POST", "https://api.anthropic.com/v1/messages"),
        ):
            body = None if method == "GET" else _messages_body()
            status, _, raw = _request(port, method, path, body=body, headers={})
            assert (status, _error_type(raw)) == (400, "compliance_route_unavailable"), path
        answers = [
            _status(_raw(port, f"CONNECT {host}:443 HTTP/1.1\r\nHost: x\r\n\r\n".encode()))
            for host in ("api.anthropic.com", "API.OpenAI.com.", "eu.chatgpt.com", bedrock)
        ]
    assert answers == [400, 400, 400, 200]
    assert tunnels == [(bedrock, 443)]
    assert sink.requests == []


def test_the_asgi_server_refuses_a_compliance_route_too(monkeypatch):
    import asyncio

    import httpx

    from tokenpak.proxy import server_async

    sent: list[object] = []

    def provider(request):
        sent.append(request)
        return httpx.Response(200, json={})

    async def open_connection(*target):
        sent.append(target)
        raise OSError("no network in tests")

    class Writer:
        data = b""

        def write(self, data):
            self.data += data

        async def drain(self):
            pass

        def close(self):
            pass

    client = httpx.AsyncClient(transport=httpx.MockTransport(provider))
    monkeypatch.setattr(server_async, "_async_client", client)
    monkeypatch.setattr(server_async.asyncio, "open_connection", open_connection)
    app = httpx.ASGITransport(app=server_async.create_async_app(object()))
    header = {"X-TokenPak-Compliance": "bedrock"}

    async def run():
        async with httpx.AsyncClient(transport=app, base_url="http://proxy.test") as user:
            answer = await user.post("/v1/messages", json={}, headers=header)
            assert answer.status_code == 400
            assert answer.json()["error"]["type"] == "compliance_route_unavailable"
            monkeypatch.setenv("TOKENPAK_COMPLIANCE_PROVIDER", "bedrock")
            assert (await user.post("/v1/messages", json={})).status_code == 400
        for host in ("api.anthropic.com", "API.OpenAI.com", "generativelanguage.googleapis.com"):
            writer = Writer()
            await server_async._handle_connect_tunnel(host, 443, None, writer)
            assert writer.data.startswith(b"HTTP/1.1 400 ") and sent == []
        await server_async._handle_connect_tunnel("example.test", 443, None, writer)
        assert sent == [("example.test", 443)]

    asyncio.run(run())


def test_other_backend_values_and_bytes_are_routed_normally(tmp_path, monkeypatch, sink):
    with _running_proxy(tmp_path, monkeypatch, sink) as (port, _):
        statuses = [
            _request(
                port,
                "POST",
                "/v1/messages",
                body=_messages_body(),
                headers={"Content-Type": "application/json", "X-TokenPak-Backend": value},
            )[0]
            for value in ("", "anthropic", "claude-code-x")
        ]
        encoded = _status(
            _raw(
                port,
                b"POST /v1/messages HTTP/1.1\r\nHost: 127.0.0.1\r\nContent-Length: 2\r\n"
                b"Content-Type: application/json\r\n"
                b"X-TokenPak-Backend: \xed\xa0\x80\r\n\r\n{}",
            )
        )
    assert statuses == [200, 200, 200]
    assert encoded < 500


# ---------------------------------------------------------------------------
# TPK-009: reroute file-path regex
# ---------------------------------------------------------------------------

_BASE_FILE_PATH_RE = re.compile(
    r"(?:[\w.-]+/)+[\w.-]+\.(?:py|ts|tsx|js|jsx|rs|go|java|cpp|c|h|md|json|yaml|yml|toml|sql|sh|ps1|astro|css|html)\b"
    r"|\b[\w-]+\.(?:py|ts|tsx|js|jsx|rs|go|java|cpp|md|json|yaml|yml|toml|sql|sh|ps1|astro)\b",
    re.IGNORECASE,
)


def _best_ms(fn, runs: int = 9) -> float:
    best = float("inf")
    for _ in range(runs):
        start = time.perf_counter()
        fn()
        best = min(best, time.perf_counter() - start)
    return best * 1000


def _blobs(size: int = 100_000) -> dict[str, str]:
    data = random.Random(9).randbytes(size)
    return {
        "hex": data.hex()[:size],
        "base64": base64.b64encode(data).decode()[:size],
        "base64url": base64.urlsafe_b64encode(data).decode()[:size],
        "slashes": "a/" * (size // 2),
        "dots": "a." * (size // 2),
        "dashes": "-" * size,
        "dotted-py": "a.py" * (size // 4),
        "path-py": ("a/b.py/" * (size // 7 + 1))[:size],
    }


def _scan_ms(fn, text: str) -> float:
    """Best time per call, repeating a fast call so one sample lasts about 20 ms."""
    start = time.perf_counter()
    fn(text)
    once = max(time.perf_counter() - start, 1e-6)
    repeat = max(1, min(400, int(0.02 / once)))

    def batch() -> None:
        for _ in range(repeat):
            fn(text)

    return _best_ms(batch, runs=5) / repeat


@pytest.mark.timeout(120)
@pytest.mark.parametrize("name", list(_blobs()))
def test_file_path_scan_grows_linearly(name):
    """Four times the input takes about four times as long, not sixteen.

    A quadratic pattern takes about 16 times as long for four times the
    text; the base pattern took 182 to 425 s on 100 KB of these inputs. The
    limit of 8 sits midway, and the ratio is the best of several rounds of
    best-of-five timings, so a loaded runner does not decide it. The CHECK
    target of 5 ms on 100 KB is met through ``_iter_file_paths``, which the
    production callers use.
    """
    from tokenpak.proxy import reroute

    small, large = _blobs(50_000)[name], _blobs(200_000)[name]
    assert len(large) == 4 * len(small)
    scanners = {
        "regex": lambda text: list(reroute._FILE_PATH_RE.finditer(text)),
        "iter": lambda text: list(reroute._iter_file_paths(text)),
    }
    for label, scan in scanners.items():
        ratio = min(_scan_ms(scan, large) / _scan_ms(scan, small) for _ in range(3))
        assert ratio < 8.0, (label, ratio)
    if name in ("hex", "base64", "base64url"):
        hundred_kb = _blobs(100_000)[name]
        assert _best_ms(lambda: list(reroute._iter_file_paths(hundred_kb))) < 50


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("see tokenpak/proxy/server.py and README.md", ["tokenpak/proxy/server.py", "README.md"]),
        ("./src/app.ts:12", ["./src/app.ts"]),
        ("a/b/c.d/e.json", ["a/b/c.d/e.json"]),
        ("run setup.sh then main.go", ["setup.sh", "main.go"]),
        ("style.css only in a path: web/style.css", ["web/style.css"]),
        ("not a file: version 1.2.3", []),
        ("", []),
        ("foo.pyc and bar.python", []),
        ("x" * 300 + ".py", []),
        # More than 64 segments: only the file name is reported.
        ("d/" * 70 + "f.py", ["f.py"]),
        ("d/" * 64 + "f.py", ["d/" * 64 + "f.py"]),
    ],
)
def test_file_paths_found(text, expected):
    from tokenpak.proxy import reroute

    assert list(reroute._iter_file_paths(text)) == expected


@pytest.mark.parametrize("value", [None, 12, b"a/b.py", ["a.py"]])
def test_file_paths_of_non_text_are_empty(value):
    from tokenpak.proxy import reroute

    assert list(reroute._iter_file_paths(value)) == []


def test_file_paths_match_the_base_pattern_on_ordinary_text():
    """Differential check against the old pattern.

    The new pattern differs only where a name follows a word character and a
    dash (``foo.py-bar.md``) or a segment or name is longer than 255
    characters; the generator avoids both.
    """
    from tokenpak.proxy import reroute

    rng = random.Random(7)
    pieces = ["src", "a", "b_c", "tokenpak", "x1", ".", "..", "/", " ", "\n", "(", ")", ":"]
    exts = [".py", ".md", ".json", ".c", ".h", ".css", ".tsx", ".pyc", ".txt", ".yaml"]
    for _ in range(4000):
        text = "".join(rng.choice(pieces + exts) for _ in range(rng.randint(1, 30)))
        base = [m.group(0) for m in _BASE_FILE_PATH_RE.finditer(text)]
        assert list(reroute._iter_file_paths(text)) == base, text


def test_file_paths_handle_non_ascii_and_surrogates():
    from tokenpak.proxy import reroute

    assert list(reroute._iter_file_paths("übersicht/café.py \ud800 x.md")) == [
        "übersicht/café.py",
        "x.md",
    ]


# ---------------------------------------------------------------------------
# TPK-012: cache invalidator events hold digests, written off the request thread
# ---------------------------------------------------------------------------


def test_cache_invalidator_events_hold_no_prompt_text_and_are_written_in_the_background(
    tmp_path, monkeypatch, sink
):
    from tokenpak.proxy import cache_invalidator

    threads: list[str] = []
    real_write = cache_invalidator._write_cache_invalidator_events

    def record(*args, **kwargs):
        threads.append(threading.current_thread().name)
        return real_write(*args, **kwargs)

    monkeypatch.setattr(cache_invalidator, "_write_cache_invalidator_events", record)
    prefix = "You are a careful assistant. " * 12

    def body(tag: str, tool_desc: str) -> bytes:
        return _messages_body(
            system=f"{prefix}PROMPTMARKER-{tag}",
            tools=[
                {
                    "name": f"TOOLMARKER-{tag}",
                    "description": tool_desc,
                    "input_schema": {"type": "object"},
                }
            ],
            tool_choice={"type": "tool", "name": f"TOOLMARKER-{tag}"},
        )

    headers = {**_MODEL_HEADERS, "X-Claude-Code-Session-Id": "audit-session"}
    with _running_proxy(tmp_path, monkeypatch, sink, log_sink=True) as (port, _):
        assert (
            _request(
                port, "POST", "/v1/messages", body=body("one", "DESCMARKER-one"), headers=headers
            )[0]
            == 200
        )
        assert (
            _request(
                port, "POST", "/v1/messages", body=body("two", "DESCMARKER-two"), headers=headers
            )[0]
            == 200
        )
        assert cache_invalidator._flush_cache_invalidator_writes(30.0)
    with sqlite3.connect(tmp_path / "monitor.db") as conn:
        rows = conn.execute("SELECT * FROM cache_invalidator_events").fetchall()
    assert rows, "the changed system prompt and tools produced no events"
    dump = json.dumps(rows, default=str)
    for marker in ("PROMPTMARKER", "TOOLMARKER", "DESCMARKER", "careful assistant"):
        assert marker not in dump
    assert threads and set(threads) == {"tokenpak-cache-invalidator-writer"}
    digest_columns = [
        value for row in rows for value in row if isinstance(value, str) and "sha256" in value
    ]
    assert digest_columns
    for value in digest_columns:
        assert set(json.loads(value)) == {
            "sha256",
            "bytes",
            "tokens_est",
            "blocks",
            "changed_block_index",
        }


# ---------------------------------------------------------------------------
# TPK-022: DLP through the proxy
# ---------------------------------------------------------------------------


def _aws_key() -> str:
    # Built at run time so the source holds no key-shaped literal.
    return "AKIA" + "Q3EXAMPLE7KEYZ2W"


def test_redact_mode_keeps_thinking_signatures_and_valid_json(tmp_path, monkeypatch, sink):
    key = _aws_key()
    value = "hunter2" + "Xy7" * 4
    password = f"password = '{value}'"  # A complete key there would refuse.
    request = {
        "model": "claude-sonnet-4-6",
        "max_tokens": 16,
        "messages": [
            {"role": "user", "content": f"deploy with {key} and {password} please"},
            {
                "role": "assistant",
                "content": [
                    {
                        "type": "thinking",
                        "thinking": f"user sent {password}",
                        "signature": "c2lnbmF0dXJl+/==",
                    },
                    {"type": "redacted_thinking", "data": f"opaque{key}"},
                    {"type": "text", "text": "ok"},
                ],
            },
            {"role": "user", "content": [{"type": "text", "text": "and \ud800 text"}]},
        ],
    }
    raw = json.dumps(request).encode()
    with _running_proxy(tmp_path, monkeypatch, sink, dlp_mode="redact", log_sink=True) as (port, _):
        status, _, _ = _request(port, "POST", "/v1/messages", body=raw, headers=_MODEL_HEADERS)
    assert status == 200
    sent = json.loads(sink.requests[0][3])
    assert not any(secret in sent["messages"][0]["content"] for secret in (key, value))
    assistant = sent["messages"][1]["content"]
    assert assistant[0] == request["messages"][1]["content"][0]
    assert assistant[1] == request["messages"][1]["content"][1]
    assert sent["messages"][2]["content"][0]["text"] == "and \ud800 text"


def test_warn_mode_forwards_unchanged_and_ignores_email_by_default(
    tmp_path, monkeypatch, sink, caplog
):
    raw = _messages_body(
        messages=[{"role": "user", "content": "mail ops@example.com or a.b@example.org " * 50}]
    )
    with caplog.at_level("WARNING"):
        with _running_proxy(tmp_path, monkeypatch, sink, dlp_mode="warn", log_sink=True) as (
            port,
            _,
        ):
            status, _, _ = _request(port, "POST", "/v1/messages", body=raw, headers=_MODEL_HEADERS)
    assert status == 200
    assert sink.requests[0][3] == raw
    assert not [r for r in caplog.records if "tokenpak.dlp" in r.getMessage()]


def test_block_mode_refuses_a_secret_without_echoing_it(tmp_path, monkeypatch, sink, caplog):
    key = _aws_key()
    raw = _messages_body(messages=[{"role": "user", "content": f"key {key}"}])
    with caplog.at_level("WARNING"):
        with _running_proxy(tmp_path, monkeypatch, sink, dlp_mode="block", log_sink=True) as (
            port,
            _,
        ):
            status, _, body = _request(
                port, "POST", "/v1/messages", body=raw, headers=_MODEL_HEADERS
            )
    assert status == 403
    assert _error_type(body) == "dlp_block"
    assert key.encode() not in body
    assert sink.requests == []
    assert all(key not in r.getMessage() for r in caplog.records)


def _strict_json(text: str):
    def refuse(name):
        raise ValueError(name)

    return json.loads(text, parse_constant=refuse)


@pytest.mark.parametrize(
    ("template", "rewritten"),
    [
        pytest.param('{"a": 1.5, "b": true, "c": null, "k": "%s"}', True, id="plain"),
        pytest.param('{"a": 1e400, "k": "%s"}', False, id="float-overflow"),
        pytest.param('{"a": -1e400, "k": "%s"}', False, id="negative-overflow"),
        pytest.param('{"a": NaN, "k": "%s"}', False, id="nan"),
        pytest.param('{"a": Infinity, "k": "%s"}', False, id="infinity"),
        pytest.param('{"k": "x", "k": "%s"}', False, id="repeated-key"),
        pytest.param('{"a": ' + str(10**400) + ', "k": "%s"}', True, id="int-10e400"),
        pytest.param('{"a": -0.5, "n": [], "k": ["%s"]}', True, id="negative-fraction"),
        pytest.param('{"s": "\\ud800", "k": "%s"}', True, id="surrogate"),
    ],
)
def test_redact_never_writes_invalid_json_or_changes_other_values(template, rewritten):
    from tokenpak.security.dlp import DLPScanner

    key = _aws_key()
    body = template % key
    out = DLPScanner(mode="redact")._redact_request_text(body)
    assert key not in out
    if rewritten:
        # The JSON walk ran: the result is strict JSON holding the same values.
        expected = json.loads(body.replace(key, "[REDACTED:aws-access-key]"))
        assert _strict_json(out) == expected
    else:
        # Re-serializing would change the body, so it is redacted as text.
        assert out == body.replace(key, "[REDACTED:aws-access-key]")


def test_redact_keeps_opaque_reasoning_content():
    from tokenpak.security.dlp import DLPScanner

    key = _aws_key()
    item = {
        "type": "reasoning",
        "encrypted_content": key,
        "summary": [{"type": "summary_text", "text": key}],
    }
    out = json.loads(DLPScanner(mode="redact")._redact_request_text(json.dumps({"input": [item]})))
    assert out["input"][0]["encrypted_content"] == key
    assert out["input"][0]["summary"][0]["text"] == "[REDACTED:aws-access-key]"


def test_clean_megabyte_scan_is_fast_with_no_email_findings():
    """The CHECK target is 5 ms; the bound here leaves room for a loaded host."""
    from tokenpak.security.dlp import DLPScanner

    words = "the proxy forwards each request and records usage for the session".split()
    rng = random.Random(3)
    prose = " ".join(rng.choice(words) for _ in range(180_000))[: 1 << 20]
    prose += " contact ops@example.com"
    scanner = DLPScanner(mode="warn")
    assert scanner.scan(prose) == []
    assert _best_ms(lambda: scanner.scan(prose), runs=15) < 50


def test_lone_surrogate_body_is_not_a_server_error(tmp_path, monkeypatch, sink):
    raw = _messages_body(system="\ud800", messages=[{"role": "user", "content": "\udfff"}])
    assert b"\\ud800" in raw
    for mode in (None, "warn", "redact", "block"):
        sink.requests.clear()
        with _running_proxy(tmp_path, monkeypatch, sink, dlp_mode=mode, log_sink=True) as (port, _):
            status, _, _ = _request(port, "POST", "/v1/messages", body=raw, headers=_MODEL_HEADERS)
        assert status < 500, mode
        if status == 200:
            assert json.loads(sink.requests[0][3])["system"] == "\ud800"


def test_env_values_are_restored():
    assert os.environ.get("TOKENPAK_CLAUDE_CODE_BACKEND") is None


def _event_table(path) -> None:
    with closing(sqlite3.connect(str(path))) as conn:
        conn.execute(
            "CREATE TABLE cache_invalidator_events (id INTEGER PRIMARY KEY, request_id INTEGER, "
            "session_id TEXT, timestamp TEXT NOT NULL, event_type TEXT, before_value TEXT, "
            "after_value TEXT)"
        )
        conn.commit()


def _event_rows(path) -> list:
    with closing(sqlite3.connect(str(path))) as conn:
        return conn.execute(
            "SELECT session_id, event_type FROM cache_invalidator_events ORDER BY id"
        ).fetchall()


@pytest.mark.timeout(60)
@pytest.mark.parametrize("failure", ["missing-directory", "read-only-database", "no-table"])
def test_cache_invalidator_writer_survives_a_failed_write(tmp_path, failure):
    """A write that cannot land is dropped; the writer keeps serving later writes."""
    from tokenpak.proxy import cache_invalidator as ci

    event = ci.CacheInvalidatorEvent("system_changed", "secret before", "secret after")
    good = tmp_path / "good.db"
    _event_table(good)
    if failure == "missing-directory":
        bad = tmp_path / "absent" / "monitor.db"
    elif failure == "read-only-database":
        bad = tmp_path / "ro.db"
        _event_table(bad)
        bad.chmod(0o444)
    else:
        bad = tmp_path / "empty.db"
        sqlite3.connect(str(bad)).close()
    try:
        assert ci._submit_cache_invalidator_events(bad, 1, "s-bad", [event]) is True
        assert ci._submit_cache_invalidator_events(good, 2, "s-good", [event]) is True
        assert ci._flush_cache_invalidator_writes(10.0) is True
    finally:
        if bad.exists():
            bad.chmod(0o644)
    assert _event_rows(good) == [("s-good", "system_changed")]
    if failure == "missing-directory":
        assert not bad.parent.exists()
    elif failure == "read-only-database" and os.geteuid() != 0:
        assert _event_rows(bad) == []


@pytest.mark.timeout(60)
def test_cache_invalidator_full_queue_drops_without_blocking(tmp_path, monkeypatch):
    from tokenpak.proxy import cache_invalidator as ci

    event = ci.CacheInvalidatorEvent("system_changed", "a", "b")
    db = tmp_path / "monitor.db"
    _event_table(db)
    assert ci._flush_cache_invalidator_writes(10.0) is True
    gate = threading.Event()
    real_write = ci._write_cache_invalidator_events

    def slow_write(*args):
        gate.wait(30)
        real_write(*args)

    monkeypatch.setattr(ci, "_write_cache_invalidator_events", slow_write)
    dropped_before = ci._dropped_writes
    try:
        results = [
            ci._submit_cache_invalidator_events(db, n, "s", [event])
            for n in range(ci._WRITE_QUEUE_MAX + 5)
        ]
        # Nothing to write is not queued.
        assert ci._submit_cache_invalidator_events(db, 0, "s", []) is False
    finally:
        gate.set()
    assert ci._flush_cache_invalidator_writes(20.0) is True
    accepted = results.count(True)
    assert ci._WRITE_QUEUE_MAX <= accepted <= ci._WRITE_QUEUE_MAX + 1
    assert results.count(False) == ci._dropped_writes - dropped_before >= 4
    assert len(_event_rows(db)) == accepted
