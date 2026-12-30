# SPDX-License-Identifier: Apache-2.0
"""TRU-02: Refuse overwriting unowned gateways across all six clients.

Covers Claude, Codex (POSIX + Windows), Cursor, Aider, Continue, and Gemini
across settings files, environment variables, and all setup/launch paths.
Includes two-local-receiver proof verifying synthetic requests hit ONLY the
existing gateway, with non-loopback DNS blocked so no external lookup occurs.
"""

from __future__ import annotations

import json
import socket
import threading
from argparse import Namespace
from contextlib import contextmanager
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from unittest.mock import patch
from urllib.parse import urlsplit

import pytest

from tests._loopback_server import LoopbackHTTPServer
from tokenpak.cli.commands import integrate, setup
from tokenpak.companion import launcher as claude_launcher
from tokenpak.companion.codex import launcher as codex_launcher
from tokenpak.companion.codex import windows_launcher as codex_win_launcher
from tokenpak.companion.config import CompanionConfig
from tokenpak.companion.gemini import launcher as gemini_launcher

SECRET_GATEWAY = "https://secret-marker:pw@gateway.invalid/tenant?token=secret-marker#frag"
SECRET_PROXY = "https://proxy-secret@proxy.invalid/v1?q=proxy-secret#frag"


@contextmanager
def _local_receiver():
    """Spin up a real loopback HTTP server recording every synthetic request."""
    seen: list[tuple[str, str | None]] = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            seen.append((self.path, self.headers.get("x-api-key")))
            self.send_response(204)
            self.end_headers()

        def do_GET(self):
            if self.path == "/health":
                body = json.dumps({"status": "ok", "version": "test"}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            self.send_response(404)
            self.end_headers()

        def log_message(self, *args):
            pass

    with LoopbackHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = threading.Thread(target=server.serve_forever, args=(0.02,), daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}", seen
        finally:
            server.shutdown()
            thread.join(timeout=2)


def _send_synthetic_request(base_url: str, path: str, marker: str = "tru02-fixture") -> None:
    parsed = urlsplit(base_url)
    assert parsed.hostname in ("127.0.0.1", "localhost")
    assert parsed.port is not None
    full_path = parsed.path.rstrip("/") + path
    conn = HTTPConnection(parsed.hostname, parsed.port, timeout=3)
    try:
        conn.request("POST", full_path, headers={"x-api-key": marker})
        assert conn.getresponse().status == 204
    finally:
        conn.close()


@pytest.fixture
def isolated_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Disposable client home with all gateway env vars cleared and external DNS blocked."""
    monkeypatch.setattr(Path, "home", staticmethod(lambda: tmp_path))
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.setenv("APPDATA", str(tmp_path / "AppData"))
    monkeypatch.setenv("TOKENPAK_HOME", str(tmp_path / ".tpk"))
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / ".codex"))
    monkeypatch.setenv("TOKENPAK_GEMINI_CONFIG_DIR", str(tmp_path / ".gemini"))
    monkeypatch.setenv("TOKENPAK_ANTIGRAVITY_CONFIG_DIR", str(tmp_path / ".gemini" / "config"))
    monkeypatch.setenv("TOKENPAK_COMPANION_JOURNAL_DIR", str(tmp_path / ".tpk" / "companion"))
    for var in (
        "ANTHROPIC_BASE_URL",
        "ANTHROPIC_API_BASE",
        "OPENAI_BASE_URL",
        "OPENAI_API_BASE",
        "OPENAI_API_KEY",
        "GOOGLE_GEMINI_BASE_URL",
        "GEMINI_API_BASE",
        "TOKENPAK_PROXY_URL",
        "TOKENPAK_OPENAI_PROXY_URL",
        "TOKENPAK_PORT",
        "TOKENPAK_ALLOW_DIRECT",
    ):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setattr(integrate, "_is_interactive", lambda: False)

    real_getaddrinfo = socket.getaddrinfo

    def loopback_only_dns(host, port, *args, **kwargs):
        if host not in ("127.0.0.1", "localhost", "::1", None, ""):
            pytest.fail(f"Unexpected external DNS lookup for {host!r}")
        return real_getaddrinfo(host, port, *args, **kwargs)

    monkeypatch.setattr(socket, "getaddrinfo", loopback_only_dns)
    return tmp_path


@pytest.fixture
def cursor_settings(isolated_env: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = isolated_env / "Cursor" / "User" / "settings.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(integrate, "_cursor_settings_path", lambda: path)
    return path


# ---------------------------------------------------------------------------
# 1. Claude (setup OPENAI_BASE_URL + companion/launcher inherited env)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("source", ["settings", "env"])
def test_claude_setup_refuses_overwriting_unowned_openai_gateway(
    isolated_env: Path, monkeypatch: pytest.MonkeyPatch, source: str
):
    settings = isolated_env / ".claude" / "settings.json"
    settings.parent.mkdir(parents=True)
    monkeypatch.setenv("OPENAI_API_KEY", "sk-fixture")
    if source == "settings":
        raw = json.dumps({"env": {"OPENAI_BASE_URL": SECRET_GATEWAY}}).encode()
        settings.write_bytes(raw)
    else:
        raw = b'{"theme":"dark"}\n'
        settings.write_bytes(raw)
        monkeypatch.setenv("OPENAI_BASE_URL", SECRET_GATEWAY)

    with pytest.raises(ValueError, match="OPENAI_BASE_URL") as exc:
        setup.configure_claude_code(claude_dir=settings.parent)
    assert "secret-marker" not in str(exc.value)
    assert "gateway.invalid" not in str(exc.value)
    assert settings.read_bytes() == raw
    assert list(settings.parent.iterdir()) == [settings]


def test_claude_launcher_keeps_inherited_gateway_two_receivers(
    isolated_env: Path, monkeypatch: pytest.MonkeyPatch
):
    run_dir = isolated_env / ".tpk" / "companion" / "run"
    run_dir.mkdir(parents=True)
    monkeypatch.setattr(CompanionConfig, "run_dir", property(lambda self: run_dir))
    monkeypatch.delenv("TOKENPAK_PROXY_URL", raising=False)

    with _local_receiver() as (existing, received), _local_receiver() as (proxy, diverted):
        monkeypatch.setenv("ANTHROPIC_BASE_URL", existing)
        monkeypatch.setattr(claude_launcher, "_default_proxy_url", lambda: proxy)
        captured: dict[str, str] = {}
        with (
            patch.dict("os.environ"),  # The Windows launcher writes to it.
            patch(
                "tokenpak.companion.launcher.os.execvpe",
                side_effect=lambda cmd, argv, env: captured.update(env),
            ),
            patch(
                "tokenpak.companion.launcher.subprocess.call",
                side_effect=lambda argv, env=None, **kw: captured.update(env or {}) or 0,
            ),
        ):
            claude_launcher.main([])
        assert captured["ANTHROPIC_BASE_URL"] == existing
        _send_synthetic_request(captured["ANTHROPIC_BASE_URL"], "/v1/messages", "claude-launcher")
        assert received == [("/v1/messages", "claude-launcher")]
        assert diverted == []


# ---------------------------------------------------------------------------
# 2. Cursor (settings + env + proxy URL validation + two local receivers)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "source",
    [
        "cursor.general.openaiBaseUrl",
        "cursor.general.anthropicBaseUrl",
        "ANTHROPIC_BASE_URL",
        "OPENAI_BASE_URL",
    ],
)
def test_cursor_refuses_unowned_gateway_without_writes_or_leak(
    cursor_settings: Path, monkeypatch: pytest.MonkeyPatch, source: str, capsys
):
    if source.startswith("cursor."):
        raw = json.dumps({"editor.fontSize": 14, source: SECRET_GATEWAY}).encode()
        cursor_settings.write_bytes(raw)
    else:
        raw = b'{"editor.fontSize": 14}\n'
        cursor_settings.write_bytes(raw)
        monkeypatch.setenv(source, SECRET_GATEWAY)

    args = Namespace(
        client="cursor", proxy_url="http://127.0.0.1:8766", apply=True, revert=False, all=False
    )
    assert integrate.run_integrate(args) == 1
    out = capsys.readouterr().out
    assert source in out
    assert "secret-marker" not in out and "gateway.invalid" not in out
    preview = integrate._preview_cursor("http://127.0.0.1:8766")
    assert "Cannot apply" in preview and "secret-marker" not in preview
    assert cursor_settings.read_bytes() == raw
    assert list(cursor_settings.parent.iterdir()) == [cursor_settings]


def test_cursor_two_local_receivers_only_contacts_existing_gateway(cursor_settings: Path):
    with _local_receiver() as (existing, received), _local_receiver() as (proxy, diverted):
        raw = json.dumps(
            {
                "cursor.general.anthropicBaseUrl": existing,
                "cursor.general.openaiBaseUrl": existing + "/v1",
            }
        ).encode()
        cursor_settings.write_bytes(raw)
        assert not integrate._apply_cursor(proxy).ok
        assert cursor_settings.read_bytes() == raw
        assert list(cursor_settings.parent.iterdir()) == [cursor_settings]
        cfg = json.loads(cursor_settings.read_bytes())
        _send_synthetic_request(cfg["cursor.general.anthropicBaseUrl"], "/v1/messages", "cursor-a")
        _send_synthetic_request(
            cfg["cursor.general.openaiBaseUrl"], "/chat/completions", "cursor-o"
        )
        assert received == [("/v1/messages", "cursor-a"), ("/v1/chat/completions", "cursor-o")]
        assert diverted == []


def test_cursor_rejects_proxy_url_with_private_components(cursor_settings: Path):
    raw = b'{"editor.fontSize": 14}\n'
    cursor_settings.write_bytes(raw)
    res = integrate._apply_cursor(SECRET_PROXY)
    assert not res.ok
    assert "proxy-secret" not in res.summary and "proxy-secret" not in (res.error or "")
    assert cursor_settings.read_bytes() == raw
    assert list(cursor_settings.parent.iterdir()) == [cursor_settings]


# ---------------------------------------------------------------------------
# 3. Aider (settings + env + proxy URL validation + two local receivers)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "source",
    [
        "openai-api-base",
        "anthropic-api-base",
        "OPENAI_API_BASE",
        "ANTHROPIC_API_BASE",
        "OPENAI_BASE_URL",
        "ANTHROPIC_BASE_URL",
    ],
)
def test_aider_refuses_unowned_gateway_without_writes_or_leak(
    isolated_env: Path, monkeypatch: pytest.MonkeyPatch, source: str, capsys
):
    conf = isolated_env / ".aider.conf.yml"
    if "-" in source:
        raw = f"model: sonnet\n{source}: {SECRET_GATEWAY}\n".encode()
        conf.write_bytes(raw)
    else:
        raw = b"model: sonnet\n"
        conf.write_bytes(raw)
        monkeypatch.setenv(source, SECRET_GATEWAY)

    args = Namespace(
        client="aider", proxy_url="http://127.0.0.1:8766", apply=True, revert=False, all=False
    )
    assert integrate.run_integrate(args) == 1
    out = capsys.readouterr().out
    assert source in out
    assert "secret-marker" not in out and "gateway.invalid" not in out
    preview = integrate._preview_aider("http://127.0.0.1:8766")
    assert "Cannot apply" in preview and "secret-marker" not in preview
    assert conf.read_bytes() == raw
    assert list(isolated_env.glob(".aider.conf.yml*")) == [conf]


def test_aider_two_local_receivers_only_contacts_existing_gateway(isolated_env: Path):
    conf = isolated_env / ".aider.conf.yml"
    with _local_receiver() as (existing, received), _local_receiver() as (proxy, diverted):
        raw = f"anthropic-api-base: {existing}\nopenai-api-base: {existing}/v1\n".encode()
        conf.write_bytes(raw)
        assert not integrate._apply_aider(proxy).ok
        assert conf.read_bytes() == raw
        assert list(isolated_env.glob(".aider.conf.yml*")) == [conf]
        parsed = dict(
            line.split(": ", 1)
            for line in conf.read_text(encoding="utf-8").splitlines()
            if ": " in line
        )
        _send_synthetic_request(parsed["anthropic-api-base"], "/v1/messages", "aider-a")
        _send_synthetic_request(parsed["openai-api-base"], "/chat/completions", "aider-o")
        assert received == [("/v1/messages", "aider-a"), ("/v1/chat/completions", "aider-o")]
        assert diverted == []


# ---------------------------------------------------------------------------
# 4. Continue (settings + env + two local receivers)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "source",
    [
        "apiBase",
        "tokenpak-sonnet",
        "tokenpak-opus",
        "tokenpak-gpt4o",
        "ANTHROPIC_BASE_URL",
        "OPENAI_BASE_URL",
    ],
)
def test_continue_refuses_unowned_gateway_without_writes_or_leak(
    isolated_env: Path, monkeypatch: pytest.MonkeyPatch, source: str, capsys
):
    cfg = isolated_env / ".continue" / "config.json"
    cfg.parent.mkdir(parents=True)
    if source == "apiBase":
        raw = json.dumps({"apiBase": SECRET_GATEWAY, "models": []}).encode()
    elif source.startswith("tokenpak-"):
        raw = json.dumps(
            {"models": [{"title": source, "provider": "anthropic", "apiBase": SECRET_GATEWAY}]}
        ).encode()
    else:
        raw = b'{"models": []}\n'
        monkeypatch.setenv(source, SECRET_GATEWAY)
    cfg.write_bytes(raw)

    args = Namespace(
        client="continue", proxy_url="http://127.0.0.1:8766", apply=True, revert=False, all=False
    )
    assert integrate.run_integrate(args) == 1
    out = capsys.readouterr().out
    assert "secret-marker" not in out and "gateway.invalid" not in out
    preview = integrate._preview_continue("http://127.0.0.1:8766")
    assert "Cannot apply" in preview and "secret-marker" not in preview
    assert cfg.read_bytes() == raw
    assert list(cfg.parent.iterdir()) == [cfg]


def test_continue_two_local_receivers_only_contacts_existing_gateway(isolated_env: Path):
    cfg = isolated_env / ".continue" / "config.json"
    cfg.parent.mkdir(parents=True)
    with _local_receiver() as (existing, received), _local_receiver() as (proxy, diverted):
        raw = json.dumps(
            {
                "models": [
                    {
                        "title": "tokenpak-sonnet",
                        "provider": "anthropic",
                        "model": "claude-sonnet-4-6",
                        "apiBase": existing,
                    }
                ]
            }
        ).encode()
        cfg.write_bytes(raw)
        assert not integrate._apply_continue(proxy).ok
        assert cfg.read_bytes() == raw
        assert list(cfg.parent.iterdir()) == [cfg]
        model = json.loads(cfg.read_bytes())["models"][0]
        _send_synthetic_request(model["apiBase"], "/v1/messages", "continue-a")
        assert received == [("/v1/messages", "continue-a")]
        assert diverted == []


# ---------------------------------------------------------------------------
# 5. Codex (POSIX + Windows launchers: settings + env + CLI + two receivers)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "mode",
    [
        "env",
        "config_openai_base_url",
        "config_custom_provider",
        "config_openai_provider_base",
        "config_corrupt",
    ],
)
def test_codex_posix_and_windows_keep_existing_gateway_two_receivers(
    isolated_env: Path, monkeypatch: pytest.MonkeyPatch, mode: str, capsys
):
    codex_home = isolated_env / ".codex"
    codex_home.mkdir(parents=True)
    cfg = codex_home / "config.toml"

    with _local_receiver() as (existing, received), _local_receiver() as (proxy, diverted):
        existing_v1 = existing + "/v1"
        monkeypatch.setenv("TOKENPAK_PROXY_URL", proxy)
        if mode == "env":
            monkeypatch.setenv("OPENAI_BASE_URL", existing_v1)
            cfg.write_text('model = "gpt-5"\n', encoding="utf-8")
        elif mode == "config_openai_base_url":
            cfg.write_text(f'openai_base_url = "{existing_v1}"\n', encoding="utf-8")
        elif mode == "config_custom_provider":
            cfg.write_text(
                f'model_provider = "corp"\n\n[model_providers.corp]\nbase_url = "{existing_v1}"\n',
                encoding="utf-8",
            )
        elif mode == "config_openai_provider_base":
            cfg.write_text(
                f'[model_providers.openai]\nbase_url = "{existing_v1}"\n',
                encoding="utf-8",
            )
        else:
            cfg.write_text("not valid toml = = =\n", encoding="utf-8")
        before_cfg = cfg.read_bytes()

        # POSIX launcher helper must not probe or override.
        monkeypatch.setattr(
            codex_launcher,
            "_local_proxy_is_healthy",
            lambda *a, **kw: pytest.fail("must not probe"),
        )
        argv, routed = codex_launcher._with_tokenpak_proxy_route(["exec", "hi"], config_path=cfg)
        assert routed is False
        assert argv == ["exec", "hi"]
        assert not any("model_provider" in a for a in argv)
        assert cfg.read_bytes() == before_cfg

        # Windows launcher must also keep the existing gateway without injecting model_provider.
        fake_codex = isolated_env / "codex.exe"
        fake_codex.write_text("stub", encoding="utf-8")
        monkeypatch.setenv("TOKENPAK_CODEX_BINARY", str(fake_codex))
        monkeypatch.setattr(codex_win_launcher._paths, "home", lambda: isolated_env / ".tpk")
        monkeypatch.setattr(codex_win_launcher, "_has_mcp_server", lambda *a, **kw: False)
        monkeypatch.setattr(codex_win_launcher, "_repair_hooks", lambda *a, **kw: None)
        win_calls: list[tuple[list[str], dict[str, str]]] = []
        monkeypatch.setattr(
            codex_win_launcher.subprocess,
            "call",
            lambda cmd, **kw: win_calls.append((list(cmd), dict(kw.get("env", {})))) or 0,
        )
        assert codex_win_launcher.main(["exec", "hi"]) == 0
        assert len(win_calls) == 1
        win_cmd, win_env = win_calls[0]
        assert not any("tokenpak_local" in a or "model_provider" in a for a in win_cmd)
        assert cfg.read_bytes() == before_cfg

        # Two-local-receiver proof for all valid gateway modes.
        if mode != "config_corrupt":
            resolved = win_env.get("OPENAI_BASE_URL") or existing_v1
            _send_synthetic_request(resolved, "/responses", f"codex-{mode}")
            assert received == [("/v1/responses", f"codex-{mode}")]
            assert diverted == []


# ---------------------------------------------------------------------------
# 6. Gemini (env + settings.json + JSONC comments + two local receivers)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "source", ["GOOGLE_GEMINI_BASE_URL", "GEMINI_API_BASE", "settings_env", "settings_baseUrl"]
)
def test_gemini_keeps_existing_gateway_two_receivers(
    isolated_env: Path, monkeypatch: pytest.MonkeyPatch, source: str, capsys
):
    gemini_dir = isolated_env / ".gemini"
    gemini_dir.mkdir(parents=True)
    settings = gemini_dir / "settings.json"
    fake_gemini = isolated_env / "gemini"
    fake_gemini.write_text("stub", encoding="utf-8")
    monkeypatch.setenv("TOKENPAK_GEMINI_BINARY", str(fake_gemini))

    with _local_receiver() as (existing, received), _local_receiver() as (proxy, diverted):
        monkeypatch.setenv("TOKENPAK_PROXY_URL", proxy)
        if source in ("GOOGLE_GEMINI_BASE_URL", "GEMINI_API_BASE"):
            monkeypatch.setenv(source, existing)
            settings.write_text("{}\n", encoding="utf-8")
        elif source == "settings_env":
            settings.write_text(
                json.dumps({"env": {"GOOGLE_GEMINI_BASE_URL": existing}}), encoding="utf-8"
            )
        else:
            settings.write_text(json.dumps({"baseUrl": existing}), encoding="utf-8")

        captured_env: dict[str, str] = {}

        def fake_run(cmd, env):
            captured_env.update(env)
            return 0

        monkeypatch.setattr(gemini_launcher, "_run_client_process", fake_run)
        rc = gemini_launcher.main(["-p", "hi"], client="gemini")
        assert rc == 0
        err = capsys.readouterr().err
        assert "not overridden by TokenPak" in err
        assert "Proxy active ->" not in err
        # Must NOT have injected TokenPak's proxy URL into GOOGLE_GEMINI_BASE_URL!
        assert captured_env.get("GOOGLE_GEMINI_BASE_URL") != proxy
        if source == "GOOGLE_GEMINI_BASE_URL":
            assert captured_env["GOOGLE_GEMINI_BASE_URL"] == existing
        elif source == "GEMINI_API_BASE":
            assert captured_env["GEMINI_API_BASE"] == existing
            assert "GOOGLE_GEMINI_BASE_URL" not in captured_env
        else:
            assert "GOOGLE_GEMINI_BASE_URL" not in captured_env

        # Two-local-receiver proof: synthetic request from effective Gemini config hits ONLY existing.
        saved = json.loads(settings.read_bytes())
        resolved = (
            captured_env.get("GOOGLE_GEMINI_BASE_URL")
            or captured_env.get("GEMINI_API_BASE")
            or saved.get("env", {}).get("GOOGLE_GEMINI_BASE_URL")
            or saved.get("baseUrl")
        )
        assert resolved == existing
        _send_synthetic_request(resolved, "/v1beta/models:generateContent", f"gemini-{source}")
        assert received == [("/v1beta/models:generateContent", f"gemini-{source}")]
        assert diverted == []


def test_gemini_refuses_clobbering_jsonc_settings_with_comments(
    isolated_env: Path, monkeypatch: pytest.MonkeyPatch
):
    gemini_dir = isolated_env / ".gemini"
    gemini_dir.mkdir(parents=True)
    settings = gemini_dir / "settings.json"
    jsonc = b'{\n  // user comment must survive\n  "baseUrl": "https://gateway.invalid"\n}\n'
    settings.write_bytes(jsonc)
    fake_gemini = isolated_env / "gemini"
    fake_gemini.write_text("stub", encoding="utf-8")
    monkeypatch.setenv("TOKENPAK_GEMINI_BINARY", str(fake_gemini))

    rc = gemini_launcher.main([], client="gemini", install_only=True)
    assert rc != 0
    assert settings.read_bytes() == jsonc


@pytest.mark.parametrize(
    ("files", "args", "routed"),
    [
        ({"config.toml": 'model = "gpt-5"\n'}, [], True),
        ({"config.toml": 'openai_base_url = "https://corp.invalid/v1"\n'}, [], False),
        ({"config.toml": 'model_provider = "corp"\n'}, [], False),
        ({"work.config.toml": 'model = "gpt-5"\n'}, ["-p", "work"], True),
        ({"work.config.toml": 'model_provider = "corp"\n'}, ["-p", "work"], False),
        (
            {"config.toml": 'profile = "work"\n', "work.config.toml": 'model_provider = "corp"\n'},
            [],
            False,
        ),
        ({"work.config.toml": "not toml ["}, ["-p", "work"], False),
        ({"config.toml": 'model = "gpt-5"\n'}, ["-p", "missing"], False),
    ],
)
@pytest.mark.parametrize("windows", [False, True], ids=["shared", "windows"])
def test_codex_per_launch_keeps_the_gateway_of_the_user(
    isolated_env: Path, monkeypatch: pytest.MonkeyPatch, files, args, routed, windows
) -> None:
    """The per-launch route yields to a gateway in config.toml or a profile, and writes nothing."""
    codex_home = isolated_env / ".codex"
    codex_home.mkdir(parents=True)
    for name, text in files.items():
        (codex_home / name).write_text(text, encoding="utf-8")
    before = {p.name: p.read_bytes() for p in codex_home.iterdir()}
    launches: list[tuple[list[str], dict[str, str]]] = []
    argv = [*args, "exec", "hi"]

    if windows:
        fake_codex = isolated_env / "codex.exe"
        fake_codex.write_text("stub", encoding="utf-8")
        monkeypatch.setenv("TOKENPAK_CODEX_BINARY", str(fake_codex))
        monkeypatch.setattr(codex_win_launcher._paths, "home", lambda: isolated_env / ".tpk")
        monkeypatch.setattr(codex_win_launcher, "_has_mcp_server", lambda *a, **kw: False)
        monkeypatch.setattr(codex_win_launcher._endpoint, "bounded_call", lambda *a: True)
        monkeypatch.setattr(
            codex_win_launcher.subprocess,
            "call",
            lambda cmd, env=None, **kw: launches.append((list(cmd), dict(env))) or 0,
        )
        assert codex_win_launcher.main(argv) == 0
    else:
        from tokenpak.companion.codex import rates_snapshot

        monkeypatch.setenv("TOKENPAK_CODEX_SESSION_MODE", "shared")
        monkeypatch.setattr(rates_snapshot, "refresh", lambda: isolated_env / "rates.json")
        monkeypatch.setattr(codex_launcher, "_local_proxy_is_healthy", lambda *a, **kw: True)
        monkeypatch.setattr(
            codex_launcher,
            "_run_codex_process",
            lambda cmd, env, **kw: (
                launches.append((list(cmd), dict(env))) or (0, codex_launcher.empty_usage())
            ),
        )
        assert codex_launcher.main(["--status-surface=off", *argv]) == 0

    [(command, child_env)] = launches
    assert any(a.startswith("model_provider=") for a in command) is routed
    assert child_env["TOKENPAK_FORECAST_ROUTING"] == ("proxy" if routed else "unknown")
    assert {p.name: p.read_bytes() for p in codex_home.iterdir()} == before
