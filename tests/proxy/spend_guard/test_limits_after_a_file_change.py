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
    [None, "", "# nothing\n", "port: 1\n", f"spend_guard: {{{LIMIT}}}\n"],
    ids=["deleted", "empty", "comment", "without the section", "without the store"],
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
    assert _ask(recording_proxy).status == 402
    if later is None:
        path.unlink()
    else:
        path.write_text(later)
    assert _ask(recording_proxy).status == 402
    assert recording_proxy.received == []


@pytest.mark.parametrize("store", ["true", "false"])
def test_the_limit_of_an_older_file_stays(recording_proxy, home, store):
    """A ``config.json`` beside a ``config.yaml`` that does not set the limit."""
    guard = {
        "reservations_enabled": store == "true",
        "rolling_caps_per_fleet_max_tokens_total": 1,
        "audit_db_path": str(home / "guard.db"),
    }
    (home / "config.json").write_text(json.dumps({"spend_guard": guard}))
    (home / "config.yaml").write_text("port: 1\n")
    config_loader.load_config()
    assert _ask(recording_proxy).status == 402
    assert recording_proxy.received == []
