# SPDX-License-Identifier: Apache-2.0
"""TokenPak must not silently replace the destination selected for Claude Code."""

from __future__ import annotations

import json
import threading
from argparse import Namespace
from contextlib import contextmanager
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from urllib.parse import urlsplit

import pytest

from tests._loopback_server import LoopbackHTTPServer
from tokenpak.cli.commands import install, integrate, setup
from tokenpak.sdk.registry import setup_platform


@pytest.fixture
def settings(tmp_path, monkeypatch):
    monkeypatch.setattr(Path, "home", staticmethod(lambda: tmp_path))
    monkeypatch.delenv("ANTHROPIC_BASE_URL", raising=False)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.setattr(integrate, "_is_interactive", lambda: False)
    path = install._settings_path()
    path.parent.mkdir()
    return path


def _args(url="http://localhost:8766"):
    return Namespace(
        client="claude-code",
        proxy_url=url,
        apply=True,
        revert=False,
        all=False,
        tier="standard",
        yes=True,
    )


def _seed(path, address):
    raw = json.dumps({"env": {"ANTHROPIC_BASE_URL": address}, "theme": "dark"}).encode()
    path.write_bytes(raw)
    return raw


@contextmanager
def _local_endpoint():
    seen = []

    class Endpoint(BaseHTTPRequestHandler):
        def do_POST(self):
            seen.append((self.path, self.headers.get("x-api-key")))
            self.send_response(204)
            self.end_headers()

        def log_message(self, *args):
            pass

    with LoopbackHTTPServer(("127.0.0.1", 0), Endpoint) as server:
        thread = threading.Thread(target=server.serve_forever, args=(0.02,), daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}", seen
        finally:
            server.shutdown()
            thread.join(timeout=2)


def test_declined_setup_still_contacts_the_configured_gateway(settings, capsys):
    with _local_endpoint() as (existing, received), _local_endpoint() as (proxy, diverted):
        raw = _seed(settings, existing)
        assert integrate.run_integrate(_args(proxy)) == 1
        assert "ANTHROPIC_BASE_URL" in capsys.readouterr().out
        assert settings.read_bytes() == raw
        assert list(settings.parent.iterdir()) == [settings]
        # A stand-in client resolves the installed setting, then sends a synthetic marker.
        address = urlsplit(json.loads(settings.read_bytes())["env"]["ANTHROPIC_BASE_URL"])
        assert address.hostname == "127.0.0.1"
        connection = HTTPConnection(address.hostname, address.port, timeout=3)
        try:
            connection.request("POST", "/v1/messages", headers={"x-api-key": "fixture-only"})
            assert connection.getresponse().status == 204
        finally:
            connection.close()
        assert received == [("/v1/messages", "fixture-only")]
        assert diverted == []


@pytest.mark.parametrize("source", ["settings", "process"])
@pytest.mark.parametrize("entry", ["integrate", "guided", "setup", "sdk"])
def test_existing_gateway_refusal_is_private_and_write_free(
    settings, source, entry, monkeypatch, capsys
):
    gateway = "https://fixture-marker@gateway.invalid/work?account=example"
    if source == "settings":
        original = _seed(settings, gateway)
    else:
        monkeypatch.setenv("ANTHROPIC_BASE_URL", gateway)
        original = b"{}"
        settings.write_bytes(original)
    if entry == "integrate":
        assert integrate.run_integrate(_args()) == 1
    elif entry == "guided":
        monkeypatch.setattr(integrate, "_tty_confirm", lambda _: True)
        assert integrate._run_guided_form(integrate._find("claude-code"), _args().proxy_url) == 1
    else:
        with pytest.raises(ValueError, match="ANTHROPIC_BASE_URL") as error:
            if entry == "setup":
                setup.run_setup_cmd(Namespace(claude_dir=str(settings.parent)))
            else:
                setup_platform("claude_cli", proxy_url=_args().proxy_url)
        assert "fixture-marker" not in str(error.value)
    captured = capsys.readouterr()
    assert "fixture-marker" not in captured.out + captured.err
    assert "gateway.invalid" not in captured.out + captured.err
    assert settings.read_bytes() == original
    assert list(settings.parent.iterdir()) == [settings]


def test_owned_route_reapplies_until_a_user_changes_it(settings, capsys):
    first, second = "http://localhost:9101", "http://localhost:9102"
    assert integrate.run_integrate(_args(first)) == 0
    assert integrate.run_integrate(_args(second)) == 0
    current = json.loads(settings.read_bytes())
    assert current["env"]["ANTHROPIC_BASE_URL"] == second
    current["env"]["ANTHROPIC_BASE_URL"] = "https://new-choice.invalid"
    settings.write_text(json.dumps(current))
    before = {p.name: p.read_bytes() for p in settings.parent.iterdir()}
    capsys.readouterr()
    assert integrate.run_integrate(_args(first)) == 1
    assert "new-choice.invalid" not in capsys.readouterr().out
    assert {p.name: p.read_bytes() for p in settings.parent.iterdir()} == before


@pytest.mark.parametrize("entry", ["install", "integrate", "setup"])
@pytest.mark.parametrize("address", ["https://gateway.invalid", "http://localhost:9911"])
def test_programmatic_routes_cannot_replace_a_user_gateway(settings, entry, address):
    before = _seed(settings, address)
    if entry == "integrate":
        result = integrate._apply_claude_code("http://localhost:8766")
        assert not result.ok
        assert "ANTHROPIC_BASE_URL" in result.summary
    else:
        configure = (
            install.configure_settings if entry == "install" else setup.configure_claude_code
        )
        with pytest.raises(ValueError, match="ANTHROPIC_BASE_URL"):
            configure(proxy_url="http://localhost:8766")
    assert settings.read_bytes() == before
    assert list(settings.parent.iterdir()) == [settings]


def test_matching_an_existing_custom_address_cannot_claim_it(settings):
    target = "https://gateway.invalid"
    before = _seed(settings, target)
    assert not integrate._apply_claude_code(target).ok
    assert settings.read_bytes() == before
    assert list(settings.parent.iterdir()) == [settings]


@pytest.mark.parametrize(
    "target",
    ["https://fixture-marker@example.invalid", "https://example.invalid/?q=fixture-marker"],
)
def test_proxy_url_with_private_components_is_not_saved(settings, target, capsys):
    assert integrate.run_integrate(_args(target)) == 1
    assert "fixture-marker" not in capsys.readouterr().out
    assert not list(settings.parent.iterdir())


def test_confirming_preview_cannot_overwrite_an_intervening_user_choice(settings, monkeypatch):
    def change_address(prompt):
        _seed(settings, "https://changed.invalid")
        return True

    monkeypatch.setattr(integrate, "_tty_confirm", change_address)
    assert integrate._run_guided_form(integrate._find("claude-code"), _args().proxy_url) == 1
    assert (
        json.loads(settings.read_bytes())["env"]["ANTHROPIC_BASE_URL"] == "https://changed.invalid"
    )
    assert list(settings.parent.iterdir()) == [settings]


@pytest.mark.parametrize("record", [None, False, [], {}, "malformed"])
@pytest.mark.parametrize("entry", ["setup", "install", "integrate"])
def test_unrecorded_loopback_gateway_cannot_be_redirected(settings, record, entry):
    env = {"ANTHROPIC_BASE_URL": "http://localhost:8766"}
    if record is not None:
        env[install._INSTALLED_BASE_URL_KEY] = record
    original = json.dumps({"env": env}).encode()
    settings.write_bytes(original)
    new = "http://localhost:9449"
    if entry == "integrate":
        assert not integrate._apply_claude_code(new).ok
    else:
        configure = (
            install.configure_settings if entry == "install" else setup.configure_claude_code
        )
        with pytest.raises(ValueError, match="ANTHROPIC_BASE_URL"):
            configure(proxy_url=new)
    assert settings.read_bytes() == original
    assert list(settings.parent.iterdir()) == [settings]


@pytest.mark.parametrize("invalid", [False, [], {}, 1, "invalid", "\ud800"])
def test_invalid_prior_address_does_not_change_files(settings, invalid):
    original = _seed(settings, invalid)
    with pytest.raises(ValueError, match="ANTHROPIC_BASE_URL"):
        setup.configure_claude_code()
    assert settings.read_bytes() == original
    assert list(settings.parent.iterdir()) == [settings]
