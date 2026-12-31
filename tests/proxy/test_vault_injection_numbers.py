"""Adding vault text must not change the value of a number that the client sent."""

from __future__ import annotations

import json
from decimal import Decimal
from types import SimpleNamespace

import pytest

from tokenpak.proxy import vault_bridge
from tokenpak.proxy.adapters.anthropic_adapter import AnthropicAdapter
from tokenpak.proxy.adapters.google_adapter import GoogleGenerativeAIAdapter
from tokenpak.proxy.adapters.openai_chat_adapter import OpenAIChatAdapter
from tokenpak.proxy.adapters.openai_codex_responses_adapter import OpenAICodexResponsesAdapter
from tokenpak.proxy.adapters.openai_responses_adapter import OpenAIResponsesAdapter
from tokenpak.proxy.pipeline import stage_vault_injection
from tokenpak.proxy.request import ProxyRequest
from tokenpak.proxy.tokenpak_guard.orchestrator import prepare_inbound
from tokenpak.proxy.tokenpak_guard.policy import SpendGuardConfig

QUESTION = "Where is the retry budget of the proxy?"
FORMS = [
    (
        AnthropicAdapter,
        "https://api.anthropic.com/v1/messages",
        '{"model":"m","system":"s","messages":[{"role":"user","content":"%s"}],"metadata":{"n":%s}}',
    ),
    (
        OpenAIChatAdapter,
        "https://api.openai.com/v1/chat/completions",
        '{"model":"m","messages":[{"role":"user","content":"%s"}],"metadata":{"n":%s}}',
    ),
    (
        OpenAIResponsesAdapter,
        "https://api.openai.com/v1/responses",
        '{"model":"m","input":[{"role":"user","content":"%s"}],"metadata":{"n":%s}}',
    ),
    (
        OpenAICodexResponsesAdapter,
        "https://chatgpt.com/backend-api/codex/responses",
        '{"model":"m","input":[{"role":"user","content":"%s"}],"metadata":{"n":%s}}',
    ),
    (
        GoogleGenerativeAIAdapter,
        "https://generativelanguage.googleapis.com/v1beta/models/m:generateContent",
        '{"contents":[{"role":"user","parts":[{"text":"%s"}]}],"generationConfig":{"n":%s}}',
    ),
]
CHANGED = [
    "0.12345678901234567890123",
    "9007199254740993.0",
    "1e400",
    "1e-400",
    "1e-9999999999999999999",
]
CHANGED += ["NaN", "Infinity", "-Infinity"]
KEPT = ["100000", "0.7", "1e-07", "-0.0", "0", str(10**400)]
#: Another spelling of the value that JSON output writes.
EQUAL = ["0.70", "1e0", "1e5", "1E-7", "1.50e+3", "-0", "0e400", "100000000000000000000000.0"]
forms = pytest.mark.parametrize(("kind", "url", "form"), FORMS, ids=[f[0].__name__ for f in FORMS])


@pytest.fixture
def stage(monkeypatch):
    from tokenpak.proxy import config

    index = SimpleNamespace(
        available=True,
        maybe_reload=lambda: None,
        search=lambda *_a, **_k: [],
        compile_injection=lambda *_a, **_k: ("VAULT TEXT", 2, ["a.md"]),
    )
    monkeypatch.setattr(config, "VAULT_INJECTION_ENABLED", True)
    monkeypatch.setattr(vault_bridge, "get_vault_index", lambda: index)
    monkeypatch.setattr(vault_bridge, "get_term_resolver", lambda: None)
    monkeypatch.setattr(vault_bridge, "RETRIEVAL_TIMEOUT_MS", 30_000)

    def run(kind, url, body):
        request = ProxyRequest(method="POST", url=url, headers={}, body=body)
        return stage_vault_injection(request, {"vault_injection": "json_inject"}, adapter=kind())

    return run


@forms
@pytest.mark.parametrize("number", CHANGED, ids=lambda n: n[:25])
def test_a_request_stays_as_it_came_when_a_number_would_change(stage, kind, url, form, number):
    body = (form % (QUESTION, number)).encode()
    request, result = stage(kind, url, body)
    assert request.body == body
    assert result.skipped and result.skip_reason == "number_would_change"
    assert not result.details.get("injected_tokens")
    assert vault_bridge.inject_vault_context(body, adapter=kind()) == (body, 0, [])


@forms
@pytest.mark.parametrize("number", KEPT, ids=lambda n: n[:25])
def test_another_request_still_gets_the_text(stage, kind, url, form, number):
    request, result = stage(kind, url, (form % (QUESTION, number)).encode())
    assert b"VAULT TEXT" in request.body
    assert f'"n": {number}'.encode() in request.body
    assert not result.skipped and result.details["injected_tokens"] > 0
    json.loads(request.body)


@forms
@pytest.mark.parametrize("number", EQUAL)
def test_another_spelling_of_a_number_still_gets_the_text(stage, kind, url, form, number):
    request, result = stage(kind, url, (form % (QUESTION, number)).encode())
    assert b"VAULT TEXT" in request.body
    assert not result.skipped and result.details["injected_tokens"] > 0
    sent = json.loads(request.body, parse_float=Decimal, parse_int=Decimal)
    assert (sent.get("metadata") or sent["generationConfig"])["n"] == Decimal(number)


def test_a_number_in_a_text_does_not_count(stage):
    kind, url, form = FORMS[0]
    request, result = stage(kind, url, (form % (QUESTION + " 1e400 NaN", "1")).encode())
    assert b"VAULT TEXT" in request.body and not result.skipped


@forms
@pytest.mark.parametrize("front", ["", r"<system-reminder>Today is Sunday.</system-reminder>\n"])
def test_vault_text_comes_without_the_directive(stage, tmp_path, kind, url, form, front):
    config = SpendGuardConfig()
    config.audit_db_path = str(tmp_path / "guard.db")
    config.rolling_caps_enabled = False
    body = (form % (front + "[TPK: max=$5] " + QUESTION, "1")).encode()
    context = prepare_inbound(body, "m", "s", {}, config=config).context
    assert context.tip_directive.max_cost_usd == 5
    request, _ = stage(kind, url, context.forward_body)
    assert b"VAULT TEXT" in request.body and QUESTION.encode() in request.body
    assert b"TPK" not in request.body and request.body.count(b"Sunday") == bool(front)
