# SPDX-License-Identifier: Apache-2.0
"""Doctor and soft uninstall agree on spellings of the TokenPak loopback route.

``tokenpak doctor`` reports Claude Code as routed through TokenPak when
``ANTHROPIC_BASE_URL`` names the proxy, however it is spelled. Soft uninstall
must recognize the same spellings, or it leaves a route that points Claude
Code at a stopped proxy. Endpoints that differ in scheme, host, effective
port, path, credentials or query are someone else's and must survive.
"""

from __future__ import annotations

import json

import pytest

from tests.cli.test_uninstall_claude_settings import seed_legacy_claude_route
from tests.cli.test_uninstall_claude_settings import settings_path as settings_path
from tokenpak.cli.commands import doctor, install, integrate, setup, uninstall

CANONICAL = "http://127.0.0.1:8766"
OPENAI_PROXY = "http://127.0.0.1:8767"
USER_GATEWAY = "https://gateway.example.invalid"

ROUTE_SPELLINGS = [
    pytest.param(CANONICAL, id="canonical"),
    pytest.param("http://localhost:8766", id="localhost"),
    pytest.param("http://127.0.0.1:8766/", id="trailing-slash"),
    pytest.param("http://localhost:8766/", id="localhost-trailing-slash"),
    pytest.param("http://LOCALHOST:8766", id="uppercase-localhost"),
    pytest.param("http://LocalHost:8766", id="mixed-case-localhost"),
    pytest.param("http://LOCALHOST:8766/", id="uppercase-localhost-trailing-slash"),
    pytest.param("HTTP://LOCALHOST:8766//", id="uppercase-scheme-and-host-double-slash"),
    pytest.param(" http://LOCALHOST:8766/ ", id="padded-uppercase-trailing-slash"),
]

UNRELATED_ENDPOINTS = [
    pytest.param("http://localhost.example.invalid:8766", id="lookalike-localhost-host"),
    pytest.param("http://127.0.0.1.example.invalid:8766", id="lookalike-loopback-host"),
    pytest.param("http://LOCALHOST:8766@gateway.example.invalid/", id="lookalike-userinfo"),
    pytest.param("http://127.0.0.1:8766@gateway.example.invalid", id="lookalike-userinfo-ip"),
    pytest.param("http://127.0.0.1:9000", id="other-loopback-port"),
    pytest.param("http://LOCALHOST:9000/", id="other-loopback-port-spelled"),
    pytest.param("http://localhost", id="loopback-default-port"),
    pytest.param("http://127.0.0.1:8767", id="openai-proxy-port"),
    pytest.param("https://localhost:8766", id="other-scheme"),
    pytest.param("http://127.0.0.1:8766/v1", id="loopback-path"),
    pytest.param("http://LOCALHOST:8766/other/", id="loopback-path-spelled"),
    pytest.param("http://127.0.0.1:8766/?route=other", id="loopback-query"),
    pytest.param("http://user@localhost:8766", id="loopback-credentials"),
    pytest.param(USER_GATEWAY, id="custom-gateway"),
    pytest.param("https://GATEWAY.example.invalid/", id="custom-gateway-spelled"),
]

UNROUTED_ONLY = "Un-route Claude Code settings.json [not routed (idempotent)]"
ACTIVE = "Un-route Claude Code settings.json [active → un-route]"


@pytest.fixture(autouse=True)
def default_proxy_urls(monkeypatch):
    """Pin the URLs read from the environment at import time to their defaults."""
    monkeypatch.setattr(doctor, "CANONICAL_PROXY_URL", CANONICAL)
    monkeypatch.setattr(install, "PROXY_URL", CANONICAL)
    monkeypatch.setattr(setup, "PROXY_URL", CANONICAL)
    monkeypatch.setattr(setup, "OPENAI_PROXY_URL", OPENAI_PROXY)
    monkeypatch.setattr(setup, "detect_openai", lambda: False)


def _files(settings_path):
    return {p.name: p.read_bytes() for p in settings_path.parent.glob("settings.json*")}


def _write(settings_path, settings):
    settings_path.write_text(json.dumps(settings), encoding="utf-8")


def _set_live_url(url):
    live = install._load_settings_for_update()
    live["env"]["ANTHROPIC_BASE_URL"] = url
    install._atomic_write_settings(live)


def _plan(capsys):
    assert uninstall.run_uninstall(soft=True, dry_run=True, output_json=True) == 0
    return json.loads(capsys.readouterr().out)["operations"][0]["op"]


def _run(capsys):
    assert uninstall.run_uninstall(soft=True, output_json=True) == 0
    return json.loads(capsys.readouterr().out)["operations"][0]["outcome"]


def _uninstall_and_repeat(settings_path, capsys):
    """Dry-run, uninstall, then prove a repeat run changes nothing."""
    before = _files(settings_path)
    assert _plan(capsys) == ACTIVE
    assert _files(settings_path) == before
    assert _run(capsys) == "done"
    after = _files(settings_path)
    assert _plan(capsys) == UNROUTED_ONLY
    assert _run(capsys) == "noop"
    assert _files(settings_path) == after
    return install._load_settings_for_update()


def _assert_left_alone(settings_path, capsys):
    before = _files(settings_path)
    assert _plan(capsys) == UNROUTED_ONLY
    assert _run(capsys) == "noop"
    assert _files(settings_path) == before


def _route(router, url=None):
    """Route through an entry point with its default URL unless *url* is given.

    Defaults are passed explicitly: the functions bind theirs at import time.
    """
    if router == "install":
        install.configure_settings(proxy_url=url or CANONICAL)
    elif router == "integrate":
        assert integrate._apply_claude_code(url or "http://localhost:8766").ok
    else:
        setup.configure_claude_code(proxy_url=url or CANONICAL, openai_proxy_url=OPENAI_PROXY)


@pytest.mark.parametrize("url", ROUTE_SPELLINGS)
def test_doctor_and_uninstall_agree_on_route_spellings(settings_path, capsys, url):
    _write(settings_path, {"env": {"ANTHROPIC_BASE_URL": url, "USER_SETTING": "keep"}, "x": 1})

    assert doctor._route_state() == ("active", url.strip())
    assert _uninstall_and_repeat(settings_path, capsys) == {
        "env": {"USER_SETTING": "keep"},
        "x": 1,
    }
    assert doctor._route_state() == ("not routed", None)


@pytest.mark.parametrize("url", UNRELATED_ENDPOINTS)
def test_unrelated_endpoints_survive_both_commands(settings_path, capsys, url):
    _write(settings_path, {"env": {"ANTHROPIC_BASE_URL": url, "USER_SETTING": "keep"}})

    assert doctor._route_state() == ("other", url)
    _assert_left_alone(settings_path, capsys)


@pytest.mark.parametrize(
    ("value", "state"),
    [
        pytest.param("http://[::1", "other", id="unclosed-ipv6"),
        pytest.param("http://localhost:99999", "other", id="port-out-of-range"),
        pytest.param("http://localhost:port", "other", id="port-not-numeric"),
        pytest.param("localhost:8766", "other", id="no-scheme"),
        pytest.param("127.0.0.1:8766", "other", id="no-scheme-ip"),
        pytest.param("http://:8766", "other", id="no-host"),
        pytest.param("", "not routed", id="empty"),
        pytest.param("   ", "not routed", id="blank"),
        pytest.param(None, "not routed", id="null"),
        pytest.param(8766, "other", id="number"),
        pytest.param(-1, "other", id="negative"),
        pytest.param(8766.5, "other", id="fractional"),
        pytest.param(float("nan"), "other", id="nan"),
        pytest.param(float("inf"), "other", id="infinity"),
        pytest.param(float("-inf"), "other", id="negative-infinity"),
        pytest.param(True, "other", id="true"),
        pytest.param(False, "not routed", id="false"),
        pytest.param([CANONICAL], "other", id="list"),
        pytest.param({"url": CANONICAL}, "other", id="object"),
    ],
)
def test_malformed_and_non_string_values_are_left_alone(settings_path, capsys, value, state):
    _write(settings_path, {"env": {"ANTHROPIC_BASE_URL": value}})

    assert doctor._route_state()[0] == state
    _assert_left_alone(settings_path, capsys)


@pytest.mark.parametrize(
    "settings",
    [
        pytest.param({"env": CANONICAL}, id="env-string"),
        pytest.param({"env": [CANONICAL]}, id="env-list"),
        pytest.param({"env": None}, id="env-null"),
        pytest.param({"env": {"USER_SETTING": "keep"}}, id="key-missing"),
        pytest.param({"ANTHROPIC_BASE_URL": CANONICAL}, id="top-level-key"),
    ],
)
def test_route_outside_env_object_is_left_alone(settings_path, capsys, settings):
    _write(settings_path, settings)

    assert doctor._route_state() == ("not routed", None)
    _assert_left_alone(settings_path, capsys)


@pytest.mark.parametrize("encoding", ["utf-8", "utf-8-sig", "utf-16", "utf-32"])
@pytest.mark.parametrize("url", [CANONICAL, "http://LOCALHOST:8766/"])
def test_both_commands_read_the_same_encodings(settings_path, capsys, encoding, url):
    settings = {"env": {"ANTHROPIC_BASE_URL": url, "USER_SETTING": "kept \u00e9"}}
    settings_path.write_bytes(json.dumps(settings, ensure_ascii=False).encode(encoding))

    assert doctor._route_state() == ("active", url)
    assert _uninstall_and_repeat(settings_path, capsys) == {"env": {"USER_SETTING": "kept \u00e9"}}


@pytest.mark.parametrize(
    "content",
    [
        pytest.param(b"[]", id="top-level-list"),
        pytest.param(json.dumps(CANONICAL).encode(), id="top-level-string"),
        pytest.param(b"null", id="top-level-null"),
        pytest.param(b"{", id="truncated"),
        pytest.param(b'{"env": {"ANTHROPIC_BASE_URL": "http://127.0.0.1:8766",}}', id="comma"),
        pytest.param(b"\xff\xfe\x00", id="bad-utf-16"),
    ],
)
def test_unreadable_settings_are_unknown_to_both_commands(settings_path, capsys, content):
    settings_path.write_bytes(content)

    assert doctor._route_state() == ("unknown", None)
    assert _plan(capsys) == "Un-route Claude Code settings.json [unreadable → left unchanged]"
    assert uninstall.run_uninstall(soft=True, output_json=True) == 1
    assert json.loads(capsys.readouterr().out)["operations"][0]["outcome"] == "fail"
    assert settings_path.read_bytes() == content


# ---------------------------------------------------------------------------
# Ownership sequences: spelling must not change who owns a value.
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("backup_kind", ["timestamped", "legacy"])
@pytest.mark.parametrize("router", ["install", "integrate", "setup"])
@pytest.mark.parametrize("url", ROUTE_SPELLINGS)
def test_route_spelling_found_before_routing_is_not_restored(
    settings_path, capsys, url, router, backup_kind
):
    """A loopback route in the backup is TokenPak's in any spelling."""
    _write(settings_path, {"env": {"ANTHROPIC_BASE_URL": url, "USER_SETTING": "keep"}})
    if backup_kind == "legacy":
        seed_legacy_claude_route(router, CANONICAL)
        for backup in settings_path.parent.glob("settings.json.bak.*"):
            backup.rename(settings_path.with_suffix(".json.bak"))
    else:
        _route(router)

    assert _uninstall_and_repeat(settings_path, capsys) == {"env": {"USER_SETTING": "keep"}}
    assert doctor._route_state() == ("not routed", None)


@pytest.mark.parametrize("router", ["install", "integrate", "setup"])
@pytest.mark.parametrize("url", ROUTE_SPELLINGS)
def test_user_respelling_of_the_route_is_removed(settings_path, capsys, url, router):
    _write(settings_path, {"env": {"USER_SETTING": "keep"}})
    _route(router)
    _set_live_url(url)

    assert doctor._route_state()[0] == "active"
    assert _uninstall_and_repeat(settings_path, capsys) == {"env": {"USER_SETTING": "keep"}}


@pytest.mark.parametrize("router", ["install", "integrate", "setup"])
@pytest.mark.parametrize("url", ROUTE_SPELLINGS)
def test_second_routing_walks_back_to_user_gateway(settings_path, capsys, url, router):
    """Install, re-spell the route, install again: the user's gateway returns."""
    _write(settings_path, {"env": {"ANTHROPIC_BASE_URL": USER_GATEWAY, "USER_SETTING": "keep"}})
    seed_legacy_claude_route(router, CANONICAL)
    _set_live_url(url)
    _route(router)
    backups = {k: v for k, v in _files(settings_path).items() if k != "settings.json"}

    assert _uninstall_and_repeat(settings_path, capsys) == {
        "env": {"ANTHROPIC_BASE_URL": USER_GATEWAY, "USER_SETTING": "keep"}
    }
    assert {k: v for k, v in _files(settings_path).items() if k != "settings.json"} == backups


@pytest.mark.parametrize("url", UNRELATED_ENDPOINTS)
def test_user_edit_to_unrelated_endpoint_is_kept(settings_path, capsys, url):
    """After modern setup (with pinned route provenance), the user's own endpoint is kept."""
    _write(settings_path, {"env": {"USER_SETTING": "keep"}})
    _route("setup")
    _set_live_url(url)

    assert doctor._route_state() == ("other", url)
    assert _uninstall_and_repeat(settings_path, capsys) == {
        "env": {"ANTHROPIC_BASE_URL": url, "USER_SETTING": "keep"}
    }
    assert doctor._route_state() == ("other", url)


@pytest.mark.parametrize("url", UNRELATED_ENDPOINTS)
def test_legacy_setup_user_edit_to_unrelated_endpoint_is_left_alone(settings_path, capsys, url):
    """After a legacy route without a profile or route marker, settings stay untouched."""
    _write(settings_path, {"env": {"USER_SETTING": "keep"}})
    seed_legacy_claude_route("setup", CANONICAL)
    _set_live_url(url)

    assert doctor._route_state() == ("other", url)
    _assert_left_alone(settings_path, capsys)


@pytest.mark.parametrize("router", ["install", "integrate", "setup"])
@pytest.mark.parametrize("url", UNRELATED_ENDPOINTS)
def test_unrelated_endpoint_from_earlier_cycle_is_restored(settings_path, capsys, url, router):
    _write(settings_path, {"env": {"ANTHROPIC_BASE_URL": url, "USER_SETTING": "keep"}})
    seed_legacy_claude_route(router, CANONICAL)

    assert _uninstall_and_repeat(settings_path, capsys) == {
        "env": {"ANTHROPIC_BASE_URL": url, "USER_SETTING": "keep"}
    }
    assert doctor._route_state() == ("other", url)


@pytest.mark.parametrize("router", ["install", "integrate"])
@pytest.mark.parametrize("url", ["http://localhost:9000", "http://LOCALHOST:9000/"])
def test_value_another_cycle_wrote_is_not_ownership(settings_path, capsys, url, router):
    """A custom proxy URL from an earlier cycle is the user's once that cycle is gone."""
    _route(router, "http://localhost:9000")
    assert _run(capsys) == "done"
    _write(settings_path, {"env": {"ANTHROPIC_BASE_URL": url, "USER_SETTING": "keep"}})

    assert doctor._route_state() == ("other", url)
    _assert_left_alone(settings_path, capsys)


@pytest.mark.parametrize("url", ["http://LOCALHOST:9000/", "http://localhost:9000"])
def test_process_proxy_url_respelling_is_not_ownership(settings_path, capsys, monkeypatch, url):
    """Only the loopback defaults match by endpoint, not this process's proxy URL."""
    monkeypatch.setattr(install, "PROXY_URL", "http://127.0.0.1:9000")
    monkeypatch.setattr(setup, "PROXY_URL", "http://127.0.0.1:9000")
    _write(settings_path, {"env": {"ANTHROPIC_BASE_URL": url, "USER_SETTING": "keep"}})

    _assert_left_alone(settings_path, capsys)
