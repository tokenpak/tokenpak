# SPDX-License-Identifier: Apache-2.0
"""Offline proposals restore only Aider lines and Continue models the installer changed."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from tokenpak._repair_routes import installed, restore
from tokenpak.cli.commands.integrate import _apply_aider, _apply_continue

PROXY = "http://127.0.0.1:8766"
PREVIOUS = b'{"title":"tokenpak-opus", "model":"mine", "custom": {"x":1.00}}'
OWNER = b'{"title": "owned by user", "text": "}, [ \\"models\\":]"}'


@pytest.mark.parametrize(
    ("client", "prior", "count", "legacy_gateway"),
    [
        ("aider", b"", 2, False),
        ("aider", b"# mine\r\nmodel: gpt-4o\nopenai-api-base: https://custom.invalid", 2, True),
        ("aider", b"anthropic-api-base: http://127.0.0.1:8766\n", 2, True),
        ("continue", b"", 3, False),
        ("continue", b' { "models" : [] , "x" : true }\r\n', 3, False),
        ("continue", b'{"models":[' + OWNER + b"," + PREVIOUS + b"]}", 3, True),
    ],
)
def test_matches_real_installer_twice_then_restores_exact_original(
    tmp_path, monkeypatch, client, prior, count, legacy_gateway
):
    monkeypatch.setattr(Path, "home", staticmethod(lambda: tmp_path))
    if client == "aider":
        target, apply = tmp_path / ".aider.conf.yml", _apply_aider
    else:
        target, apply = tmp_path / ".continue/config.json", _apply_continue
    target.parent.mkdir(exist_ok=True)
    if prior:
        target.write_bytes(prior)
    predicted = installed(client, prior, PROXY)
    assert (target.read_bytes() if target.exists() else b"") == prior
    if legacy_gateway:
        # TRU-02: new installers refuse overwriting an unowned gateway, while
        # offline repair still restores exact original bytes for legacy fixtures.
        assert not apply(PROXY).ok
        assert target.read_bytes() == prior
    else:
        assert apply(PROXY).ok
        assert target.read_bytes() == predicted
        assert apply(PROXY).ok
        assert target.read_bytes() == predicted
    assert installed(client, predicted, PROXY) == predicted
    assert restore(client, prior, predicted, predicted) == (prior, count, 0)
    assert restore(client, prior, predicted, prior) == (prior, 0, 0)
    assert restore(client, predicted, predicted, predicted) == (predicted, 0, 0)
    assert target.read_bytes() == (prior if legacy_gateway else predicted)


def test_aider_restores_original_comment_and_preserves_later_edits_and_mixed_endings():
    old = b"openai-api-base: 'https://company.invalid/v1' # user setting"
    prior = old + b"\r\nmodel: foo\r\n"
    applied = installed("aider", prior, PROXY)
    changed = applied.replace(b"model: foo\r\n", b"model: bar  # do not edit\n")
    changed += "# user added café\r\ndark-mode: true".encode()
    result, restored, unresolved = restore("aider", prior, applied, changed)
    assert (restored, unresolved) == (2, 0)
    assert (
        result
        == old + "\r\nmodel: bar  # do not edit\n# user added café\r\ndark-mode: true".encode()
    )
    assert restore("aider", prior, applied, result) == (result, 0, 0)


def test_aider_keeps_replacement_even_if_it_also_uses_a_local_address():
    prior = b"openai-api-base: https://old.invalid/v1\n"
    applied = installed("aider", prior, PROXY)
    user = b"openai-api-base: http://localhost:4444/v1 # different service\n"
    current = user + applied.splitlines(keepends=True)[1]
    assert restore("aider", prior, applied, current) == (user, 1, 1)
    assert restore("aider", prior, applied, user) == (user, 0, 1)
    assert restore("aider", prior, applied, b"") == (b"", 0, 1)


def test_continue_preserves_nested_text_unicode_and_raw_user_tokens_around_removed_models():
    prior = b'{"models":[' + PREVIOUS + b"]}"
    applied = installed("continue", prior, PROXY)
    opus, sonnet, gpt = [json.dumps(m).encode() for m in json.loads(applied)["models"]]
    extra = '{"title":"café","value":1.2500e0,"tab":"\\t"}'.encode()
    prefix = b' \r\n{"other":{"models":[1]},"m\\u006fdels" : ['
    suffix = b'], "x" : ["{,}", {"k":null}] }\t\r\n'
    current = (
        prefix + sonnet + b",\r\n\t" + OWNER + b", " + opus + b"," + gpt + b", " + extra + suffix
    )
    expected = prefix + b"\r\n\t" + OWNER + b", " + PREVIOUS + b", " + extra + suffix
    assert restore("continue", prior, applied, current) == (expected, 3, 0)
    assert restore("continue", prior, applied, expected) == (expected, 0, 0)


@pytest.mark.parametrize("position", [0, 1, 2])
def test_continue_removes_only_new_property_at_every_member_position(position):
    prior = b'{"mine":"unchanged"}'
    applied = installed("continue", prior, PROXY)
    owned = b'"models" : ' + json.dumps(json.loads(applied)["models"]).encode()
    others = [b'  "mine": "user edit"', b'\n\t"new" : {"z": -0.000} ']
    parts = others.copy()
    parts.insert(position, owned)
    current = b"{" + b",".join(parts) + b"}\n"
    expected = b"{" + b",".join(others) + b"}\n"
    assert restore("continue", prior, applied, current) == (expected, 3, 0)


def test_continue_leaves_updated_model_and_existing_matching_entry_untouched():
    matching = json.loads(installed("continue", b"", PROXY))["models"][0]
    prior = json.dumps({"models": [matching]}).encode()
    applied = installed("continue", prior, PROXY)
    mine, edited, other = json.loads(applied)["models"]
    edited["contextLength"] = 256
    current = json.dumps({"models": [other, mine, edited]}, indent=4).encode()
    expected = json.dumps({"models": [mine, edited]}, indent=4).encode()
    assert restore("continue", prior, applied, current) == (expected, 1, 1)
    assert restore("continue", prior, applied, expected) == (expected, 0, 1)


@pytest.mark.parametrize(
    ("client", "bad"),
    [
        ("aider", b"openai-api-base: old\nopenai-api-base: second\n"),
        ("aider", b"'openai-api-base': owned\n"),
        ("aider", b"  anthropic-api-base: indented\n"),
        ("aider", b"openai-api-base: |\n  multiline\n"),
        ("aider", b"openai-api-base:\n  next-line\n"),
        ("aider", b"openai-api-base: &name value\nmodel: *name\n"),
        ("aider", b"openai-api-base: [one]\n"),
        ("aider", b"{model: flow}\n"),
        ("aider", b"<<:\n  openai-api-base: https://gateway.invalid\nmodel: x\n"),
        ("aider", b"model: ended\n...\n"),
        ("aider", b"model: one\n---\nmodel: two\n"),
        ("aider", b"setting: 'unterminated\n"),
        ("aider", b"model: text\rcomment: illegal"),
        ("aider", b"\xff"),
        ("continue", b'{"models":[], "m\\u006fdels":[]}'),
        ("continue", b'{"x":{"nested":0,"nested":1}}'),
        ("continue", b'{"models":[{"title":"tokenpak-opus"},{"title":"tokenpak-opus"}]}'),
        ("continue", b'{"models":[1]}'),
        ("continue", b'{"models":[{"title":[]}]}'),
        ("continue", b'{"models":null}'),
        ("continue", b'{"number":NaN}'),
        ("continue", b'{"number":1e9999}'),
        ("continue", b'{"name":"\\ud800"}'),
        ("continue", b'{"x":1,}'),
        ("continue", b"[]"),
        ("continue", b"\xff"),
    ],
)
def test_ambiguous_input_is_refused_in_each_snapshot(client, bad):
    applied = installed(client, b"", PROXY)
    with pytest.raises(ValueError):
        installed(client, bad, PROXY)
    for args in [(bad, applied, applied), (b"", bad, applied), (b"", applied, bad)]:
        with pytest.raises(ValueError):
            restore(client, *args)


@pytest.mark.parametrize("client", ["aider", "continue"])
def test_refuses_unverified_installation(client):
    applied = installed(client, b"", PROXY)
    changed = applied.replace(b"8766", b"8888", 1)
    with pytest.raises(ValueError):
        restore(client, b"", changed, changed)


@pytest.mark.parametrize(
    "bad",
    [
        None,
        False,
        [],
        {},
        0,
        "",
        "\ud800",
        "https://host\nmodel: word",
        "http://a:b@host",
        "http://host:65536",
    ],
)
def test_invalid_proxy_cannot_change_additional_settings(bad):
    with pytest.raises(ValueError, match="proxy URL"):
        installed("aider", b"", bad)


def test_unknown_client_is_not_a_fallback_and_invalid_bytes_are_refused():
    with pytest.raises(ValueError):
        installed("unknown", b"", PROXY)
    with pytest.raises(ValueError):
        restore("unknown", b"", b"", b"")
    with pytest.raises(ValueError):
        installed("continue", None, PROXY)
