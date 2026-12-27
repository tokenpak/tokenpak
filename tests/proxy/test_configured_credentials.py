# SPDX-License-Identifier: Apache-2.0
"""A request without a key gets the key that the user configured, and a web page does not."""

from __future__ import annotations

import json
from dataclasses import replace

import pytest

from tokenpak.creds.model import (
    KIND_API_KEY,
    KIND_BEARER,
    KIND_OAUTH,
    REFRESH_NONE,
    Credential,
)
from tokenpak.proxy.custom_providers import CustomProvider

CHAT = ("/chat/completions", {"model": "m", "messages": [{"role": "user", "content": "x"}]})
RESPONSES = ("/responses", {"model": "m", "input": "x"})
MESSAGES = ("/messages", {**CHAT[1], "max_tokens": 5})
GEMINI = ("/models/m:generateContent", {"contents": [{"role": "user", "parts": [{"text": "x"}]}]})
BEARER = {"authorization": "Bearer configured"}
FORMATS = {
    "openai-chat": (CHAT, BEARER),
    "openai-responses": (RESPONSES, BEARER),
    "anthropic-messages": (MESSAGES, {"x-api-key": "configured"}),
    "google-generative-ai": (GEMINI, {"x-goog-api-key": "configured"}),
}
POWERSHELL = "Mozilla/5.0 (Windows NT 10.0; Microsoft Windows 10.0.26300; en-US) PowerShell/7.5.4"
WEB_PAGES = [
    {"Origin": "https://page.test"},
    {"Sec-Fetch-Site": "cross-site"},
    {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"},
    {"Origin": "https://page.test", "User-Agent": POWERSHELL},
    {"Sec-Fetch-Site": "cross-site", "User-Agent": POWERSHELL},
]
NAMES = ("authorization", "x-api-key", "x-goog-api-key")


def _credentials(request):
    return {name: request.headers[name] for name in NAMES if name in request.headers}


@pytest.fixture
def gateway(monkeypatch, request):
    """``start(format, api_key_env)``: a proxy that knows one custom provider."""

    # Other tests load this module again, so take the one that the proxy finds now.
    from tokenpak.proxy import config

    def start(wire_format="openai-chat", api_key_env="GATEWAY_KEY"):
        endpoint = "https://gateway.test/v1"
        provider = CustomProvider("gateway", endpoint, wire_format, api_key_env, "gateway.test")
        monkeypatch.setattr(config, "CUSTOM_PROVIDER_ROUTES", {"custom-gateway": endpoint})
        monkeypatch.setattr(config, "CUSTOM_PROVIDER_HOSTS", {endpoint: "custom-gateway"})
        monkeypatch.setattr(config, "REGISTERED_CUSTOM_PROVIDERS", [provider])
        monkeypatch.setenv("GATEWAY_KEY", "configured")
        proxy = request.getfixturevalue("recording_proxy")
        proxy._intercept_hosts = {"gateway.test"}
        path, body = FORMATS[wire_format][0]
        proxy.ask = lambda headers=None: proxy.send("POST", endpoint + path, body, headers)
        return proxy

    return start


@pytest.mark.parametrize("wire_format", FORMATS)
def test_a_request_without_a_key_gets_the_key_of_the_custom_provider(gateway, wire_format):
    proxy = gateway(wire_format)
    agents = ("client/1.0", POWERSHELL, POWERSHELL.replace(" PowerShell", " WindowsPowerShell"))
    for headers in ({}, *({"User-Agent": agent} for agent in agents)):
        response = proxy.ask(headers)
        assert response.status == 200, response.body
    assert [_credentials(request) for request in proxy.received] == [FORMATS[wire_format][1]] * 4


@pytest.mark.parametrize("end", ["", " ", "\t"])
@pytest.mark.parametrize("name", ["Authorization", "aUTHORIZATION"])
def test_no_provider_gets_the_token_of_the_proxy(gateway, monkeypatch, name, end):
    """A client on another computer sends this token as its bearer token."""
    monkeypatch.setattr("tokenpak.proxy.proxy_auth._is_localhost", lambda _ip: False)
    monkeypatch.setenv("TOKENPAK_PROXY_AUTH_TOKEN", "proxy-token")
    proxy = gateway()
    headers = {name: "Bearer proxy-token" + end}
    assert proxy.ask(headers).status == 200
    assert _credentials(proxy.received[0]) == BEARER
    for host in ("api.anthropic.com", "api.openai.com", "generativelanguage.googleapis.com"):
        assert proxy.send("POST", f"https://{host}/v1/files", {}, headers).status == 200
    assert [_credentials(request) for request in proxy.received[1:]] == [{}] * 3
    assert proxy.ask({name: "Bearer other"}).status == 401


def test_the_key_of_the_client_wins(gateway):
    proxy = gateway()
    assert proxy.ask({"Authorization": "Bearer own"}).status == 200
    assert [_credentials(request) for request in proxy.received] == [
        {"authorization": "Bearer own"}
    ]


def test_the_refusal_names_a_configured_key_that_is_not_set(gateway, monkeypatch):
    proxy = gateway()
    monkeypatch.delenv("GATEWAY_KEY")
    response = proxy.ask()
    assert (response.status, proxy.received) == (401, [])
    error = json.loads(response.body)["error"]
    assert error["type"] == "authentication_error"
    assert "The key GATEWAY_KEY of this provider is not set or not valid." in error["message"]


@pytest.mark.parametrize("value", ["configured\n", "configured\r\n", " configured "])
def test_space_around_the_configured_key_is_not_sent(gateway, monkeypatch, value):
    proxy = gateway()
    monkeypatch.setenv("GATEWAY_KEY", value)
    assert proxy.ask().status == 200
    assert [_credentials(request) for request in proxy.received] == [BEARER]


@pytest.mark.parametrize("value", ["configured\nsecret", "configured\u2019secret"])
def test_a_key_that_http_cannot_carry_is_refused(gateway, monkeypatch, value):
    proxy = gateway()
    monkeypatch.setenv("GATEWAY_KEY", value)
    response = proxy.ask()
    assert (response.status, proxy.received) == (401, [])
    assert b"GATEWAY_KEY" in response.body and b"secret" not in response.body


@pytest.mark.parametrize("wire_format", FORMATS)
def test_a_google_key_is_a_key_only_for_googles_format(gateway, wire_format):
    proxy = gateway(wire_format)
    google = wire_format == "google-generative-ai"
    assert proxy.ask({"x-goog-api-key": "own"}).status == (200 if google else 401)
    assert [_credentials(request) for request in proxy.received] == [
        {"x-goog-api-key": "own"}
    ] * google


def test_a_provider_that_needs_no_key_gets_the_request(gateway):
    proxy = gateway(api_key_env="")
    assert proxy.ask().status == 200
    assert [_credentials(request) for request in proxy.received] == [{}]
    # A credential in a wrong form is an error of the client, as before.
    assert proxy.ask({"Authorization": "Token x"}).status == 401
    assert len(proxy.received) == 1


@pytest.mark.parametrize("page", WEB_PAGES, ids=lambda page: "+".join(page))
@pytest.mark.parametrize("api_key_env", ["GATEWAY_KEY", ""])
def test_a_web_page_gets_no_configured_key(gateway, api_key_env, page):
    proxy = gateway(api_key_env=api_key_env)
    response = proxy.ask(page)
    assert (response.status, proxy.received) == (401, [])
    assert b"GATEWAY_KEY" not in response.body
    assert b"A request from a browser gets no configured key." in response.body
    # Also not for a request that the proxy does not read, such as a file.
    assert proxy.send("POST", "https://gateway.test/v1/files", {}, page).status == 200
    assert [_credentials(request) for request in proxy.received] == [{}]


ANTHROPIC = "https://api.anthropic.com/v1/messages"
GOOGLE = "https://generativelanguage.googleapis.com/v1beta/models/m:generateContent"


@pytest.fixture
def router(recording_proxy, monkeypatch):
    """The credential router is on and knows one key for each provider."""
    monkeypatch.setenv("TOKENPAK_CREDS_ROUTER_ENABLED", "1")
    known = [
        Credential(name, name, KIND_API_KEY, "test", "user-config", REFRESH_NONE, secret_ref=name)
        for name in ("anthropic", "google")
    ]
    monkeypatch.setattr("tokenpak.creds.router.discover_all", lambda: known)
    monkeypatch.setattr("tokenpak.creds.router.load_rules", list)
    monkeypatch.setattr("tokenpak.creds.providers.resolve_secret", lambda _: "configured\n")
    recording_proxy.known_credentials = known
    return recording_proxy


@pytest.mark.parametrize(
    ("url", "wire_format"),
    [(ANTHROPIC, "anthropic-messages"), (GOOGLE, "google-generative-ai")],
    ids=["anthropic", "google"],
)
def test_the_credential_router_supplies_the_key(router, monkeypatch, url, wire_format):
    (_, body), expected = FORMATS[wire_format]
    router._intercept_hosts = None
    headers = {"X-Tokenpak-Credential": wire_format.split("-")[0]}
    response = router.send("POST", url, body, headers)
    assert response.status == 200, response.body
    assert [_credentials(request) for request in router.received] == [expected]

    for page in WEB_PAGES:
        assert router.send("POST", url, body, {**headers, **page}).status == 401
    monkeypatch.setenv("TOKENPAK_CREDS_ROUTER_ENABLED", "0")
    assert router.send("POST", url, body, headers).status == 401
    assert len(router.received) == 1


@pytest.mark.parametrize("wire_format", ["anthropic-messages", "google-generative-ai"])
def test_another_name_for_an_api_key_is_no_token(router, wire_format):
    """``credentials.toml`` can hold any kind, and nothing checks it."""
    router._intercept_hosts = None
    router.known_credentials[:] = [replace(c, kind="apikey") for c in router.known_credentials]
    (_, body), expected = FORMATS[wire_format]
    url = ANTHROPIC if wire_format.startswith("anthropic") else GOOGLE
    headers = {"X-Tokenpak-Credential": wire_format.split("-")[0]}
    assert router.send("POST", url, body, headers).status == 200
    assert [_credentials(request) for request in router.received] == [expected]


@pytest.mark.parametrize("kind", [KIND_BEARER, KIND_OAUTH])
@pytest.mark.parametrize("url", [ANTHROPIC, GOOGLE], ids=["anthropic", "google"])
def test_the_credential_router_sends_a_token_as_a_bearer_token(router, url, kind):
    router._intercept_hosts = None
    router.known_credentials[:] = [replace(c, kind=kind) for c in router.known_credentials]
    headers = {"X-Tokenpak-Credential": "anthropic" if url == ANTHROPIC else "google"}
    body = MESSAGES[1] if url == ANTHROPIC else GEMINI[1]
    assert router.send("POST", url, body, headers).status == 200
    assert [_credentials(request) for request in router.received] == [BEARER]


def test_the_credential_router_does_not_send_a_damaged_secret(router, monkeypatch):
    monkeypatch.setattr("tokenpak.creds.providers.resolve_secret", lambda _: "configured\nsecret")
    router._intercept_hosts = None
    headers = {"X-Tokenpak-Credential": "anthropic"}
    response = router.send("POST", ANTHROPIC, MESSAGES[1], headers)
    assert (response.status, router.received) == (401, [])


CODEX = "https://chatgpt.com/backend-api/codex"


def test_the_codex_login_is_not_for_every_program(recording_proxy, monkeypatch):
    login = ("codex-login", "account")
    monkeypatch.setattr("tokenpak.proxy.server._load_codex_credentials", lambda: login)
    path, body = RESPONSES
    assert recording_proxy.send("POST", CODEX + path, body).status == 401
    assert recording_proxy.received == []
    for page in WEB_PAGES:
        recording_proxy.send("POST", CODEX + "/other", {}, page)
    assert [_credentials(request) for request in recording_proxy.received] == [{}] * len(WEB_PAGES)


@pytest.mark.parametrize("value", ["application/json", "application/json; charset=utf-8"])
def test_anthropic_gets_the_content_type(recording_proxy, value):
    headers = {"x-api-key": "own", "anthropic-version": "2023-06-01", "Content-Type": value}
    assert recording_proxy.send("POST", ANTHROPIC, MESSAGES[1], headers).status == 200
    (request,) = recording_proxy.received
    assert request.headers.get_list("content-type") == [value]


@pytest.mark.parametrize("key", ["opaque-gateway-key", None], ids=["client", "configured"])
def test_the_key_of_a_gateway_is_no_sign_in(gateway, monkeypatch, key):
    """A secret is taken out of a Responses request to a gateway, as for any API key."""
    monkeypatch.setenv("TOKENPAK_DLP_MODE", "redact")
    proxy = gateway("openai-responses")
    secret = "AKIA" + "IOSFODNN7" + "ABCDEFG"
    headers = {"Authorization": f"Bearer {key}"} if key else {}
    body = {"model": "m", "input": f"key {secret}"}
    response = proxy.send("POST", "https://gateway.test/v1/responses", body, headers)
    assert response.status == 200, response.body
    (request,) = proxy.received
    assert secret.encode() not in request.content
    assert request.headers["authorization"] == f"Bearer {key or 'configured'}"


@pytest.mark.parametrize("kind", [KIND_API_KEY, KIND_BEARER])
def test_a_gateway_key_of_the_credential_router_is_no_sign_in(router, monkeypatch, kind):
    monkeypatch.setenv("TOKENPAK_DLP_MODE", "redact")
    monkeypatch.setitem(router.router.provider_urls, "openai", "https://gateway.test")
    key = Credential("gateway", "openai", kind, "test", "user-config", REFRESH_NONE, secret_ref="x")
    router.known_credentials.append(replace(key, scope_hosts=("gateway.test",)))
    router._intercept_hosts = {"gateway.test"}
    secret = "AKIA" + "IOSFODNN7" + "ABCDEFG"
    body = {"model": "m", "input": f"key {secret}"}
    headers = {"X-Tokenpak-Credential": "gateway"}
    response = router.send("POST", "https://gateway.test/v1/responses", body, headers)
    assert response.status == 200, response.body
    (request,) = router.received
    assert secret.encode() not in request.content
    assert request.headers["authorization"] == "Bearer configured"


@pytest.mark.parametrize("name", ["openai", "anthropic", "google"])
def test_the_credential_that_is_sent_decides_about_redaction(router, monkeypatch, name):
    """Not the unused token of the client, and no OAuth token of Google."""
    monkeypatch.setenv("TOKENPAK_DLP_MODE", "redact")
    router._intercept_hosts = None
    secret = "AKIA" + "IOSFODNN7" + "ABCDEFG"
    headers = {"X-Tokenpak-Credential": name}
    if name == "openai":
        key = Credential(name, name, KIND_API_KEY, "test", "user-config", REFRESH_NONE)
        router.known_credentials.append(replace(key, secret_ref=name))
        url = "https://api.openai.com/v1/chat/completions"
        headers["Authorization"] = "Bearer unused"
        body = {"model": "gpt-4o", "messages": [{"role": "user", "content": f"key {secret}"}]}
    elif name == "anthropic":
        url = ANTHROPIC
        headers["Authorization"] = "Bearer sk-ant-oat01-unused"
        body = {
            "model": "claude-opus-5-5",
            "max_tokens": 5,
            "messages": [{"role": "user", "content": f"key {secret}"}],
        }
    else:
        router.known_credentials[:] = [
            replace(c, kind=KIND_OAUTH) for c in router.known_credentials
        ]
        url, body = GOOGLE, {"contents": [{"role": "user", "parts": [{"text": f"key {secret}"}]}]}
    response = router.send("POST", url, body, headers)
    assert response.status == 200, response.body
    (request,) = router.received
    assert secret.encode() not in request.content
    sent = {"x-api-key": "configured"} if name == "anthropic" else BEARER
    assert _credentials(request) == sent


@pytest.mark.parametrize("token", ["unused", "sk-ant-oat01-unused"])
def test_an_unused_token_does_not_stop_the_vault(router, monkeypatch, token):
    """The proxy sends the selected key, so the request gets its context as without the token."""
    monkeypatch.setattr("tokenpak.proxy.config.VAULT_INJECTION_ENABLED", True)

    def retrieve(body, *, adapter, request):
        return adapter.inject_system_context(body, "from the vault"), 3, ["doc"], "from the vault"

    monkeypatch.setattr("tokenpak.proxy.vault_bridge._retrieve_vault_context_with_text", retrieve)
    router._intercept_hosts = None
    name, url = ("openai", "https://api.openai.com/v1/chat/completions")
    if token != "unused":
        name, url = "anthropic", ANTHROPIC
    key = Credential(name, name, KIND_API_KEY, "test", "user-config", REFRESH_NONE)
    router.known_credentials[:] = [replace(key, secret_ref=name)]
    body = {"model": "m", "max_tokens": 5, "messages": [{"role": "user", "content": "hello"}]}
    headers = {"X-Tokenpak-Credential": name, "Authorization": f"Bearer {token}"}
    assert router.send("POST", url, body, headers).status == 200
    (request,) = router.received
    assert b"from the vault" in request.content and token.encode() not in request.content
    assert token not in str(request.headers)


@pytest.mark.parametrize(
    "extra",
    [{}, {"x-goog-api-key": "not-sent"}, {"x-api-key": "synthetic"}],
    ids=["alone", "google", "x-api-key"],
)
def test_a_sign_in_of_chatgpt_is_never_redacted(recording_proxy, monkeypatch, extra):
    """The request of a sign-in keeps its bytes, so a secret in it stops the request."""
    monkeypatch.setenv("TOKENPAK_DLP_MODE", "redact")
    recording_proxy._intercept_hosts = None
    body = {"model": "m", "input": "key AKIA" + "IOSFODNN7" + "ABCDEFG"}
    headers = {"Authorization": "Bearer opaque-sign-in", **extra}
    url = "https://chatgpt.com/backend-api/codex/responses"
    response = recording_proxy.send("POST", url, body, headers)
    assert (response.status, recording_proxy.received) == (403, [])
    assert b"dlp_block_byte_exact" in response.body
