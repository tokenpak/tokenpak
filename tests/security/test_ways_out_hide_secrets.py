# SPDX-License-Identifier: Apache-2.0
"""A synthetic secret must not leave through an alert, a goal export, the fingerprint sync or a
dashboard export. What leaves is read at a receiver on this computer, or in the written file.

``telemetry export`` and ``cost --export-csv`` are in ``test_export_secret_markers.py``.
"""

from __future__ import annotations

import csv
import io
import json
import logging
import re
import socketserver
import threading
import time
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
OPAQUE = "q7Zt2Lm9" * 3 + "Xw4R"  # A secret only because of the name before it.
SECRETS = (AWS, GITHUB, KEY, KEY.splitlines()[1], OPAQUE)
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
    forms = [text]
    for _ in range(4):
        text = re.sub(r"\\+u([0-9a-f]{4})", lambda found: chr(int(found[1], 16)), text)
        text = re.sub(r"\\+n", "\n", text)
        forms.append(text)
    return any(secret in form for secret in SECRETS for form in forms)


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
def mail(monkeypatch):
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

    # smtplib looks up the name of this computer for its greeting. That needs a name server,
    # which a test must not ask.
    monkeypatch.setattr("socket.getfqdn", lambda *args: "test.invalid")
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


@pytest.fixture
def stored_names(home, monkeypatch):
    """A client of the telemetry server; each name of the first trace has a secret."""
    pytest.importorskip("fastapi", reason="fastapi is optional (install [serve] or [telemetry])")
    from starlette.testclient import TestClient

    from tokenpak.telemetry.models import Cost, Segment, TelemetryEvent, Usage
    from tokenpak.telemetry.server import create_app
    from tokenpak.telemetry.storage import TelemetryDB

    monkeypatch.setattr(logging.getLogger("httpx"), "disabled", True)  # It shows the address.
    storage = TelemetryDB(str(home / "telemetry.db"))
    for number, name in enumerate([f"m {AWS}", *["clean"] * 5]):
        key = f"trace-{number}"
        event = TelemetryEvent(
            trace_id=key,
            request_id=f"{key}-{GITHUB}",
            ts=time.time() - number,
            provider=name,
            model=name,
            status=name,
            payload={"model": name, "text": KEY if number == 0 else "text"},
        )
        event.agent_id = name
        cost = Cost(trace_id=key, cost_total=0.5 if number else 100.0)
        segment = Segment(trace_id=key, segment_id=key, segment_type=name, tokens_raw=7)
        storage.insert_trace(event, Usage(trace_id=key, input_billed=5551234567), cost, [segment])
    # The rollups are for days in UTC.
    days = [time.strftime("%Y-%m-%d", time.gmtime(time.time() + n * 86400)) for n in (-1, 1)]
    with TestClient(create_app(db_path=str(home / "telemetry.db"), storage=storage)) as client:
        dates = {"from_date": days[0], "to_date": days[1]}
        assert client.post("/v1/rollups/rebuild", params=dates).status_code == 200
        assert client.post("/v1/rollups/compute").status_code == 200
        yield client
    storage.close()


DATES = [time.strftime("%Y-%m-%d", time.gmtime(time.time() + n * 86400)) for n in (-1, 0, 1)]
RANGE = {"from_date": DATES[0], "to_date": DATES[2]}
ENTRIES = {"start_date": DATES[0], "end_date": DATES[2]}
FILTERS = {key: f"m {AWS}" for key in ("provider", "model", "agent", "status", "compression")}
EVENT = {key: f"m {AWS}" for key in ("provider", "model", "agent_id")}
NAMES, NO_NAMES = True, False

# Each route of the two servers: what to ask, and whether the answer has the stored names.
# The answer of a route with a filter has them only if the filter finds the stored name.
TELEMETRY_ROUTES = {
    "GET /openapi.json": ({}, NO_NAMES),
    "GET /docs": ({}, NO_NAMES),
    "GET /docs/oauth2-redirect": ({}, NO_NAMES),
    "GET /redoc": ({}, NO_NAMES),
    "GET /health": ({}, NO_NAMES),
    "GET /v1/health": ({}, NO_NAMES),
    "GET /v1/settings/alerts": ({}, NO_NAMES),
    "GET /v1/telemetry/stats": ({}, NO_NAMES),
    "GET /v1/summary": ({}, NAMES),
    "GET /v1/timeseries": ({}, NO_NAMES),
    "GET /v1/traces": ({}, NAMES),
    "GET /v1/trace/{trace_id}": ({}, NAMES),
    "GET /v1/trace/{trace_id}/segments": ({}, NAMES),
    "GET /v1/trace/{trace_id}/events": ({}, NAMES),
    "GET /v1/models": ({}, NAMES),
    "GET /v1/providers": ({}, NAMES),
    "GET /v1/agents": ({}, NAMES),
    "GET /v1/pricing": ({}, NO_NAMES),
    "GET /v1/exports/trace/{trace_id}": ({}, NAMES),
    "GET /metrics": ({}, NAMES),
    "GET /v1/rollups/status": ({}, NO_NAMES),
    "GET /v1/pricing/rates": ({}, NAMES),
    "GET /v1/filters/options": ({}, NAMES),
    "GET /v1/insights": ({}, NAMES),
    "GET /v1/rollups/consistency": ({}, NO_NAMES),
    "GET /v1/cache/stats": ({}, NO_NAMES),
    "GET /dashboard/": ({}, NAMES),
    "GET /dashboard/finops": ({"params": FILTERS}, NAMES),
    "GET /dashboard/engineering": ({"params": FILTERS}, NAMES),
    "GET /dashboard/audit": ({"params": FILTERS}, NAMES),
    "GET /dashboard/audit/trace/{trace_id}": ({}, NAMES),
    "GET /dashboard/executive-summary": ({"params": FILTERS}, NO_NAMES),
    "GET /dashboard/integration": ({}, NO_NAMES),
    "GET /dashboard/export/csv": ({"params": FILTERS}, NAMES),
    "GET /dashboard/export/json": ({"params": FILTERS}, NAMES),
    "GET /dashboard/export/trace/{trace_id}": ({}, NAMES),
    "GET /dashboard/settings": ({}, NO_NAMES),
    "GET /dashboard/settings/{section}": ({}, NO_NAMES),
    "GET /dashboard/notifications": ({}, NO_NAMES),
    "GET /dashboard/glossary": ({}, NO_NAMES),
    "MOUNT /dashboard/static": ({}, NO_NAMES),
    "PUT /v1/settings/alerts": ({"json": {}}, NO_NAMES),
    "POST /v1/settings/alerts/test": ({}, NO_NAMES),
    "POST /v1/telemetry/ingest": ({"json": {"events": [EVENT]}}, NO_NAMES),
    "POST /v1/capsule": ({"json": {"segments": [], "budget_tokens": 100}}, NO_NAMES),
    "POST /v1/rollups/compute": ({}, NO_NAMES),
    "POST /v1/rollups/refresh": ({}, NO_NAMES),
    "POST /v1/rollups/rebuild": ({"params": RANGE}, NO_NAMES),
    "POST /v1/telemetry/refresh": ({}, NO_NAMES),
    "POST /v1/admin/recalculate": ({"params": RANGE}, NO_NAMES),
    "POST /v1/cache/clear": ({}, NO_NAMES),
    "POST /v1/cache/evict": ({}, NO_NAMES),
    "POST /dashboard/settings/save": ({"json": {}}, NO_NAMES),
    "POST /dashboard/notifications/{notification_id}/read": ({}, NO_NAMES),
    "POST /dashboard/notifications/read-all": ({}, NO_NAMES),
}
QUERY_ROUTES = {
    "GET /openapi.json": ({}, NO_NAMES),
    "GET /docs": ({}, NO_NAMES),
    "GET /docs/oauth2-redirect": ({}, NO_NAMES),
    "GET /redoc": ({}, NO_NAMES),
    "GET /health": ({}, NO_NAMES),
    "GET /query/entries": ({"params": ENTRIES}, NAMES),
    "GET /query/stats": ({"params": {"date": DATES[1]}}, NO_NAMES),
    "GET /query/rollups": ({"params": ENTRIES}, NO_NAMES),
    "GET /query/top-users": ({"params": {"date": DATES[1]}}, NAMES),
    "GET /query/cache-trends": ({"params": ENTRIES}, NO_NAMES),
    "GET /query/compression-ratio": ({"params": {"date": DATES[1]}}, NAMES),
    "GET /query/usage-summary": ({"params": {"date": DATES[1]}}, NO_NAMES),
    "POST /query/export": ({"json": ENTRIES}, NAMES),
}


def routes_of(routes, prefix=""):
    """Each route as "METHOD /path", also those of an included router."""
    for route in routes:
        inner = getattr(route, "original_router", None)  # Newer versions of FastAPI keep it.
        if inner is not None:
            yield from routes_of(inner.routes, prefix + route.include_context.prefix)
            continue
        for method in getattr(route, "methods", None) or {"MOUNT"}:
            if method != "HEAD":
                yield f"{method} {prefix}{route.path}"


@pytest.fixture
def runs(monkeypatch):
    """The name of each function of a route that ran."""
    reason = "fastapi is optional (install [serve] or [telemetry])"
    routing = pytest.importorskip("fastapi.routing", reason=reason)

    names = []
    run = routing.run_endpoint_function

    async def counted(*, dependant, **more):
        names.append(dependant.call.__name__)
        return await run(dependant=dependant, **more)

    monkeypatch.setattr(routing, "run_endpoint_function", counted)
    return names


def ask(client, method, path, options):
    """The last answer, and whether a header of one before it, or of itself, has a secret.

    A client that follows a redirect shows only the last headers. This looks at each one.
    """
    from urllib.parse import unquote_plus

    seen = False
    answer = client.request(method, path, follow_redirects=False, **options)
    for _ in range(5):
        # The IDs in a path stay as they are.
        seen = seen or leaks(unquote_plus(repr(answer.headers.multi_items())))
        if answer.status_code not in (301, 302, 303, 307, 308):
            break
        method = "GET" if answer.status_code == 303 else method
        target = str(answer.request.url.join(answer.headers["location"]))
        body = {} if method == "GET" else {"json": options.get("json")}
        answer = client.request(method, target, follow_redirects=False, **body)
    return answer, seen


def assert_each_route_hides_the_names(client, table, runs):
    assert sorted(routes_of(client.app.routes)) == sorted(table)  # A new route needs a row.
    wrong = []
    for _ in range(2):  # The second answer can come from the cache.
        for route, (options, names) in table.items():
            method, path = route.split(" ")
            path = path.replace("{trace_id}", "trace-0").replace("{section}", "personal")
            path = path.replace("{notification_id}", "none")
            if method == "MOUNT":
                method, path = "GET", f"{path}/js/filters.js"
            answer, in_header = ask(client, method, path, options)
            if in_header:
                wrong.append((route, "header"))
            # The router sends an address with another slash at the end to the right one.
            query = {**options.get("params", {}), "note": f"m {AWS}"}
            other = path[:-1] if path.endswith("/") else f"{path}/"
            for address in (path, other):
                runs.clear()
                found, in_header = ask(client, method, address, {**options, "params": query})
                if in_header:
                    wrong.append((route, address == other, "header"))
                # A write runs once, and with its body: without one, it answers 422.
                if method != "GET" and (found.status_code, len(runs)) != (200, 1):
                    wrong.append((route, address == other, found.status_code, len(runs)))
            # A request ID stays as it is, as in the trace bundle.
            text = answer.text.replace(f"trace-0-{GITHUB}", "")
            found = (answer.status_code, leaks(text), "[REDACTED:" in text)
            if found != (200, False, names):
                wrong.append((route, *found))
    assert wrong == []


@pytest.mark.timeout(180)  # More than 300 requests.
def test_each_route_of_the_telemetry_server_hides_a_stored_name(stored_names, home, dlp, runs):
    from tokenpak.telemetry.cost import CostEngine

    name = f"m {AWS}"
    CostEngine(db_path=str(home / "telemetry.db")).add_pricing(name, name, 1.0, 2.0, source=name)
    assert_each_route_hides_the_names(stored_names, TELEMETRY_ROUTES, runs)


def test_each_route_of_the_query_server_hides_a_stored_name(home, monkeypatch, dlp, runs):
    pytest.importorskip("fastapi", reason="fastapi is optional (install [serve] or [telemetry])")
    from starlette.testclient import TestClient

    from tokenpak.telemetry.query import api

    entry = {key: f"m {AWS}" for key in ("provider", "model", "agent", "status")}
    entry |= {"id": "e0", "timestamp": f"{DATES[1]}T00:00:00Z", "tokens": 5551234567, "cost": 1.0}
    entry |= {"session_id": GITHUB, "extra": {"compression_ratio": 0.5, "note": KEY}}
    (home / f"{DATES[1]}.jsonl").write_text(json.dumps(entry) + "\n")
    monkeypatch.setattr(api, "_store", api.EntryStore(home))
    with TestClient(api.create_query_app()) as client:
        (shown,) = client.get("/query/entries", params=ENTRIES).json()["entries"]
        kept = [shown[key] == entry[key] for key in ("id", "session_id", "tokens", "cost")]
        assert kept == [True] * 4
        # The session ID stays as it is, so the entry must not have one for this check.
        (home / f"{DATES[1]}.jsonl").write_text(json.dumps({**entry, "session_id": "s"}) + "\n")
        assert_each_route_hides_the_names(client, QUERY_ROUTES, runs)


@pytest.mark.parametrize("page", ["finops", "engineering", "audit"])
def test_the_address_of_a_page_has_no_secret_and_keeps_its_filter(stored_names, page):
    """The scripts of the page read the address, ask for the data again and keep filters."""
    from urllib.parse import parse_qs, parse_qsl, urlsplit

    query = [("days", "30"), *FILTERS.items()]
    answer = stored_names.get(f"/dashboard/{page}", params=query)
    address = urlsplit(str(answer.url))
    shown = dict(parse_qsl(address.query))
    hidden = [leaks(str(answer.url)), leaks(answer.text), leaks(repr(shown))]
    assert hidden == [False] * 3
    assert shown.keys() == {"days", *(f"{key}_ref" for key in FILTERS)} and shown["days"] == "30"
    # The same filter of another process finds nothing instead of everything.
    unknown = shown["model_ref"][:-32] + "0" * 32
    refreshed = stored_names.get(f"/dashboard/{page}", params={**shown, "partial": 1})
    other = stored_names.get(f"/dashboard/{page}", params={"model_ref": unknown, "partial": 1})
    if page != "finops":  # This page has no filter for its data.
        for text, expected in ((answer.text, True), (refreshed.text, True), (other.text, False)):
            found = ["trace-0" in text, "trace-1" in text]
            assert found == [expected, False]
    exported = stored_names.get("/dashboard/export/json", params=shown)
    assert_hidden(exported.text.replace(f"trace-0-{GITHUB}", ""))
    data = exported.json()
    assert_same(data["export_metadata"]["filters"]["model"], "m [REDACTED:aws-access-key]")
    assert data["export_metadata"]["record_count"] == 1
    # Of a repeated filter, the page and its scripts use the last one.
    twice = stored_names.get(f"/dashboard/{page}?model=clean&model=m+{AWS}&days=7&days=30")
    query_twice = parse_qs(urlsplit(str(twice.url)).query)
    assert_same(query_twice, {"model_ref": [shown["model_ref"]], "days": ["30"]})
    clean = stored_names.get(f"/dashboard/{page}?days=30&model=clean", follow_redirects=False)
    assert clean.status_code == 200


@pytest.mark.parametrize("page", ["finops", "engineering", "audit"])
@pytest.mark.parametrize("slash", ["", "/"])
def test_the_first_answer_has_the_clean_address(stored_names, page, slash):
    address = f"/dashboard/{page}{slash}"
    first = stored_names.get(address, params={"model": f"m {AWS}"}, follow_redirects=False)
    location = first.headers["location"]
    clean = location.startswith("?model_ref=tokenpak-hidden-name-")
    assert first.status_code == 303 and clean
    # Without a secret, the router sends the address as before.
    plain = stored_names.get(f"/dashboard/{page}/?model=clean", follow_redirects=False)
    assert plain.status_code == 307
    assert plain.headers["location"].endswith(f"/dashboard/{page}?model=clean")


@pytest.mark.parametrize("trace", ["run%2F42", "run%252F42", "a b+c", "é"])
def test_an_encoded_id_does_not_open_the_redirect(stored_names, trace):
    """The path is decoded once, as the server does it, and its bytes stay as they are."""
    from urllib.parse import quote, unquote

    from tokenpak.telemetry.models import Cost, TelemetryEvent, Usage

    event = TelemetryEvent(trace_id=trace, request_id=trace, ts=time.time(), provider="p")
    storage = stored_names.app.state.storage
    storage.insert_trace(event, Usage(trace_id=trace), Cost(trace_id=trace, cost_total=1.0), [])
    paths = []
    app = stored_names.app.middleware_stack

    async def outer(scope, receive, send):
        # The test client decodes it twice, a real server once.
        scope["path"] = unquote(scope["raw_path"].decode())
        await app(scope, receive, send)
        paths.append(scope["raw_path"])

    stored_names.app.middleware_stack = outer
    address = f"/v1/trace/{quote(trace, safe='')}"
    for query in (f"m_{AWS}", f"m {AWS}"):
        answer = stored_names.get(f"{address}/", params={"model": query}, follow_redirects=False)
        in_header = leaks(repr(answer.headers.multi_items()))
        assert (answer.status_code, in_header) == (200, False)
        assert answer.json()["trace"]["event"]["trace_id"] == trace
    assert paths == [f"{address}/".encode()] * 2
    plain = stored_names.get(f"{address}/?model=clean", follow_redirects=False)
    assert plain.status_code == 307


def test_the_slash_middleware_keeps_the_encoded_path():
    import asyncio

    pytest.importorskip("fastapi", reason="fastapi is optional (install [serve] or [telemetry])")
    from tokenpak.telemetry._slash_redirect import _NoSecretInSlashRedirect

    asked = []

    async def app(scope, receive, send):
        asked.append((scope["path"], scope.get("raw_path")))
        if len(asked) == 1:
            headers = [(b"location", b"anything")]
            await send({"type": "http.response.start", "status": 307, "headers": headers})
        else:
            await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b""})

    query = f"model=m_{AWS}".encode()
    for path, raw, right in (
        ("/t/a%2Fb/", b"/t/a%252Fb/", ("/t/a%2Fb", b"/t/a%252Fb")),
        ("/t/a", b"/t/%61", ("/t/a/", b"/t/%61/")),
        ("/t/a/", b"/t/a%2F", ("/t/a", b"/t/a")),
        ("/t/a/", None, ("/t/a", None)),
    ):
        asked.clear()
        sent = []

        async def send(message):
            sent.append(message)

        scope = {"type": "http", "path": path, "query_string": query}
        if raw is not None:
            scope["raw_path"] = raw
        asyncio.run(_NoSecretInSlashRedirect(app)(scope, None, send))
        assert asked[1:] == [right]
        assert [message.get("status") for message in sent] == [200, None]


def test_a_key_in_a_provider_is_hidden_after_the_ingest(stored_names):
    """The ingest stores a provider in lower case, and the ID has only capitals."""
    for number, provider in enumerate((f"team_{AWS}", AWS, "Azure_OpenAI")):
        event = {"trace_id": f"low-{number}", "provider": provider, "model": "m"}
        event["messages"] = [{"role": "user", "content": "Repair the test. " * 40}]
        answer = stored_names.post("/v1/telemetry/ingest", json={"events": [event]})
        assert answer.json()["processed"] == 1
    for path in (
        *("/v1/providers", "/v1/traces", "/v1/filters/options", "/metrics", "/v1/trace/low-0"),
        *("/dashboard/audit", "/dashboard/engineering", "/dashboard/export/json"),
        *("/dashboard/export/csv", "/dashboard/export/trace/low-0", "/v1/exports/trace/low-0"),
        *("/v1/trace/low-0/events", "/dashboard/audit/trace/low-0"),
        "/dashboard/audit/trace/low-0?format=json",
    ):
        text = stored_names.get(path).text.lower()
        hidden = AWS.lower() not in text
        assert hidden, path
    names = stored_names.get("/v1/providers").json()["providers"]
    assert "azure_openai" in names and "team_[REDACTED:aws-access-key]" in names


def test_a_stored_name_that_looks_like_a_stand_in_is_a_name(stored_names):
    """Anybody can store the text of a stand-in as a name. A filter with it finds that name."""
    from urllib.parse import parse_qsl, urlsplit

    from tokenpak.telemetry.models import Cost, TelemetryEvent, Usage

    asked = stored_names.get("/dashboard/audit", params={"model": f"m {AWS}"})
    ((_key, stand_in),) = parse_qsl(urlsplit(str(asked.url)).query)
    other = stand_in[:-32] + "0" * 32  # As one of an earlier process.
    for key, name in (("trace-like", stand_in), ("trace-old", other)):
        event = TelemetryEvent(trace_id=key, request_id=key, ts=time.time(), provider="p")
        event.model = name
        storage = stored_names.app.state.storage
        storage.insert_trace(event, Usage(trace_id=key), Cost(trace_id=key, cost_total=1.0), [])

    def found(**query):
        pages = [
            stored_names.get(f"/dashboard/{page}", params=query).text
            for page in ("audit", "engineering", "export/json", "export/csv")
        ]
        keys = ("trace-0", "trace-1", "trace-like", "trace-old")
        rows = [[key for key in keys if key in text] for text in pages]
        assert rows == [rows[0]] * 4
        return rows[0]

    assert found(model=stand_in) == ["trace-like"]
    assert found(model=other) == ["trace-old"]
    assert found(model_ref=stand_in) == ["trace-0"]
    # What stands for no stored name finds nothing, also with the text of a name.
    for unknown in (other, "clean", f"m {AWS}", stand_in + "0"):
        assert found(model_ref=unknown) == []
    # A page that sets a name itself does not know of the hidden one before it.
    assert found(model=stand_in, model_ref=stand_in) == ["trace-like"]
    assert found(model="", model_ref=stand_in) == ["trace-0"]
    assert found(model="", model_ref="") == ["trace-0", "trace-1", "trace-like", "trace-old"]


def test_a_request_reads_the_names_for_a_stand_in_once(stored_names, monkeypatch):
    from tokenpak.telemetry.dashboard import dashboard

    asked = stored_names.get("/dashboard/audit", params={"model": f"m {AWS}"})
    made = []
    stand_in = dashboard._stand_in
    monkeypatch.setattr(dashboard, "_stand_in", lambda name: made.append(1) or stand_in(name))
    query = asked.url.query.decode()
    for page in ("finops", "engineering", "audit", "export/json", "export/csv"):
        made.clear()
        assert stored_names.get(f"/dashboard/{page}?{query}").status_code == 200
        assert 1 <= len(made) <= 2, page  # There are two names.


def test_the_json_routes_keep_ids_numbers_and_clean_names(stored_names):
    def get(path, **params):
        return stored_names.get(path, params=params).json()

    hidden = "m [REDACTED:aws-access-key]"
    assert_same(get("/v1/models"), {"status": "ok", "count": 2, "models": ["clean", hidden]})
    (event,) = get("/v1/trace/trace-0/events")["events"]
    assert_same(event["event_id"], f"trace-0-{GITHUB}")
    trace = get("/v1/trace/trace-0")["trace"]
    assert_same(trace["event"]["request_id"], f"trace-0-{GITHUB}")
    assert trace["usage"]["input_billed"] == 5551234567
    (segment,) = trace["segments"]
    assert segment["segment_id"] == "trace-0" and segment["tokens_raw"] == 7
    clean = get("/v1/trace/trace-1")["trace"]["event"]
    assert json.loads(clean["payload"]) == {"model": "clean", "text": "text"}
    # The filter still takes the stored name.
    found = get("/v1/traces", filter=f"model:m {AWS}")
    assert_same([row["trace_id"] for row in found["traces"]], ["trace-0"])


def test_the_export_of_one_trace_has_its_names(stored_names):
    hidden = "m [REDACTED:aws-access-key]"
    for key, name in (("trace-0", hidden), ("trace-1", "clean")):
        trace = stored_names.get(f"/dashboard/export/trace/{key}").json()["trace"]
        found = [trace[field] for field in ("trace_id", "provider", "model", "status")]
        assert_same(found, [key, name, name, name])


@pytest.mark.parametrize("partial", [0, 1])
@pytest.mark.parametrize("page", ["finops", "engineering", "audit"])
def test_a_page_hides_a_secret_in_its_filters(stored_names, dlp, page, partial):
    filters = {key: f"m {AWS}" for key in ("provider", "model", "agent", "status", "compression")}
    answer = stored_names.get(f"/dashboard/{page}", params={**filters, "partial": partial})
    assert answer.status_code == 200
    assert_hidden(answer.text)
    if page != "finops":  # The filter finds the row by its stored name.
        found = ["trace-0" in answer.text, "trace-1" in answer.text]
        assert found == [True, False]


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


@pytest.mark.parametrize("keep_clean", [False, True])
def test_the_trace_bundle_hides_a_secret_and_keeps_its_ids(monkeypatch, dlp, keep_clean):
    pytest.importorskip("fastapi", reason="fastapi is optional (install [serve] or [telemetry])")
    from starlette.testclient import TestClient

    from tokenpak.telemetry.models import Segment
    from tokenpak.telemetry.server import create_app
    from tokenpak.telemetry.storage import TelemetryDB

    name, key, text = ("é m", "k", UNCERTAIN) if keep_clean else (f"m {AWS}", GITHUB, KEY)
    monkeypatch.setattr(logging.getLogger("httpx"), "disabled", True)  # It shows the address.
    trace_id = f"trace-{AWS}"
    event = {
        "trace_id": trace_id,
        "session_id": GITHUB,
        "provider": name,
        "model": name,
        "agent_id": name,
        "status": name,
        "messages": [
            {"role": "user", "content": text},
            {"role": "assistant", "content": [{"type": "thinking", "thinking": text}]},
        ],
        "usage": {"input_tokens": 5551234567, "note": {key: name}},
        "tool_output": json.dumps({"inner": text}),
    }
    storage = TelemetryDB(":memory:")
    with TestClient(create_app(storage=storage)) as client:
        answer = client.post("/v1/telemetry/ingest", json={"events": [event]})
        assert answer.json()["processed"] == 1
        actions = json.dumps([name])
        storage.insert_segments([Segment(trace_id=trace_id, segment_id="s1", actions=actions)])
        answer = client.get(f"/v1/exports/trace/{trace_id}")
    assert answer.status_code == 200
    bundle = answer.json()
    ids = [bundle["trace_id"], bundle["event"].pop("trace_id"), bundle["event"].pop("session_id")]
    assert_same(ids, [trace_id, trace_id, GITHUB])
    del bundle["trace_id"]
    for part in (bundle["usage"], bundle["cost"], bundle["segments"][0]):
        assert_same(part.pop("trace_id"), trace_id)
    if keep_clean:  # Only the copy of the IDs in the stored event changes.
        stored = storage.get_trace(trace_id)
        for part in ("usage", "cost"):
            assert_same(bundle[part].items() <= stored[part].items(), True)
        raw = json.loads(bundle["event"]["payload"])["raw"]
        assert_same([raw[k] for k in ("messages", "usage")], [event["messages"], event["usage"]])
        assert_same(raw["tool_output"], event["tool_output"])
        return
    assert_hidden(json.dumps(bundle))
    assert_hidden(bundle["event"]["payload"])
    assert_hidden(bundle["usage"]["provider_usage_raw"])
    assert_same(json.loads(bundle["segments"][0]["actions"]), ["m [REDACTED:aws-access-key]"])
    assert bundle["usage"]["input_billed"] == 5551234567


def test_the_csv_of_the_usage_entries_hides_a_secret(home, monkeypatch, dlp):
    pytest.importorskip("fastapi", reason="fastapi is optional (install [serve] or [telemetry])")
    from starlette.testclient import TestClient

    from tokenpak.dashboard.app import create_combined_app
    from tokenpak.telemetry.query import api

    monkeypatch.setattr(api, "VAULT_ENTRIES_DIR", home / "entries")
    (home / "entries").mkdir()
    rows = [
        {"id": AWS, "agent": name, "model": name, "provider": name, "tokens": 5551234567}
        for name in (f"m {AWS}", UNCERTAIN)
    ]
    text = "\n".join(json.dumps({**row, "session_id": GITHUB}) for row in rows)
    (home / "entries" / "2026-01-02.jsonl").write_text(text)
    with TestClient(create_combined_app()) as client:
        dates = {"start_date": "2026-01-02", "end_date": "2026-01-02"}
        answer = client.post("/query/export", json=dates)
    assert answer.status_code == 200
    found = list(csv.DictReader(io.StringIO(answer.text)))
    names = [row[field] for row in found for field in ("agent", "model", "provider")]
    assert_same(names, ["m [REDACTED:aws-access-key]"] * 3 + [UNCERTAIN] * 3)
    kept = [(row["id"], row["session_id"], row["tokens"]) for row in found]
    assert_same(kept, [(AWS, GITHUB, "5551234567")] * 2)


# -- Alerts about a sign-in and about memory --------------------------------------------------


def test_the_webhook_about_a_sign_in_hides_a_secret(web, dlp):
    from tokenpak.security.auth_alert import WebhookNotificationHook

    details = {"consecutive_failures": 3, "timestamp": AWS, "more": [{GITHUB: KEY}]}
    WebhookNotificationHook(web.url)(f"p {AWS}", "auth-failure-detected", details)
    assert_hidden(web.bodies[0])
    sent = json.loads(web.bodies[0])
    assert_same(sent["provider"], "p [REDACTED:aws-access-key]")
    leaked = AWS.lower() in web.bodies[0].lower()  # The message changes the case of the provider.
    assert not leaked
    assert sent["details"]["consecutive_failures"] == 3


@pytest.mark.parametrize("about", ["sign-in", "memory"])
def test_the_telegram_message_outside_the_channels_hides_a_secret(monkeypatch, caplog, dlp, about):
    """Both senders have the address of Telegram in the code, so the request is read here."""
    import urllib.request

    from tokenpak.security import auth_alert
    from tokenpak.telemetry.monitoring import swap_alert

    sent = []

    def answer(request, timeout):
        sent.append(request.data.decode())
        return io.BytesIO(b'{"ok": true}')

    monkeypatch.setattr(urllib.request, "urlopen", answer)
    caplog.set_level("DEBUG")
    if about == "sign-in":
        monkeypatch.setattr(auth_alert, "TELEGRAM_BOT_TOKEN", "token")
        monkeypatch.setattr(auth_alert, "TELEGRAM_CHAT_ID", "chat")
        auth_alert._on_auth_failure(f"p {AWS}", "auth-failure-detected", {"timestamp": GITHUB})
    else:
        monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "token")
        monkeypatch.setattr(swap_alert, "HOSTNAME", AWS)
        monkeypatch.setattr(swap_alert, "_last_alert_time", 0.0)
        monkeypatch.setattr(swap_alert, "_get_swap_mb", lambda: (2048.0, 4096.0, 50.0))
        fired = swap_alert.check_swap_pressure(threshold_mb=1, cooldown_s=0)
        assert fired
    assert len(sent) == 1
    shown = sent[0] + caplog.text
    caplog.clear()
    leaked = leaks(shown) or AWS.lower() in shown.lower()
    marked = "[redacted:" in sent[0].lower()
    assert (leaked, marked) == (False, True)


@pytest.mark.parametrize("answer", ["ok", "refused", "unusable"])
def test_the_log_about_a_sign_in_does_not_show_the_address(web, caplog, monkeypatch, answer):
    from tokenpak.security import auth_alert, auth_guard

    private = "private-part-of-the-address"
    port = {"ok": "", "refused": "", "unusable": "x"}[answer]
    url = f"{web.url}{port}/{private}"
    if answer == "refused":
        web.RequestHandlerClass.do_POST = lambda self: self.send_error(404)
    monkeypatch.setenv("TOKENPAK_ALERT_WEBHOOK_URL", url)
    monkeypatch.setattr(auth_guard, "AUTH_GUARD", auth_guard.AuthGuard())
    caplog.set_level("DEBUG")
    auth_alert._auto_register_from_env()
    (hook,) = auth_guard.AUTH_GUARD._handlers
    hook("p", "auth-failure-detected", {})
    monkeypatch.setattr(auth_alert, "TELEGRAM_BOT_TOKEN", f"{private}\n")
    auth_alert._send_telegram("text", "chat")
    assert "webhook" in caplog.text and "Telegram" in caplog.text
    assert private not in caplog.text


# -- One rule for all of them ----------------------------------------------------------------


def forms():
    """A secret in each kind of place, also where a request to a provider keeps it.

    Each one goes out alone: a key in the same text can hide that another one is missed.
    """
    inner = {"x-api-key": [OPAQUE]}
    escaped = "".join(f"\\u{ord(letter):04x}" for letter in OPAQUE)
    alone, in_list = f'{{"n": 1, "api_key": "{escaped}"}}', f'{{"x-api-key": ["a", "{escaped}"]}}'
    return {
        "list": {"list": ["a", {"deep": [KEY]}]},
        "name": {AWS: "name"},
        "encrypted": {"encrypted_content": AWS},
        "thinking": {"block": {"type": "thinking", "thinking": GITHUB}},
        "sign-in": {"mcp_servers": [{"type": "url", "authorization_token": GITHUB}]},
        "escaped": {"escaped": '["' + AWS.replace("A", "\\u0041") + '"]'},
        "named": {"api_key": OPAQUE},
        "header": {"headers": {"Authorization": f"Bearer {OPAQUE}"}},
        "named-list": {"headers": inner},
        "header-list": {"headers": {"Authorization": ["none", f"Bearer {OPAQUE}"]}},
        "later-in-list": {"x-api-key": ["it's", 1, None, {"a": ["]", "}"]}, OPAQUE]},
        "list-in-list": {"x-api-key": [["none"], [OPAQUE]]},
        "text-list": {"x-api-key": json.dumps([OPAQUE])},
        "json": {"json": json.dumps(inner)},
        "json-in-json": {"json": json.dumps({"json": json.dumps(inner, indent=2)})},
        "yaml": {"text": f"x-api-key: [ {OPAQUE} ]"},
        "python": {"text": str(inner)},
        "escaped-named": {"api_key": escaped},
        "escaped-alone": {"text": alone},
        "escaped-in-list": {"text": in_list},
        "escaped-alone-in-json": {"json": json.dumps({"json": json.dumps({"json": alone})})},
        "escaped-in-list-in-json": {"json": json.dumps({"json": in_list})},
        "escaped-under-a-secret": {"text": json.dumps({"token": alone})},
        "cut-off": {"text": json.dumps(inner)[:-3]},
    }


def _through_webhook(data, web, **_):
    WebhookChannel(web.url).send("e", "info", json.dumps(data), **data)
    WebhookChannel(web.url).send("e", "info", "m", type="thinking", extra=data)
    return web.bodies


def _through_sign_in(data, web, **_):
    from tokenpak.security.auth_alert import WebhookNotificationHook

    WebhookNotificationHook(web.url)("p", "auth-failure-detected", data)
    return web.bodies


def _through_slack(data, web, **_):
    SlackChannel(web.url).send("e", "info", json.dumps(data))
    return web.bodies


def _through_telegram(data, web, monkeypatch, **_):
    monkeypatch.setattr(telegram, "_API_BASE", web.url)
    TelegramChannel("token", "chat").send("e", "info", json.dumps(data))
    return web.bodies


def _through_mail(data, mail, **_):
    channel = EmailChannel("127.0.0.1", mail.server_address[1], "to@example.com", use_tls=False)
    channel.send("e", "info", json.dumps(data))
    return [message_from_string(mail.letters[0]).get_payload(decode=True).decode()]


def _through_goals(data, home, capsys, **_):
    import yaml

    goals(capsys, "add", "--type", "metric", "--target", "1", "--name", "n", "--metric", "m")
    stored = home / "goals.yaml"
    content = yaml.safe_load(stored.read_text())
    content["goals"][0]["metadata"] = data
    stored.write_text(yaml.safe_dump(content))
    return [goals(capsys, "export")]


def _through_fingerprint(data, **_):
    from tokenpak.compression.fingerprinting import PrivacyLevel, apply_privacy

    segments = [{"type": key} for key in (AWS, GITHUB, KEY)]
    found = {"segments": segments, "total_tokens": 3, "more": data}
    return [json.dumps(apply_privacy(found, level)) for level in list(PrivacyLevel)[1:]]


def _through_trace(data, **_):
    pytest.importorskip("fastapi", reason="fastapi is optional (install [serve] or [telemetry])")
    from starlette.testclient import TestClient

    from tokenpak.telemetry.server import create_app
    from tokenpak.telemetry.storage import TelemetryDB

    event = {"trace_id": "t", "provider": "p", "model": "m", "raw": {"tool": data}}
    with TestClient(create_app(storage=TelemetryDB(":memory:"))) as client:
        client.post("/v1/telemetry/ingest", json={"events": [event]})
        return [client.get("/v1/exports/trace/t").text]


def _through_names(data, home, **_):
    name = json.dumps(data)
    body, _status, _headers = ExportAPI.handle(b"{}", [{"request_id": "r", "model": name}])
    tracker = BudgetTracker(db_path=str(home / "budget.db"))
    try:
        tracker.record_spend(model=name, cost_usd=0.25, agent=name, request_id="r")
        return [body.decode(), tracker.export_csv()]
    finally:
        tracker.close()


WAYS = [value for key, value in list(globals().items()) if key.startswith("_through_")]


@pytest.mark.parametrize("way", WAYS, ids=lambda way: way.__name__[9:])
@pytest.mark.parametrize("form", forms())
def test_the_same_structure_leaks_nowhere(home, web, mail, monkeypatch, capsys, way, form):
    data = forms()[form]
    texts = way(data, home=home, web=web, mail=mail, monkeypatch=monkeypatch, capsys=capsys)
    assert texts
    assert [leaks(text) for text in texts] == [False] * len(texts)
    assert ["[REDACTED:" in text for text in texts] == [True] * len(texts)


@pytest.mark.parametrize(
    "text",
    [
        "tokens: [1, 2]",
        json.dumps({"tokens": [OPAQUE], "token_ids": [OPAQUE]}),
        json.dumps({"max_tokens": [4096, 8192], "token_count": [10**24]}),
        json.dumps({"password": [12345678901, 1.5, True, None], "key": ["ctrl+c", "enter"]}),
        json.dumps({"token": ["hello", "wonderful"], "in": json.dumps({"secret": ["change_me"]})}),
        "api_key: [REDACTED:generic-api-key]",
        json.dumps(
            {"name": "caf\u00e9 no. 12345", "e": [json.dumps({"dish": ["caf\u00e9 2024"]})]}
        ),
        json.dumps({"key": "caf\u00e9", "password": "none\n", "tokens": f"{OPAQUE}\n"}),
    ],
    ids=["count", "plural", "numbers", "values", "words", "placeholder", "escapes", "escapes-2"],
)
def test_an_ordinary_list_stays_as_it_is(web, text):
    WebhookChannel(web.url).send("e", "info", text, more=[text])
    sent = json.loads(web.bodies[0])
    assert_same([sent["message"], *sent["more"]], [text, text])


def test_only_the_secret_in_a_list_changes(web):
    text = f'{{"n": 1.0, "x-api-key": [ "a\\\\",2.0, "{OPAQUE}" ],  "e": "\\u00e9"}}'
    WebhookChannel(web.url).send("e", "info", text)
    expected = text.replace(OPAQUE, "[REDACTED:generic-api-key]")
    assert_same(json.loads(web.bodies[0])["message"], expected)


@pytest.mark.parametrize(
    "text",
    ["token:[" * 40_000, 'token: ["' + "['\"" * 60_000, "token: [" + "'a " * 90_000]
    + ["token: " + "[" * 250_000, "token: [" + "\\" * 250_000, "a-" * 125_000 + "["]
    + ['"token": "' * 40_000 + "\\n"],
    ids=["names", "quotes", "open", "brackets", "backslashes", "long-name", "texts"],
)
@pytest.mark.timeout(60)
def test_a_long_text_does_not_take_long(text):
    from tokenpak.security.retention_policy import _redact_export_value

    start = time.process_time()
    _redact_export_value({"text": text})
    # About 0.5 s when it is linear, and minutes when it is not.
    assert time.process_time() - start < 20


def test_only_the_places_of_a_secret_change(web):
    text = f'{{"key": "{AWS}", "n": 9007199254740993.0, "e": "\\u00e9",  "t": "\\n"}}'
    entries = {AWS: 1, AWS[:-1] + "Q": 2, "[REDACTED:aws-access-key]": 3, "password": "none"}
    WebhookChannel(web.url).send("e", "info", text, entries=entries, tool_output=[text])
    sent = json.loads(web.bodies[0])
    expected = text.replace(AWS, "[REDACTED:aws-access-key]")
    assert_same([sent["message"], *sent["tool_output"]], [expected] * 2)
    first = "[REDACTED:aws-access-key]"
    names = {first: 1, f"{first} (2)": 2, f"{first} (3)": 3, "password": "none"}
    assert_same(sent["entries"], names)


def test_a_segment_without_a_type_stays_valid():
    from tokenpak.compression.fingerprinting import PrivacyLevel, apply_privacy

    found = {"segments": [{"token_estimate": 1}], "total_tokens": 1}
    assert apply_privacy(found, PrivacyLevel.FULL) == found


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
