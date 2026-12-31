# SPDX-License-Identifier: Apache-2.0
"""The guide names the requests that TokenPakGuard does not check, and the proxy agrees."""

from pathlib import Path

import pytest

from tokenpak.proxy.provider_paths import _is_guarded_target

_GUIDE = Path(__file__).resolve().parents[3] / "docs" / "tokenpak-guard.md"
_GOOGLE = "https://generativelanguage.googleapis.com/v1beta/"


@pytest.mark.parametrize(
    ("name", "url"),
    [
        ("embeddings", "https://api.openai.com/v1/embeddings"),
        ("token counts", "https://api.anthropic.com/v1/messages/count_tokens"),
        ("token counts", _GOOGLE + "models/gemini-2.5-pro:countTokens"),
        ("cached contents", _GOOGLE + "cachedContents"),
        ("images", "https://api.openai.com/v1/images/generations"),
        ("files", "https://api.openai.com/v1/files"),
        ("the cancel of a batch", "https://api.anthropic.com/v1/messages/batches/b/cancel"),
        ("OpenAI and Google batches", "https://api.openai.com/v1/batches"),
        ("OpenAI and Google batches", _GOOGLE + "models/gemini-2.5-pro:batchGenerateContent"),
        ("addresses that TokenPak does not know", "https://api.openai.com/v1/unknown"),
    ],
)
def test_the_guide_names_each_request_without_a_check(name, url):
    text = " ".join(_GUIDE.read_text(encoding="utf-8").split())
    start = text.find("TokenPakGuard does not check other requests")
    assert start >= 0
    assert name in text[start : text.index("goes out without a hold", start)]
    assert not _is_guarded_target("POST", url)


@pytest.mark.parametrize(
    "path",
    [
        "messages",
        "messages/batches",
        "messages/a-new-name",
        "chat/completions",
        "completions",
        "responses",
    ],
)
def test_the_requests_that_the_guide_calls_checked_are_checked(path):
    text = " ".join(_GUIDE.read_text(encoding="utf-8").split())
    assert "for other `POST` requests below `messages`, such as a new Anthropic batch" in text
    assert _is_guarded_target("POST", "https://api.example.com/v1/" + path)
