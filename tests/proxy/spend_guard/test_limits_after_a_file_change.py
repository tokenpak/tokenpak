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


@pytest.mark.parametrize("store", ["true", "false"])
@pytest.mark.parametrize(
    "later",
    [None, "", "# nothing\n", "port: 1\n", f"spend_guard: {{{LIMIT}}}\n"],
    ids=["deleted", "empty", "comment", "without the section", "without the store"],
)
def test_the_limit_stays(recording_proxy, tmp_path, monkeypatch, store, later):
    path = tmp_path / "config.yaml"
    monkeypatch.setenv("TOKENPAK_CONFIG", str(path))
    for name in ("ENABLED", "RESERVATIONS_ENABLED"):
        monkeypatch.delenv(f"TOKENPAK_SPEND_GUARD_{name}", raising=False)
    monkeypatch.setattr(config_loader, "_config", None)
    audit = json.dumps(str(tmp_path / "guard.db"))
    path.write_text(
        f"spend_guard: {{reservations_enabled: {store}, {LIMIT}, audit_db_path: {audit}}}\n"
    )
    config_loader.load_config()  # The proxy reads the file at its start.
    assert _ask(recording_proxy).status == 402
    if later is None:
        path.unlink()
    else:
        path.write_text(later)
    assert _ask(recording_proxy).status == 402
    assert recording_proxy.received == []
