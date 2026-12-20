# SPDX-License-Identifier: Apache-2.0
"""An address from a file or the command line never becomes an option of ssh."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest
import yaml

from tokenpak.cli.commands import dashboard, doctor
from tokenpak.cli.commands import dashboard_tunnel as tunnel
from tokenpak.cli.commands._ssh_target import ssh_target

BAD = [
    ("-oProxyCommand=run", None),
    ("-oProxyCommand=a@b", None),
    ("-Elog", "me"),
    ("box", "-oProxyCommand=run"),
    ("me@-Elog", None),
    ("@box", None),
    ("me@", None),
    ("box\nother", None),
    ("box\x00", "me"),
    ("box", "me\x1b"),
    ("box other", None),
    ("ssh://-oProxyCommand=run@box", None),
    ("ssh://me@-Elog:22", None),
    ("SSH://%2doProxyCommand=run@box", None),
    ("ssh://me@box%20other", None),
    ("ssh://", None),
    ("  ", "me"),
]
GOOD = [
    ("box", None, "box"),
    (" box.example ", " me ", "me@box.example"),
    ("me@box", "other", "me@box"),
    ("box", "name@corp.example", "name@corp.example@box"),
    ("box", "Two Words", "Two Words@box"),
    ("box", 1001, "1001@box"),
    ("ssh://me@box:2222", "other", "ssh://me@box:2222"),
    ("::1", "", "::1"),
    ("b-o-x", "m-e", "m-e@b-o-x"),
]


@pytest.fixture
def started(monkeypatch):
    """Record each program that a command starts, and start none."""
    commands: list[list[str]] = []

    def run(command, **_options):
        commands.append(command)
        return subprocess.CompletedProcess(command, 0, stdout="{}", stderr="")

    monkeypatch.setattr(subprocess, "run", run)
    return commands


@pytest.mark.parametrize(("host", "user"), BAD)
def test_an_address_that_is_no_address_is_refused(host, user):
    with pytest.raises(ValueError):
        ssh_target(host, user)


@pytest.mark.parametrize(("host", "user", "target"), GOOD)
def test_a_good_address_stays_as_it_is(host, user, target):
    assert ssh_target(host, user) == target


@pytest.mark.parametrize(("host", "user"), BAD)
def test_no_command_starts_for_a_bad_address(monkeypatch, tmp_path, started, host, user):
    agent = {"name": "one", "host": host, "user": user}
    file = tmp_path / "fleet.yaml"
    file.write_text(yaml.safe_dump({"agents": [agent]}), encoding="utf-8")
    monkeypatch.setattr(dashboard, "_fleet_config_file", lambda: file)

    (remote,) = dashboard.collect_fleet_data()
    assert remote["proxy_status"] == "unreachable"
    assert doctor._run_remote_doctor(agent)["errors"] == 1
    assert doctor._deploy_doctor(agent)["success"] is False
    assert started == []


def test_each_command_puts_two_hyphens_in_front_of_the_address(monkeypatch, tmp_path, started):
    agent = {"name": "one", "host": "box", "user": "me"}
    file = tmp_path / "fleet.yaml"
    file.write_text(yaml.safe_dump({"agents": [agent]}), encoding="utf-8")
    monkeypatch.setattr(dashboard, "_fleet_config_file", lambda: file)

    dashboard.collect_fleet_data()
    doctor._run_remote_doctor(agent, fix=True)
    doctor._deploy_doctor(agent)
    socket = tmp_path / "control.sock"
    socket.touch()
    tunnel._run_ssh_control("me@box", socket, "exit")

    ends = [command[command.index("--") :] for command in started]
    assert ends[0] == ["--", "me@box", "tokenpak dashboard --json"]
    assert ends[1] == ["--", "me@box", "tokenpak doctor --fix"]
    assert ends[2][:2] == ["--", doctor.__file__] and ends[2][2].startswith("me@box:~/")
    assert ends[3] == ["--", "me@box"]
    assert [command[0] for command in started] == ["ssh", "ssh", "scp", "ssh"]


def test_the_tunnel_refuses_a_bad_address(monkeypatch, tmp_path, capsys, started):
    monkeypatch.setattr(tunnel, "_start_ssh_tunnel", lambda *_a: pytest.fail("ssh was started"))
    monkeypatch.setenv("TOKENPAK_HOME", str(tmp_path))
    for action in ("connect", "disconnect"):
        args = type("Args", (), {"dashboard_action": action, "host": "-oProxyCommand=a@b"})
        args.json_output = True
        assert tunnel.cmd_dashboard_tunnel(args) == 1
        assert "not a valid SSH address" in json.loads(capsys.readouterr().out)["error"]
    assert started == []


def test_a_changed_record_does_not_reach_ssh(tmp_path: Path, started):
    socket = tmp_path / "control.sock"
    socket.touch()
    assert tunnel._run_ssh_control("-oProxyCommand=a@b", socket, "check") is False
    assert started == []


def test_the_user_of_this_computer_is_not_needed_when_the_address_names_one(monkeypatch):
    def no_user():
        raise OSError("No username set in the environment")

    monkeypatch.delenv("TOKENPAK_DASHBOARD_SSH_USER", raising=False)
    monkeypatch.setattr(tunnel.getpass, "getuser", no_user)
    assert tunnel.build_ssh_target("me@box") == "me@box"
    assert tunnel.build_ssh_target("box", "me") == "me@box"
    monkeypatch.setattr(tunnel.getpass, "getuser", lambda: "here")
    assert tunnel.build_ssh_target("box") == "here@box"
