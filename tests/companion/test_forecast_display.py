# SPDX-License-Identifier: Apache-2.0
"""Session isolation, truthful fallbacks, and real shell reader coverage."""

from __future__ import annotations

import io
import json
import os
import re
import shutil
import subprocess
import time
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import Mock

import pytest

from tests.session_economics_fixtures import available_payload, learning_payload
from tokenpak.companion.statusline import launch
from tokenpak.core.contracts.session_economics import SessionEconomics
from tokenpak.status import binding as session_binding
from tokenpak.status import snapshot, worker
from tokenpak.status.display import WIDTHS, render

ROOT = Path(__file__).resolve().parents[2]
NATIVE = ROOT / "tokenpak/companion/statusline/native.sh"
BIND = ROOT / "tokenpak/companion/hooks/session_bind.sh"


def observed(session="sess-fixture-1"):
    data = learning_payload()
    data["session"]["id"] = session
    data["as_of"] = datetime.now(timezone.utc).isoformat()
    return SessionEconomics.from_dict(data)


def cache(monkeypatch, directory, session="sess-fixture-1", *, longer=0.0):
    """Write the status files. They count for 10 seconds, or *longer* seconds more."""
    monkeypatch.setenv(session_binding.ENV, str(directory))
    directory.mkdir(exist_ok=True)
    session_binding.write_session(session)
    fact = snapshot.StatusSnapshot(session, time.time() + longer, "proxy", observed(session), "")
    monkeypatch.setattr(worker, "fetch_snapshot", lambda *a, **kw: fact)
    worker.refresh(directory, "http://127.0.0.1:8766", "proxy")
    return fact


def native(directory, payload, *, columns=100, path=None):
    env = {**os.environ, session_binding.ENV: str(directory), "COLUMNS": str(columns)}
    if path is not None:
        env["PATH"] = path
    return subprocess.run(
        ["/bin/bash", str(NATIVE)],
        input=payload,
        env=env,
        text=True,
        capture_output=True,
        timeout=3,
    )


@pytest.mark.parametrize("value", ["../secret", "a.b", "", "a" * 65, "a\n", "a/secret", "$(id)"])
def test_rejects_non_session_path_keys(value, tmp_path, monkeypatch):
    monkeypatch.setenv(session_binding.ENV, str(tmp_path))
    session_binding.write_session(value)
    assert not (tmp_path / "current-session").exists()


def test_bound_launch_never_reads_global_marker(tmp_path, monkeypatch):
    from tokenpak import _paths
    from tokenpak.companion.mcp.tools import current_session_id

    (tmp_path / "current-session").write_text("other-session")
    monkeypatch.setattr(_paths, "companion_run_dir", lambda: tmp_path)
    monkeypatch.setenv(session_binding.ENV, str(tmp_path / "fresh"))
    assert current_session_id() == ""
    session_binding.write_session("this-session")
    assert current_session_id() == "this-session"
    assert (tmp_path / "current-session").read_text() == "other-session"


def test_native_reader_separates_sessions_and_clear(tmp_path, monkeypatch):
    cache(monkeypatch, tmp_path / "first", "session-one")
    cache(monkeypatch, tmp_path / "second", "session-two")
    got = native(tmp_path / "first", json.dumps({"session_id": "session-one"}))
    assert got.returncode == 0 and not got.stderr
    assert "session-" in got.stdout and "forecast learning" in got.stdout
    assert "spent ~$1.23 est" in got.stdout
    changed = native(tmp_path / "first", json.dumps({"session_id": "session-two"}))
    assert "waiting for data" in changed.stdout and "1.23" not in changed.stdout


def _has_locale(name):
    try:
        listed = subprocess.run(["locale", "-a"], capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.SubprocessError):
        return False
    key = name.lower().replace("-", "")
    return any(line.strip().lower().replace("-", "") == key for line in listed.stdout.splitlines())


@pytest.mark.skipif(not _has_locale("en_US.UTF-8"), reason="en_US.UTF-8 locale is not installed")
def test_native_reader_prints_ascii_line_under_collating_locale(tmp_path, monkeypatch):
    # Outside the C locale, regex bracket ranges follow collation order; the
    # reader's ASCII guard must still accept a plain ASCII line.
    cache(monkeypatch, tmp_path, "session-one")
    monkeypatch.setenv("LANG", "en_US.UTF-8")
    monkeypatch.delenv("LC_ALL", raising=False)
    monkeypatch.delenv("LC_COLLATE", raising=False)
    got = native(tmp_path, json.dumps({"session_id": "session-one"}))
    assert got.returncode == 0 and not got.stderr
    assert "forecast learning" in got.stdout


@pytest.mark.parametrize(
    "payload",
    [
        "{}",
        "null",
        "{bad",
        '{"session_id":"../../secret"}',
        '{"session_id":"\\u001b[2J"}',
        "x" * 100000,
    ],
)
def test_native_bad_input_is_bounded_unknown(tmp_path, payload):
    got = native(tmp_path, payload)
    assert got.returncode == 0 and got.stdout == "TokenPak | status unavailable"
    assert not got.stderr


@pytest.mark.parametrize("columns", [12, 24, 32, 40, 64, 80, 120])
def test_native_and_ascii_control_obey_terminal_width(tmp_path, monkeypatch, columns):
    fact = cache(monkeypatch, tmp_path)
    got = native(tmp_path, '{"session_id":"sess-fixture-1"}', columns=columns)
    assert len(got.stdout) <= columns - 4
    assert all(32 <= ord(c) < 127 for c in got.stdout)
    assert len("x" * len(got.stdout)) == len(got.stdout)
    for width in WIDTHS:
        line = render(fact, width)
        assert len(line) <= width and "guard allow" in line


def test_expired_cache_cannot_render_numbers(tmp_path, monkeypatch):
    cache(monkeypatch, tmp_path)
    path = tmp_path / "status/sess-fixture-1.line"
    lines = path.read_text().splitlines()
    lines[0] = "1"
    path.write_text("\n".join(lines))
    got = native(tmp_path, '{"session_id":"sess-fixture-1"}')
    assert "stale" in got.stdout and "1.23" not in got.stdout


def test_missing_jq_has_fixed_fallback(tmp_path):
    bins = tmp_path / "bin"
    bins.mkdir()
    for name in ["cat", "dirname", "stty"]:
        resolved = shutil.which(name)
        assert resolved
        (bins / name).symlink_to(resolved)
    got = native(tmp_path, '{"session_id":"sess-fixture-1"}', path=str(bins))
    assert got.stdout == "TokenPak | status unavailable" and not got.stderr


@pytest.mark.parametrize("source", ["startup", "resume", "clear", "compact"])
def test_session_start_binds_quietly_before_first_request(tmp_path, source):
    env = {**os.environ, session_binding.ENV: str(tmp_path)}
    got = subprocess.run(
        ["bash", str(BIND)],
        input=json.dumps({"session_id": "new-id", "source": source}),
        env=env,
        capture_output=True,
        text=True,
        timeout=3,
    )
    assert got.returncode == 0 and not got.stdout and not got.stderr
    assert (tmp_path / "current-session").read_text().strip() == "new-id"
    assert (tmp_path / "current-session").stat().st_mode & 0o777 == 0o600


def test_snapshot_does_not_follow_other_session_or_stale_response(monkeypatch):
    data = observed("another-session").to_dict()
    opener = Mock()
    monkeypatch.setattr(snapshot, "build_opener", lambda *a: opener)
    opener.open.return_value = io.BytesIO(json.dumps(data).encode())
    result = snapshot.fetch_snapshot("wanted-session", "http://127.0.0.1:8766")
    assert result.economics is None and result.reason == "session mismatch"
    req = opener.open.call_args.args[0]
    assert json.loads(req.data) == {"session_id": "wanted-session"}
    data["session"]["id"] = "wanted-session"
    data["as_of"] = "2000-01-01T00:00:00Z"
    opener.open.return_value = io.BytesIO(json.dumps(data).encode())
    assert snapshot.fetch_snapshot("wanted-session", "http://localhost:8766").reason == "stale"


@pytest.mark.parametrize(
    "url",
    [
        "https://example.com",
        "http://example.com",
        "http://user@localhost",
        "http://127.0.0.1/secret",
        "http://127.0.0.1?secret=1",
    ],
)
def test_remote_or_credentialed_endpoint_never_opened(monkeypatch, url):
    opener = Mock()
    monkeypatch.setattr(snapshot, "build_opener", opener)
    assert snapshot.fetch_snapshot("a-session", url).economics is None
    opener.assert_not_called()


def test_snapshot_cache_is_private_and_retains_field_sources(tmp_path, monkeypatch):
    cache(monkeypatch, tmp_path)
    doc = json.loads((tmp_path / "status/sess-fixture-1.json").read_text())
    assert doc["session_cost"]["value"]["state"] == "estimated"
    assert doc["session_cost"]["source"] == "monitor_db"
    assert doc["routing_mode"] == "proxy"
    assert doc["session_budget"]["value"] is None
    assert (tmp_path / "status").stat().st_mode & 0o777 == 0o700
    assert all(p.stat().st_mode & 0o777 == 0o600 for p in (tmp_path / "status").iterdir())


def test_surface_selection_keeps_native_arguments_and_explicit_off():
    assert launch.options(["--status-surface=off", "--model", "selected"], "codex") == (
        ["--model", "selected"],
        "off",
    )
    assert launch.options(["--", "--status-surface=off"], "codex")[0] == [
        "--",
        "--status-surface=off",
    ]
    assert launch.options(["--status-surface=native"], "codex") == ([], "native")
    with pytest.raises(ValueError, match="supports on, auto"):
        launch.options(["--status-surface=other"], "codex")


@pytest.mark.parametrize("client", ["claude", "codex"])
def test_footer_is_default_on_with_explicit_environment_and_flag_overrides(monkeypatch, client):
    monkeypatch.delenv("TOKENPAK_STATUS_SURFACE", raising=False)
    assert launch.options([], client) == ([], "on")
    monkeypatch.setenv("TOKENPAK_STATUS_SURFACE", "off")
    assert launch.options([], client) == ([], "off")
    assert launch.options(["--status-surface=on"], client) == ([], "on")
    assert launch.options(["--status-surface=auto"], client) == ([], "auto")


@pytest.mark.parametrize(
    "args,tokenpak_footer",
    [([], True), (["--status-surface=auto"], False), (["--status-surface=off"], False)],
)
def test_claude_default_footer_overlay_preserves_saved_custom_settings(
    monkeypatch, tmp_path, args, tokenpak_footer
):
    from tokenpak.companion import launcher
    from tokenpak.companion.config import CompanionConfig

    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.delenv("TOKENPAK_STATUS_SURFACE", raising=False)
    user = tmp_path / ".claude/settings.json"
    user.parent.mkdir()
    original = '{"statusLine":{"type":"command","command":"echo custom"}}'
    user.write_text(original)
    config = CompanionConfig(
        journal_dir=tmp_path / "journal", proxy_url="http://127.0.0.1:1", hooks_enabled=False
    )
    monkeypatch.setattr(launcher.CompanionConfig, "from_env", lambda: config)
    monkeypatch.setattr(launch, "interactive", lambda args: True)
    writer_env = []
    monkeypatch.setattr(launch, "start_writer", lambda env: writer_env.append(env))
    monkeypatch.setattr(launcher.os, "execvpe", lambda *args: None)
    launcher.main(args)
    directory = next(config.run_dir.glob("launch-*"))
    settings = json.loads((directory / "settings.json").read_text())
    assert ("native.sh" in settings["statusLine"]["command"]) is tokenpak_footer
    assert bool(writer_env) is tokenpak_footer
    assert user.read_text() == original


def test_available_forecast_preserves_currency_precision_and_intervals():
    economics = SessionEconomics.from_dict(available_payload())
    fact = snapshot.StatusSnapshot("sess-fixture-1", time.time(), "proxy", economics, "")
    line = render(fact, 240)
    assert "remain est 0.41-1.64 USD (50%)" in line
    assert "90% ceiling ~3.28 est USD" in line
    assert "spent ~$1.23 est" in line
    assert "guard limit ~14 turns est" in line


def test_surface_detection_does_not_interpret_model_or_config_values(monkeypatch):
    monkeypatch.setattr(launch.sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(launch.sys.stdout, "isatty", lambda: True)
    assert launch.interactive(["--model", "review", "--config", "exec"])
    assert launch.interactive(["resume", "previous-session"])
    assert not launch.interactive(["--model", "local", "exec", "task"])
    assert not launch.interactive(["--print", "task"])


def test_clear_removes_only_previous_disposable_cache(tmp_path, monkeypatch):
    cache(monkeypatch, tmp_path, "before-clear")
    (tmp_path / "journal-history").write_text("preserved")
    cache(monkeypatch, tmp_path, "after-clear")
    assert {p.name for p in (tmp_path / "status").iterdir()} == {
        "after-clear.line",
        "after-clear.json",
    }
    assert (tmp_path / "journal-history").read_text() == "preserved"


def test_claude_overlay_refreshes_when_idle_and_preserves_user_file(tmp_path, monkeypatch):
    from tokenpak.companion import launcher
    from tokenpak.companion.config import CompanionConfig

    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.delenv("TOKENPAK_STATUS_REFRESH_SECONDS", raising=False)
    user = tmp_path / ".claude/settings.json"
    user.parent.mkdir()
    original = '{"statusLine":{"type":"command","command":"echo custom"}}'
    user.write_text(original)
    assert launch.user_statusline([])
    config = CompanionConfig(journal_dir=tmp_path / "journal")
    directory = session_binding.create_launch_dir(tmp_path / "run")
    overlay = json.loads(
        Path(launcher._write_settings(config, run_dir=directory, status_line=True)).read_text()
    )
    assert overlay["statusLine"]["refreshInterval"] == 5
    assert "native.sh" in overlay["statusLine"]["command"]
    assert "SessionStart" in overlay["hooks"]
    assert user.read_text() == original


def test_real_local_endpoint_writer_cli_and_shutdown(tmp_path, monkeypatch):
    """Exercise installed-style subprocesses against a local fixture, never a provider."""
    import sys
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    requests = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            requests.append((self.path, body))
            payload = observed(body["session_id"]).to_dict()
            raw = json.dumps(payload).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    directory = session_binding.create_launch_dir(tmp_path)
    monkeypatch.setenv(session_binding.ENV, str(directory))
    session_binding.write_session("exact-session")
    port = str(server.server_port)
    env = {
        **os.environ,
        "PYTHONPATH": str(ROOT),
        "TOKENPAK_PORT": port,
        "TOKENPAK_FORECAST_PROXY": "http://127.0.0.1:" + port,
    }
    process = None
    try:
        process = launch.start_writer(env)
        line, got = directory / "status/exact-session.line", None
        deadline = time.monotonic() + 20
        while True:
            assert process.poll() is None, "writer exited before caching"
            if line.exists():
                got = native(directory, '{"session_id":"exact-session"}')
                if "spent" in got.stdout or time.monotonic() > deadline:
                    break
                # A busy computer: the answer came too late. After two of them, a writer
                # asks only half a minute later.
                launch.stop_writer(process)
                line.unlink()
                process = launch.start_writer(env)
            assert time.monotonic() < deadline, got and got.stdout
            time.sleep(0.05)
        assert "spent ~$1.23 est" in got.stdout
        cli = subprocess.run(
            [sys.executable, "-m", "tokenpak", "status", "--line", "--session", "explicit-session"],
            env=env,
            capture_output=True,
            text=True,
            timeout=15,
        )
        assert cli.returncode == 0, cli.stderr
        assert "TP explicit" in cli.stdout and "forecast learning" in cli.stdout
        assert ("/v1/messages/session-economics", {"session_id": "explicit-session"}) in requests
        assert all(path == "/v1/messages/session-economics" for path, _ in requests)
    finally:
        launch.stop_writer(process)
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)
    assert process is not None and process.poll() is not None


# --- pending update marker ---------------------------------------------------


def test_pending_marker_is_absent_unless_pending():
    snap = snapshot.StatusSnapshot("sess-fixture-1", 0.0, "unknown", observed(), "")
    for width in WIDTHS:
        assert render(snap, width) == render(snap, width, "")
        assert "update" not in render(snap, width)


def test_pending_marker_rendered_last_when_it_fits():
    snap = snapshot.StatusSnapshot("sess-fixture-1", 0.0, "unknown", observed(), "")
    plain, marked = render(snap, 240), render(snap, 240, "1.30.3")
    assert marked == f"{plain} | update 1.30.3 pending"
    assert all(len(render(snap, w, "1.30.3")) <= w for w in WIDTHS)
    assert render(snap, 32, "1.30.3") == render(snap, 32)  # does not fit: never clipped


def test_pending_marker_without_data():
    snap = snapshot.StatusSnapshot("", 0.0, reason="waiting for session")
    assert render(snap, 80, "1.30.3") == "TokenPak | waiting for session | update 1.30.3 pending"


def test_writer_cache_carries_marker_only_when_pending(tmp_path, monkeypatch):
    cache(monkeypatch, tmp_path)
    monkeypatch.setattr(
        worker,
        "fetch_snapshot",
        lambda *a, **k: snapshot.StatusSnapshot(
            "sess-fixture-1", time.time(), "unknown", observed(), ""
        ),
    )
    monkeypatch.setattr(worker, "pending_version", lambda: "")
    worker.refresh(tmp_path, "http://127.0.0.1:1", "unknown")
    clean = (tmp_path / "status" / "sess-fixture-1.line").read_text().split("\n", 1)[1]
    assert "update" not in clean
    monkeypatch.setattr(worker, "pending_version", lambda: "1.30.3")
    worker.refresh(tmp_path, "http://127.0.0.1:1", "unknown")
    marked = (tmp_path / "status" / "sess-fixture-1.line").read_text().split("\n", 1)[1]
    assert "| update 1.30.3 pending" in marked


@pytest.mark.skipif(shutil.which("jq") is None, reason="jq is required by the native reader")
def test_native_reader_prints_marker_only_when_pending(tmp_path, monkeypatch):
    cache(monkeypatch, tmp_path)
    monkeypatch.setattr(
        worker,
        "fetch_snapshot",
        lambda *a, **k: snapshot.StatusSnapshot(
            "sess-fixture-1", time.time(), "unknown", observed(), ""
        ),
    )
    outputs = {}
    for label, version in (("clean", ""), ("pending", "1.30.3")):
        monkeypatch.setattr(worker, "pending_version", lambda v=version: v)
        worker.refresh(tmp_path, "http://127.0.0.1:1", "unknown")
        env = {**os.environ, "COLUMNS": "244", "TOKENPAK_COMPANION_SESSION_DIR": str(tmp_path)}
        outputs[label] = subprocess.run(
            ["bash", str(NATIVE)],
            input='{"session_id": "sess-fixture-1"}',
            capture_output=True,
            text=True,
            env=env,
            stdin=None,
        ).stdout
    assert "update" not in outputs["clean"]
    assert outputs["pending"] == f"{outputs['clean']} | update 1.30.3 pending"


# -- A chosen footer on Linux and macOS ---------------------------------------

#: Variables that the shared footer reads. A test sets the ones it needs.
_FOOTER_ENVIRONMENT = (
    "TOKENPAK_FOOTER_ITEMS",
    "TOKENPAK_FOOTER_PRESET",
    "TOKENPAK_HOME",
    "TOKENPAK_CONNECTION",
    "TOKENPAK_CACHE_TTL",
    "CLAUDE_CODE_USE_BEDROCK",
    "CLAUDE_CODE_USE_VERTEX",
    "CLAUDE_CODE_USE_FOUNDRY",
    "FORCE_PROMPT_CACHING_5M",
    "CLAUDE_CODE_PROMPT_CACHE_TTL",
    "ENABLE_PROMPT_CACHING_1H",
)
_PAYLOAD = '{"session_id":"sess-fixture-1"}'
_CODEX_ONLY = '{"clients": {"codex": {"preset": "minimal"}}}'

posix_only = pytest.mark.skipif(
    os.name == "nt", reason="native.sh is the reader of Linux and macOS"
)


def stand_in_footer(tmp_path):
    """A command in the place of the shared footer: it keeps its input and answers."""
    script = tmp_path / "footer.sh"
    script.write_text(
        'cat > "$0.input"\nprintf "shared footer"\nexit "${STAND_IN_EXIT:-0}"\n',
        encoding="utf-8",
    )
    return ["/bin/bash", str(script)], tmp_path / "footer.sh.input"


def native_with_footer(directory, places, command, *, settings=None, payload=_PAYLOAD, columns=200):
    env = {**os.environ, session_binding.ENV: str(directory)}
    for name in (*_FOOTER_ENVIRONMENT, "COLUMNS"):
        env.pop(name, None)
    if columns is not None:
        env["COLUMNS"] = str(columns)
    env.update(settings or {})
    return subprocess.run(
        ["/bin/bash", str(NATIVE), *map(str, places), "--", *command],
        input=payload,
        env=env,
        text=True,
        encoding="utf-8",
        capture_output=True,
        timeout=20,
        # No terminal: the width comes from COLUMNS, also in a wide interactive shell.
        start_new_session=True,
    )


def real_footer(tmp_path, monkeypatch, *, version_info=None):
    """The current overlay, or the earlier command in an existing session."""
    from tokenpak import _paths
    from tokenpak.companion import launcher

    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.delenv("TOKENPAK_HOME", raising=False)
    words = launcher._shared_footer_arguments()
    split = words.index("--")
    places, command = words[:split], words[split + 1 :]
    if version_info is not None:
        from tokenpak._python_spawn import python_module_command

        places = [str(home / "footer.json") for home in _paths.read_candidates()]
        command = python_module_command(
            "tokenpak.companion.hooks.windows_native", version_info=version_info
        )
        command[1:1] = ["-X", "utf8"]
        command.append("chosen-status")
    return [Path(place) for place in places], command


def forecast_line(directory, columns=200):
    return native(directory, _PAYLOAD, columns=columns).stdout


@posix_only
def test_without_a_chosen_footer_no_python_starts(tmp_path, monkeypatch):
    cache(monkeypatch, tmp_path)
    command, received = stand_in_footer(tmp_path)
    places = [tmp_path / "home-a" / "footer.json", tmp_path / "home-b" / "footer.json"]
    got = native_with_footer(tmp_path, places, command)
    assert got.stdout == forecast_line(tmp_path)
    assert got.stdout.startswith("TP sess-fix") and not got.stderr
    assert not received.exists()


@posix_only
@pytest.mark.parametrize(
    "settings, first, second",
    [
        ({"TOKENPAK_FOOTER_ITEMS": "model,cache-ttl"}, None, None),
        ({"TOKENPAK_FOOTER_PRESET": "minimal"}, None, None),
        ({}, None, '{"preset": "minimal"}'),
        ({}, '{"clients": {"claude": {"items": ["model"]}}}', None),
        ({}, '{"modes": {"rate-limits": "always"}}', _CODEX_ONLY),
    ],
    ids=["items", "preset", "file-in-second-home", "file-for-claude", "file-with-modes"],
)
def test_a_choice_starts_the_shared_footer(tmp_path, monkeypatch, settings, first, second):
    cache(monkeypatch, tmp_path)
    command, received = stand_in_footer(tmp_path)
    places = [tmp_path / "home-a" / "footer.json", tmp_path / "home-b" / "footer.json"]
    for place, text in zip(places, (first, second)):
        if text is not None:
            place.parent.mkdir()
            place.write_text(text, encoding="utf-8")
    got = native_with_footer(tmp_path, places, command, settings=settings)
    assert got.stdout == "shared footer" and not got.stderr
    assert received.read_text(encoding="utf-8") == _PAYLOAD


@posix_only
@pytest.mark.parametrize(
    "settings, first, second",
    [
        ({"TOKENPAK_FOOTER_ITEMS": "  "}, None, None),
        ({}, _CODEX_ONLY, None),
        ({}, "{not json", None),
        ({}, "[]", None),
        # Python reads only the first file that exists.
        ({}, _CODEX_ONLY, '{"preset": "minimal"}'),
        ({}, "folder", '{"preset": "minimal"}'),
    ],
    ids=["blank", "codex-only", "not-json", "not-a-table", "first-file-counts", "a-folder"],
)
def test_no_choice_for_claude_starts_no_python(tmp_path, monkeypatch, settings, first, second):
    cache(monkeypatch, tmp_path)
    command, received = stand_in_footer(tmp_path)
    places = [tmp_path / "home-a" / "footer.json", tmp_path / "home-b" / "footer.json"]
    for place, text in zip(places, (first, second)):
        if text == "folder":
            place.mkdir(parents=True)
        elif text is not None:
            place.parent.mkdir()
            place.write_text(text, encoding="utf-8")
    got = native_with_footer(tmp_path, places, command, settings=settings)
    assert got.stdout == forecast_line(tmp_path) and not got.stderr
    assert not received.exists()


@posix_only
def test_a_failed_shared_footer_gives_the_forecast_line(tmp_path, monkeypatch):
    cache(monkeypatch, tmp_path)
    command, _ = stand_in_footer(tmp_path)
    settings = {"STAND_IN_EXIT": "1", "TOKENPAK_FOOTER_PRESET": "minimal"}
    got = native_with_footer(tmp_path, [tmp_path / "none.json"], command, settings=settings)
    assert got.stdout == forecast_line(tmp_path) and not got.stderr


@posix_only
def test_an_older_overlay_keeps_the_forecast_line(tmp_path, monkeypatch):
    """Settings written by an earlier version name no footer command."""
    cache(monkeypatch, tmp_path)
    monkeypatch.setenv("TOKENPAK_FOOTER_PRESET", "minimal")
    got = native(tmp_path, _PAYLOAD)
    assert got.stdout.startswith("TP sess-fix") and not got.stderr


def test_overlay_uses_shared_footer_by_default(tmp_path, monkeypatch):
    import shlex

    from tokenpak.companion import launcher
    from tokenpak.companion.config import CompanionConfig

    if os.name == "nt":
        pytest.skip("Windows draws the shared footer without native.sh")
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setenv("TOKENPAK_HOME", str(tmp_path / "chosen home"))
    directory = session_binding.create_launch_dir(tmp_path / "run")
    config = CompanionConfig(journal_dir=tmp_path / "journal")
    overlay = json.loads(
        Path(launcher._write_settings(config, run_dir=directory, status_line=True)).read_text()
    )
    words = shlex.split(overlay["statusLine"]["command"])
    assert words[0] == "bash" and Path(words[1]).resolve() == NATIVE.resolve()
    split = words.index("--")
    assert split == 2
    command = words[split + 1 :]
    assert command[1:3] == ["-X", "utf8"] and command[-1] == "status"
    assert any("tokenpak.companion.hooks.windows_native" in word for word in command)


@posix_only
@pytest.mark.parametrize("version_info", [None, (3, 10)], ids=["this-python", "python-3.10-form"])
def test_the_shared_footer_decides_by_the_rules_of_python(tmp_path, monkeypatch, version_info):
    places, command = real_footer(tmp_path, monkeypatch, version_info=version_info)
    launch_dir = tmp_path / "launch"
    # Each call starts programs, so a slow computer needs more than 10 seconds for all.
    cache(monkeypatch, launch_dir, longer=600)
    forecast = forecast_line(launch_dir)
    payload = json.dumps({"session_id": "sess-fixture-1", "model": {"display_name": "Opus"}})

    def footer(settings, **kw):
        got = native_with_footer(
            launch_dir,
            places,
            command,
            settings={"HOME": str(tmp_path), **settings},
            payload=payload,
            **kw,
        )
        assert not got.stderr
        return got.stdout

    def without_countdown(row):
        """Time passes between two calls, so a later row has a second less. The rest is equal."""
        return re.sub(r"(?<= Cache Hot )\d+m\d\ds(?= \(til )", "...", row)

    balanced = footer({"TOKENPAK_FOOTER_PRESET": "balanced"})
    assert " Cache Hot ... (til " in without_countdown(balanced)
    default = without_countdown(balanced) if version_info is None else forecast
    assert without_countdown(footer({})) == default
    assert without_countdown(footer({"TOKENPAK_FOOTER_PRESET": "bogus"})) == default
    assert without_countdown(footer({"TOKENPAK_FOOTER_ITEMS": ","})) == default
    # The default preset by name is a choice.
    assert footer({"TOKENPAK_FOOTER_PRESET": "balanced"}).startswith("TokenPak  sess-fix")
    # Each field off: the line is empty.
    assert footer({"TOKENPAK_FOOTER_ITEMS": "none"}) == ""
    # Rows give lines.
    settings_file = tmp_path / ".tpk" / "footer.json"
    settings_file.parent.mkdir(exist_ok=True)
    settings_file.write_text(
        json.dumps(
            {
                "clients": {
                    "claude": {"items": ["brand", "model"], "rows": [["model"], ["@default"]]}
                }
            }
        ),
        encoding="utf-8",
    )
    assert footer({}) == "Opus\nTokenPak"
    # Without COLUMNS the width of the terminal bounds the line, as on the forecast line.
    settings_file.write_text('{"preset": "all"}', encoding="utf-8")
    narrow = footer({}, columns=None)
    assert narrow and all(len(line) <= 76 for line in narrow.splitlines())


#: ``expires_at`` and ``resets_at`` are seconds from the start of the test.
_PLAN = {"five_hour": {"used_percentage": 20, "resets_at": 3000}}


def _from_now(node, now):
    if isinstance(node, dict):
        return {
            key: now + value if key in ("expires_at", "resets_at") else _from_now(value, now)
            for key, value in node.items()
        }
    return node


@posix_only
@pytest.mark.parametrize(
    "payload, settings, expected",
    [
        (  # A plan, the cache of one hour, warm.
            {
                "rate_limits": _PLAN,
                "prompt_cache": {
                    "ttl": "1h",
                    "expires_at": 3000,
                    "warm": True,
                    "caching_observed": True,
                },
            },
            {},
            r"Sub  Cache Hot (4\d|50)m\d\ds \(til .+\)",
        ),
        (  # A plan, the cache of one hour, cold.
            {
                "rate_limits": _PLAN,
                "prompt_cache": {
                    "ttl": "1h",
                    "expires_at": -5,
                    "warm": False,
                    "caching_observed": True,
                },
            },
            {},
            r"Sub  Cache Expired \(cold start\)",
        ),
        (  # An API key, the cache of five minutes.
            {
                "prompt_cache": {
                    "ttl": "5m",
                    "expires_at": 200,
                    "warm": True,
                    "caching_observed": True,
                }
            },
            {"TOKENPAK_CONNECTION": "api"},
            r"API  Cache Hot [23]m\d\ds \(til .+\)",
        ),
        (  # Bedrock.
            {
                "prompt_cache": {
                    "ttl": "5m",
                    "expires_at": 200,
                    "warm": True,
                    "caching_observed": True,
                }
            },
            {"CLAUDE_CODE_USE_BEDROCK": "1"},
            r"API·Bedrock  Cache Hot [23]m\d\ds \(til .+\)",
        ),
        (  # Claude Code without prompt_cache, and no clock of this session: no guess.
            {"rate_limits": _PLAN},
            {},
            r"Sub",
        ),
        (  # Claude Code saw no caching.
            {
                "rate_limits": _PLAN,
                "prompt_cache": {
                    "ttl": "1h",
                    "expires_at": 3000,
                    "warm": True,
                    "caching_observed": False,
                },
            },
            {},
            r"Sub  no cache seen",
        ),
    ],
    ids=["plan-1h-warm", "plan-1h-cold", "api-5m", "bedrock", "no-prompt-cache", "no-caching"],
)
def test_the_shared_footer_follows_the_cache_rules_on_linux_and_macos(
    tmp_path, monkeypatch, payload, settings, expected
):
    places, command = real_footer(tmp_path, monkeypatch)
    directory = tmp_path / "launch"
    directory.mkdir()
    got = native_with_footer(
        directory,
        places,
        command,
        settings={
            "TOKENPAK_FOOTER_ITEMS": "connection,cache-ttl",
            "HOME": str(tmp_path),
            **settings,
        },
        payload=json.dumps({"session_id": "sess-fixture-1", **_from_now(payload, time.time())}),
    )
    assert re.fullmatch(expected, got.stdout.strip()), (got.stdout, got.stderr)
