# SPDX-License-Identifier: Apache-2.0
"""Fixtures for P0 real-client qualification (disposable homes, offline provider, write watch).

Hard safety invariants:
- Skips every test cleanly unless ``TOKENPAK_REALCLIENT=1`` is set.
- Never reads, copies, or writes real user homes or credentials.
- Unsets all inherited ``TOKENPAK_*`` and provider environment variables.
- Routes traffic exclusively to an ephemeral loopback HTTP fixture (never port 8766).
- Verifies real ``~/.codex``, ``~/.claude``, ``~/.gemini``, ``~/.agents``, and
  ``~/.antigravity*`` SHA-256 manifests are byte-identical before and after.
"""

from __future__ import annotations

import json
import os
import platform
import shutil
import socket
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

from tests.realclient.write_watch import (
    FileEntry,
    diff_snapshots,
    real_home_dir,
    real_user_client_homes,
    snapshot_real_client_configs,
    snapshot_tree,
)

REALCLIENT_ENV = "TOKENPAK_REALCLIENT"

# Strict allow-list of benign OS/runtime environment variables inherited by
# disposable client subprocesses. Prevents leaking GOOGLE_*, AWS_*, AZURE_*,
# GH_TOKEN, ANTHROPIC_*, OPENAI_*, TOKENPAK_*, CLAUDE_*, CODEX_*, or GEMINI_*.
_SAFE_ENV_ALLOWLIST = frozenset(
    {
        "PATH",
        "PATHEXT",
        "SYSTEMROOT",
        "WINDIR",
        "COMSPEC",
        "TEMP",
        "TMP",
        "TMPDIR",
        "LANG",
        "LC_ALL",
        "LC_CTYPE",
        "TERM",
        "USER",
        "USERNAME",
        "LOGNAME",
        "SHELL",
        "OS",
        "NUMBER_OF_PROCESSORS",
        "PROCESSOR_ARCHITECTURE",
        "PROGRAMFILES",
        "PROGRAMFILES(X86)",
        "COMMONPROGRAMFILES",
        "SYSTEMDRIVE",
        "NODE_EXTRA_CA_CERTS",
        "SSL_CERT_FILE",
        "SSL_CERT_DIR",
        "VIRTUAL_ENV",
    }
)


def reserve_closed_loopback_port() -> int:
    """Bind and immediately release an ephemeral loopback port (never 8766 or 28766)."""
    for _ in range(16):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.bind(("127.0.0.1", 0))
            port = int(s.getsockname()[1])
        if port not in (8766, 28766):
            return port
    raise RuntimeError("Could not allocate a non-default closed loopback port")


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    """Skip all real-client qualification tests unless TOKENPAK_REALCLIENT=1."""
    if os.environ.get(REALCLIENT_ENV) == "1":
        return
    marker = pytest.mark.skip(reason=f"P0 real-client qualification requires {REALCLIENT_ENV}=1")
    for item in items:
        if "tests/realclient" in str(item.fspath).replace("\\", "/"):
            item.add_marker(marker)


def find_binary(name: str, extra_candidates: tuple[Path, ...] = ()) -> str | None:
    """Locate a client binary on PATH or in known local install paths."""
    found = shutil.which(name)
    if found:
        return found
    for candidate in extra_candidates:
        if candidate.is_file():
            return str(candidate)
    return None


def probe_version(binary: str | None) -> str:
    """Return a short single-line version string for *binary*, or ``unavailable``."""
    if not binary:
        return "unavailable"
    try:
        proc = subprocess.run(
            [binary, "--version"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=10,
        )
        first = (proc.stdout or "").strip().splitlines()
        return first[0].strip() if first else f"exit={proc.returncode}"
    except (OSError, subprocess.TimeoutExpired) as exc:
        return f"error:{type(exc).__name__}"


@dataclass(frozen=True)
class RecordedRequest:
    """Sanitized record of one request received by the offline loopback provider."""

    method: str
    path: str
    headers: dict[str, str]
    body_text: str
    body_json: dict[str, Any] | None
    timestamp: float


class OfflineProviderServer:
    """Ephemeral loopback HTTP server answering Anthropic, OpenAI/Codex, and Gemini endpoints."""

    def __init__(self) -> None:
        self.requests: list[RecordedRequest] = []
        self._lock = threading.Lock()
        server_ref = self

        class _Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return

            def _record_and_read(self) -> RecordedRequest:
                length = int(self.headers.get("Content-Length") or "0")
                raw = self.rfile.read(length) if length > 0 else b""
                text = raw.decode("utf-8", errors="replace")
                parsed: dict[str, Any] | None = None
                try:
                    obj = json.loads(text) if text.strip() else None
                    if isinstance(obj, dict):
                        parsed = obj
                except ValueError:
                    parsed = None
                req = RecordedRequest(
                    method=self.command,
                    path=self.path,
                    headers={k.lower(): v for k, v in self.headers.items()},
                    body_text=text,
                    body_json=parsed,
                    timestamp=time.time(),
                )
                with server_ref._lock:
                    server_ref.requests.append(req)
                return req

            def _send_json(self, code: int, payload: dict[str, Any]) -> None:
                body = json.dumps(payload).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(body)

            def _send_sse(self, events: list[str]) -> None:
                body = "".join(events).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Cache-Control", "no-cache")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self) -> None:  # noqa: N802
                self._record_and_read()
                if self.path.startswith("/health"):
                    self._send_json(200, {"status": "ok", "version": "offline-fixture"})
                    return
                if "/models" in self.path:
                    self._send_json(
                        200,
                        {
                            "object": "list",
                            "data": [{"id": "gpt-6.3-astra", "object": "model"}],
                            "models": [{"slug": "gpt-6.3-astra", "display_name": "GPT-6.3 Astra"}],
                        },
                    )
                    return
                self._send_json(200, {"ok": True, "path": self.path})

            def do_POST(self) -> None:  # noqa: N802
                req = self._record_and_read()
                stream = bool((req.body_json or {}).get("stream"))
                if "/v1/messages" in self.path:
                    if stream:
                        self._send_sse(
                            [
                                'event: message_start\ndata: {"type":"message_start","message":{"id":"msg_p0","type":"message","role":"assistant","model":"claude-opus-5-5","content":[],"usage":{"input_tokens":10,"output_tokens":1}}}\n\n',
                                'event: content_block_start\ndata: {"type":"content_block_start","index":0,"content_block":{"type":"text","text":""}}\n\n',
                                'event: content_block_delta\ndata: {"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"P0_OK"}}\n\n',
                                'event: content_block_stop\ndata: {"type":"content_block_stop","index":0}\n\n',
                                'event: message_delta\ndata: {"type":"message_delta","delta":{"stop_reason":"end_turn"},"usage":{"output_tokens":2}}\n\n',
                                'event: message_stop\ndata: {"type":"message_stop"}\n\n',
                            ]
                        )
                        return
                    self._send_json(
                        200,
                        {
                            "id": "msg_p0",
                            "type": "message",
                            "role": "assistant",
                            "model": "claude-opus-5-5",
                            "content": [{"type": "text", "text": "P0_OK"}],
                            "stop_reason": "end_turn",
                            "usage": {"input_tokens": 10, "output_tokens": 2},
                        },
                    )
                    return

                if "/responses" in self.path:
                    if stream:
                        self._send_sse(
                            [
                                'event: response.created\ndata: {"type":"response.created","response":{"id":"resp_p0","status":"in_progress"}}\n\n',
                                'event: response.output_text.delta\ndata: {"type":"response.output_text.delta","delta":"P0_OK"}\n\n',
                                'event: response.completed\ndata: {"type":"response.completed","response":{"id":"resp_p0","status":"completed","output":[{"type":"message","role":"assistant","content":[{"type":"output_text","text":"P0_OK"}]}],"usage":{"input_tokens":10,"output_tokens":2,"total_tokens":12}}}\n\n',
                            ]
                        )
                        return
                    self._send_json(
                        200,
                        {
                            "id": "resp_p0",
                            "object": "response",
                            "status": "completed",
                            "output": [
                                {
                                    "type": "message",
                                    "role": "assistant",
                                    "content": [{"type": "output_text", "text": "P0_OK"}],
                                }
                            ],
                            "usage": {"input_tokens": 10, "output_tokens": 2, "total_tokens": 12},
                        },
                    )
                    return

                if "/v1beta/" in self.path:
                    payload = {
                        "candidates": [
                            {
                                "content": {"role": "model", "parts": [{"text": "P0_OK"}]},
                                "finishReason": "STOP",
                            }
                        ],
                        "usageMetadata": {
                            "promptTokenCount": 10,
                            "candidatesTokenCount": 2,
                            "totalTokenCount": 12,
                        },
                    }
                    if "alt=sse" in self.path or "streamGenerateContent" in self.path:
                        self._send_sse([f"data: {json.dumps(payload)}\n\n"])
                        return
                    self._send_json(200, payload)
                    return

                self._send_json(
                    200,
                    {
                        "id": "chatcmpl_p0",
                        "object": "chat.completion",
                        "choices": [
                            {
                                "index": 0,
                                "message": {"role": "assistant", "content": "P0_OK"},
                                "finish_reason": "stop",
                            }
                        ],
                        "usage": {"prompt_tokens": 10, "completion_tokens": 2, "total_tokens": 12},
                    },
                )

        self._httpd = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self.port: int = int(self._httpd.server_address[1])
        self.base_url: str = f"http://127.0.0.1:{self.port}"
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._httpd.shutdown()
        self._httpd.server_close()
        self._thread.join(timeout=5)

    def clear(self) -> None:
        with self._lock:
            self.requests.clear()


@dataclass(frozen=True)
class DisposableHomes:
    """Isolated per-test directory tree and sanitized environment."""

    root: Path
    home: Path
    tokenpak_home: Path
    codex_home: Path
    claude_dir: Path
    gemini_dir: Path
    workspace: Path
    env: dict[str, str]

    def snapshot_outside_tokenpak(self) -> dict[str, FileEntry]:
        return snapshot_tree([self.home, self.workspace], exclude_roots=[self.tokenpak_home])


@pytest.fixture(scope="session", autouse=True)
def verify_real_homes_unchanged():
    """Assert the user's real client homes are byte-identical before and after P0."""
    if os.environ.get(REALCLIENT_ENV) != "1":
        yield
        return
    roots = real_user_client_homes()
    before = snapshot_real_client_configs(roots)
    yield
    after = snapshot_real_client_configs(roots)
    diff = diff_snapshots(before, after)
    assert diff.is_clean, (
        f"Real client homes changed during P0 qualification: {diff.format_summary()}"
    )


@pytest.fixture
def offline_provider():
    """Start an ephemeral loopback provider fixture on a random free port (never 8766)."""
    srv = OfflineProviderServer()
    assert srv.port != 8766
    srv.start()
    try:
        yield srv
    finally:
        srv.stop()


@pytest.fixture
def disposable_homes(tmp_path: Path) -> DisposableHomes:
    """Create disposable HOME, CODEX_HOME, CLAUDE_CONFIG_DIR, GEMINI_CLI_HOME, and TOKENPAK_HOME."""
    home = tmp_path / "home"
    tokenpak_home = tmp_path / "tpk_home"
    codex_home = home / ".codex"
    claude_dir = home / ".claude"
    gemini_dir = home / ".gemini"
    appdata = home / "AppData" / "Roaming"
    localappdata = home / "AppData" / "Local"
    workspace = tmp_path / "workspace"
    for folder in (
        home,
        tokenpak_home,
        codex_home,
        claude_dir,
        gemini_dir,
        appdata,
        localappdata,
        workspace,
    ):
        folder.mkdir(parents=True, exist_ok=True)

    env: dict[str, str] = {}
    for k, v in os.environ.items():
        if k.upper() in _SAFE_ENV_ALLOWLIST:
            env[k] = v

    closed_egress_port = reserve_closed_loopback_port()
    closed_proxy_port = reserve_closed_loopback_port()
    egress_sink = f"http://127.0.0.1:{closed_egress_port}"

    env["HOME"] = str(home)
    env["USERPROFILE"] = str(home)
    env["APPDATA"] = str(appdata)
    env["LOCALAPPDATA"] = str(localappdata)
    env["TOKENPAK_HOME"] = str(tokenpak_home)
    env["TOKENPAK_PORT"] = str(closed_proxy_port)
    env["TOKENPAK_PROXY_URL"] = f"http://127.0.0.1:{closed_proxy_port}"
    env["CODEX_HOME"] = str(codex_home)
    env["CLAUDE_CONFIG_DIR"] = str(claude_dir)
    env["GEMINI_CLI_HOME"] = str(home)
    env["XDG_CONFIG_HOME"] = str(home / ".config")
    env["XDG_DATA_HOME"] = str(home / ".local" / "share")
    env["XDG_STATE_HOME"] = str(home / ".local" / "state")
    env["XDG_CACHE_HOME"] = str(home / ".cache")
    # Explicit offline telemetry opt-outs + closed-port egress sink so any
    # unexpected external traffic fails closed immediately while loopback works.
    env["CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC"] = "1"
    env["DISABLE_TELEMETRY"] = "1"
    env["DO_NOT_TRACK"] = "1"
    env["GEMINI_TELEMETRY_ENABLED"] = "false"
    env["HTTP_PROXY"] = egress_sink
    env["HTTPS_PROXY"] = egress_sink
    env["ALL_PROXY"] = egress_sink
    env["http_proxy"] = egress_sink
    env["https_proxy"] = egress_sink
    env["all_proxy"] = egress_sink
    env["NO_PROXY"] = "127.0.0.1,localhost"
    env["no_proxy"] = "127.0.0.1,localhost"
    env["PYTHONUTF8"] = "1"
    # Synthetic auth file for Codex (never touches OS keyring or real auth.json).
    (codex_home / "config.toml").write_text(
        'cli_auth_credentials_store = "file"\n',
        encoding="utf-8",
    )
    synthetic_key = "-".join(("tpk", "p0", "offline", "fixture", "key"))
    (codex_home / "auth.json").write_text(
        json.dumps({"OPENAI_API_KEY": synthetic_key}) + "\n",
        encoding="utf-8",
    )

    return DisposableHomes(
        root=tmp_path,
        home=home,
        tokenpak_home=tokenpak_home,
        codex_home=codex_home,
        claude_dir=claude_dir,
        gemini_dir=gemini_dir,
        workspace=workspace,
        env=env,
    )


@pytest.fixture(scope="session")
def client_versions() -> dict[str, str]:
    """Installed versions on the current host for P0 qualification records."""
    home = Path.home()
    codex_bin = find_binary("codex")
    claude_bin = find_binary(
        "claude", (home / ".local" / "bin" / "claude.exe", home / ".local" / "bin" / "claude")
    )
    gemini_bin = find_binary("gemini")
    agy_bin = find_binary(
        "agy", (home / ".gemini" / "bin" / "agy.exe", home / ".gemini" / "bin" / "agy")
    )
    return {
        "os": f"{platform.system()} {platform.release()}",
        "python": sys.version.split()[0],
        "codex": probe_version(codex_bin),
        "claude": probe_version(claude_bin),
        "gemini": probe_version(gemini_bin),
        "agy": probe_version(agy_bin),
    }
