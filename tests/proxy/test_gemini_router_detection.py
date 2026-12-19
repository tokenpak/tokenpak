# SPDX-License-Identifier: Apache-2.0
"""Verify ProviderRouter routes all Gemini CLI request shapes to Google upstream."""

from __future__ import annotations

import json

import pytest

from tokenpak.proxy.router import ProviderRouter


@pytest.mark.parametrize(
    ("path", "headers"),
    [
        ("/v1beta/models/gemini-2.5-pro:generateContent", {}),
        ("/v1beta/models/gemini-2.5-pro:streamGenerateContent?alt=sse", {}),
        ("/v1beta/models/gemini-2.5-flash:countTokens", {}),
        ("/v1beta/models/gemini-embedding-001:embedContent", {}),
        ("/v1beta/models/gemini-2.5-pro", {}),
        ("/v1/models/gemini-2.5-pro:streamGenerateContent", {}),
        ("/v1/models/gemini-2.5-flash:countTokens", {}),
        ("/v1/models/gemini-embedding-001:embedContent", {}),
        ("/v1beta/cachedContents", {"x-goog-api-key": "test-key"}),
    ],
)
def test_gemini_cli_endpoints_route_to_google(path, headers):
    router = ProviderRouter()
    result = router.route(path, headers)
    assert result.provider == "google"
    assert result.base_url == "https://generativelanguage.googleapis.com"
    assert result.full_url == f"https://generativelanguage.googleapis.com{path}"


# ── Precedence against the merge base ───────────────────────────────────────
#
# An ``x-goog-api-key`` header decides only when nothing else does: Anthropic
# headers, a body model and a Bearer token keep the precedence they had before
# this change. Operations are read from the path, never from the query string.

_GOOG = {"x-goog-api-key": "test-key"}
_ANTHROPIC_KEY = {"x-api-key": "test-key"}
_ANTHROPIC_VERSION = {"anthropic-version": "2023-06-01"}
_BEARER = {"authorization": "Bearer test-token"}


def _model(name: str) -> bytes:
    return json.dumps({"model": name}).encode()


# Each expected provider here is what the merge base (ad9b6ea3) gives.
SAME_AS_BASE = [
    ("/v1/foo", {**_GOOG, **_ANTHROPIC_KEY}, None, "anthropic"),
    ("/v1/foo", _GOOG, _model("claude-sonnet-4-6"), "anthropic"),
    ("/v1/foo", _GOOG, _model("gpt-4o"), "openai"),
    ("/v1/foo", _GOOG, _model("o3-mini"), "openai"),
    ("/v1/foo", _GOOG, _model("gpt-5-codex"), "openai-codex"),
    ("/v1/foo", {**_GOOG, **_BEARER}, None, "openai"),
    ("/v1/models/x?q=countTokens", _BEARER, None, "openai"),
    ("/v1/models/x?q=embedContent", _BEARER, None, "openai"),
    ("/v1/models/x?q=batchEmbedContents", _BEARER, None, "openai"),
    ("/v1/models/x?q=countTokens", {}, None, "anthropic"),
    ("/v1/foo?next=/v1beta/models/x", _BEARER, None, "openai"),
    ("/v1/foo?next=/v1beta/models/x", {}, None, "anthropic"),
    ("/v1beta/models/gemini-2.5-pro:generateContent", _ANTHROPIC_KEY, None, "google"),
    ("/v1/models/x:generateContentX", _BEARER, None, "google"),
    ("/v1/models/x:COUNTTOKENS", _BEARER, None, "openai"),
    ("/v1/models/x:counttokens", {}, None, "anthropic"),
    ("/v1/models/x/countTokens", _BEARER, None, "openai"),
    ("/v1/models/countTokens:list", _BEARER, None, "openai"),
    ("/v1/foo/countTokens", _BEARER, None, "openai"),
    ("/v1/foo", {"x-goog-api-key": ""}, None, "anthropic"),
    ("/v1/foo", {}, None, "anthropic"),
    ("/v1/foo", _BEARER, None, "openai"),
    ("/v1/messages", _GOOG, None, "anthropic"),
    ("/v1/chat/completions", _GOOG, None, "openai"),
    ("/v1/responses", _GOOG, None, "openai"),
    ("/googleapis/v1/models/x", _BEARER, None, "google"),
    # An operation outside a ``/models/`` path is not a Gemini operation.
    ("/v1/x:generateContent", _BEARER, None, "openai"),
    ("/v1/files/x:countTokens", _BEARER, None, "openai"),
    ("/v1/tunedModels/x:embedContent", {}, None, "anthropic"),
    ("/v1/x:streamGenerateContent", {}, None, "anthropic"),
]

# Only Google has these paths, so no header, key or body sends them elsewhere.
GOOGLE_PATHS = [
    ("/v1beta/cachedContents", {**_GOOG, **_ANTHROPIC_KEY}, None, "google"),
    ("/v1beta/cachedContents", {**_GOOG, **_ANTHROPIC_VERSION}, None, "google"),
    ("/v1beta/models/gemini-2.5-pro", _ANTHROPIC_KEY, None, "google"),
    ("/v1beta/models/gemini-2.5-pro", _ANTHROPIC_VERSION, None, "google"),
    ("/v1beta/models/gemini-2.5-pro", _BEARER, None, "google"),
    ("/v1beta/models/gemini-2.5-pro", {}, _model("gpt-4o"), "google"),
    ("/v1beta/models/gemini-2.5-pro", {}, _model("claude-x"), "google"),
    ("/v1beta/openai/chat/completions", _BEARER, _model("gpt-4o"), "google"),
    ("/v1alpha/models", _BEARER, None, "google"),
    ("/upload/v1beta/files", _BEARER, None, "google"),
    ("/upload/v1/files", _ANTHROPIC_KEY, None, "google"),
]

# What this change adds on purpose: the documented Gemini operations on the
# path (like ``generateContent`` before), and Google-only signals where the
# merge base fell back to its Anthropic default. Base result in the comment.
GEMINI_ADDITIONS = [
    # base: anthropic (default)
    ("/v1/foo", _GOOG, None, "google"),
    ("/v1/foo", {"X-Goog-Api-Key": "k"}, None, "google"),
    ("/v1/foo", _GOOG, b'{"contents": []}', "google"),
    ("/v1/foo?k=1", _GOOG, None, "google"),
    ("/v1beta/models/gemini-embedding-001:batchEmbedContents", {}, None, "google"),
    # base: anthropic (headers): the operation path decides, as generateContent did
    ("/v1/models/gemini-2.5-flash:countTokens", _ANTHROPIC_KEY, None, "google"),
    (
        "/v1beta/models/gemini-2.5-pro:streamGenerateContent?alt=sse",
        {**_ANTHROPIC_KEY, **_BEARER},
        _model("claude-x"),
        "google",
    ),
    # base: openai (Bearer)
    ("/v1/models/gemini-2.5-flash:countTokens", _BEARER, None, "google"),
    ("/v1/models/gemini-embedding-001:embedContent", _BEARER, None, "google"),
    ("/v1beta/models/gemini-embedding-001:batchEmbedContents", _BEARER, None, "google"),
    # base: anthropic (default); the body names a Google embedding model
    (
        "/v1beta/models/text-embedding-004:embedContent",
        _GOOG,
        _model("models/text-embedding-004"),
        "google",
    ),
]


@pytest.mark.parametrize(("path", "headers", "body", "expected"), SAME_AS_BASE)
def test_other_providers_keep_their_precedence(path, headers, body, expected):
    assert ProviderRouter().route(path, headers, body).provider == expected


@pytest.mark.parametrize(
    ("path", "headers", "body", "expected"), [*GEMINI_ADDITIONS, *GOOGLE_PATHS]
)
def test_gemini_requests_route_to_google(path, headers, body, expected):
    assert ProviderRouter().route(path, headers, body).provider == expected


def test_operation_in_query_text_is_not_an_operation():
    """The merge base read ``generateContent`` anywhere, query text included."""
    router = ProviderRouter()
    assert router.route("/v1/models/x?op=generateContent", _BEARER).provider == "openai"
    assert router.route("/v1/models/x?op=generateContent", {}).provider == "anthropic"
    assert router.route("/v1/models/x:generateContent?op=1", {}).provider == "google"


@pytest.mark.parametrize(
    "body",
    [
        b"[1]",
        b'"claude"',
        b"1e400",
        b"NaN",
        b"null",
        b"true",
        b"{}",
        b'{"model": 5}',
        b'{"model": null}',
        b'{"model": true}',
        b'{"model": ["claude"]}',
        b'{"model": {"name": "claude"}}',
        b'{"model": 1.5}',
        b"\xff\xfe",
        b"[" * 100_000,
        b"",
    ],
)
@pytest.mark.parametrize(
    ("headers", "without_model"),
    [({}, "anthropic"), (_GOOG, "google"), (_BEARER, "openai")],
)
def test_a_body_without_a_text_model_is_read_as_no_model(body, headers, without_model):
    """Only a text ``model`` in a JSON object names a provider."""
    result = ProviderRouter().route("/v1/foo", headers, body)
    assert result.provider == without_model
    assert result.model == "unknown"


def test_a_body_model_with_a_lone_surrogate_is_read_as_text():
    result = ProviderRouter().route("/v1/foo", {}, b'{"model": "\\ud800"}')
    assert result.provider == "anthropic"
    assert result.model == "\ud800"


@pytest.mark.parametrize("body", [b"[1]", b'{"model": 5}', b"[" * 100_000])
def test_a_full_url_route_reads_the_same_model(body):
    result = ProviderRouter().route("https://api.example.test/v1/foo", {}, body)
    assert result.model == "unknown"


@pytest.mark.parametrize(
    ("path", "headers", "expected"),
    [
        # A path pattern in the query no longer outranks the real path.
        (
            "/v1beta/models/gemini-2.5-pro:streamGenerateContent?alt=sse&next=/chat/completions",
            _GOOG,
            "google",
        ),
        ("/v1beta/models/gemini-2.5-flash:countTokens?x=/v1/messages", _GOOG, "google"),
        ("/v1beta/models/gemini-embedding-001:embedContent?r=/v1/responses", _GOOG, "google"),
        ("/v1beta/models/gemini-2.5-pro:generateContent?r=/codex/responses", {}, "google"),
        ("/v1/foo?u=/v1/messages", _BEARER, "openai"),
        ("/v1/foo?u=/chat/completions", {}, "anthropic"),
        ("/v1/foo?u=/v1/responses", {}, "anthropic"),
        ("/v1/foo?u=/codex/responses", {}, "anthropic"),
        ("/v1/foo?provider=google", _BEARER, "openai"),
        # The real path still decides, with or without a query.
        ("/v1/messages?beta=true", _BEARER, "anthropic"),
        ("/v1/chat/completions?stream=1", {}, "openai"),
        ("/v1/responses?x=1", {}, "openai"),
        ("/codex/responses?x=1", {}, "openai-codex"),
        ("/google/v1/foo?x=1", _BEARER, "google"),
    ],
)
def test_query_text_never_selects_a_provider(path, headers, expected):
    assert ProviderRouter().route(path, headers).provider == expected
