# SPDX-License-Identifier: Apache-2.0
"""Native Windows smoke: run this file outside the checkout in a wheel-only venv.

The smoke uses synthetic PE clients, a disposable home and an ephemeral
loopback HTTP server. The launcher audit hook limits the CPython operations
these paths use: subprocess.Popen for client and daemon starts, and
socket.getaddrinfo and socket.connect for urllib health probes. Its scope is
the Python launcher process. The trusted PE shims check their own HTTP target.
This harness is designed for these fixtures and provides no OS sandbox.
"""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

MODULES = {
    "claude": "tokenpak.companion.windows_claude",
    "codex": "tokenpak.companion.codex.windows_launcher",
}
SESSION_ENV = "TOKENPAK_COMPANION_SESSION_DIR"
PROMPT = 'local smoke with spaces, "quotes", and café'

# Install the audit hook before entering the packaged __main__.
AUDIT_GUARD = r"""
import os, pathlib, subprocess
def guard(event, args):
    forbidden = False
    if event == "socket.getaddrinfo":
        # urllib resolves the host before attempting a connection.
        forbidden = args[0] != "127.0.0.1"
    elif event == "socket.connect":
        forbidden = args[1] != ("127.0.0.1", int(os.environ["SMOKE_PORT"]))
    elif event == "subprocess.Popen":
        clients = {
            pathlib.Path(os.environ["SMOKE_BIN"], name + ".exe")
            for name in ("claude", "codex")
        }
        executable, command_line = args[:2]
        if executable is not None:
            forbidden = pathlib.Path(executable).resolve() not in {
                client.resolve() for client in clients
            }
        else:
            # Windows leaves executable=None and supplies list2cmdline(argv).
            # Match only a complete, known absolute executable token; do not
            # parse Windows quoting with POSIX shlex or accept arbitrary prefixes.
            prefixes = [subprocess.list2cmdline([str(client)]) for client in clients]
            forbidden = not isinstance(command_line, str) or not any(
                command_line == prefix or command_line.startswith(prefix + " ")
                for prefix in prefixes
            )
    if forbidden:
        # A refused health probe can lead to a second refusal at daemon startup.
        with pathlib.Path(os.environ["SMOKE_BLOCKED"]).open("a", encoding="ascii") as log:
            log.write(event + "\n")
        raise RuntimeError("smoke refused external network or non-fixture process")
"""

BOOTSTRAP = (
    AUDIT_GUARD
    + r"""
import runpy, sys
sys.addaudithook(guard)
sys.argv = sys.argv[1:]
runpy.run_module(sys.argv[0], run_name="__main__")
"""
)

FAKE_CLIENT = r"""#!python
import json, os, sys
from pathlib import Path
from urllib.parse import urlsplit
from urllib.request import Request, urlopen

if sys.version_info >= (3, 11):
    import tomllib
else:
    import tomli as tomllib

args = sys.argv[1:]
if args[-3:-1] == ["mcp", "get"]:
    raise SystemExit(0)  # The launcher asks if the server is registered.
record_path = Path(os.environ["SMOKE_RECORD"])
record = {"args": args}
# A rejected launch must detect a client even if it exits before HTTP.
record_path.write_text(json.dumps(record), encoding="utf-8")
if args not in (["--help"], ["--version"]):
    settings = {}
    for index, arg in enumerate(args[:-1]):
        if arg in ("-c", "--config"):
            key, value = args[index + 1].split("=", 1)
            settings[key] = tomllib.loads("v = " + value)["v"]
    base = os.environ.get("ANTHROPIC_BASE_URL")
    if base:
        url = base + "/v1/messages"
    else:
        provider = settings["model_provider"]
        url = settings["model_providers." + provider + ".base_url"] + "/responses"
    assert urlsplit(url).netloc == "127.0.0.1:" + os.environ["SMOKE_PORT"], url
    request = Request(url, data=b'{"smoke": true}',
                      headers={"Content-Type": "application/json"})
    with urlopen(request, timeout=5) as response:
        assert json.load(response) == {"smoke": "ok"}
    record.update(url=url, overrides=settings,
                  forecast_routing=os.environ.get("TOKENPAK_FORECAST_ROUTING"),
                  session=os.environ["TOKENPAK_COMPANION_SESSION_DIR"],
                  session_alias=os.environ.get("TOKENPAK_SESSION_DIR"),
                  python=os.environ["TOKENPAK_COMPANION_PYTHON"])
    record_path.write_text(json.dumps(record), encoding="utf-8")
print("local fake client executed")
raise SystemExit(int(os.environ["SMOKE_EXIT"]))
"""


class LauncherAuditGuardTests(unittest.TestCase):
    """Exercise audit event shapes on every platform using synthetic arguments."""

    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="audit guard café ")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.bin = self.root / "fake clients"
        self.blocked = self.root / "blocked.txt"
        environment = patch.dict(
            os.environ,
            {
                "SMOKE_BIN": str(self.bin),
                "SMOKE_BLOCKED": str(self.blocked),
                "SMOKE_PORT": "12345",
            },
        )
        environment.start()
        self.addCleanup(environment.stop)
        scope = {}
        exec(AUDIT_GUARD, scope)
        self.guard = scope["guard"]

    def test_windows_none_executable_accepts_only_complete_fixture_tokens(self):
        for client in ("claude", "codex"):
            for args in ([], ["--help"], ["-p", PROMPT]):
                with self.subTest(client=client, args=args):
                    command = subprocess.list2cmdline([str(self.bin / (client + ".exe")), *args])
                    self.guard("subprocess.Popen", (None, command, None, {}))
        self.assertFalse(self.blocked.exists())

    def test_windows_none_executable_rejects_other_or_ambiguous_commands(self):
        client = self.bin / "claude.exe"
        prefix = subprocess.list2cmdline([str(client)])
        for command in (
            None,
            [],
            "",
            "claude.exe --help",
            prefix + "suffix --help",
            subprocess.list2cmdline([str(client) + ".other", "--help"]),
            subprocess.list2cmdline([sys.executable, "-m", "tokenpak", "start"]),
        ):
            with self.subTest(command=command):
                self.blocked.unlink(missing_ok=True)
                with self.assertRaisesRegex(RuntimeError, "non-fixture process"):
                    self.guard("subprocess.Popen", (None, command, None, {}))
                self.assertEqual(self.blocked.read_text().splitlines(), ["subprocess.Popen"])

    def test_explicit_executable_controls_admission(self):
        for client in ("claude", "codex"):
            executable = str(self.bin / (client + ".exe"))
            self.guard("subprocess.Popen", (executable, [executable, "--help"], None, {}))
        with self.assertRaisesRegex(RuntimeError, "non-fixture process"):
            self.guard(
                "subprocess.Popen", (sys.executable, [str(self.bin / "claude.exe")], None, {})
            )
        self.assertEqual(self.blocked.read_text().splitlines(), ["subprocess.Popen"])

    def test_network_remains_fixture_only(self):
        self.guard("socket.getaddrinfo", ("127.0.0.1", 12345, 0, 1, 0))
        self.guard("socket.connect", (None, ("127.0.0.1", 12345)))
        self.assertFalse(self.blocked.exists())
        with self.assertRaisesRegex(RuntimeError, "external network"):
            self.guard("socket.connect", (None, ("192.0.2.1", 12345)))
        self.assertEqual(self.blocked.read_text().splitlines(), ["socket.connect"])


@unittest.skipUnless(sys.platform == "win32", "requires native Windows and an installed wheel")
@unittest.skipUnless(__name__ == "__main__", "run this smoke script directly in a wheel-only venv")
class WindowsPackagedLaunchers(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="launcher smoke café ")
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.home = self.root / "user home"
        self.state = self.home / ".tpk"
        self.bin = self.root / "fake clients"
        self.work = self.root / "empty project"
        for directory in (self.state, self.bin, self.work):
            directory.mkdir(parents=True)
        self.record = self.root / "client.json"
        self.blocked = self.root / "blocked.txt"
        # Allowlist OS plumbing, never inherit provider credentials, proxy
        # settings, Python paths, or a developer's TokenPak configuration.
        keep = {"systemroot", "windir", "comspec", "pathext", "systemdrive"}
        self.env = {key: value for key, value in os.environ.items() if key.lower() in keep}
        self.env.update(
            HOME=str(self.home),
            USERPROFILE=str(self.home),
            APPDATA=str(self.home / "AppData" / "Roaming"),
            LOCALAPPDATA=str(self.home / "AppData" / "Local"),
            TEMP=str(self.root),
            TMP=str(self.root),
            PATH=os.pathsep.join((str(self.bin), str(Path(sys.executable).parent))),
            # Keep urllib from falling back to Windows registry proxy settings.
            NO_PROXY="*",
            PYTHONUTF8="1",
            TOKENPAK_HOME=str(self.state),
            CODEX_HOME=str(self.home / ".codex"),
            TOKENPAK_COMPANION_JOURNAL_DIR=str(self.state / "companion"),
            TOKENPAK_CODEX_BINARY=str(self.bin / "codex.exe"),
            TOKENPAK_PROXY_PROBE_TIMEOUT_SECONDS="2",
            SMOKE_BIN=str(self.bin),
            SMOKE_RECORD=str(self.record),
            SMOKE_BLOCKED=str(self.blocked),
            SMOKE_EXIT="0",
        )
        # pip's bundled launcher generator produces real Windows .exe shims,
        # so CreateProcess, discovery, quoting and exit propagation are native.
        from pip._vendor.distlib.scripts import ScriptMaker

        source = self.root / "client source"
        source.mkdir()
        maker = ScriptMaker(str(source), str(self.bin))
        maker.executable = sys.executable
        for name in MODULES:
            (source / (name + ".py")).write_text(FAKE_CLIENT, encoding="utf-8")
            maker.make(name + ".py")
            self.assertTrue((self.bin / (name + ".exe")).is_file())
        self.requests = []
        requests = self.requests

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                requests.append(("GET", self.path))
                self.respond({"status": "ok", "version": "smoke"}, self.path == "/health")

            def do_POST(self):
                requests.append(("POST", self.path))
                body = self.rfile.read(int(self.headers.get("Content-Length", "0")))
                self.respond(
                    {"smoke": "ok"},
                    self.path in ("/v1/messages", "/v1/responses", "/caller-v1/responses")
                    and json.loads(body) == {"smoke": True},
                )

            def respond(self, body, valid):
                data = json.dumps(body).encode()
                self.send_response(200 if valid else 400)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, *args):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.addCleanup(self.stop_server)
        self.env["SMOKE_PORT"] = str(self.server.server_port)
        self.base = f"http://127.0.0.1:{self.server.server_port}"
        settings = self.home / ".claude" / "settings.json"
        settings.parent.mkdir()
        self.original_settings = '{"theme":"dark","permissions":{"defaultMode":"default"}}'
        settings.write_text(self.original_settings, encoding="utf-8")

    def stop_server(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)
        self.assertFalse(self.thread.is_alive())

    def launch(self, client, args, expected=0, *, blocked=()):
        self.record.unlink(missing_ok=True)
        self.blocked.unlink(missing_ok=True)
        self.requests.clear()
        result = subprocess.run(
            [sys.executable, "-I", "-X", "utf8", "-c", BOOTSTRAP, MODULES[client], *args],
            cwd=self.work,
            env=self.env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=30,
        )
        denied = tuple(self.blocked.read_text().splitlines()) if self.blocked.exists() else ()
        self.assertEqual(denied, blocked, result.stdout + result.stderr)
        self.assertEqual(result.returncode, expected, result.stdout + result.stderr)
        return result

    def exercise(self, client, address):
        self.env["TOKENPAK_PORT"] = str(self.server.server_port)
        if address == "url":
            # The explicit URL must win over a different port and normalize '/'.
            self.env["TOKENPAK_PORT"] = "1"
            self.env["TOKENPAK_PROXY_URL"] = self.base + "/"
        sessions = []
        for exit_code in (0, 37):
            with self.subTest(client=client, address=address, exit_code=exit_code):
                self.env["SMOKE_EXIT"] = str(exit_code)
                args = ["-p", PROMPT] if client == "claude" else ["exec", PROMPT]
                if client == "codex":
                    args = ["-c", 'model_reasoning_effort="low"', *args]
                self.launch(client, args, exit_code)
                record = json.loads(self.record.read_text(encoding="utf-8"))
                self.assertIn(PROMPT, record["args"])
                self.assertIn(("GET", "/health"), self.requests)
                endpoint = "/v1/messages" if client == "claude" else "/v1/responses"
                self.assertIn(("POST", endpoint), self.requests)
                self.assertEqual(record["url"], self.base + endpoint)
                self.assertEqual(Path(record["python"]), Path(sys.executable))
                session = Path(record["session"])
                self.assertTrue(session.is_dir())
                self.assertTrue(session.is_relative_to(self.state / "companion" / "run"))
                sessions.append(session)
                self.assertNotIn("--dangerously-skip-permissions", record["args"])
                self.assertNotIn("--dangerously-bypass-approvals-and-sandbox", record["args"])
                if client == "claude":
                    self.check_claude_overlay(record, session)
                else:
                    overrides = record["overrides"]
                    self.assertEqual(overrides["model_reasoning_effort"], "low")
                    self.assertEqual(overrides["model_provider"], "tokenpak_local")
                    prefix = "model_providers.tokenpak_local."
                    self.assertEqual(overrides[prefix + "wire_api"], "responses")
                    self.assertIs(overrides[prefix + "requires_openai_auth"], True)
                    self.assertIs(overrides[prefix + "supports_websockets"], False)
                    self.assertIs(overrides["features.codex_hooks"], True)
                    for event in (
                        "SessionStart",
                        "UserPromptSubmit",
                        "PreToolUse",
                        "PostToolUse",
                        "Stop",
                    ):
                        self.assertIn("hooks." + event, overrides)
                    self.assertEqual(record["session_alias"], str(session))
                    self.assertEqual(
                        overrides["mcp_servers.tokenpak-companion.env." + SESSION_ENV], str(session)
                    )
                    self.assertEqual(
                        overrides["mcp_servers.tokenpak-companion.env.TOKENPAK_SESSION_DIR"],
                        str(session),
                    )
                    self.assertIn("--no-daemon", record["args"])
                print(f"PASS {client} {address} child exit={exit_code}", flush=True)
        self.assertEqual(len(set(sessions)), 2, "launches must have separate session directories")

    def check_claude_overlay(self, record, session):
        args = record["args"]
        settings = Path(args[args.index("--settings") + 1])
        self.assertEqual(settings.parent, session)
        overlay = json.loads(settings.read_text(encoding="utf-8"))
        self.assertEqual(overlay["theme"], "dark")
        self.assertEqual(overlay["permissions"]["defaultMode"], "default")
        hooks = [h for entries in overlay["hooks"].values() for e in entries for h in e["hooks"]]
        self.assertTrue(any(h.get("args", [])[-1:] == ["bind"] for h in hooks))
        self.assertTrue(
            any("tokenpak.companion.hooks.pre_send" in " ".join(h.get("args", [])) for h in hooks)
        )
        for hook in hooks:
            self.assertEqual(Path(hook["command"]), Path(sys.executable))
            # Python 3.10 has no ``-P``: the code takes the current folder off the path itself.
            safe = "-P" if sys.version_info >= (3, 11) else "import sys; sys.path.pop(0); "
            self.assertTrue(any(arg.startswith(safe) for arg in hook["args"]), hook)
        mcp = json.loads(Path(args[args.index("--mcp-config") + 1]).read_text(encoding="utf-8"))
        self.assertEqual(mcp["mcpServers"]["tokenpak-companion"]["env"][SESSION_ENV], str(session))
        self.assertEqual(
            (self.home / ".claude" / "settings.json").read_text(encoding="utf-8"),
            self.original_settings,
        )

    def test_claude_explicit_url(self):
        self.exercise("claude", "url")

    def test_claude_port_fallback(self):
        self.exercise("claude", "port")

    def test_codex_explicit_url(self):
        self.exercise("codex", "url")

    def test_codex_path_discovery_with_port_fallback(self):
        # The isolated PATH puts the synthetic codex.exe first.
        del self.env["TOKENPAK_CODEX_BINARY"]
        self.exercise("codex", "port")

    def test_codex_explicit_provider_override_preserves_routing_and_session_isolation(self):
        # Explicit caller `model_provider` override must win over TokenPak's local proxy
        # route without injecting `model_providers.tokenpak_local.*`, while preserving
        # per-launch session isolation, hooks, MCP env binding, and exit propagation.
        self.env["TOKENPAK_PROXY_URL"] = self.base
        caller_base = self.base + "/caller-v1"
        sessions = []
        for exit_code in (0, 29):
            with self.subTest(exit_code=exit_code):
                self.env["SMOKE_EXIT"] = str(exit_code)
                args = [
                    "-c",
                    'model_provider="caller_custom"',
                    "-c",
                    f'model_providers.caller_custom.base_url="{caller_base}"',
                    "exec",
                    PROMPT,
                ]
                self.launch("codex", args, exit_code)
                record = json.loads(self.record.read_text(encoding="utf-8"))
                self.assertIn(PROMPT, record["args"])
                self.assertIn(("GET", "/health"), self.requests)
                self.assertIn(("POST", "/caller-v1/responses"), self.requests)
                self.assertNotIn(("POST", "/v1/responses"), self.requests)
                self.assertEqual(record["url"], caller_base + "/responses")
                self.assertEqual(record["forecast_routing"], "unknown")
                overrides = record["overrides"]
                self.assertEqual(overrides["model_provider"], "caller_custom")
                self.assertFalse(
                    any(k.startswith("model_providers.tokenpak_local.") for k in overrides),
                    overrides,
                )
                session = Path(record["session"])
                self.assertTrue(session.is_dir())
                self.assertTrue(session.is_relative_to(self.state / "companion" / "run"))
                sessions.append(session)
                self.assertEqual(record["session_alias"], str(session))
                self.assertEqual(
                    overrides["mcp_servers.tokenpak-companion.env." + SESSION_ENV], str(session)
                )
                self.assertEqual(
                    overrides["mcp_servers.tokenpak-companion.env.TOKENPAK_SESSION_DIR"],
                    str(session),
                )
                self.assertIs(overrides["features.codex_hooks"], True)
                for event in (
                    "SessionStart",
                    "UserPromptSubmit",
                    "PreToolUse",
                    "PostToolUse",
                    "Stop",
                ):
                    self.assertIn("hooks." + event, overrides)
                self.assertIn("--no-daemon", record["args"])
                self.assertNotIn("--dangerously-bypass-approvals-and-sandbox", record["args"])
                print(
                    f"PASS codex explicit-provider-override child exit={exit_code}",
                    flush=True,
                )
        self.assertEqual(len(set(sessions)), 2, "launches must have separate session directories")
        # With spend guard required, explicit provider override refuses fail-closed before client:
        self.env["TOKENPAK_CODEX_REQUIRE_GUARD"] = "1"
        result = self.launch(
            "codex",
            [
                "-c",
                'model_provider="caller_custom"',
                "-c",
                f'model_providers.caller_custom.base_url="{caller_base}"',
                "exec",
                PROMPT,
            ],
            expected=1,
        )
        self.assertIn("no healthy TokenPak proxy route", result.stderr)
        self.assertFalse(self.record.exists())

    def test_help_and_version_without_proxy(self):
        self.env["TOKENPAK_PROXY_URL"] = "http://127.0.0.1:invalid"
        for client in MODULES:
            for argument in ("--help", "--version"):
                with self.subTest(client=client, argument=argument):
                    self.launch(client, [argument])
                    record = json.loads(self.record.read_text(encoding="utf-8"))
                    self.assertEqual(record["args"], [argument])
                    self.assertEqual(self.requests, [])

    def test_invalid_proxy_refuses_before_client(self):
        self.env["TOKENPAK_PROXY_URL"] = "http://127.0.0.1:invalid"
        for client in MODULES:
            with self.subTest(client=client):
                result = self.launch(client, [PROMPT], expected=1)
                self.assertEqual(result.stdout, "")
                self.assertEqual(
                    result.stderr.splitlines(),
                    ["tokenpak: Port could not be cast to integer value as 'invalid'"],
                )
                self.assertFalse(self.record.exists())
                self.assertEqual(self.requests, [])

    def test_unhealthy_fixture_cannot_start_daemon(self):
        self.env["TOKENPAK_PROXY_URL"] = self.base + "/unhealthy"
        for client in MODULES:
            with self.subTest(client=client):
                self.launch(client, [PROMPT], expected=1, blocked=("subprocess.Popen",))
                self.assertEqual(self.requests, [("GET", "/unhealthy/health")])
                self.assertFalse(self.record.exists())

    def test_proxy_probe_is_blocked_before_resolving_external_host_or_connecting_elsewhere(self):
        for url, event in (
            ("http://launcher-smoke.invalid:80", "socket.getaddrinfo"),
            ("http://127.0.0.1:1", "socket.connect"),
        ):
            self.env["TOKENPAK_PROXY_URL"] = url
            for client in MODULES:
                with self.subTest(client=client, event=event):
                    self.launch(client, [PROMPT], expected=1, blocked=(event, "subprocess.Popen"))
                    self.assertEqual(self.requests, [])
                    self.assertFalse(self.record.exists())

    def test_imports_are_from_installed_wheel(self):
        self.assertNotEqual(sys.prefix, sys.base_prefix, "use a disposable venv")
        for module in (*MODULES.values(), "tokenpak.companion._proxy_endpoint"):
            spec = importlib.util.find_spec(module)
            self.assertIsNotNone(spec)
            path = Path(spec.origin).resolve()
            self.assertTrue(path.is_relative_to(Path(sys.prefix).resolve()), str(path))
            self.assertIn("site-packages", path.parts)
            print(f"Installed module: {module}: {path}", flush=True)


if __name__ == "__main__":
    if sys.platform != "win32":
        raise SystemExit("This smoke requires native Windows; Linux skips are not acceptance.")
    unittest.main(verbosity=2)
