# SPDX-License-Identifier: Apache-2.0
"""A change of the configuration file does not switch off the limits of a running proxy."""

from __future__ import annotations

import json

import pytest

from tokenpak.core import config_loader

LIMIT = "rolling_caps_per_fleet_max_tokens_total: 1"
BODY = json.dumps(
    {
        "model": "claude-haiku-4-5",
        "max_tokens": 10,
        "messages": [{"role": "user", "content": "hello"}],
    }
).encode()


def _ask(proxy):
    return proxy.send(
        "POST",
        "/v1/messages",
        BODY,
        {"x-api-key": "synthetic-only"},
    )


def _assert_the_limit_refuses(proxy):
    answer = _ask(proxy)
    # Not only 402: an error of the guard itself has this status too.
    assert (answer.status, b"per_fleet_tokens_total" in answer.body) == (402, True), answer.body
    assert proxy.received == []


@pytest.fixture
def home(tmp_path, monkeypatch):
    for name in ("HOME", "USERPROFILE"):
        monkeypatch.setenv(name, str(tmp_path))
    for name in ("HOME", "CONFIG", "SPEND_GUARD_ENABLED", "SPEND_GUARD_RESERVATIONS_ENABLED"):
        monkeypatch.delenv(f"TOKENPAK_{name}", raising=False)
    monkeypatch.setattr(config_loader, "_config", None)
    (tmp_path / ".tpk").mkdir()
    return tmp_path / ".tpk"


@pytest.mark.parametrize("named", [True, False], ids=["named file", "file of the home"])
@pytest.mark.parametrize("store", ["true", "false", "by variable"])
@pytest.mark.parametrize(
    "later",
    [
        None,
        "",
        "# nothing\n",
        "port: 1\n",
        f"spend_guard: {{{LIMIT}}}\n",
        "spend_guard: {warn_tokens: 5}\n",
        "tip_spend_guard: {rolling_caps: {per_fleet: {max_tokens_total: null}}}\n",
    ],
    ids=[
        "deleted",
        "empty",
        "comment",
        "without the section",
        "without the store",
        "without the limit",
        "without a value",
    ],
)
def test_the_limit_stays(recording_proxy, home, monkeypatch, named, store, later):
    path = home / "config.yaml"
    if named:
        monkeypatch.setenv("TOKENPAK_CONFIG", str(path))
    if store == "by variable":
        monkeypatch.setenv("TOKENPAK_SPEND_GUARD_RESERVATIONS_ENABLED", "1")
    audit = json.dumps(str(home / "guard.db"))
    switch = f"reservations_enabled: {store}, " if store in ("true", "false") else ""
    path.write_text(f"spend_guard: {{{switch}{LIMIT}, audit_db_path: {audit}}}\n")
    config_loader.load_config()  # The proxy reads the file at its start.
    _assert_the_limit_refuses(recording_proxy)
    if later is None:
        path.unlink()
    else:
        path.write_text(later)
    if later is None and named:
        # The guard can also refuse because the named file is missing.
        assert _ask(recording_proxy).status == 402
        assert recording_proxy.received == []
    else:
        _assert_the_limit_refuses(recording_proxy)


def test_a_file_that_is_right_again_works(recording_proxy, home):
    path = home / "config.yaml"
    audit = json.dumps(str(home / "guard.db"))
    right = f"reservations_enabled: true, audit_db_path: {audit}"
    path.write_text(f"spend_guard: {{{right}, nope: 1}}")
    config_loader.load_config()
    assert _ask(recording_proxy).status == 402
    path.write_text(f"spend_guard: {{{right}}}")
    assert _ask(recording_proxy).status == 200


@pytest.mark.parametrize("where", ["config.json", ".tokenpak/config.yaml"])
def test_the_limit_stays_when_another_file_takes_over(recording_proxy, home, where):
    path = home / "config.yaml"
    audit = json.dumps(str(home / "guard.db"))
    path.write_text(f"spend_guard: {{reservations_enabled: true, {LIMIT}, audit_db_path: {audit}}}")
    config_loader.load_config()
    other = (home.parent if "/" in where else home) / where
    other.parent.mkdir(exist_ok=True)
    other.write_text('{"spend_guard": {"warn_tokens": 5}, "port": 1}')
    path.write_text("")
    _assert_the_limit_refuses(recording_proxy)


@pytest.mark.parametrize("nested", [True, False])
@pytest.mark.parametrize("store", [True, False])
@pytest.mark.parametrize(
    "text",
    [
        "port: 1\n",
        "spend_guard: {rolling_caps: {per_agent: {max_tokens_total: 9}}}\n",
        "tip_spend_guard: {warn_tokens: 5, rolling_caps_per_fleet_max_tokens_total: null}\n",
        None,
    ],
    ids=["no guard", "nested", "other name", "named file is missing"],
)
def test_the_limit_of_an_older_file_stays(recording_proxy, home, monkeypatch, text, store, nested):
    """A ``config.json`` beside a ``config.yaml`` that does not set the limit."""
    guard = {"reservations_enabled": store, "audit_db_path": str(home / "guard.db")}
    if nested:
        guard["rolling_caps"] = {"per_fleet": {"max_tokens_total": 1}}
    else:
        guard["rolling_caps_per_fleet_max_tokens_total"] = 1
    (home / "config.json").write_text(json.dumps({"spend_guard": guard}))
    if text:
        (home / "config.yaml").write_text(text)
    else:
        monkeypatch.setenv("TOKENPAK_CONFIG", str(home / "missing.yaml"))
    config_loader.load_config()
    _assert_the_limit_refuses(recording_proxy)
