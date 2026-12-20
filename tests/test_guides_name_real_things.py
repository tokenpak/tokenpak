# SPDX-License-Identifier: Apache-2.0
"""The guides name no image, address or command that does not exist."""

from __future__ import annotations

import re
from pathlib import Path

import pytest
import yaml

from tokenpak import _cli_core
from tokenpak.proxy import server

ROOT = Path(__file__).resolve().parents[1]
GUIDES = sorted((ROOT / "docs").rglob("*.md"))
ENTERPRISE = sorted((ROOT / "docs" / "guides" / "enterprise").glob("*.md"))


@pytest.mark.parametrize(
    "pattern",
    [
        r"\btokenpak/tokenpak:",
        r"(?:docker (?:pull|run)|image:?)\s(?:(?!github\.com).)*\btokenpak/tokenpak\b",
        r"charts\.tokenpak\.ai",
    ],
)
def test_no_guide_names_an_image_or_a_chart_that_this_project_does_not_publish(pattern):
    """Somebody else could publish one under this name, and it would get the user's keys."""
    files = [*GUIDES, ROOT / "README.md", ROOT / "docker-compose.yml"]
    found = [f.name for f in files if re.search(pattern, f.read_text(encoding="utf-8"))]
    assert found == []


def test_the_enterprise_guides_name_only_commands_that_work():
    commands = {
        word
        for guide in ENTERPRISE
        for word in re.findall(r"(?m)(?:`|^)tokenpak ([a-z][a-z-]+)", guide.read_text("utf-8"))
    }
    assert {"status", "doctor", "last", "compliance"} <= commands
    assert commands - _cli_core._core_command_names() == set()
    assert not commands & {"audit", "watch"}  # They only say that they do nothing.


@pytest.mark.parametrize(
    ("value", "address"), [(None, "127.0.0.1"), ("", "127.0.0.1"), ("0.0.0.0", "0.0.0.0")]
)
def test_serve_listens_on_the_address_that_the_guides_name(monkeypatch, value, address):
    """The image of the Dockerfile starts ``serve``. On 127.0.0.1 nobody outside reaches it."""
    if value is None:
        monkeypatch.delenv("TOKENPAK_BIND_ADDRESS", raising=False)
    else:
        monkeypatch.setenv("TOKENPAK_BIND_ADDRESS", value)
    started = []
    monkeypatch.setattr("tokenpak.proxy.server.start_proxy", lambda **given: started.append(given))
    monkeypatch.setattr("sys.argv", ["tokenpak", "serve", "--port", "28899"])
    _cli_core.main()
    assert [(given["host"], given["port"]) for given in started] == [(address, 28899)]


@pytest.mark.parametrize(("value", "address"), [("", "127.0.0.1"), ("0.0.0.0", "0.0.0.0")])
def test_an_empty_address_does_not_open_the_proxy(monkeypatch, tmp_path, value, address):
    class Started(Exception):
        pass

    def start(*, host, port):
        raise Started(host)

    monkeypatch.setenv("TOKENPAK_HOME", str(tmp_path))
    monkeypatch.setenv("TOKENPAK_BIND_ADDRESS", value)
    monkeypatch.setattr("tokenpak.proxy.config.apply_profile_to_environ", lambda: None)
    monkeypatch.setattr(server, "ProxyServer", start)
    monkeypatch.setattr("sys.argv", ["tokenpak"])
    with pytest.raises(Started, match=f"^{address}$"):
        server.main()


def test_the_compose_file_gives_the_proxy_an_address_and_a_token():
    compose = yaml.safe_load((ROOT / "docker-compose.yml").read_text(encoding="utf-8"))
    proxy = compose["services"]["tokenpak"]
    assert proxy["environment"]["TOKENPAK_BIND_ADDRESS"] == "0.0.0.0"
    assert proxy["environment"]["TOKENPAK_PROXY_AUTH_TOKEN"] == "${TOKENPAK_PROXY_AUTH_TOKEN:-}"
    inside = proxy["environment"]["TOKENPAK_PORT"]
    assert proxy["ports"] == ["127.0.0.1:${TOKENPAK_PORT:-8766}:" + inside]


def test_an_nginx_example_on_the_same_computer_checks_the_token():
    """The proxy does not: for it, each request of this nginx is a local one."""
    missing = []
    for guide in GUIDES:
        if guide.name == "DOCKER.md":  # There the proxy is in a container, and it checks.
            continue
        for block in re.findall(r"```nginx\n(.*?)```", guide.read_text(encoding="utf-8"), re.S):
            if re.search(r"(?:localhost|127\.0\.0\.1):8766", block):
                if "if ($http_x_tokenpak_auth !=" not in block or "return 401" not in block:
                    missing.append(guide.name)
    assert missing == []


def test_the_metrics_are_off_without_a_decision_of_the_user():
    compose = yaml.safe_load((ROOT / "docker-compose.yml").read_text(encoding="utf-8"))
    value = compose["services"]["tokenpak"]["environment"]["TOKENPAK_METRICS_ENABLED"]
    assert value == "${TOKENPAK_METRICS_ENABLED:-false}"
    for name in (".env.example", "tokenpak/.env.example"):
        lines = (ROOT / name).read_text(encoding="utf-8").splitlines()
        assert "TOKENPAK_METRICS_ENABLED=false" in lines
