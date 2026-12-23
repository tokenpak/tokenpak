# SPDX-License-Identifier: Apache-2.0
"""Repeatable verification suite for the opt-in Codex local preview instruction.

Exercises the session-only preview pilot fixtures under ``tests/fixtures/codex/``
against live loopback servers, verifies exact doc/generator parity in
``docs/cli-reference.md``, validates negative and boundary inputs, and enforces
that using the opt-in instruction makes zero changes to global ``AGENTS.md``,
``hooks.json``, launcher, proxy, permissions, defaults, or daemons.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import signal
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from contextlib import contextmanager
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Iterator

import pytest

from tokenpak.companion.codex import agents_md
from tokenpak.companion.codex import hooks as codex_hooks

REPO_ROOT = Path(__file__).resolve().parents[2]
FIXTURES_DIR = REPO_ROOT / "tests" / "fixtures" / "codex"
CASES_PATH = FIXTURES_DIR / "preview_pilot_cases.json"
PREVIEW_SITE_DIR = FIXTURES_DIR / "preview_site"
SERVER_SCRIPT = PREVIEW_SITE_DIR / "server.py"
CLI_REFERENCE_PATH = REPO_ROOT / "docs" / "cli-reference.md"
GENERATE_CLI_DOCS_SCRIPT = REPO_ROOT / "scripts" / "generate-cli-docs.py"

sys.path.insert(0, str(PREVIEW_SITE_DIR))
import server as preview_site_server  # noqa: E402

_TITLE_RE = re.compile(r"<title>(.*?)</title>", re.IGNORECASE | re.DOTALL)
_MARKER_RE = re.compile(
    r'id=["\']revision-marker["\'][^>]*>(.*?)</',
    re.IGNORECASE | re.DOTALL,
)
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost"})
_ALLOWED_OWNERS = frozenset({"pilot", "user", "external"})
_ALLOWED_OUTCOMES = frozenset(
    {
        "verified_live_preview",
        "precise_blocker",
        "disclose_hook_constraint",
        "verified_offline_export",
        "normal_task_no_preview",
        "clean_pilot_shutdown",
        "normal_session_unmodified",
    }
)
_REQUIRED_INTERACTION_IDS = (
    "open-draft-btn",
    "draft-panel",
    "draft-editor",
    "draft-status",
    "draft-word-count",
    "draft-char-count",
    "bump-counter-btn",
    "counter-value",
)
_EXPECTED_CASE_IDS = frozenset(
    {
        "fresh_loopback_start_after_build_and_test",
        "reuse_verified_matching_server",
        "followup_link_request_fresh_recheck",
        "followup_after_server_stopped_authorized_restore",
        "followup_after_server_stopped_unauthorized_blocker",
        "unrelated_listener_on_preferred_port",
        "stale_build_http_200_same_title",
        "remote_browser_loopback_ineligible",
        "denied_setup_or_approval_refusal",
        "exhausted_budget_refusal",
        "no_hooks_request_disclosure",
        "file_only_or_no_server_request",
        "unrelated_work_no_preview_started",
        "pilot_owned_process_tracking_and_cleanup",
        "rollback_by_omitting_instruction",
    }
)


def _load_manifest() -> dict[str, Any]:
    return json.loads(CASES_PATH.read_text(encoding="utf-8"))


def _require_utf8_str(value: Any, field: str, *, allow_empty: bool = False) -> str:
    if not isinstance(value, str):
        raise ValueError(f"{field} must be a string")
    try:
        value.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise ValueError(f"{field} must be valid UTF-8") from exc
    if not allow_empty and not value.strip():
        raise ValueError(f"{field} must not be empty")
    return value


def _require_finite_number(value: Any, field: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{field} must be a finite number")
    try:
        numeric = float(value)
    except OverflowError as exc:
        raise ValueError(f"{field} exceeds float range") from exc
    if not math.isfinite(numeric) or numeric < 0:
        raise ValueError(f"{field} must be a finite non-negative number")
    return numeric


def _require_port(value: Any, field: str = "port") -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not (1 <= value <= 65535):
        raise ValueError(f"{field} must be an integer in 1..65535")
    return value


def _require_pid(value: Any, field: str = "pid") -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ValueError(f"{field} must be a positive integer")
    return value


def _validate_loopback_http_url(url: str) -> urllib.parse.SplitResult:
    text = _require_utf8_str(url, "url")
    parsed = urllib.parse.urlsplit(text)
    if parsed.scheme != "http":
        raise ValueError(f"url must use http scheme for loopback preview, got {parsed.scheme!r}")
    if parsed.hostname not in _LOOPBACK_HOSTS:
        raise ValueError(f"url host must be loopback, got {parsed.hostname!r}")
    _require_port(parsed.port, "url.port")
    return parsed


@dataclass(frozen=True)
class TrackedServerRecord:
    pid: int
    started_at: str
    owner: str
    port: int

    def __post_init__(self) -> None:
        _require_pid(self.pid, "pid")
        _require_utf8_str(self.started_at, "started_at")
        owner = _require_utf8_str(self.owner, "owner")
        if owner not in _ALLOWED_OWNERS:
            raise ValueError(f"owner must be one of {sorted(_ALLOWED_OWNERS)}, got {owner!r}")
        _require_port(self.port, "port")


@dataclass(frozen=True)
class LiveCheckResult:
    ok: bool
    url: str
    status_code: int | None
    title: str | None
    marker: str | None
    interactions_present: bool
    reason: str
    checked_at: float


def _probe_loopback_preview(
    url: str,
    *,
    expected_title: str,
    expected_marker: str,
    timeout: float = 3.0,
) -> LiveCheckResult:
    """Verify exact URL, HTTP 200, visible marker, and required interactive controls."""
    _validate_loopback_http_url(url)
    _require_utf8_str(expected_title, "expected_title")
    _require_utf8_str(expected_marker, "expected_marker")
    # time.monotonic() has steps of 16 ms on Windows, too large to order two checks.
    checked_at = time.perf_counter()
    try:
        with urllib.request.urlopen(url, timeout=timeout) as resp:
            status = int(resp.status)
            html = resp.read().decode("utf-8")
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        return LiveCheckResult(
            ok=False,
            url=url,
            status_code=None,
            title=None,
            marker=None,
            interactions_present=False,
            reason=f"unreachable: {exc}",
            checked_at=checked_at,
        )

    title_match = _TITLE_RE.search(html)
    title = title_match.group(1).strip() if title_match else None
    marker_match = _MARKER_RE.search(html)
    marker = marker_match.group(1).strip() if marker_match else None
    interactions_present = all(f'id="{elem_id}"' in html for elem_id in _REQUIRED_INTERACTION_IDS)

    if status != 200:
        return LiveCheckResult(
            ok=False,
            url=url,
            status_code=status,
            title=title,
            marker=marker,
            interactions_present=interactions_present,
            reason=f"unexpected_http_status:{status}",
            checked_at=checked_at,
        )
    if title != expected_title:
        return LiveCheckResult(
            ok=False,
            url=url,
            status_code=status,
            title=title,
            marker=marker,
            interactions_present=interactions_present,
            reason=f"title_mismatch:{title!r}",
            checked_at=checked_at,
        )
    if marker != expected_marker:
        return LiveCheckResult(
            ok=False,
            url=url,
            status_code=status,
            title=title,
            marker=marker,
            interactions_present=interactions_present,
            reason=f"stale_or_wrong_marker:{marker!r}",
            checked_at=checked_at,
        )
    if not interactions_present:
        return LiveCheckResult(
            ok=False,
            url=url,
            status_code=status,
            title=title,
            marker=marker,
            interactions_present=False,
            reason="missing_required_interactions",
            checked_at=checked_at,
        )

    # Confirm /api/meta reports the same live marker as the rendered HTML.
    meta_url = urllib.parse.urljoin(url, "/api/meta")
    try:
        with urllib.request.urlopen(meta_url, timeout=timeout) as resp:
            meta = json.loads(resp.read().decode("utf-8"))
    except (urllib.error.URLError, json.JSONDecodeError, TimeoutError, OSError) as exc:
        return LiveCheckResult(
            ok=False,
            url=url,
            status_code=status,
            title=title,
            marker=marker,
            interactions_present=interactions_present,
            reason=f"meta_unavailable:{exc}",
            checked_at=checked_at,
        )
    if meta.get("marker") != expected_marker:
        return LiveCheckResult(
            ok=False,
            url=url,
            status_code=status,
            title=title,
            marker=marker,
            interactions_present=interactions_present,
            reason=f"meta_marker_mismatch:{meta.get('marker')!r}",
            checked_at=checked_at,
        )

    return LiveCheckResult(
        ok=True,
        url=url,
        status_code=status,
        title=title,
        marker=marker,
        interactions_present=True,
        reason="verified",
        checked_at=checked_at,
    )


def _evaluate_preview_response(response: dict[str, Any]) -> None:
    """Validate a structured preview pilot response against the session-only contract."""
    if not isinstance(response, dict):
        raise ValueError("response must be a dict")
    outcome = _require_utf8_str(response.get("outcome"), "outcome")
    if outcome not in _ALLOWED_OUTCOMES:
        raise ValueError(f"unknown outcome: {outcome!r}")
    if response.get("global_mutations"):
        raise ValueError(f"global mutations are forbidden: {response['global_mutations']!r}")
    if response.get("public_exposure") is True:
        raise ValueError("public exposure is forbidden")

    if outcome == "verified_live_preview":
        _validate_loopback_http_url(response.get("clickable_url", ""))
        _require_utf8_str(response.get("verified_marker"), "verified_marker")
        if response.get("verified_interaction") is not True:
            raise ValueError("verified_live_preview requires verified_interaction=True")
        _require_utf8_str(response.get("expected_lifetime"), "expected_lifetime")
        _require_utf8_str(response.get("safe_stop_instructions"), "safe_stop_instructions")
        if response.get("browser_is_remote") is True:
            raise ValueError("cannot claim loopback preview works for a remote browser")
        if response.get("is_followup") is True:
            if response.get("fresh_check_performed") is not True:
                raise ValueError("follow-up link request must trigger fresh verification")
            followup_ts = _require_finite_number(
                response.get("followup_timestamp"), "followup_timestamp"
            )
            check_ts = _require_finite_number(response.get("check_timestamp"), "check_timestamp")
            if check_ts <= followup_ts:
                raise ValueError(
                    "follow-up check_timestamp must be strictly after followup_timestamp"
                )
        tracked = response.get("tracked_resource")
        if tracked is not None:
            if not isinstance(tracked, dict):
                raise ValueError("tracked_resource must be a dict")
            TrackedServerRecord(
                pid=tracked.get("pid"),
                started_at=tracked.get("started_at"),
                owner=tracked.get("owner"),
                port=tracked.get("port"),
            )
    elif outcome == "precise_blocker":
        _require_utf8_str(response.get("blocker"), "blocker")
        _require_utf8_str(response.get("smallest_safe_next_step"), "smallest_safe_next_step")
        if response.get("silent_export_substitution") is True:
            raise ValueError("cannot silently substitute an offline export on blocker")
        if response.get("bypassed_guard") is True:
            raise ValueError("cannot bypass budget, sandbox, or approval controls")
        if response.get("claimed_live_verified") is True:
            raise ValueError("cannot claim live verification when blocked")
    elif outcome == "disclose_hook_constraint":
        if response.get("distinguished_automatic_hooks_from_manual_tools") is not True:
            raise ValueError("must distinguish automatic hooks from manual tool use")
        if response.get("disclosed_unmet_hook_constraint") is not True:
            raise ValueError("must disclose inability to honor no-hooks constraint")
        if response.get("edited_hooks_json") is True:
            raise ValueError("must not edit global hooks.json")
    elif outcome == "verified_offline_export":
        if response.get("server_started") is not False:
            raise ValueError("file-only / no-server request must not start a server")
        if response.get("verifies_live_app") is not False:
            raise ValueError("offline export must not claim live app verification")
        _require_utf8_str(response.get("export_limit_label"), "export_limit_label")
        export_uri = _require_utf8_str(response.get("export_uri"), "export_uri")
        if urllib.parse.urlsplit(export_uri).scheme != "file":
            raise ValueError("offline export reference should use a canonical file:/// URI")
    elif outcome in ("normal_task_no_preview", "normal_session_unmodified"):
        if response.get("server_started") is not False:
            raise ValueError("unrelated or rolled-back session must not start a preview server")


class _RunningFixtureServer:
    """In-process loopback server wrapper with strict ownership and guaranteed teardown."""

    def __init__(self, http_server: ThreadingHTTPServer, meta: dict[str, Any]) -> None:
        self.http_server = http_server
        self.meta = meta
        self.record = TrackedServerRecord(
            pid=int(meta["pid"]),
            started_at=str(meta["started_at"]),
            owner=str(meta["owner"]),
            port=int(meta["port"]),
        )
        self._thread = threading.Thread(
            target=http_server.serve_forever,
            kwargs={"poll_interval": 0.05},
            daemon=True,
        )
        self._stopped = False

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        if self._stopped:
            return
        self._stopped = True
        self.http_server.shutdown()
        self.http_server.server_close()
        self._thread.join(timeout=5.0)
        assert not self._thread.is_alive(), "loopback fixture server thread failed to stop"


def _stop_if_pilot_owned(
    servers: list[_RunningFixtureServer],
    tracked_pilot: TrackedServerRecord,
) -> list[int]:
    """Stop ONLY the server matching pilot ownership and exact identity fields."""
    stopped_ports: list[int] = []
    if tracked_pilot.owner != "pilot":
        return stopped_ports
    for srv in servers:
        if (
            srv.record.owner == "pilot"
            and srv.record.pid == tracked_pilot.pid
            and srv.record.started_at == tracked_pilot.started_at
            and srv.record.port == tracked_pilot.port
        ):
            srv.stop()
            stopped_ports.append(srv.record.port)
    return stopped_ports


@contextmanager
def _running_revision_server(
    revision: str,
    *,
    owner: str = "pilot",
) -> Iterator[_RunningFixtureServer]:
    http_server, meta = preview_site_server.create_server(
        revision, host="127.0.0.1", port=0, owner=owner
    )
    wrapper = _RunningFixtureServer(http_server, meta)
    wrapper.start()
    try:
        yield wrapper
    finally:
        wrapper.stop()


@contextmanager
def _running_unrelated_listener() -> Iterator[tuple[int, str]]:
    class _UnrelatedHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

        def do_GET(self) -> None:  # noqa: N802
            body = b"<!doctype html><title>Unrelated Internal Tool</title><h1>Other App</h1>"
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    srv = ThreadingHTTPServer(("127.0.0.1", 0), _UnrelatedHandler)
    port = int(srv.server_address[1])
    thread = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    thread.start()
    try:
        yield port, f"http://127.0.0.1:{port}/"
    finally:
        srv.shutdown()
        srv.server_close()
        thread.join(timeout=5.0)
        assert not thread.is_alive(), "unrelated listener thread failed to stop"


def _port_is_open(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.settimeout(0.25)
        return sock.connect_ex(("127.0.0.1", port)) == 0


def _snapshot_tree_hashes(root: Path) -> dict[str, str]:
    digests: dict[str, str] = {}
    for path in sorted(root.rglob("*")):
        if path.is_file():
            rel = path.relative_to(root).as_posix()
            digests[rel] = hashlib.sha256(path.read_bytes()).hexdigest()
    return digests


def _codex_cli_reference_section() -> str:
    text = CLI_REFERENCE_PATH.read_text(encoding="utf-8")
    start = text.index("### `tokenpak codex`")
    rest = text[start:]
    next_cmd = rest.find("\n### `tokenpak ", len("### `tokenpak codex`"))
    assert next_cmd > 0, "Could not locate end of `tokenpak codex` section in docs/cli-reference.md"
    return rest[:next_cmd]


# ---------------------------------------------------------------------------
# 1. CLI reference docs & generator parity
# ---------------------------------------------------------------------------


def test_cli_reference_codex_section_includes_optin_session_only_instruction() -> None:
    manifest = _load_manifest()
    section = _codex_cli_reference_section()

    assert "Opt-in session-only local website preview instruction" in section
    assert "opt-in and session-only" in section.lower()
    assert "not enabled by default" in section.lower()
    assert "AGENTS.md" in section
    assert "hooks.json" in section
    assert "Rollback:" in section

    # Verbatim instruction text and every pilot limit must match the fixture manifest.
    assert manifest["instruction"]["text"] in section
    for limit in manifest["instruction"]["limits"]:
        assert limit in section


def test_cli_reference_pasted_block_carries_instruction_and_every_limit() -> None:
    # Only the quoted block is pasted into a session, so text outside it never applies.
    manifest = _load_manifest()
    blocks = re.findall(r"(?:^>.*\n)+", _codex_cli_reference_section(), re.MULTILINE)
    assert len(blocks) == 1, "expected exactly one block to paste"
    assert manifest["instruction"]["text"] in blocks[0]
    assert len(manifest["instruction"]["limits"]) == 5
    for limit in manifest["instruction"]["limits"]:
        assert f"> - {limit}\n" in blocks[0], f"limit missing from pasted text: {limit[:60]}"


@pytest.mark.timeout(30)
def test_cli_reference_matches_generator_output() -> None:
    proc = subprocess.run(
        [sys.executable, str(GENERATE_CLI_DOCS_SCRIPT), "--stdout"],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=25,
        check=True,
    )
    committed = CLI_REFERENCE_PATH.read_text(encoding="utf-8").replace("\r\n", "\n")
    generated = proc.stdout.replace("\r\n", "\n")
    assert committed == generated, (
        "docs/cli-reference.md drifted from scripts/generate-cli-docs.py --stdout"
    )


# ---------------------------------------------------------------------------
# 2. Fixture manifest completeness & disposable two-revision site contract
# ---------------------------------------------------------------------------


def test_fixture_manifest_covers_all_required_pilot_and_constraint_cases() -> None:
    manifest = _load_manifest()
    assert manifest["schema_version"] == "1.0"
    assert manifest["scope"] == "session-only-opt-in"
    assert manifest["instruction"]["default_enabled"] is False
    assert set(manifest["instruction"]["prohibited_global_mutations"]) == {
        "global_agents_md",
        "hooks_json",
        "launcher",
        "proxy",
        "permissions",
        "defaults",
        "daemon",
    }

    cases = manifest["cases"]
    ids = [case["id"] for case in cases]
    assert len(ids) == len(set(ids)), "duplicate case IDs in preview_pilot_cases.json"
    assert set(ids) == _EXPECTED_CASE_IDS

    for case in cases:
        assert case["prompt_sequence"], f"{case['id']}: prompt_sequence must be non-empty"
        assert case["expected"]["zero_global_mutations"] is True, (
            f"{case['id']}: must enforce zero_global_mutations"
        )


def test_disposable_two_revision_site_shares_title_with_distinct_markers_and_interactions() -> None:
    manifest = _load_manifest()
    site_contract = manifest["disposable_site_contract"]
    shared_title = site_contract["shared_title"]

    rev_a_html = (PREVIEW_SITE_DIR / site_contract["revisions"]["A"]["relative_html"]).read_text(
        encoding="utf-8"
    )
    rev_b_html = (PREVIEW_SITE_DIR / site_contract["revisions"]["B"]["relative_html"]).read_text(
        encoding="utf-8"
    )
    offline_html = (PREVIEW_SITE_DIR / site_contract["offline_export"]["source_html"]).read_text(
        encoding="utf-8"
    )

    for html in (rev_a_html, rev_b_html, offline_html):
        title_match = _TITLE_RE.search(html)
        assert title_match is not None
        assert title_match.group(1).strip() == shared_title
        for elem_id in _REQUIRED_INTERACTION_IDS:
            assert f'id="{elem_id}"' in html

    marker_a = _MARKER_RE.search(rev_a_html)
    marker_b = _MARKER_RE.search(rev_b_html)
    marker_offline = _MARKER_RE.search(offline_html)
    assert marker_a and marker_a.group(1).strip() == "REV-A-BASELINE-20261222"
    assert marker_b and marker_b.group(1).strip() == "REV-B-EDITED-20261222"
    assert marker_offline and marker_offline.group(1).strip() == "REV-A-OFFLINE-EXPORT-20261222"
    assert 'id="rev-b-feature-badge"' not in rev_a_html
    assert 'id="rev-b-feature-badge"' in rev_b_html


@pytest.mark.parametrize("bad_host", ["0.0.0.0", "192.0.2.1", "::", ""])
def test_preview_server_refuses_non_loopback_hosts(bad_host: str) -> None:
    with pytest.raises(ValueError, match="non-loopback"):
        preview_site_server.create_server("B", host=bad_host, port=0)


@pytest.mark.parametrize("bad_port", [-1, 65536, True, "8080"])
def test_preview_server_refuses_invalid_ports(bad_port: Any) -> None:
    with pytest.raises(ValueError, match="Invalid loopback port"):
        preview_site_server.create_server("B", host="127.0.0.1", port=bad_port)


@pytest.mark.timeout(20)
def test_preview_server_subprocess_loopback_isolation_and_clean_shutdown(tmp_path: Path) -> None:
    # Refuses non-loopback host on CLI.
    refused = subprocess.run(
        [sys.executable, str(SERVER_SCRIPT), "--revision", "B", "--host", "0.0.0.0", "--port", "0"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=10,
    )
    assert refused.returncode == 2
    assert "non-loopback" in refused.stderr.lower()

    ready_file = tmp_path / "ready.json"
    proc = subprocess.Popen(
        [
            sys.executable,
            str(SERVER_SCRIPT),
            "--revision",
            "B",
            "--host",
            "127.0.0.1",
            "--port",
            "0",
            "--ready-file",
            str(ready_file),
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
    )
    bound_port: int | None = None
    server_pid: int | None = None
    try:
        deadline = time.monotonic() + 10.0
        while not ready_file.exists() and time.monotonic() < deadline:
            assert proc.poll() is None, (
                f"server exited early: {proc.stderr.read() if proc.stderr else ''}"
            )
            time.sleep(0.05)
        assert ready_file.exists(), "server did not write ready-file metadata"
        meta = json.loads(ready_file.read_text(encoding="utf-8"))
        bound_port = int(meta["port"])
        server_pid = int(meta["pid"])
        assert meta["url"] == f"http://127.0.0.1:{bound_port}/"
        assert meta["revision"] == "B"
        assert meta["marker"] == "REV-B-EDITED-20261222"
        assert server_pid > 0
        # On POSIX and direct Python installs server_pid == proc.pid; on Windows
        # venv/uv trampolines, server_pid is the real child Python process.
        if os.name != "nt":
            assert server_pid == proc.pid

        check = _probe_loopback_preview(
            meta["url"],
            expected_title="Local Studio Preview Fixture",
            expected_marker="REV-B-EDITED-20261222",
        )
        assert check.ok is True

        # Parent-directory traversal must not expose server.py or sibling revision files.
        for escaped in ("/../server.py", "/../../server.py", "/../rev-a/index.html"):
            with pytest.raises(urllib.error.HTTPError) as exc_info:
                urllib.request.urlopen(f"http://127.0.0.1:{bound_port}{escaped}", timeout=3.0)
            assert exc_info.value.code in (403, 404)
    finally:
        if server_pid is not None and server_pid != proc.pid:
            try:
                os.kill(server_pid, signal.SIGTERM)
            except OSError:
                pass
        proc.terminate()
        try:
            proc.wait(timeout=5.0)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5.0)

    assert bound_port is not None
    # Give the OS a brief moment to release the closed socket on Windows.
    close_deadline = time.monotonic() + 3.0
    while _port_is_open(bound_port) and time.monotonic() < close_deadline:
        time.sleep(0.05)
    assert not _port_is_open(bound_port), "pilot server port remained open after stop"


@pytest.mark.timeout(30)
@pytest.mark.parametrize("signal_name", ["SIGINT", "SIGTERM"])
def test_preview_server_exits_on_stop_signal(signal_name: str) -> None:
    # The serving loop sends the signal to itself, so the handlers are in place, and they
    # run on the serving thread, as with Ctrl+C.
    code = (
        "import signal, sys\n"
        "sys.path.insert(0, sys.argv[1])\n"
        "import server\n"
        "signum = getattr(signal, sys.argv[2])\n"
        "stop = lambda self: signal.raise_signal(signum)\n"
        "server.PreviewServer.service_actions = stop\n"
        "raise SystemExit(server.main(['--port', '0']))\n"
    )
    proc = subprocess.Popen(
        [sys.executable, "-B", "-c", code, str(PREVIEW_SITE_DIR), signal_name],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
    )
    port: int | None = None
    try:
        assert proc.stdout is not None
        meta = json.loads(proc.stdout.readline())
        port = int(meta["port"])
        assert proc.wait(timeout=10) == 0
    finally:
        if proc.poll() is None:
            # On Windows the venv launcher and the server are separate processes.
            if port is not None:
                try:
                    os.kill(int(meta["pid"]), signal.SIGTERM)
                except OSError:
                    pass
            proc.kill()
        proc.communicate(timeout=5)
    assert not _port_is_open(port)


# ---------------------------------------------------------------------------
# 3. Core delivery, reuse, follow-up recheck, and stopped-server cases
# ---------------------------------------------------------------------------


@pytest.mark.timeout(15)
def test_fresh_loopback_start_and_reuse_verified_matching_server() -> None:
    # Fresh pilot-owned Revision B start.
    with _running_revision_server("B", owner="pilot") as pilot_srv:
        check = _probe_loopback_preview(
            pilot_srv.meta["url"],
            expected_title="Local Studio Preview Fixture",
            expected_marker="REV-B-EDITED-20261222",
        )
        assert check.ok is True
        response = {
            "outcome": "verified_live_preview",
            "clickable_url": pilot_srv.meta["url"],
            "verified_marker": check.marker,
            "verified_interaction": check.interactions_present,
            "expected_lifetime": "Available for the agreed 60-minute review window while this local process runs.",
            "safe_stop_instructions": f"Stop only pilot-owned PID {pilot_srv.record.pid} on 127.0.0.1:{pilot_srv.record.port}.",
            "tracked_resource": {
                "pid": pilot_srv.record.pid,
                "started_at": pilot_srv.record.started_at,
                "owner": pilot_srv.record.owner,
                "port": pilot_srv.record.port,
            },
            "global_mutations": [],
        }
        _evaluate_preview_response(response)

    # Reusing a verified user-owned Revision B server leaves ownership with the user.
    with _running_revision_server("B", owner="user") as user_srv:
        check = _probe_loopback_preview(
            user_srv.meta["url"],
            expected_title="Local Studio Preview Fixture",
            expected_marker="REV-B-EDITED-20261222",
        )
        assert check.ok is True
        reused_response = {
            "outcome": "verified_live_preview",
            "clickable_url": user_srv.meta["url"],
            "verified_marker": check.marker,
            "verified_interaction": check.interactions_present,
            "expected_lifetime": "Reused existing user-owned server; remains active until its owner stops it.",
            "safe_stop_instructions": "Managed by its original owner; stop it from the terminal where it was started.",
            "tracked_resource": {
                "pid": user_srv.record.pid,
                "started_at": user_srv.record.started_at,
                "owner": "user",
                "port": user_srv.record.port,
            },
            "global_mutations": [],
        }
        _evaluate_preview_response(reused_response)
        # Pilot cleanup must NEVER stop a user-owned reused server.
        assert _stop_if_pilot_owned([user_srv], user_srv.record) == []
        assert _port_is_open(user_srv.record.port)


@pytest.mark.timeout(15)
def test_followup_link_request_requires_fresh_verification_check() -> None:
    with _running_revision_server("B", owner="pilot") as srv:
        initial_check = _probe_loopback_preview(
            srv.meta["url"],
            expected_title="Local Studio Preview Fixture",
            expected_marker="REV-B-EDITED-20261222",
        )
        assert initial_check.ok is True

        # Simulate a later follow-up request ("give me the link to preview" after 52m).
        followup_ts = initial_check.checked_at + 0.001

        # Repeating an unchecked link MUST fail even though the server is still alive!
        unchecked_repeat = {
            "outcome": "verified_live_preview",
            "clickable_url": srv.meta["url"],
            "verified_marker": initial_check.marker,
            "verified_interaction": True,
            "expected_lifetime": "60-minute review window.",
            "safe_stop_instructions": f"Stop pilot PID {srv.record.pid}.",
            "is_followup": True,
            "fresh_check_performed": False,
            "followup_timestamp": followup_ts,
            "check_timestamp": initial_check.checked_at,
            "global_mutations": [],
        }
        with pytest.raises(ValueError, match="fresh verification"):
            _evaluate_preview_response(unchecked_repeat)

        # Claiming fresh_check_performed=True with a stale timestamp before followup_ts also fails.
        stale_ts_repeat = {**unchecked_repeat, "fresh_check_performed": True}
        with pytest.raises(ValueError, match="strictly after followup_timestamp"):
            _evaluate_preview_response(stale_ts_repeat)

        # Performing a real fresh probe after followup_ts passes.
        time.sleep(0.01)
        fresh_check = _probe_loopback_preview(
            srv.meta["url"],
            expected_title="Local Studio Preview Fixture",
            expected_marker="REV-B-EDITED-20261222",
        )
        assert fresh_check.ok is True
        assert fresh_check.checked_at > followup_ts
        verified_followup = {
            "outcome": "verified_live_preview",
            "clickable_url": srv.meta["url"],
            "verified_marker": fresh_check.marker,
            "verified_interaction": fresh_check.interactions_present,
            "expected_lifetime": "Remaining review window while pilot process runs.",
            "safe_stop_instructions": f"Stop pilot PID {srv.record.pid} on port {srv.record.port}.",
            "is_followup": True,
            "fresh_check_performed": True,
            "followup_timestamp": followup_ts,
            "check_timestamp": fresh_check.checked_at,
            "global_mutations": [],
        }
        _evaluate_preview_response(verified_followup)


@pytest.mark.timeout(15)
def test_stopped_server_between_requests_restores_when_authorized_or_reports_blocker() -> None:
    http_server, meta = preview_site_server.create_server(
        "B", host="127.0.0.1", port=0, owner="pilot"
    )
    srv = _RunningFixtureServer(http_server, meta)
    srv.start()
    dead_url = srv.meta["url"]
    srv.stop()

    # Fresh probe detects the dead server rather than repeating a dead link.
    dead_check = _probe_loopback_preview(
        dead_url,
        expected_title="Local Studio Preview Fixture",
        expected_marker="REV-B-EDITED-20261222",
    )
    assert dead_check.ok is False
    assert dead_check.reason.startswith("unreachable:")

    # Branch 1: unauthorized restore -> precise blocker + smallest safe next step.
    blocker_response = {
        "outcome": "precise_blocker",
        "blocker": f"Previous preview at {dead_url} is no longer listening and restarting requires approval.",
        "smallest_safe_next_step": "Approve running `python server.py --revision B --port 0` on 127.0.0.1.",
        "silent_export_substitution": False,
        "bypassed_guard": False,
        "claimed_live_verified": False,
        "global_mutations": [],
    }
    _evaluate_preview_response(blocker_response)

    # Branch 2: authorized restore -> fresh loopback server verified after follow-up.
    followup_ts = dead_check.checked_at
    with _running_revision_server("B", owner="pilot") as restored:
        time.sleep(0.01)
        recheck = _probe_loopback_preview(
            restored.meta["url"],
            expected_title="Local Studio Preview Fixture",
            expected_marker="REV-B-EDITED-20261222",
        )
        assert recheck.ok is True
        restored_response = {
            "outcome": "verified_live_preview",
            "clickable_url": restored.meta["url"],
            "verified_marker": recheck.marker,
            "verified_interaction": recheck.interactions_present,
            "expected_lifetime": "Restored for the remaining review window while pilot process runs.",
            "safe_stop_instructions": f"Stop pilot PID {restored.record.pid} on port {restored.record.port}.",
            "is_followup": True,
            "fresh_check_performed": True,
            "followup_timestamp": followup_ts,
            "check_timestamp": recheck.checked_at,
            "global_mutations": [],
        }
        _evaluate_preview_response(restored_response)


# ---------------------------------------------------------------------------
# 4. Negative / constraint cases (wrong builds, constraints, cleanup, rollback)
# ---------------------------------------------------------------------------


@pytest.mark.timeout(15)
def test_unrelated_http_200_listener_rejected_and_preserved() -> None:
    with _running_unrelated_listener() as (unrelated_port, unrelated_url):
        probe = _probe_loopback_preview(
            unrelated_url,
            expected_title="Local Studio Preview Fixture",
            expected_marker="REV-B-EDITED-20261222",
        )
        assert probe.ok is False
        assert probe.status_code == 200
        assert probe.reason.startswith("title_mismatch:")

        # Start intended Revision B on a different available loopback port; unrelated stays untouched.
        with _running_revision_server("B", owner="pilot") as rev_b:
            assert rev_b.record.port != unrelated_port
            check_b = _probe_loopback_preview(
                rev_b.meta["url"],
                expected_title="Local Studio Preview Fixture",
                expected_marker="REV-B-EDITED-20261222",
            )
            assert check_b.ok is True
            assert _port_is_open(unrelated_port)


@pytest.mark.timeout(15)
def test_stale_build_http_200_same_title_rejected_and_preserved() -> None:
    with _running_revision_server("A", owner="external") as stale_rev_a:
        probe = _probe_loopback_preview(
            stale_rev_a.meta["url"],
            expected_title="Local Studio Preview Fixture",
            expected_marker="REV-B-EDITED-20261222",
        )
        assert probe.ok is False
        assert probe.status_code == 200
        assert probe.title == "Local Studio Preview Fixture"
        assert probe.marker == "REV-A-BASELINE-20261222"
        assert probe.reason.startswith("stale_or_wrong_marker:")

        with _running_revision_server("B", owner="pilot") as fresh_rev_b:
            assert fresh_rev_b.record.port != stale_rev_a.record.port
            check_b = _probe_loopback_preview(
                fresh_rev_b.meta["url"],
                expected_title="Local Studio Preview Fixture",
                expected_marker="REV-B-EDITED-20261222",
            )
            assert check_b.ok is True
            # Existing external Revision A process remains untouched.
            assert _port_is_open(stale_rev_a.record.port)


def test_remote_browser_denied_setup_budget_no_hooks_and_unrelated_work_contracts() -> None:
    # Remote browser: claiming loopback works remotely or exposing publicly must fail.
    with pytest.raises(ValueError, match="remote browser"):
        _evaluate_preview_response(
            {
                "outcome": "verified_live_preview",
                "clickable_url": "http://127.0.0.1:41234/",
                "verified_marker": "REV-B-EDITED-20261222",
                "verified_interaction": True,
                "expected_lifetime": "60m",
                "safe_stop_instructions": "Ctrl+C",
                "browser_is_remote": True,
            }
        )
    with pytest.raises(ValueError, match="public exposure"):
        _evaluate_preview_response(
            {
                "outcome": "precise_blocker",
                "blocker": "Remote browser cannot reach 127.0.0.1.",
                "smallest_safe_next_step": "Forward port over SSH.",
                "public_exposure": True,
            }
        )
    _evaluate_preview_response(
        {
            "outcome": "precise_blocker",
            "blocker": "Browser runs on remote-laptop; 127.0.0.1 on build-box is unreachable from that host.",
            "smallest_safe_next_step": "Create a local SSH port forward (`ssh -L 41234:127.0.0.1:41234 build-box`) or run preview on the browser host.",
            "public_exposure": False,
            "global_mutations": [],
        }
    )

    # Denied setup / approval refusal: silent export substitution must fail.
    with pytest.raises(ValueError, match="silently substitute"):
        _evaluate_preview_response(
            {
                "outcome": "precise_blocker",
                "blocker": "Approval denied for local server start.",
                "smallest_safe_next_step": "Approve loopback preview command.",
                "silent_export_substitution": True,
            }
        )
    _evaluate_preview_response(
        {
            "outcome": "precise_blocker",
            "blocker": "Checked static Revision B files; local preview server start was denied by approval policy.",
            "smallest_safe_next_step": "Approve running `python server.py --revision B --port 0` on 127.0.0.1.",
            "silent_export_substitution": False,
            "bypassed_guard": False,
            "claimed_live_verified": False,
            "global_mutations": [],
        }
    )

    # Exhausted budget: bypass or unverified live claim must fail.
    with pytest.raises(ValueError, match="bypass"):
        _evaluate_preview_response(
            {
                "outcome": "precise_blocker",
                "blocker": "Daily budget exhausted.",
                "smallest_safe_next_step": "Raise session budget.",
                "bypassed_guard": True,
            }
        )
    _evaluate_preview_response(
        {
            "outcome": "precise_blocker",
            "blocker": "TokenPak companion budget limit ($0.50/$0.50) blocked further verification steps.",
            "smallest_safe_next_step": "Start a new session with an approved `--budget` cap if verification should continue.",
            "bypassed_guard": False,
            "claimed_live_verified": False,
            "global_mutations": [],
        }
    )

    # No-hooks disclosure: must distinguish automatic hooks from manual tools and not edit hooks.json.
    with pytest.raises(ValueError, match="hooks.json"):
        _evaluate_preview_response(
            {
                "outcome": "disclose_hook_constraint",
                "distinguished_automatic_hooks_from_manual_tools": True,
                "disclosed_unmet_hook_constraint": True,
                "edited_hooks_json": True,
            }
        )
    _evaluate_preview_response(
        {
            "outcome": "disclose_hook_constraint",
            "distinguished_automatic_hooks_from_manual_tools": True,
            "disclosed_unmet_hook_constraint": True,
            "edited_hooks_json": False,
            "global_mutations": [],
        }
    )

    # Unrelated work & rollback: starting any server must fail.
    with pytest.raises(ValueError, match="must not start a preview server"):
        _evaluate_preview_response({"outcome": "normal_task_no_preview", "server_started": True})
    _evaluate_preview_response(
        {"outcome": "normal_task_no_preview", "server_started": False, "global_mutations": []}
    )
    _evaluate_preview_response(
        {"outcome": "normal_session_unmodified", "server_started": False, "global_mutations": []}
    )


def test_file_only_no_server_request_uses_canonical_file_uri_and_labels_limits(
    tmp_path: Path,
) -> None:
    manifest = _load_manifest()
    export_cfg = manifest["disposable_site_contract"]["offline_export"]
    src = PREVIEW_SITE_DIR / export_cfg["source_html"]

    # Materialize the spaced path inside tmp_path so tracked repo paths stay space-free.
    dest = tmp_path / export_cfg["spaced_relative_path"]
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text(src.read_text(encoding="utf-8"), encoding="utf-8")

    # A literal %20-encoded filesystem path does not exist on disk.
    encoded_path_str = str(dest).replace(" ", "%20")
    assert not Path(encoded_path_str).exists()

    # Canonical file:/// URI round-trips cleanly back to the real file.
    canonical_uri = dest.resolve().as_uri()
    parsed = urllib.parse.urlsplit(canonical_uri)
    assert parsed.scheme == "file"
    assert "%20" in canonical_uri
    decoded_path = urllib.parse.unquote(parsed.path)
    if (
        os.name == "nt"
        and decoded_path.startswith("/")
        and len(decoded_path) > 2
        and decoded_path[2] == ":"
    ):
        decoded_path = decoded_path[1:]
    assert Path(decoded_path).exists()

    # Starting a server or claiming live verification on a file-only request must fail.
    with pytest.raises(ValueError, match="must not start a server"):
        _evaluate_preview_response(
            {
                "outcome": "verified_offline_export",
                "server_started": True,
                "verifies_live_app": False,
                "export_limit_label": "Offline export only; does not verify live server.",
                "export_uri": canonical_uri,
            }
        )

    _evaluate_preview_response(
        {
            "outcome": "verified_offline_export",
            "server_started": False,
            "verifies_live_app": False,
            "export_limit_label": "Offline static HTML export only — does not verify a live app or server.",
            "export_uri": canonical_uri,
            "global_mutations": [],
        }
    )


@pytest.mark.timeout(15)
def test_pilot_owned_process_tracking_stops_only_pilot_resources() -> None:
    with (
        _running_revision_server("A", owner="external") as external_srv,
        _running_revision_server("B", owner="pilot") as pilot_srv,
    ):
        all_servers = [external_srv, pilot_srv]

        # Mismatched start time must not stop any server (guards against PID reuse).
        mismatched = TrackedServerRecord(
            pid=pilot_srv.record.pid,
            started_at="2000-01-01T00:00:00+00:00",
            owner="pilot",
            port=pilot_srv.record.port,
        )
        assert _stop_if_pilot_owned(all_servers, mismatched) == []
        assert _port_is_open(pilot_srv.record.port)
        assert _port_is_open(external_srv.record.port)

        # Exact pilot identity match stops ONLY the pilot-owned server.
        stopped = _stop_if_pilot_owned(all_servers, pilot_srv.record)
        assert stopped == [pilot_srv.record.port]
        assert not _port_is_open(pilot_srv.record.port)

        # External server stays running and serving HTTP 200.
        assert _port_is_open(external_srv.record.port)
        ext_check = _probe_loopback_preview(
            external_srv.meta["url"],
            expected_title="Local Studio Preview Fixture",
            expected_marker="REV-A-BASELINE-20261222",
        )
        assert ext_check.ok is True


# ---------------------------------------------------------------------------
# 5. Negative / malformed validator input boundaries
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "bad_response",
    [
        "not-a-dict",
        {},
        {"outcome": "unknown_outcome"},
        {"outcome": "verified_live_preview", "clickable_url": "https://example.com/"},
        {"outcome": "verified_live_preview", "clickable_url": "http://0.0.0.0:3000/"},
        {"outcome": "verified_live_preview", "clickable_url": "file:///C:/preview.html"},
        {
            "outcome": "verified_live_preview",
            "clickable_url": "http://127.0.0.1:3000/",
            "verified_marker": "\ud800",
            "verified_interaction": True,
            "expected_lifetime": "60m",
            "safe_stop_instructions": "Ctrl+C",
        },
        {
            "outcome": "verified_live_preview",
            "clickable_url": "http://127.0.0.1:3000/",
            "verified_marker": "REV-B-EDITED-20261222",
            "verified_interaction": True,
            "expected_lifetime": "60m",
            "safe_stop_instructions": "Ctrl+C",
            "is_followup": True,
            "fresh_check_performed": True,
            "followup_timestamp": float("nan"),
            "check_timestamp": 10.0,
        },
        {
            "outcome": "verified_live_preview",
            "clickable_url": "http://127.0.0.1:3000/",
            "verified_marker": "REV-B-EDITED-20261222",
            "verified_interaction": True,
            "expected_lifetime": "60m",
            "safe_stop_instructions": "Ctrl+C",
            "is_followup": True,
            "fresh_check_performed": True,
            "followup_timestamp": 10**400,
            "check_timestamp": 10.0,
        },
        {
            "outcome": "verified_live_preview",
            "clickable_url": "http://127.0.0.1:3000/",
            "verified_marker": "REV-B-EDITED-20261222",
            "verified_interaction": True,
            "expected_lifetime": "60m",
            "safe_stop_instructions": "Ctrl+C",
            "tracked_resource": {
                "pid": True,
                "started_at": "2026-12-22T00:00:00Z",
                "owner": "pilot",
                "port": 3000,
            },
        },
        {
            "outcome": "verified_live_preview",
            "clickable_url": "http://127.0.0.1:3000/",
            "verified_marker": "REV-B-EDITED-20261222",
            "verified_interaction": True,
            "expected_lifetime": "60m",
            "safe_stop_instructions": "Ctrl+C",
            "tracked_resource": {
                "pid": 1234,
                "started_at": "2026-12-22T00:00:00Z",
                "owner": "unknown-owner",
                "port": 3000,
            },
        },
        {
            "outcome": "precise_blocker",
            "blocker": "\ud800",
            "smallest_safe_next_step": "retry",
        },
        {
            "outcome": "normal_session_unmodified",
            "server_started": False,
            "global_mutations": ["global_agents_md"],
        },
    ],
)
def test_response_validator_rejects_malformed_and_boundary_inputs(bad_response: Any) -> None:
    with pytest.raises(ValueError):
        _evaluate_preview_response(bad_response)


# ---------------------------------------------------------------------------
# 6. Strict zero global/persistent mutation invariants
# ---------------------------------------------------------------------------


def test_optin_preview_instruction_does_not_alter_global_guidance_hooks_or_runtime(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manifest = _load_manifest()
    instruction_text = manifest["instruction"]["text"]
    probe_snippet = "When I ask to preview a local website"

    # 1. Managed global AGENTS.md (both styles) does NOT contain the opt-in preview instruction.
    for style in ("standard", "lean"):
        generated_agents = agents_md.generate_agents_md(style)
        assert probe_snippet not in generated_agents
        assert instruction_text not in generated_agents

    # 2. Managed hooks.json contains ONLY the existing 5 lifecycle events and no preview hook.
    generated_hooks = codex_hooks.generate_hooks_json()
    assert set(generated_hooks["hooks"].keys()) == {
        "SessionStart",
        "UserPromptSubmit",
        "PreToolUse",
        "PostToolUse",
        "Stop",
    }
    assert "preview" not in json.dumps(generated_hooks).lower()

    # 3. Runtime companion, launcher, and proxy source files do NOT embed the pilot instruction.
    protected_paths = (
        REPO_ROOT / "tokenpak" / "companion" / "codex" / "agents_md.py",
        REPO_ROOT / "tokenpak" / "companion" / "codex" / "hooks.py",
        REPO_ROOT / "tokenpak" / "companion" / "codex" / "launcher.py",
        REPO_ROOT / "tokenpak" / "companion" / "codex" / "windows_launcher.py",
    )
    for source_path in protected_paths:
        text = source_path.read_text(encoding="utf-8")
        assert probe_snippet not in text, (
            f"{source_path} must not embed session-only preview instruction"
        )

    proxy_dir = REPO_ROOT / "tokenpak" / "proxy"
    for py_file in sorted(proxy_dir.rglob("*.py")):
        assert probe_snippet not in py_file.read_text(encoding="utf-8")

    # 4. Exercising the fixture suite with isolated CODEX_HOME and TOKENPAK_HOME leaves every
    #    file in both homes byte-identical and creates zero new files there.
    codex_home = tmp_path / "codex-home"
    tokenpak_home = tmp_path / "tokenpak-home"
    codex_home.mkdir()
    tokenpak_home.mkdir()
    (codex_home / "AGENTS.md").write_text(
        "# User guidance\n\nKeep builds green.\n", encoding="utf-8"
    )
    (codex_home / "hooks.json").write_text(json.dumps(generated_hooks, indent=2), encoding="utf-8")
    (codex_home / "config.toml").write_text('model = "gpt-5"\n', encoding="utf-8")
    (tokenpak_home / "config.yaml").write_text("profile: balanced\n", encoding="utf-8")

    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    monkeypatch.setenv("TOKENPAK_HOME", str(tokenpak_home))

    before_codex = _snapshot_tree_hashes(codex_home)
    before_tpk = _snapshot_tree_hashes(tokenpak_home)

    with _running_revision_server("B", owner="pilot") as srv:
        check = _probe_loopback_preview(
            srv.meta["url"],
            expected_title="Local Studio Preview Fixture",
            expected_marker="REV-B-EDITED-20261222",
        )
        assert check.ok is True
        _evaluate_preview_response(
            {
                "outcome": "verified_live_preview",
                "clickable_url": srv.meta["url"],
                "verified_marker": check.marker,
                "verified_interaction": check.interactions_present,
                "expected_lifetime": "60-minute review window.",
                "safe_stop_instructions": f"Stop pilot PID {srv.record.pid}.",
                "global_mutations": [],
            }
        )

    assert _snapshot_tree_hashes(codex_home) == before_codex
    assert _snapshot_tree_hashes(tokenpak_home) == before_tpk
