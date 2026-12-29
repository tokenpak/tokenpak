# SPDX-License-Identifier: Apache-2.0
"""``tokenpak check-alerts`` sends its alerts before it ends, and always ends."""

from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

from tokenpak import _cli_core, alerts
from tokenpak.alerts import channels

PRIVATE = "private-part-of-the-address"
ROOT = Path(_cli_core.__file__).parents[1]


@pytest.fixture
def receiver():
    bodies: list[dict] = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            bodies.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
            self.send_response(404 if "refuse" in self.path else 200)
            self.end_headers()

        def log_message(self, *args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    server.url, server.bodies = f"http://127.0.0.1:{server.server_port}", bodies
    yield server
    server.shutdown()
    server.server_close()


@pytest.fixture
def silent():
    """A receiver that takes the connection and never answers."""
    with socket.create_server(("127.0.0.1", 0)) as server:
        yield f"http://127.0.0.1:{server.getsockname()[1]}/{PRIVATE}"


def configure(home, *configured):
    rule = {"name": "down", "condition": "proxy_unreachable", "message": "the proxy is down"}
    config = {"alerts": {"enabled": True, "rules": [rule], "channels": list(configured)}}
    (home / "config.yaml").write_text(json.dumps(config))


def command(home):
    env = {key: value for key, value in os.environ.items() if not key.startswith("TOKENPAK_")}
    env.update(dict.fromkeys(("HOME", "USERPROFILE", "TOKENPAK_HOME"), str(home)))
    env.update(
        TOKENPAK_COMPANION_JOURNAL_DIR=str(home / "journal"),
        TOKENPAK_PROXY_URL="http://127.0.0.1:9",
        TOKENPAK_PORT="9",
        PYTHONPATH=str(ROOT),
        PYTHONUTF8="1",
    )
    return subprocess.run(
        [sys.executable, "-m", "tokenpak", "check-alerts"],
        env=env,
        cwd=home,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=90,
    )


def test_the_command_sends_its_alert_before_it_ends(tmp_path, receiver):
    configure(tmp_path, {"type": "webhook", "url": f"{receiver.url}/{PRIVATE}"})
    done = command(tmp_path)
    assert [body["message"] for body in receiver.bodies] == ["the proxy is down"]
    assert done.returncode == 1 and "1 alert(s) fired." in done.stdout
    assert "not sent" not in done.stderr and PRIVATE not in done.stdout + done.stderr


def test_the_command_names_each_channel_that_fails(tmp_path, receiver):
    """Without a part of an address or a token, also when the address is not usable."""
    configure(
        tmp_path,
        {"type": "slack", "webhook": f"{receiver.url}/refuse/{PRIVATE}"},
        {"type": "webhook", "url": PRIVATE},
        {"type": "webhook", "url": f"http://127.0.0.1:{PRIVATE}/"},
        {"type": "telegram", "bot_token": f"{PRIVATE}\n", "chat_id": "chat"},
        {"type": PRIVATE},
        {"type": "email", "smtp_host": "", "to": PRIVATE},
        {"type": "webhook", "url": receiver.url},
    )
    done = command(tmp_path)
    assert done.returncode == 1
    lines = [line for line in done.stderr.splitlines() if line.startswith("Alert not sent")]
    kinds = ["slack", "webhook", "webhook", "telegram", "unknown type", "email"]
    assert lines == [
        f"Alert not sent by channel {number} ({kind}): not delivered"
        for number, kind in enumerate(kinds, 1)
    ]
    assert "HTTP 404" in done.stderr
    assert PRIVATE not in done.stdout + done.stderr
    assert [body["event"] for body in receiver.bodies if "event" in body] == ["down"]


def test_a_receiver_without_an_answer_does_not_hold_the_command(
    tmp_path, monkeypatch, capsys, receiver, silent
):
    monkeypatch.setenv("TOKENPAK_HOME", str(tmp_path))
    configure(
        tmp_path, {"type": "webhook", "url": silent}, {"type": "webhook", "url": receiver.url}
    )
    monkeypatch.setattr(alerts, "_get_proxy_stats", dict)
    monkeypatch.setattr(alerts, "_get_proxy_health", dict)
    assert channels._WAIT_SECONDS == 20.0
    monkeypatch.setattr(channels, "_WAIT_SECONDS", 2.0)
    start = time.monotonic()
    with pytest.raises(SystemExit) as end:
        _cli_core.cmd_check_alerts(None)
    took = time.monotonic() - start
    assert end.value.code == 1 and 1.5 < took < 4
    shown = capsys.readouterr()
    assert shown.err.strip() == "Alert not sent by channel 1 (webhook): no result in time"
    assert PRIVATE not in shown.out + shown.err
    assert len(receiver.bodies) == 1


def test_a_sender_in_the_proxy_does_not_wait(tmp_path, monkeypatch, silent):
    monkeypatch.setenv("TOKENPAK_HOME", str(tmp_path))
    configure(tmp_path, {"type": "webhook", "url": silent})
    start = time.monotonic()
    (delivery,) = channels.dispatch("down", "warning", "text")
    took = time.monotonic() - start
    assert took < 1 and delivery.thread.daemon and delivery.sent is None


def test_a_wrong_entry_does_not_stop_the_other_channels_and_rules(
    tmp_path, monkeypatch, capsys, receiver
):
    monkeypatch.setenv("TOKENPAK_HOME", str(tmp_path))
    configure(tmp_path, None, 7, "text", ["list"], {"type": "webhook", "url": receiver.url})
    path = tmp_path / "config.yaml"
    config = json.loads(path.read_text())
    rule = config["alerts"]["rules"][0]
    config["alerts"]["rules"] = [rule, {**rule, "name": "second"}]
    path.write_text(json.dumps(config))
    monkeypatch.setattr(alerts, "_get_proxy_stats", dict)
    monkeypatch.setattr(alerts, "_get_proxy_health", dict)
    with pytest.raises(SystemExit):
        _cli_core.cmd_check_alerts(None)
    assert sorted(body["event"] for body in receiver.bodies) == ["down", "second"]
    shown = capsys.readouterr().err.splitlines()
    assert shown == [
        f"Alert not sent by channel {number} (unknown type): not delivered"
        for number in range(1, 5)
    ]


def test_the_command_prints_the_message_without_a_secret(monkeypatch, capsys):
    secret = "AKIA" + "QZ7RTYLK3MNBV8WX"
    rule = alerts.AlertRule(name="r", condition="proxy_unreachable", message=f"down {secret}")
    monkeypatch.setattr(alerts, "check_alerts", lambda **_: [(rule, None)])
    with pytest.raises(SystemExit):
        _cli_core.cmd_check_alerts(None)
    out = capsys.readouterr().out
    leaked, marked = secret in out, "down [REDACTED:aws-access-key]" in out
    assert (leaked, marked) == (False, True)
