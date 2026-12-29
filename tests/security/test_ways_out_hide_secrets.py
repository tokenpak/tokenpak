# SPDX-License-Identifier: Apache-2.0
"""A synthetic secret must not leave through an alert, a goal export, the fingerprint sync or a
dashboard export. What leaves is read at a receiver on this computer, or in the written file.

``telemetry export`` and ``cost --export-csv`` are in ``test_export_secret_markers.py``.
"""

from __future__ import annotations

import csv
import io
import json
import re
import socketserver
import threading
from email import message_from_string
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

from tokenpak import _cli_core, alerts
from tokenpak.alerts.channels import telegram
from tokenpak.alerts.channels.email import EmailChannel
from tokenpak.alerts.channels.slack import SlackChannel
from tokenpak.alerts.channels.telegram import TelegramChannel
from tokenpak.alerts.channels.webhook import WebhookChannel
from tokenpak.dashboard.export_api import ExportAPI
from tokenpak.telemetry.budget import BudgetTracker

AWS = "AKIA" + "QZ7RTYLK3MNBV8WX"
GITHUB = "ghp_" + "a1B2c3D4e5F6g7H8i9J0k1L2m3N4o5P6q7R8"
KEY = "-----BEGIN RSA PRIVATE" + " KEY-----\n" + "MIIEowIBAAKCAQEA" * 8
KEY += "\n-----END RSA PRIVATE" + " KEY-----"
SECRETS = (AWS, GITHUB, KEY, KEY.splitlines()[1])
UNCERTAIN = "call 555-123-4567"


@pytest.fixture(autouse=True)
def home(tmp_path, monkeypatch):
    for key in ("HOME", "USERPROFILE", "TOKENPAK_HOME"):
        monkeypatch.setenv(key, str(tmp_path))
    for key in ("TOKENPAK_ALERT_CHANNEL", "TOKENPAK_CONFIG", "TOKENPAK_API_KEY"):
        monkeypatch.delenv(key, raising=False)
    return tmp_path


@pytest.fixture(params=["warn", "off"])
def dlp(request, monkeypatch):
    """The setting for provider traffic does not open another way out."""
    if request.param == "off":
        monkeypatch.setenv("TOKENPAK_DLP_ENABLED", "0")
    else:
        monkeypatch.setenv("TOKENPAK_DLP_MODE", request.param)


def leaks(text):
    """Whether a secret is in *text*, also with the escapes of JSON."""
    return any(secret in text or json.dumps(secret)[1:-1] in text for secret in SECRETS)


def assert_hidden(text):
    leaked, marked = leaks(text), "[REDACTED:" in text
    assert (leaked, marked) == (False, True)


def assert_same(got, expected):
    """A failure does not print the values: a secret can be in them."""
    same = got == expected
    assert same


@pytest.fixture
def web():
    """An HTTP receiver on this computer: its address and the bodies that arrived."""
    bodies: list[str] = []
    arrived = threading.Event()

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            bodies.append(self.rfile.read(int(self.headers["Content-Length"])).decode())
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b'{"directives": []}')
            arrived.set()

        def log_message(self, *args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    server.url, server.bodies, server.arrived = (
        f"http://127.0.0.1:{server.server_port}",
        bodies,
        arrived,
    )
    yield server
    server.shutdown()
    server.server_close()


@pytest.fixture
def mail():
    """A mail receiver on this computer."""
    letters: list[str] = []

    class Handler(socketserver.StreamRequestHandler):
        def handle(self):
            self.wfile.write(b"220 ready\r\n")
            while line := self.rfile.readline():
                if line.upper().startswith(b"QUIT"):
                    self.wfile.write(b"221 bye\r\n")
                    return
                if line.upper().startswith(b"DATA"):
                    self.wfile.write(b"354 go\r\n")
                    lines = []
                    while (line := self.rfile.readline()) != b".\r\n":
                        lines.append(line.decode())
                    letters.append("".join(lines))
                self.wfile.write(b"250 ok\r\n")

    server = socketserver.TCPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    server.letters = letters
    yield server
    server.shutdown()
    server.server_close()


# -- Alert channels ------------------------------------------------------------------------


def test_an_alert_rule_of_the_user_hides_a_secret(home, web, monkeypatch, dlp):
    """`check_alerts` sends the name and the message of a rule in the configuration."""
    rule = {"name": f"rule {AWS}", "condition": "proxy_unreachable", "message": f"down {GITHUB}"}
    channel = {"type": "webhook", "url": web.url}
    (home / "config.json").write_text(json.dumps({}))
    (home / "config.yaml").write_text(
        json.dumps({"alerts": {"enabled": True, "rules": [rule], "channels": [channel]}})
    )
    monkeypatch.setattr(alerts, "_get_proxy_stats", dict)
    monkeypatch.setattr(alerts, "_get_proxy_health", dict)
    assert len(alerts.check_alerts()) == 1
    assert web.arrived.wait(10)
    assert_hidden(web.bodies[0])
    sent = json.loads(web.bodies[0])
    names = [sent["event"], sent["rule"], sent["message"], sent["value"]]
    hidden = "rule [REDACTED:aws-access-key]"
    assert_same(names, [hidden, hidden, "down [REDACTED:github-token]", None])


def test_a_webhook_hides_a_secret_in_each_field(web, dlp):
    extra = {"session_id": AWS, "nested": {"names": [f"mcp {GITHUB}"]}, "count": 5551234567}
    arrived = WebhookChannel(web.url).send(AWS, GITHUB, f"é {KEY}", **extra)
    assert arrived
    assert_hidden(web.bodies[0])
    sent = json.loads(web.bodies[0])
    assert_same(sent["message"].split("-key")[0], "é [REDACTED:private")
    assert_same(sent["nested"], {"names": ["mcp [REDACTED:github-token]"]})
    assert sent["count"] == 5551234567


@pytest.mark.parametrize("kind", ["slack", "telegram"])
def test_a_chat_alert_hides_a_secret(web, monkeypatch, dlp, kind):
    monkeypatch.setattr(telegram, "_API_BASE", web.url)
    channel = SlackChannel(web.url) if kind == "slack" else TelegramChannel("token", "chat")
    arrived = channel.send(AWS, "info", f"{GITHUB} {KEY}")
    assert arrived
    assert_hidden(web.bodies[0])


def test_a_mail_alert_hides_a_secret(mail, dlp):
    channel = EmailChannel("127.0.0.1", mail.server_address[1], "to@example.com", use_tls=False)
    arrived = channel.send(AWS, GITHUB, f"é {KEY}", session_id=AWS)
    assert arrived and len(mail.letters) == 1
    letter = message_from_string(mail.letters[0])
    assert_hidden(letter.get_payload(decode=True).decode())
    from email.header import decode_header, make_header

    assert_hidden(str(make_header(decode_header(letter["Subject"]))))


def test_a_clean_alert_does_not_change(web, mail):
    text = f'"é" {UNCERTAIN}\n'
    assert SlackChannel(web.url).send("test", "info", text)
    assert WebhookChannel(web.url).send("test", "info", text, value=1.5)
    assert web.bodies[0] == json.dumps({"text": f"ℹ️ *[test]* {text}"})
    sent = json.loads(web.bodies[1])
    assert web.bodies[1] == json.dumps(sent) and sent["message"] == text and sent["value"] == 1.5


# -- Goals ---------------------------------------------------------------------------------


def goals(capsys, *words):
    args = _cli_core.build_parser().parse_args(["goals", *words])
    args.func(args)
    return capsys.readouterr().out


@pytest.mark.parametrize("to_file", [True, False])
def test_the_goal_export_hides_a_secret(home, capsys, dlp, to_file):
    add = ["add", "--type", "metric", "--target", "5551234567"]
    goals(capsys, *add, "--name", f"n {AWS}", "--description", KEY, "--metric", GITHUB)
    stored = home / "goals.yaml"
    import yaml

    data = yaml.safe_load(stored.read_text())
    goal_id = data["goals"][0]["goal_id"]
    data["goals"][0]["metadata"] = {"owner": [{"note": AWS}], GITHUB: 1}
    stored.write_text(yaml.safe_dump(data))

    path = home / "out.json"
    out = goals(capsys, "export", *(["-o", str(path)] if to_file else []))
    text = path.read_text() if to_file else out
    assert_hidden(text)
    (goal,) = json.loads(text)["goals"]
    assert_same(goal["name"], "n [REDACTED:aws-access-key]")
    assert_same(goal["target_value"], 5551234567)
    assert_same(
        goal["metadata"],
        {"owner": [{"note": "[REDACTED:aws-access-key]"}], "[REDACTED:github-token]": 1},
    )
    assert goal["goal_id"] == goal_id and list(json.loads(text)["progress"]) == [goal_id]


def test_a_clean_goal_export_does_not_change(capsys):
    goals(capsys, "add", "--type", "savings", "--target", "nan", "--name", UNCERTAIN)
    manager = _cli_core._get_goal_manager()
    expected = {
        "goals": [goal.to_dict() for goal in manager.list_goals()],
        "progress": {key: value.to_dict() for key, value in manager.progress.items()},
        "summary": manager.get_summary_stats(),
    }
    out = goals(capsys, "export")
    assert out == json.dumps(expected, indent=2) + "\n" and UNCERTAIN in out


# -- Fingerprint sync ----------------------------------------------------------------------


@pytest.mark.parametrize("privacy", ["minimal", "standard", "full"])
def test_the_fingerprint_sync_sends_no_text_of_a_message(home, web, monkeypatch, capsys, privacy):
    monkeypatch.setenv("TOKENPAK_INTELLIGENCE_URL", web.url)
    messages = [
        {"role": AWS, "content": f"{GITHUB}\n```\n{KEY}\n```"},
        {"role": "user", "content": [{"type": "text", "text": KEY}], "name": AWS},
        {"role": "critic", "content": AWS},
    ]
    (home / "messages.json").write_text(json.dumps(messages))
    words = ["fingerprint", "sync", "--messages", str(home / "messages.json")]
    words += ["--privacy", privacy, "--skip-cache"]
    shown = []
    for more in (["--dry-run", "--json"], []):
        args = _cli_core.build_parser().parse_args([*words, *more])
        args.func(args)
        shown.append(capsys.readouterr().out)
    leaked = [leaks(text) for text in (*shown, *web.bodies)]
    assert leaked == [False, False, False]
    (body,) = web.bodies
    preview = json.loads(shown[0])["payload_preview"]
    sent = json.loads(body)
    assert preview.keys() == sent.keys() and sent["segment_count"] == 4
    if privacy == "standard":
        kinds = {"[REDACTED:aws-access-key]": 1, "code": 1, "user": 1, "critic": 1}
        assert_same(sent["segment_type_distribution"], kinds)
    if privacy == "full":
        types = [segment["type"] for segment in sent["segments"]]
        assert_same(types, ["[REDACTED:aws-access-key]", "code", "user", "critic"])


def test_the_fingerprint_sync_hides_a_secret_in_the_model_hint(home, web):
    from tokenpak.compression.fingerprinting import (
        FingerprintGenerator,
        FingerprintSync,
        PrivacyLevel,
    )

    client = FingerprintSync(server_url=web.url, privacy_level=PrivacyLevel.FULL)
    for hint in (f"m {AWS}", "claude-3"):
        found = FingerprintGenerator(model_hint=hint).generate("text")
        arrived = client.sync(found, skip_cache=True).success
        assert arrived
        assert_same(found.model_hint, hint)  # The object of the caller stays as it is.
    hints = [json.loads(body)["model_hint"] for body in web.bodies]
    assert_same(hints, ["m [REDACTED:aws-access-key]", "claude-3"])


# -- Exports of the dashboard --------------------------------------------------------------


@pytest.mark.parametrize("fmt", ["csv", "json"])
def test_the_dashboard_export_hides_a_secret(dlp, fmt):
    pytest.importorskip("fastapi", reason="fastapi is optional (install [serve] or [telemetry])")
    from starlette.testclient import TestClient

    from tokenpak.telemetry.models import Cost, TelemetryEvent, Usage
    from tokenpak.telemetry.server import create_app
    from tokenpak.telemetry.storage import TelemetryDB

    storage = TelemetryDB(":memory:")
    for number, name in enumerate([f"m {AWS}", UNCERTAIN]):
        key = f"trace-{number}"
        event = TelemetryEvent(
            trace_id=key, request_id=key, ts=2.0 - number, provider=name, model=name, status=name
        )
        event.agent_id = name
        storage.insert_trace(event, Usage(trace_id=key), Cost(trace_id=key), [])
    with TestClient(create_app(storage=storage)) as client:
        everything = client.get(f"/dashboard/export/{fmt}").text
        filters = {"provider": f"m {AWS}", "model": f"m {AWS}", "agent": f"m {AWS}"}
        filtered = client.get(f"/dashboard/export/{fmt}", params=filters).text
        one = client.get("/dashboard/export/trace/trace-0").text
    assert_hidden(everything)
    assert_hidden(filtered)
    leaked = leaks(one)
    assert not leaked
    kept = [text.count(UNCERTAIN) for text in (everything, filtered)]
    found = [text.count("trace-0") for text in (everything, filtered)]
    assert kept == [3, 0] and found == [1, 1]  # The filter finds the row by its stored name.


@pytest.mark.parametrize("fmt", ["full", "simplified"])
def test_the_proxy_csv_export_hides_a_secret(dlp, fmt):
    traces = [
        {"request_id": f"r{n}", "model": name, "status": "complete", "input_tokens": 5551234567}
        for n, name in enumerate([AWS, f"m {GITHUB}", UNCERTAIN])
    ]
    body, status, _headers = ExportAPI.handle(json.dumps({"format": fmt}).encode(), traces)
    assert status == 200
    assert_hidden(body.decode())
    rows = list(csv.DictReader(io.StringIO(body.decode())))
    assert_same(
        [row["model"] for row in rows],
        ["[REDACTED:aws-access-key]", "m [REDACTED:github-token]", UNCERTAIN],
    )


def test_the_budget_csv_export_hides_a_secret(home, dlp):
    tracker = BudgetTracker(db_path=str(home / "budget.db"))
    try:
        for number, name in enumerate([AWS, UNCERTAIN]):
            tracker.record_spend(
                model=name, cost_usd=0.25, agent=name, request_id=f"r{number}", tokens_input=7
            )
        text = tracker.export_csv()
    finally:
        tracker.close()
    assert_hidden(text)
    rows = {row["request_id"]: row for row in csv.DictReader(io.StringIO(text))}
    names = [rows[key][field] for key in ("r0", "r1") for field in ("model", "agent")]
    assert_same(names, ["[REDACTED:aws-access-key]"] * 2 + [UNCERTAIN] * 2)
    assert rows["r0"]["tokens_input"] == "7" and rows["r0"]["cost_usd"] == "0.25"


# -- Team templates ------------------------------------------------------------------------


def test_nothing_reaches_the_module_that_sends_a_template(capsys):
    """``cli/commands/template.py`` has a `create` that sends its text without a check.

    No command and no other module reaches it. Give it the check of `pak export` before you
    connect it.
    """
    with pytest.raises(SystemExit):
        _cli_core.build_parser().parse_args(["template", "create", "x", "--content", "text"])
    assert "invalid choice: 'create'" in capsys.readouterr().err
    package = Path(_cli_core.__file__).parent
    uses = re.compile(r"commands[./]template\b|commands import [^\n]*\btemplate\b|\btemplate_cmd\(")
    found = [
        path.relative_to(package).as_posix()
        for path in package.rglob("*.py")
        if uses.search(path.read_text(encoding="utf-8"))
    ]
    assert found == ["cli/commands/template.py"]
