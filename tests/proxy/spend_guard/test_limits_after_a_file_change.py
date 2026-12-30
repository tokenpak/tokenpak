# SPDX-License-Identifier: Apache-2.0
"""A change of the configuration file does not switch off the limits of a running proxy."""

from __future__ import annotations

import json

import pytest

from tests.proxy.spend_guard.conftest import insert_request
from tokenpak.core import config_loader
from tokenpak.proxy.guard_snapshot_endpoint import _effective_config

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


@pytest.mark.parametrize(
    ("wrong", "right"),
    [
        ("nope: 1", ""),
        ("reservation_ttl_seconds: abc", ""),
        ("default_context_window_percent: 200", ""),
        ("hard_stop_context_window_percent: 50", ""),
        ("rolling_caps_per_fleet_max_tokens_total: -1", ""),
        ("rolling_caps_window_seconds: abc", ""),
        (
            "default_context_window_percent: 99, hard_stop_context_window_percent: 99, "
            "rolling_caps_per_fleet_max_tokens_total: 1",
            "hard_stop_context_window_percent: 95, rolling_caps_per_fleet_max_tokens_total: 900000",
        ),
    ],
)
def test_a_file_that_is_right_again_works(recording_proxy, home, wrong, right):
    path = home / "config.yaml"
    audit = json.dumps(str(home / "guard.db"))
    always = f"reservations_enabled: true, audit_db_path: {audit}"
    path.write_text(f"spend_guard: {{{always}, {wrong}}}")
    config_loader.load_config()
    first = _ask(recording_proxy).status
    assert first == 402 or "window_seconds" in wrong  # The guard ignores this one.
    path.write_text(f"spend_guard: {{{always}, {right}}}")
    assert _ask(recording_proxy).status == 200


@pytest.mark.parametrize(("seconds", "later"), [(1, 3600), (3600, 3600), (7200, 7200)])
def test_a_removed_window_makes_no_limit_weaker(home, seconds, later):
    path = home / "config.yaml"
    path.write_text(f"spend_guard: {{{LIMIT}, rolling_caps_window_seconds: {seconds}}}")
    config_loader.load_config()
    assert _effective_config().rolling_caps_window_seconds == seconds
    path.write_text(f"spend_guard: {{{LIMIT}}}")
    assert _effective_config().rolling_caps_window_seconds == later


@pytest.mark.parametrize("wrong", ["1d", "''", "[]", "true", ".inf", "null"])
def test_a_wrong_window_hides_no_longer_one(home, wrong):
    path = home / "config.yaml"
    day = "rolling_caps_window_seconds: 86400"
    path.write_text(f"spend_guard: {{{day}, rolling_caps: {{window_seconds: {wrong}}}}}")
    (home / "config.json").write_text('{"spend_guard": {"warn_tokens": 5}}')
    assert _effective_config().rolling_caps_window_seconds == 86400
    path.write_text(f"spend_guard: {{rolling_caps_window_seconds: {wrong}}}")
    (home / "config.json").write_text('{"spend_guard": {"rolling_caps_window_seconds": 86400}}')
    assert _effective_config().rolling_caps_window_seconds == 86400


@pytest.mark.parametrize(("spent", "status"), [(4.99, 402), (4.9, 200)])
def test_a_damaged_window_forgets_no_spend(recording_proxy, home, tmp_path, spent, status):
    """The window was a day at the start. Another section still has one of two hours."""

    def write(window):
        guard = {
            "reservations_enabled": True,
            "audit_db_path": str(home / "guard.db"),
            "rolling_caps": {"window_seconds": 7200, "per_fleet": {"max_cost_usd": 5}},
        }
        new = {"rolling_caps": {"window_seconds": window}}
        (home / "config.yaml").write_text(json.dumps({"spend_guard": guard, "tokenpak_guard": new}))

    write(86400)
    config_loader.load_config()
    write("1d")
    insert_request(str(tmp_path / "monitor.db"), "earlier", spent, seconds_ago=3 * 3600)
    body = {**json.loads(BODY), "max_tokens": 4000}  # Reserves about 2 cents.
    answer = recording_proxy.send(
        "POST", "/v1/messages", json.dumps(body).encode(), {"x-api-key": "synthetic-only"}
    )
    assert answer.status == status, answer.body
    assert (b"per_fleet_cost_usd" in answer.body) == (status == 402)


@pytest.mark.parametrize("wrong", ["NaN", -1, ".inf"])
@pytest.mark.parametrize("store", [True, False])
def test_a_damaged_cap_in_an_older_file_alone_keeps_the_valid_one(
    recording_proxy, home, store, wrong
):
    """Without a ``config.yaml`` the same file is the selected one and the older one."""
    cap = "rolling_caps_per_fleet_max_cost_usd"
    guard = {"reservations_enabled": store, "audit_db_path": str(home / "guard.db"), cap: 0.01}
    (home / "config.json").write_text(
        json.dumps({"spend_guard": guard, "tokenpak_guard": {cap: wrong}})
    )
    config_loader.load_config()
    body = {**json.loads(BODY), "max_tokens": 4000}  # About 2 cents, and no agent header.
    answer = recording_proxy.send(
        "POST", "/v1/messages", json.dumps(body).encode(), {"x-api-key": "synthetic-only"}
    )
    assert (answer.status, b"per_fleet_cost_usd" in answer.body) == (402, True), answer.body
    assert recording_proxy.received == []


@pytest.mark.parametrize("switch", ["enabled", "rolling_caps_enabled"])
def test_a_removed_switch_does_not_keep_the_guard_off(recording_proxy, home, switch):
    path = home / "config.yaml"
    audit = json.dumps(str(home / "guard.db"))
    limit = f"reservations_enabled: true, audit_db_path: {audit}, {LIMIT}"
    path.write_text(f"spend_guard: {{{limit}, {switch}: false}}")
    config_loader.load_config()
    assert _ask(recording_proxy).status == 200
    recording_proxy.received.clear()
    path.write_text(f"spend_guard: {{{limit}}}")
    _assert_the_limit_refuses(recording_proxy)


CAP, MORE = "rolling_caps_per_fleet_max_tokens_total", "900000"
NESTED = "rolling_caps: {per_fleet: {max_tokens_total: %s}}"


@pytest.mark.parametrize("older", [False, True], ids=["one file", "with a config.json"])
@pytest.mark.parametrize("store", ["true", "false"])
@pytest.mark.parametrize(
    "text",
    [
        f"spend_guard: {{{NESTED % 1}}}\ntip_spend_guard: {{{CAP}: {MORE}}}\n",
        f"spend_guard: {{{CAP}: {MORE}, {NESTED % 1}}}\n",
        f"spend_guard: {{{NESTED % MORE}}}\ntip_spend_guard: {{{NESTED % 1}}}\n",
        f"spend_guard: {{{CAP}: {MORE}}}\ntip_spend_guard: {{{CAP}: 1}}\n",
        f"spend_guard: {{rolling_caps: {{enabled: false}}}}\ntip_spend_guard: {{{NESTED % 1}}}\n",
        f"spend_guard: {{{CAP}: 1, rolling_caps: {{enabled: false}}}}\n"
        "tip_spend_guard: {warn_tokens: 900000, rolling_caps: }\n",
        *(
            f"spend_guard: {{{CAP}: 1, {NESTED % wrong}}}\n"
            for wrong in ("abc", "[]", "true", "''", "1e6", "'1.5'")
        ),
    ],
)
def test_the_limit_that_wins_in_one_file(recording_proxy, home, text, store, older):
    """The nested name wins, then ``tip_spend_guard``. What is no number hides no limit."""
    audit = json.dumps(str(home / "guard.db"))
    more = f"spend_guard: {{reservations_enabled: {store}, audit_db_path: {audit}, "
    (home / "config.yaml").write_text(text.replace("spend_guard: {", more, 1))
    if older:
        (home / "config.json").write_text('{"spend_guard": {"warn_tokens": 900000}}')
    config_loader.load_config()
    _assert_the_limit_refuses(recording_proxy)


@pytest.mark.parametrize(
    ("config", "older"),
    [
        (f"spend_guard: {{{CAP}: 1, rolling_caps: {{per_fleet_max_tokens_total: {MORE}}}}}", "{}"),
        (f"spend_guard: {{{CAP}: 1, rolling_caps_per_fleet: {{max_tokens_total: {MORE}}}}}", "{}"),
        ("port: 1", '{"spend_guard": [1]}'),
        ("port: 1", '{"tip_spend_guard": "off"}'),
        ("spend_guard: {warn_tokens: 5}", '{"spend_guard": {"rolling_caps": {"nope": 1}}}'),
        (
            "spend_guard: {rolling_caps: {per_flet: {max_tokens_total: 1}}}\n"
            "tip_spend_guard: {rolling_caps: {per_agent: {max_cost_usd: 5}}}",
            "{}",
        ),
    ],
)
def test_a_wrong_guard_section_refuses(recording_proxy, home, config, older):
    (home / "config.yaml").write_text(config)
    (home / "config.json").write_text(older)
    config_loader.load_config()
    assert _ask(recording_proxy).status == 402
    assert recording_proxy.received == []


@pytest.mark.parametrize("scope", ["per_fleet", "per_agent"])
@pytest.mark.parametrize("older", ["{}", '{"spend_guard": {"warn_tokens": 900000}}'])
def test_a_scope_without_a_limit_refuses_nothing(recording_proxy, home, scope, older):
    (home / "config.yaml").write_text(f"spend_guard:\n  rolling_caps:\n    {scope}:\n")
    (home / "config.json").write_text(older)
    config_loader.load_config()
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
        "spend_guard: {rolling_caps_per_fleet_max_tokens_total: 1e6}\n",  # A text in YAML.
        None,
    ],
    ids=["no guard", "nested", "other name", "no number", "named file is missing"],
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
