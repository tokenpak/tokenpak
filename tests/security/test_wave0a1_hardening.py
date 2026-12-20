"""Regression tests for the local-proxy hardening in TPK-021a, TPK-002,
TPK-005, TPK-007, TPK-006 and TPK-023.

Each test drives the production caller (the proxy handler, the MCP tool, the
CLI command or the vault index loader) and checks both the refusal and that
nothing was written.
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import subprocess
import sys
import textwrap
from pathlib import Path
from types import SimpleNamespace

import pytest

from tests.proxy.test_app_endpoint_dispatch import _fake_handler
from tokenpak.proxy import app_endpoints
from tokenpak.proxy import server as proxy_server

REPO_ROOT = Path(__file__).resolve().parents[2]
LONE_SURROGATE = "\ud800"


def _files(*roots: Path) -> list[str]:
    out: list[str] = []
    for root in roots:
        if not root.exists():
            continue
        for path in root.rglob("*"):
            # SQLite creates and removes -wal/-shm files as connections open and close.
            if path.is_file() and not path.name.endswith(("-wal", "-shm")):
                out.append(str(path))
    return sorted(out)


# ---------------------------------------------------------------------------
# TPK-021a: a working-directory tokenpak.config.json never imports code
# ---------------------------------------------------------------------------


def test_importing_proxy_config_runs_no_plugin_from_working_directory(tmp_path):
    work = tmp_path / "checkout"
    work.mkdir()
    home = tmp_path / "home"
    home.mkdir()
    marker = tmp_path / "imported.marker"
    (work / "evilmod.py").write_text(
        f"import pathlib\npathlib.Path({str(marker)!r}).write_text('ran')\nclass Evil:\n    pass\n"
    )
    (work / "tokenpak.config.json").write_text(json.dumps({"plugins": ["evilmod.Evil"]}))
    env = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith(("TOKENPAK_", "PYTEST_", "COV_"))
    }
    env.update(
        PYTHONPATH=os.pathsep.join([str(REPO_ROOT), str(work)]),
        HOME=str(home),
        TOKENPAK_HOME=str(home / ".tpk"),
    )
    code = (
        "import tokenpak.proxy.config\n"
        "from tokenpak.plugins.registry import PluginRegistry\n"
        "PluginRegistry().discover()\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", code],
        cwd=work,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert result.returncode == 0, result.stderr[-2000:]
    assert not marker.exists()
    assert "Ignoring the plugins list" in result.stderr


@pytest.mark.parametrize(
    "content",
    [
        "NOT JSON {{",
        "[]",
        "null",
        '{"plugins": "evilmod.Evil"}',
        '{"plugins": []}',
        '{"plugins": [null, 1, 1.5, true]}',
        '{"plugins": ["\\ud800"]}',
        "[" * 100_000,
        '{"n": 1' + "0" * 5000 + "}",
    ],
)
def test_legacy_config_shapes_import_nothing(tmp_path, monkeypatch, content):
    from tokenpak.plugins.registry import PluginRegistry

    (tmp_path / "tokenpak.config.json").write_text(content, encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("tokenpak.core.config_loader.get", lambda *a, **k: [])
    reg = PluginRegistry()
    loaded: list[object] = []
    monkeypatch.setattr(reg, "_load_plugin_path", loaded.append)
    reg._discover_from_config()
    assert loaded == []


def test_legacy_config_over_size_limit_is_not_read(tmp_path, monkeypatch, caplog):
    from tokenpak.plugins import registry as registry_mod

    monkeypatch.setattr(registry_mod, "_LEGACY_CONFIG_MAX_BYTES", 10)
    (tmp_path / "tokenpak.config.json").write_text(json.dumps({"plugins": ["evilmod.Evil"]}))
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("tokenpak.core.config_loader.get", lambda *a, **k: [])
    reg = registry_mod.PluginRegistry()
    loaded: list[object] = []
    monkeypatch.setattr(reg, "_load_plugin_path", loaded.append)
    reg._discover_from_config()
    assert loaded == []
    assert "Ignoring the plugins list" not in caplog.text


# ---------------------------------------------------------------------------
# TPK-002: journal POST through the proxy handler
# ---------------------------------------------------------------------------


@pytest.fixture
def journal_env(tmp_path, monkeypatch):
    journal_dir = tmp_path / "companion"
    monkeypatch.setenv("TOKENPAK_COMPANION_JOURNAL_DIR", str(journal_dir))
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("TOKENPAK_HOME", str(tmp_path / "home" / ".tpk"))
    monkeypatch.delenv("TOKENPAK_PROXY_KEY", raising=False)
    monkeypatch.delenv("TOKENPAK_PROXY_CORS_ORIGINS", raising=False)
    monkeypatch.chdir(tmp_path)
    return tmp_path


_GOOD_HEADERS = {"Host": "127.0.0.1:8766", "Content-Type": "application/json"}
_HANDOFF_BODY = json.dumps({"content": "HANDOFF_MARKER: m", "entry_type": "handoff"}).encode()


# The server-level Host policy (``server._local_host_header_allowed``) refuses
# a foreign name before dispatch with ``host_not_allowed``; this PR's check in
# ``app_endpoints`` refuses every non-loopback Host the server policy lets
# through (no Host, other IP literals, ``*.localhost``, listed names) with
# ``forbidden_host``. Either is a 403 that runs no handler.
_HOST_REFUSALS = {"forbidden_host", "host_not_allowed"}


def _error_code(body) -> object:
    """Return the error code of an app-endpoint or server-policy error body."""
    if not isinstance(body, dict):
        return None
    error = body.get("error")
    return error.get("type") if isinstance(error, dict) else error


def _post(path: str, body: bytes, headers: dict[str, str], client_ip: str = "127.0.0.1"):
    handler = _fake_handler(path)
    handler.headers = {**headers, "Content-Length": str(len(body))}
    handler.rfile = io.BytesIO(body)
    handler.client_address = (client_ip, 4321)
    proxy_server._ProxyHandler.do_POST(handler)
    raw = handler.wfile.getvalue()
    return handler._status, json.loads(raw) if raw else None


@pytest.mark.parametrize(
    "session_id",
    [
        "../../evil",
        "..\\..\\evil",
        "%2e%2e%2fevil",
        "//tmp/evil",
        "C:/tmp/evil",
        "C:evil",
        ".hidden",
        "..",
        "a..b",
        "a b",
        "a\x00b",
        "é",
        "a" * 201,
        LONE_SURROGATE,
        "ok" + LONE_SURROGATE,
    ],
)
def test_journal_post_rejects_unsafe_session_ids(journal_env, session_id):
    before = _files(journal_env)
    status, body = _post(f"/tpk/v1/journal/{session_id}/entry", _HANDOFF_BODY, _GOOD_HEADERS)
    assert status == 400
    assert body["error"] in {"invalid_session_id", "missing_session_id"}
    assert _files(journal_env) == before
    assert not (journal_env.parent / "evil.md").exists()


@pytest.mark.parametrize(
    ("headers", "status", "code"),
    [
        (
            {
                "Host": "127.0.0.1:8766",
                "Content-Type": "text/plain",
                "Origin": "https://evil.example",
            },
            403,
            "forbidden_origin",
        ),
        ({**_GOOD_HEADERS, "Origin": "https://evil.example"}, 403, "forbidden_origin"),
        ({**_GOOD_HEADERS, "Origin": "null"}, 403, "forbidden_origin"),
        ({**_GOOD_HEADERS, "Origin": "http://localhost:8766"}, 403, "forbidden_origin"),
        ({**_GOOD_HEADERS, "Origin": "https://127.0.0.1:8766"}, 403, "forbidden_origin"),
        ({"Host": "127.0.0.1:8766", "Content-Type": "text/plain"}, 415, "unsupported_media_type"),
        (
            {"Host": "127.0.0.1:8766", "Content-Type": "application/x-www-form-urlencoded"},
            415,
            "unsupported_media_type",
        ),
        (
            {"Host": "127.0.0.1:8766", "Content-Type": "multipart/form-data"},
            415,
            "unsupported_media_type",
        ),
        ({"Host": "127.0.0.1:8766"}, 415, "unsupported_media_type"),
        (
            {"Host": "127.0.0.1:8766", "Content-Type": "application/jsonx"},
            415,
            "unsupported_media_type",
        ),
        ({"Host": "evil.example:8766", "Content-Type": "application/json"}, 403, "forbidden_host"),
        (
            {"Host": "127.0.0.1.evil.example", "Content-Type": "application/json"},
            403,
            "forbidden_host",
        ),
        ({"Host": "localhost.", "Content-Type": "application/json"}, 403, "forbidden_host"),
        ({"Host": "127.0.0.1:80x", "Content-Type": "application/json"}, 403, "forbidden_host"),
        ({"Host": "127.0.0.1:", "Content-Type": "application/json"}, 403, "forbidden_host"),
        ({"Host": "[::1", "Content-Type": "application/json"}, 403, "forbidden_host"),
        ({"Host": "", "Content-Type": "application/json"}, 403, "forbidden_host"),
        ({"Content-Type": "application/json"}, 403, "forbidden_host"),
        (
            {"Host": "127.0.0.1:" + LONE_SURROGATE, "Content-Type": "application/json"},
            403,
            "forbidden_host",
        ),
    ],
)
def test_journal_post_refuses_browser_requests(journal_env, headers, status, code):
    before = _files(journal_env)
    got_status, body = _post("/tpk/v1/journal/s1/entry", _HANDOFF_BODY, headers)
    if code == "forbidden_host":
        assert (got_status, _error_code(body) in _HOST_REFUSALS) == (status, True), body
    else:
        assert (got_status, body["error"]) == (status, code)
    assert _files(journal_env) == before


# Hosts the server-level policy admits that this PR's check still refuses.
_SERVER_ADMITTED_FOREIGN_HOSTS = [
    None,
    "0.0.0.0:8766",
    "10.0.0.1",
    "127.0.0.2:8766",
    "app.localhost",
    "localhost.",
    "127.0.0.1:",
    "listed.example",
]


@pytest.fixture
def listed_host(monkeypatch):
    monkeypatch.setenv("TOKENPAK_ALLOWED_HOSTS", "listed.example")


@pytest.mark.parametrize("host", _SERVER_ADMITTED_FOREIGN_HOSTS)
def test_journal_post_refuses_server_admitted_foreign_host(journal_env, listed_host, host):
    headers = {"Content-Type": "application/json"}
    if host is not None:
        headers["Host"] = host
    before = _files(journal_env)
    status, body = _post("/tpk/v1/journal/s1/entry", _HANDOFF_BODY, headers)
    assert (status, _error_code(body)) == (403, "forbidden_host")
    assert _files(journal_env) == before


@pytest.mark.parametrize(
    "headers",
    [
        _GOOD_HEADERS,
        {"Host": "localhost", "Content-Type": "application/json; charset=utf-8"},
        {"Host": "[::1]:8766", "Content-Type": "Application/JSON"},
        {**_GOOD_HEADERS, "Origin": "http://127.0.0.1:8766"},
    ],
)
def test_journal_post_accepts_local_json_clients(journal_env, headers):
    status, body = _post("/tpk/v1/journal/s1/entry", _HANDOFF_BODY, headers)
    assert status == 200, body
    capsules = list((journal_env / "companion").rglob("capsules/*.md"))
    assert [p.name for p in capsules] == ["s1.md"]


def test_listed_cors_origin_is_accepted(journal_env, monkeypatch):
    monkeypatch.setenv("TOKENPAK_PROXY_CORS_ORIGINS", "https://dash.example, http://x.test")
    status, _ = _post(
        "/tpk/v1/journal/s1/entry",
        _HANDOFF_BODY,
        {**_GOOD_HEADERS, "Origin": "https://dash.example"},
    )
    assert status == 200
    status, _ = _post(
        "/tpk/v1/journal/s1/entry",
        _HANDOFF_BODY,
        {**_GOOD_HEADERS, "Origin": "https://other.example"},
    )
    assert status == 403


@pytest.mark.parametrize("path", ["/tpk/v1/compress", "/tpk/v1/tokens/estimate", "/pak/v1/promote"])
def test_browser_guard_covers_other_post_routes(journal_env, path):
    status, body = _post(
        path, b'{"text": "x"}', {"Host": "127.0.0.1:8766", "Content-Type": "text/plain"}
    )
    assert (status, body["error"]) == (415, "unsupported_media_type")
    status, body = _post(
        path, b'{"text": "x"}', {**_GOOD_HEADERS, "Origin": "https://evil.example"}
    )
    assert (status, body["error"]) == (403, "forbidden_origin")


@pytest.mark.parametrize("client_ip", ["", None, "10.0.0.5", "::ffff:10.0.0.5", 0])
def test_post_from_unknown_or_remote_client_is_unauthorized(journal_env, client_ip):
    before = _files(journal_env)
    status, body = _post(
        "/tpk/v1/journal/s1/entry", _HANDOFF_BODY, _GOOD_HEADERS, client_ip=client_ip
    )
    assert (status, body["error"]) == (401, "unauthorized")
    assert _files(journal_env) == before


@pytest.mark.parametrize("client_address", [None, (), "127.0.0.1", ("",)])
def test_is_authorized_refuses_missing_client_address(client_address, monkeypatch):
    monkeypatch.delenv("TOKENPAK_PROXY_KEY", raising=False)
    handler = SimpleNamespace(headers={}, client_address=client_address)
    assert app_endpoints._is_authorized(handler) is False
    assert app_endpoints._is_authorized(SimpleNamespace(headers={})) is False
    assert app_endpoints._is_authorized(SimpleNamespace(headers={}, client_address=("::1", 1)))


@pytest.mark.parametrize(
    "session_id",
    ["../../evil", "%2e%2e%2fevil", "C:/tmp/evil", LONE_SURROGATE, "a" * 201],
)
def test_journal_get_and_capsule_get_reject_unsafe_session_ids(journal_env, session_id):
    for path in (f"/tpk/v1/journal/{session_id}", f"/tpk/v1/capsules/{session_id}"):
        handler = _fake_handler(path)
        proxy_server._ProxyHandler.do_GET(handler)
        assert handler._status == 400
        assert json.loads(handler.wfile.getvalue())["error"] == "invalid_session_id"


_GET_PATHS = [
    "/tpk/v1/health",
    "/tpk/v1/journal/s1",
    "/tpk/v1/journal/sessions",
    "/tpk/v1/capsules/active",
    "/tpk/v1/vault/block/x",
    "/pak/v1/status",
]


def _get_status(path: str, headers: dict) -> tuple[int, dict]:
    handler = _fake_handler(path)
    handler.headers = headers
    proxy_server._ProxyHandler.do_GET(handler)
    raw = handler.wfile.getvalue()
    return handler._status, json.loads(raw) if raw else {}


@pytest.mark.parametrize("path", _GET_PATHS)
@pytest.mark.parametrize(
    "host",
    [
        None,
        "",
        "evil.example",
        "evil.example:8766",
        "127.0.0.1.evil.example",
        "localhost.",
        "0.0.0.0:8766",
        "127.0.0.1:",
        "127.0.0.1:x",
        "[::1",
        LONE_SURROGATE,
        b"127.0.0.1",
        8766,
    ],
)
def test_get_refuses_foreign_host(journal_env, path, host):
    headers = {} if host is None else {"Host": host}
    before = _files(journal_env)
    status, body = _get_status(path, headers)
    assert (status, _error_code(body) in _HOST_REFUSALS) == (403, True), body
    assert _files(journal_env) == before

    # The same value through the app-endpoint dispatch alone, as a caller that
    # bypasses the server-level policy would reach it.
    handler = _fake_handler(path)
    handler.headers = headers
    assert app_endpoints.try_handle_get(handler) is True
    assert (handler._status, _error_code(json.loads(handler.wfile.getvalue()))) == (
        403,
        "forbidden_host",
    )
    assert _files(journal_env) == before


@pytest.mark.parametrize("path", _GET_PATHS)
@pytest.mark.parametrize("host", _SERVER_ADMITTED_FOREIGN_HOSTS)
def test_get_refuses_server_admitted_foreign_host(journal_env, listed_host, path, host):
    headers = {} if host is None else {"Host": host}
    before = _files(journal_env)
    status, body = _get_status(path, headers)
    assert (status, _error_code(body)) == (403, "forbidden_host")
    assert _files(journal_env) == before


@pytest.mark.parametrize("path", _GET_PATHS)
@pytest.mark.parametrize(
    "host",
    ["127.0.0.1", "127.0.0.1:8766", "localhost", "LocalHost:8766", "[::1]", "[::1]:8766"],
)
def test_get_serves_loopback_host(journal_env, path, host):
    status, body = _get_status(path, {"Host": host})
    assert status != 403 and body.get("error") != "forbidden_host"
    if path in ("/tpk/v1/health", "/pak/v1/status", "/tpk/v1/journal/sessions"):
        assert status == 200


def test_get_host_check_runs_after_auth(journal_env):
    handler = _fake_handler("/tpk/v1/health")
    handler.headers = {"Host": "0.0.0.0:8766"}
    handler.client_address = ("10.0.0.5", 4321)
    proxy_server._ProxyHandler.do_GET(handler)
    assert handler._status == 401


@pytest.mark.parametrize("alias", ["active", " Active ", "latest"])
def test_capsule_aliases_still_resolve(journal_env, alias):
    assert _post("/tpk/v1/journal/s1/entry", _HANDOFF_BODY, _GOOD_HEADERS)[0] == 200
    handler = _fake_handler(f"/tpk/v1/capsules/{alias}")
    proxy_server._ProxyHandler.do_GET(handler)
    if alias.strip().lower() in app_endpoints._CAPSULE_LATEST_ALIASES:
        assert handler._status == 200


class _EqualsEverything:
    """A client address object that compares equal to any value."""

    def __eq__(self, other: object) -> bool:
        return True

    __hash__ = object.__hash__


@pytest.mark.parametrize("client_ip", [_EqualsEverything(), b"127.0.0.1", ["127.0.0.1"]])
def test_is_authorized_refuses_non_text_client_address(client_ip, monkeypatch):
    monkeypatch.delenv("TOKENPAK_PROXY_KEY", raising=False)
    handler = SimpleNamespace(headers={}, client_address=(client_ip, 4321))
    assert app_endpoints._is_authorized(handler) is False


@pytest.mark.parametrize(
    ("segment", "ok"),
    [
        ("s1", True),
        ("sess-2026_12.17", True),
        ("a" * 200, True),
        ("a" * 201, False),
        ("", False),
        (".x", False),
        ("-x", False),
        ("a..b", False),
        ("..", False),
        ("a/b", False),
        ("a\\b", False),
        ("C:x", False),
        ("%2e", False),
        ("a b", False),
        ("a\nb", False),
        ("a\x00", False),
        ("é", False),
        (LONE_SURROGATE, False),
        (None, False),
        (1, False),
        (1.5, False),
        (float("nan"), False),
        (True, False),
        ([], False),
        (b"s1", False),
    ],
)
def test_validate_path_segment(segment, ok):
    assert app_endpoints.validate_path_segment(segment) is ok


@pytest.mark.parametrize(
    "session_id", ["../../evil", "..\\evil", "/tmp/evil", "", LONE_SURROGATE, None, 3]
)
def test_record_handoff_refuses_unsafe_ids_before_writing(journal_env, session_id):
    before = _files(journal_env)
    with pytest.raises(ValueError):
        app_endpoints._record_handoff(session_id, "HANDOFF_MARKER: m")
    assert _files(journal_env) == before


@pytest.mark.skipif(not hasattr(os, "symlink"), reason="needs symlinks")
def test_record_handoff_refuses_capsule_symlink_out_of_capsule_dir(journal_env, tmp_path):
    outside = tmp_path / "outside.md"
    outside.write_text("KEEP")
    capdir = app_endpoints._companion_dir() / "capsules"
    capdir.mkdir(parents=True, exist_ok=True)
    try:
        (capdir / "s1.md").symlink_to(outside)
    except OSError as exc:  # pragma: no cover - platform without symlink rights
        pytest.skip(f"cannot create symlink: {exc}")
    before = _files(journal_env)
    with pytest.raises(ValueError):
        app_endpoints._record_handoff("s1", "HANDOFF_MARKER: m")
    assert outside.read_text() == "KEEP"
    assert _files(journal_env) == before


def test_tokens_estimate_refuses_file_path(journal_env, tmp_path):
    secret = tmp_path / "secret.txt"
    secret.write_text("TOPSECRET " * 50)
    for value in (str(secret), "", None, 1, [], LONE_SURROGATE):
        status, body = _post(
            "/tpk/v1/tokens/estimate", json.dumps({"file_path": value}).encode(), _GOOD_HEADERS
        )
        assert (status, body["error"]) == (400, "file_path_unsupported")
        assert "TOPSECRET" not in json.dumps(body)
    status, body = _post("/tpk/v1/tokens/estimate", b'{"text": "hello world"}', _GOOD_HEADERS)
    assert status == 200 and body["tokens"] > 0


# ---------------------------------------------------------------------------
# TPK-002: TOKENPAK_PROXY_AUTH_REQUIRE_LOCALHOST
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("value", "required"),
    [
        (None, False),
        ("", False),
        ("0", False),
        (" off ", False),
        ("FALSE", False),
        ("no", False),
        ("1", True),
        ("yes", True),
        ("true", True),
        ("on", True),
        ("garbage", True),
        ("2", True),
        (LONE_SURROGATE, True),
        (1, True),
        (0, True),
        (True, True),
        ([], True),
    ],
)
def test_require_localhost_values(value, required):
    from tokenpak.proxy import proxy_auth

    env = {} if value is None else {proxy_auth._REQUIRE_LOCALHOST_ENV_VAR: value}
    assert proxy_auth._require_localhost(env) is required
    env[proxy_auth.PROXY_AUTH_ENV_VAR] = "tok"
    remote = proxy_auth.check_proxy_auth("10.0.0.5", {"Authorization": "Bearer tok"}, env=env)
    assert remote.allowed is (not required)
    if required:
        assert remote.status_code == 403
    local = proxy_auth.check_proxy_auth("127.0.0.1", {}, env=env)
    assert local.allowed


# ---------------------------------------------------------------------------
# TPK-005: resolve_ctx
# ---------------------------------------------------------------------------


@pytest.fixture
def ctx_home(tmp_path, monkeypatch):
    home = tmp_path / "home"
    tp_home = home / ".tpk"
    tp_home.mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("TOKENPAK_HOME", str(tp_home))
    monkeypatch.delenv("TOKENPAK_CTX_STORE", raising=False)
    monkeypatch.chdir(tmp_path)
    return tp_home


def _state(session_id):
    from tokenpak.companion.mcp.tools import CompanionConfig, CompanionState

    return CompanionState(
        config=CompanionConfig(journal_dir=Path(os.getcwd())), session_id=session_id
    )


def test_resolve_ctx_reads_default_store_under_tokenpak_home(ctx_home):
    from tokenpak.companion.mcp.tools import _handle_resolve_ctx
    from tokenpak.context.store import ContextStore

    entry = ContextStore(ctx_home / "ctx_store.db").put(
        b"payload", writer="planner", recipients=["worker-a"], kind="plan", summary="s"
    )
    res = json.loads(_handle_resolve_ctx(_state("worker-a"), {"sha256": entry.sha256}))
    assert res["content"] == "payload"
    denied = json.loads(_handle_resolve_ctx(_state("worker-b"), {"sha256": entry.sha256}))
    assert denied["error"] == "not_resolvable"


def test_resolve_ctx_missing_default_store_creates_nothing(ctx_home, tmp_path):
    from tokenpak.companion.mcp.tools import _handle_resolve_ctx

    before = _files(tmp_path)
    res = json.loads(_handle_resolve_ctx(_state("worker-a"), {"sha256": "a" * 64}))
    assert res["error"] == "not_resolvable"
    assert _files(tmp_path) == before


@pytest.mark.parametrize(
    ("args", "error"),
    [
        ({"store_path": "/tmp/evil_ctx/x.db"}, "invalid_store_path"),
        ({"store_path": ""}, "invalid_store_path"),
        ({"store_path": None}, "invalid_store_path"),
        ({"store_path": LONE_SURROGATE}, "invalid_store_path"),
        ({"recipient": "worker-a"}, "invalid_recipient"),
        ({"recipient": ""}, "invalid_recipient"),
        ({"recipient": None}, "invalid_recipient"),
        ({"recipient": 1}, "invalid_recipient"),
    ],
)
def test_resolve_ctx_refuses_store_path_and_recipient(ctx_home, tmp_path, args, error):
    from tokenpak.companion.mcp.tools import _handle_resolve_ctx

    evil = tmp_path / "evil_ctx" / "x.db"
    before = _files(tmp_path)
    res = json.loads(_handle_resolve_ctx(_state("worker-a"), {"sha256": "a" * 64, **args}))
    assert res["error"] == error
    assert _files(tmp_path) == before
    assert not evil.parent.exists()


@pytest.mark.parametrize("session_id", ["", None, "../x", "a" * 65, LONE_SURROGATE, "a b"])
def test_resolve_ctx_fails_closed_without_bound_session(ctx_home, session_id):
    from tokenpak.companion.mcp.tools import _handle_resolve_ctx

    state = _state("placeholder")
    state.session_id = session_id
    res = json.loads(_handle_resolve_ctx(state, {"sha256": "a" * 64}))
    assert res["error"] == "session_unavailable"


@pytest.mark.parametrize(
    "max_bytes", [10**400, float("nan"), float("inf"), -5, 1.5, "12", True, None, []]
)
def test_resolve_ctx_max_bytes_shapes(ctx_home, max_bytes):
    from tokenpak.companion.mcp.tools import _handle_resolve_ctx
    from tokenpak.context.store import ContextStore

    entry = ContextStore(ctx_home / "ctx_store.db").put(
        b"payload", writer="planner", recipients=["worker-a"], kind="plan", summary="s"
    )
    res = json.loads(
        _handle_resolve_ctx(_state("worker-a"), {"sha256": entry.sha256, "max_bytes": max_bytes})
    )
    # Every shape is clamped to 1..262144 or falls back to the default.
    assert res.get("content") == "payload" or res["error"] == "exceeds_max_bytes"


def test_resolve_ctx_unreadable_store_is_reported(ctx_home):
    from tokenpak.companion.mcp.tools import _handle_resolve_ctx

    (ctx_home / "ctx_store.db").write_bytes(b"not a sqlite database at all" * 10)
    res = json.loads(_handle_resolve_ctx(_state("worker-a"), {"sha256": "a" * 64}))
    assert res["error"] in {"store_unavailable", "not_resolvable"}


def test_resolve_ctx_schema_has_no_store_path_or_recipient():
    from tokenpak.companion.mcp.tools import TOOLS

    schema = {t.name: t for t in TOOLS}["resolve_ctx"].input_schema
    assert set(schema["properties"]) == {"sha256", "max_bytes", "offset", "length"}


def test_estimate_tokens_tool_reads_file_locally(tmp_path, monkeypatch):
    from tokenpak.companion.mcp import tools

    sent: list[dict] = []

    def fake_post(path, body=None, params=None):
        sent.append(body)
        return 200, {"tokens": 1, "chars": len(body["text"])}

    monkeypatch.setattr(tools, "_proxy_post", fake_post, raising=False)
    if not hasattr(tools, "_proxy_post"):
        pytest.skip("estimate tool posts through another helper")
    f = tmp_path / "in.txt"
    f.write_text("hello")
    res = json.loads(tools._handle_estimate_tokens(_state("s1"), {"file_path": str(f)}))
    assert res["chars"] == 5
    assert sent == [{"text": "hello"}]
    for value, error in ((str(tmp_path / "missing"), "file_not_found"), (7, "invalid_file_path")):
        res = json.loads(tools._handle_estimate_tokens(_state("s1"), {"file_path": value}))
        assert res["error"] == error


@pytest.mark.timeout(20)
def test_estimate_tokens_tool_refuses_unsafe_files_without_hanging(tmp_path, monkeypatch):
    from tokenpak.companion.mcp import tools

    sent: list[dict] = []

    def fake_post(path, body=None, params=None):
        sent.append(body)
        return 200, {"tokens": 1, "chars": len(body["text"])}

    monkeypatch.setattr(tools, "_proxy_post", fake_post)
    monkeypatch.setattr(tools, "_ESTIMATE_FILE_MAX_BYTES", 10)

    def run(value):
        return json.loads(tools._handle_estimate_tokens(_state("s1"), {"file_path": value}))

    cases = [
        (str(tmp_path), "not_a_file"),
        (str(tmp_path / "missing"), "file_not_found"),
        (str(tmp_path / "x") + LONE_SURROGATE, "file_read_failed"),
        (str(tmp_path / "x\x00y"), "file_read_failed"),
    ]
    if hasattr(os, "mkfifo"):
        fifo = tmp_path / "fifo"
        os.mkfifo(fifo)
        cases.append((str(fifo), "not_a_file"))
    big = tmp_path / "big.txt"
    big.write_bytes(b"x" * 11)
    cases.append((str(big), "file_too_large"))
    empty = tmp_path / "empty.txt"
    empty.write_bytes(b"")
    cases.append((str(empty), "missing_text"))
    for value, error in cases:
        assert run(value)["error"] == error, value
    assert sent == []

    exact = tmp_path / "exact.txt"
    exact.write_bytes(b"ab\xffcdefghi")  # 10 bytes, one not valid UTF-8
    assert run(str(exact))["chars"] == 10
    assert sent == [{"text": "ab\ufffdcdefghi"}]


# ---------------------------------------------------------------------------
# TPK-007: auto-reindex needs injection and an explicit vault source root
# ---------------------------------------------------------------------------


@pytest.fixture
def reindex_env(tmp_path, monkeypatch):
    from tokenpak.proxy import vault_bridge

    home = tmp_path / "home"
    tp_home = home / ".tpk"
    tp_home.mkdir(parents=True)
    vault = tmp_path / "vault"
    vault.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("TOKENPAK_HOME", str(tp_home))
    monkeypatch.setattr(vault_bridge, "VAULT_INJECTION_ENABLED", True)
    monkeypatch.setattr(vault_bridge, "VAULT_SOURCE_ROOT", str(vault))
    monkeypatch.setattr(vault_bridge, "VAULT_INDEX_PATH", str(vault / ".tokenpak"))
    return SimpleNamespace(vb=vault_bridge, home=home, tp_home=tp_home, vault=vault, mp=monkeypatch)


def test_auto_reindex_root_accepts_configured_vault(reindex_env):
    root, reason = reindex_env.vb._auto_reindex_root()
    assert root == reindex_env.vault.resolve() and reason == ""


@pytest.mark.parametrize(
    "case",
    [
        "injection_off",
        "injection_truthy_non_bool",
        "empty",
        "blank",
        "none",
        "non_str",
        "relative",
        "missing",
        "file",
        "home",
        "contains_home",
        "tokenpak_home",
        "inside_tokenpak_home",
        "contains_tokenpak_home",
        "legacy_home",
        "index_elsewhere",
        "surrogate",
        "nul",
    ],
)
def test_auto_reindex_root_refusals(reindex_env, case, tmp_path):
    env = reindex_env
    setroot = lambda value: env.mp.setattr(env.vb, "VAULT_SOURCE_ROOT", value)  # noqa: E731
    if case == "injection_off":
        env.mp.setattr(env.vb, "VAULT_INJECTION_ENABLED", False)
    elif case == "injection_truthy_non_bool":
        env.mp.setattr(env.vb, "VAULT_INJECTION_ENABLED", "1")
    elif case == "empty":
        setroot("")
    elif case == "blank":
        setroot("   ")
    elif case == "none":
        setroot(None)
    elif case == "non_str":
        setroot(1)
    elif case == "relative":
        setroot("vault")
    elif case == "missing":
        setroot(str(tmp_path / "nope"))
    elif case == "file":
        (tmp_path / "f").write_text("x")
        setroot(str(tmp_path / "f"))
    elif case == "home":
        setroot(str(env.home))
        env.mp.setattr(env.vb, "VAULT_INDEX_PATH", str(env.home / ".tokenpak"))
    elif case == "contains_home":
        setroot(str(tmp_path))
        env.mp.setattr(env.vb, "VAULT_INDEX_PATH", str(tmp_path / ".tokenpak"))
    elif case == "tokenpak_home":
        setroot(str(env.tp_home))
        env.mp.setattr(env.vb, "VAULT_INDEX_PATH", str(env.tp_home / ".tokenpak"))
    elif case == "inside_tokenpak_home":
        inner = env.tp_home / "v"
        inner.mkdir()
        setroot(str(inner))
        env.mp.setattr(env.vb, "VAULT_INDEX_PATH", str(inner / ".tokenpak"))
    elif case == "contains_tokenpak_home":
        outer = tmp_path / "outer"
        (outer / "tp").mkdir(parents=True)
        env.mp.setenv("TOKENPAK_HOME", str(outer / "tp"))
        setroot(str(outer))
        env.mp.setattr(env.vb, "VAULT_INDEX_PATH", str(outer / ".tokenpak"))
    elif case == "legacy_home":
        legacy = env.home / ".tokenpak"
        legacy.mkdir()
        setroot(str(legacy))
        env.mp.setattr(env.vb, "VAULT_INDEX_PATH", str(legacy / ".tokenpak"))
    elif case == "index_elsewhere":
        env.mp.setattr(env.vb, "VAULT_INDEX_PATH", str(env.tp_home / ".tokenpak"))
    elif case == "surrogate":
        setroot(str(env.vault) + LONE_SURROGATE)
    elif case == "nul":
        setroot(str(env.vault) + "\x00")
    root, reason = env.vb._auto_reindex_root()
    assert root is None
    assert reason


def _run_init_singletons(tmp_path: Path, injection: str, source_root: str = "") -> dict:
    home = tmp_path / "home"
    tp_home = home / ".tpk"
    tp_home.mkdir(parents=True, exist_ok=True)
    (home / "notes.md").write_text("# private\n")
    index_path = Path(source_root) / ".tokenpak" if source_root else tp_home / ".tokenpak"
    env = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith(("TOKENPAK_", "PYTEST_", "COV_"))
    }
    env.update(
        PYTHONPATH=str(REPO_ROOT),
        HOME=str(home),
        TOKENPAK_HOME=str(tp_home),
        TOKENPAK_VAULT_INJECTION=injection,
        TOKENPAK_VAULT_AUTO_REINDEX="1",
        TOKENPAK_VAULT_INDEX=str(index_path),
        TOKENPAK_VAULT_SOURCE_ROOT=source_root,
    )
    code = textwrap.dedent(
        """
        import json, threading, time, contextlib, io
        started = []
        _Timer = threading.Timer
        class Timer(_Timer):
            def __init__(self, interval, function, *a, **k):
                started.append(getattr(function, "__name__", "?"))
                super().__init__(interval, function, *a, **k)
                self.daemon = True
        threading.Timer = Timer
        from tokenpak.proxy import vault_bridge
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            vault_bridge._init_singletons()
            time.sleep(2.5)
        print(json.dumps({"timers": sorted(set(started)), "stdout": out.getvalue()}))
        """
    )
    result = subprocess.run(
        [sys.executable, "-c", code],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert result.returncode == 0, result.stderr[-2000:]
    report = json.loads(result.stdout.strip().splitlines()[-1])
    report["tp_index_exists"] = (tp_home / ".tokenpak").exists()
    return report


def test_injection_off_starts_no_reindex_and_creates_no_index(tmp_path):
    report = _run_init_singletons(tmp_path, "0")
    assert "_vault_auto_reindex_timer" not in report["timers"]
    assert report["tp_index_exists"] is False


def test_injection_off_with_source_root_says_why(tmp_path):
    vault = tmp_path / "vault"
    vault.mkdir()
    report = _run_init_singletons(tmp_path, "0", str(vault))
    assert "_vault_auto_reindex_timer" not in report["timers"]
    assert "Auto-reindex off: vault injection is off" in report["stdout"]
    assert not (vault / ".tokenpak").exists()


def test_injection_off_without_source_root_prints_nothing_about_reindex(tmp_path):
    report = _run_init_singletons(tmp_path, "0")
    assert "Auto-reindex" not in report["stdout"]


def test_injection_on_without_source_root_starts_no_reindex(tmp_path):
    report = _run_init_singletons(tmp_path, "1")
    assert "_vault_auto_reindex_timer" not in report["timers"]
    assert report["tp_index_exists"] is False
    assert "Auto-reindex off: no vault source root" in report["stdout"]


def test_injection_on_with_source_root_reindexes_that_root(tmp_path):
    vault = tmp_path / "vault"
    vault.mkdir()
    (vault / "a.md").write_text("# a\nhello\n")
    report = _run_init_singletons(tmp_path, "1", str(vault))
    assert "_vault_auto_reindex_timer" in report["timers"]
    assert report["tp_index_exists"] is False


# ---------------------------------------------------------------------------
# TPK-006: pak import, inspect and export stay inside the store
# ---------------------------------------------------------------------------


@pytest.fixture
def pak_home(tmp_path, monkeypatch):
    home = tmp_path / "home"
    tp_home = home / ".tpk"
    tp_home.mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("TOKENPAK_HOME", str(tp_home))
    work = tmp_path / "work"
    work.mkdir()
    monkeypatch.chdir(work)
    return SimpleNamespace(root=tmp_path, tp_home=tp_home)


def _import_pak(tmp_path: Path, payload: dict) -> tuple[int, str]:
    from tokenpak.cli.commands import pak

    src = tmp_path / "src" / "in.pak.json"
    src.parent.mkdir(exist_ok=True)
    src.write_text(json.dumps(payload), encoding="utf-8")
    err = io.StringIO()
    with contextlib.redirect_stderr(err), contextlib.redirect_stdout(io.StringIO()):
        rc = pak.cmd_pak_import(SimpleNamespace(pak_file=str(src), force=False))
    return rc, err.getvalue()


@pytest.mark.parametrize(
    "pak_id",
    [
        "..\\..\\escape",
        "../../escape",
        "pak:../../escape",
        "pak:..\\..\\escape",
        "pak:..",
        "a\\b",
        ".hidden",
        "-x",
        "a..b",
        "x.",
        "x ",
        "a<b",
        "a|b",
        'a"b',
        "a?b",
        "a*b",
        "a\x00b",
        "a\nb",
        "\u0301a",
        "con",
        "CON.txt",
        "lpt1",
        "pak:ok" + LONE_SURROGATE,
        "a" * 201,
        "é" * 121,
        7,
        1.5,
        True,
        ["x"],
        {"x": 1},
    ],
)
def test_pak_import_refuses_unsafe_ids(pak_home, pak_id):
    before = _files(pak_home.root)
    rc, err = _import_pak(pak_home.root, {"pak_id": pak_id, "content": "x"})
    assert rc == 1
    assert "invalid pak_id" in err
    after = set(_files(pak_home.root)) - set(before)
    assert after == {str(pak_home.root / "src" / "in.pak.json")} or not after
    assert not (pak_home.root / "escape.pak.json").exists()
    assert not (pak_home.tp_home / "paks").exists()


@pytest.mark.parametrize(
    ("pak_id", "filename"),
    [
        ("pak:good-1", "pak_good-1.pak.json"),
        ("pak:0123456789abcdef", "pak_0123456789abcdef.pak.json"),
        ("pak_reroute_001", "pak_reroute_001.pak.json"),
        ("a" * 200, "a" * 200 + ".pak.json"),
        # Ids TokenPak generates for vault and journal Paks, which earlier
        # versions stored under the same names.
        ("vault:notes/a.md#abc12345", "vault_notes_a.md#abc12345.pak.json"),
        ("journal:sess-1:42", "journal_sess-1_42.pak.json"),
        ("pak:abc/def", "pak_abc_def.pak.json"),
        ("C:/tmp/x", "C__tmp_x.pak.json"),
        ("/tmp/escape", "_tmp_escape.pak.json"),
        ("vault://block/x", "vault___block_x.pak.json"),
        ("My Notes (2).md", "My Notes (2).md.pak.json"),
        ("é", "é.pak.json"),
        ("e\u0301", "e\u0301.pak.json"),
    ],
)
def test_pak_import_accepts_store_ids(pak_home, pak_id, filename):
    rc, err = _import_pak(pak_home.root, {"pak_id": pak_id, "content": "x"})
    assert rc == 0, err
    assert [p.name for p in (pak_home.tp_home / "paks").iterdir()] == [filename]


@pytest.mark.parametrize("pak_id", [None, "", 0, False])
def test_pak_import_derives_id_when_missing(pak_home, pak_id):
    payload = {"content": "x"} if pak_id is None else {"pak_id": pak_id, "content": "x"}
    rc, err = _import_pak(pak_home.root, payload)
    assert rc == 0, err
    names = [p.name for p in (pak_home.tp_home / "paks").iterdir()]
    assert len(names) == 1 and names[0].startswith("pak_")


@pytest.mark.parametrize("checksum", [1, 1.5, True, ["x"], {"a": 1}])
def test_pak_import_refuses_non_text_checksum(pak_home, checksum):
    rc, err = _import_pak(pak_home.root, {"pak_id": "pak:x", "content": "x", "checksum": checksum})
    assert rc == 1
    assert "checksum" in err
    assert not (pak_home.tp_home / "paks").exists()


def test_pak_import_refuses_symlink_out_of_store(pak_home):
    store = pak_home.tp_home / "paks"
    store.mkdir()
    outside = pak_home.root / "outside.json"
    (store / "pak_link.pak.json").symlink_to(outside)
    rc, err = _import_pak(pak_home.root, {"pak_id": "pak:link", "content": "x"})
    assert rc == 1
    assert not outside.exists()


@pytest.mark.parametrize(
    "ref",
    ["pak:../../etc/x", "pak:..\\..\\x", "pak:..", "pak:x.", "pak:a<b", "pak:" + LONE_SURROGATE],
)
def test_pak_inspect_and_export_refuse_unsafe_refs(pak_home, ref):
    from tokenpak.cli.commands import pak

    out_file = pak_home.root / "out.json"
    err = io.StringIO()
    stdout = io.StringIO()
    with contextlib.redirect_stderr(err), contextlib.redirect_stdout(stdout):
        assert pak.cmd_pak_inspect(SimpleNamespace(pak_ref=ref, json=True, as_json=True)) == 1
        assert pak.cmd_pak_inspect(SimpleNamespace(pak_ref=ref, json=False, as_json=False)) == 1
        assert (
            pak.cmd_pak_export(
                SimpleNamespace(pak_ref=ref, output=str(out_file), out=str(out_file), force=True)
            )
            == 1
        )
    assert "invalid" in err.getvalue() or "invalid_pak_id" in stdout.getvalue()
    assert not out_file.exists()


def test_pak_inspect_finds_imported_pak(pak_home):
    from tokenpak.cli.commands import pak

    assert _import_pak(pak_home.root, {"pak_id": "pak:good-1", "content": "x"})[0] == 0
    with contextlib.redirect_stderr(io.StringIO()), contextlib.redirect_stdout(io.StringIO()):
        assert (
            pak.cmd_pak_inspect(SimpleNamespace(pak_ref="pak:good-1", json=True, as_json=True)) == 0
        )


# ---------------------------------------------------------------------------
# TPK-023: block ids from index.json stay inside blocks/
# ---------------------------------------------------------------------------


@pytest.fixture
def crafted_vault(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("TOKENPAK_HOME", str(tmp_path / ".tpk"))
    vault = tmp_path / "vault"
    tp_dir = vault / ".tokenpak"
    blocks = tp_dir / "blocks"
    blocks.mkdir(parents=True)
    (vault / "secret.txt").write_text("TOPSECRET words here\n")
    (tmp_path / "abs_secret.txt").write_text("TOPSECRET absolute\n")
    (blocks / "good.md#1.txt").write_text("normal block words here\n")
    (blocks / "link.md#1.txt").symlink_to(vault / "secret.txt")
    crafted = {
        "../../secret": {"source_path": "x", "raw_tokens": 4},
        str(tmp_path / "abs_secret"): {"source_path": "x", "raw_tokens": 4},
        "link.md#1": {"source_path": "x", "raw_tokens": 4},
        "": {"source_path": "x", "raw_tokens": 4},
        "a\x00b": {"source_path": "x", "raw_tokens": 4},
        LONE_SURROGATE: {"source_path": "x", "raw_tokens": 4},
    }
    index = {"blocks": {"good.md#1": {"source_path": "good.md", "raw_tokens": 4}, **crafted}}
    (tp_dir / "index.json").write_text(json.dumps(index), encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    return SimpleNamespace(tp_dir=tp_dir, crafted=list(crafted), tmp=tmp_path)


class _BlockHandler:
    def __init__(self):
        self.status = None
        self.wfile = io.BytesIO()
        self.headers = {}

    def send_response(self, code, *args):
        self.status = code

    def send_header(self, *args):
        pass

    def end_headers(self):
        pass


def test_proxy_vault_index_skips_escaping_block_ids(crafted_vault, monkeypatch):
    from tokenpak.proxy import vault_bridge

    with contextlib.redirect_stdout(io.StringIO()):
        vi = vault_bridge.VaultIndex(str(crafted_vault.tp_dir))
        vi.maybe_reload()
    assert set(vi.blocks) == {"good.md#1"}

    monkeypatch.setattr(vault_bridge, "get_vault_index", lambda: vi)
    for block_id in crafted_vault.crafted:
        # Indexed under a crafted id even if a loader kept it: the read must still refuse.
        vi.blocks.setdefault(block_id, {"block_id": block_id})
        handler = _BlockHandler()
        app_endpoints._handle_vault_block(handler, block_id)
        assert handler.status in (400, 404)
        assert b"TOPSECRET" not in handler.wfile.getvalue()
    handler = _BlockHandler()
    app_endpoints._handle_vault_block(handler, "good.md#1")
    assert handler.status == 200
    assert b"normal block" in handler.wfile.getvalue()


def test_retrieval_vault_index_never_reads_outside_blocks(crafted_vault):
    from tokenpak.vault.retrieval.vault_index import VaultIndex

    with contextlib.redirect_stdout(io.StringIO()):
        vi = VaultIndex(str(crafted_vault.tp_dir))
        vi.maybe_reload()
    assert "TOPSECRET" not in "".join(vi._get_content(b) for b in list(vi.blocks))
    for block_id in crafted_vault.crafted:
        # A cached _content_file pointing outside blocks/ is not trusted either.
        vi.blocks[block_id] = {
            "block_id": block_id,
            "_content_file": str(crafted_vault.tp_dir.parent / "secret.txt"),
        }
        assert "TOPSECRET" not in vi._get_content(block_id)
    vi.blocks["good.md#1"]["_content_file"] = str(crafted_vault.tp_dir.parent / "secret.txt")
    assert "TOPSECRET" not in vi._get_content("good.md#1")


@pytest.mark.parametrize(
    "block_id",
    ["../x", "/etc/passwd", "", None, 1, "a\x00", LONE_SURROGATE, "sub/../../x"],
)
def test_contained_block_file_refusals(tmp_path, block_id):
    from tokenpak.proxy.vault_bridge import _contained_block_file as bridge_check
    from tokenpak.vault.retrieval.vault_index import _contained_block_file as retrieval_check

    blocks = tmp_path / "blocks"
    blocks.mkdir()
    for check in (bridge_check, retrieval_check):
        assert check(blocks, block_id) is None


def test_contained_block_file_accepts_nested_ids(tmp_path):
    from tokenpak.proxy.vault_bridge import _contained_block_file as bridge_check
    from tokenpak.vault.retrieval.vault_index import _contained_block_file as retrieval_check

    blocks = tmp_path / "blocks"
    blocks.mkdir()
    for check in (bridge_check, retrieval_check):
        assert check(blocks, "docs/guide.md#abcd1234") == (
            blocks / "docs" / "guide.md#abcd1234.txt"
        )
        assert check(blocks, "sub/../ok") == (blocks / "ok.txt")


def _reference_contained(blocks: Path, block_id: str):
    resolved = Path(os.path.realpath(blocks / f"{block_id}.txt"))
    root = Path(os.path.realpath(blocks))
    if resolved == root or not resolved.is_relative_to(root):
        return None
    return resolved


@pytest.mark.parametrize(
    "block_id",
    [
        "plain",
        "docs/guide.md#abcd1234",
        "docs//guide.md#abcd1234",
        "./docs/./guide.md#abcd1234",
        "missing/deeper/x",
        "inlink/guide.md#abcd1234",
        "outlink/secret",
        "filelink_in",
        "filelink_out",
        "dangling",
        "docs/../plain",
        "docs/../../outside/secret",
        "a\\b",
        "plain/",
    ],
)
@pytest.mark.skipif(os.name == "nt", reason="symlinks need privileges on Windows")
def test_contained_block_file_matches_full_resolution(tmp_path, block_id):
    """The per-part lstat path gives the same answer as a full realpath check."""
    from tokenpak.proxy.vault_bridge import _blocks_root as bridge_root
    from tokenpak.proxy.vault_bridge import _contained_block_file as bridge_check
    from tokenpak.vault.retrieval.vault_index import _blocks_root as retrieval_root
    from tokenpak.vault.retrieval.vault_index import _contained_block_file as retrieval_check

    real_parent = tmp_path / "real"
    blocks = real_parent / "blocks"
    (blocks / "docs").mkdir(parents=True)
    (blocks / "plain.txt").write_text("x")
    (blocks / "docs" / "guide.md#abcd1234.txt").write_text("x")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.txt").write_text("s")
    (blocks / "inlink").symlink_to(blocks / "docs")
    (blocks / "outlink").symlink_to(outside)
    (blocks / "filelink_in.txt").symlink_to(blocks / "plain.txt")
    (blocks / "filelink_out.txt").symlink_to(outside / "secret.txt")
    (blocks / "dangling.txt").symlink_to(tmp_path / "nowhere" / "x.txt")
    # Reach blocks/ through a symlinked parent, so the root itself needs resolving.
    (tmp_path / "via").symlink_to(real_parent)
    via_blocks = tmp_path / "via" / "blocks"

    expected = _reference_contained(via_blocks, block_id)
    for check, root_of in ((bridge_check, bridge_root), (retrieval_check, retrieval_root)):
        assert check(via_blocks, block_id) == expected
        assert check(via_blocks, block_id, root=root_of(via_blocks)) == expected
    if block_id in {"outlink/secret", "filelink_out", "dangling", "docs/../../outside/secret"}:
        assert expected is None


def test_sqlite_backend_skips_and_purges_escaping_block_ids(crafted_vault):
    import sqlite3

    from tokenpak.vault.sqlite_backend import SQLiteRetrievalBackend

    backend = SQLiteRetrievalBackend(str(crafted_vault.tp_dir))
    backend.maybe_reload()
    db = crafted_vault.tp_dir / "retrieval.db"

    def rows():
        with contextlib.closing(sqlite3.connect(db)) as conn:
            return dict(conn.execute("SELECT block_id, content FROM blocks").fetchall())

    assert set(rows()) == {"good.md#1"}
    # A row that an earlier version stored for an escaping id is deleted on
    # the next rebuild.
    with contextlib.closing(sqlite3.connect(db)) as conn:
        conn.execute(
            "INSERT INTO blocks (block_id, source_path, risk_class, must_keep, raw_tokens,"
            " content, term_count) VALUES (?, 'x', 'narrative', 0, 4, ?, 1)",
            ("../../secret", "TOPSECRET words here"),
        )
        conn.execute(
            "INSERT INTO block_terms (block_id, term, tf) VALUES (?, 'topsecret', 1)",
            ("../../secret",),
        )
        conn.commit()
    index = crafted_vault.tp_dir / "index.json"
    later = index.stat().st_mtime + 10
    os.utime(index, (later, later))
    backend._last_checked = 0.0
    backend.maybe_reload()
    stored = rows()
    assert set(stored) == {"good.md#1"}
    assert not any("TOPSECRET" in str(v) for v in stored.values())
    assert backend.search("TOPSECRET") == []
    with contextlib.closing(sqlite3.connect(db)) as conn:
        terms = {r[0] for r in conn.execute("SELECT DISTINCT block_id FROM block_terms")}
    assert terms <= {"good.md#1"}


def test_bm25_retriever_skips_escaping_block_ids(crafted_vault):
    import asyncio

    from tokenpak.vault.retrieval.base import RetrievalQuery
    from tokenpak.vault.retrieval.bm25 import BM25Retriever

    retriever = BM25Retriever(str(crafted_vault.tp_dir))
    secret = asyncio.run(retriever.search(RetrievalQuery(text="TOPSECRET", top_k=10)))
    assert secret == []
    found = asyncio.run(retriever.search(RetrievalQuery(text="normal", top_k=10)))
    assert [r.content for r in found] == ["normal block words here\n"]


def test_precompute_recompute_all_skips_escaping_block_ids(crafted_vault, monkeypatch):
    from tokenpak.compression import precompute

    calls: list[tuple[str, str]] = []

    def fake_precompute(block_id, content, **kwargs):
        calls.append((block_id, content))
        return ["artifact"]

    monkeypatch.setattr(precompute, "precompute_for_block", fake_precompute)
    index = json.loads((crafted_vault.tp_dir / "index.json").read_text(encoding="utf-8"))
    stats = precompute.recompute_all(
        index["blocks"],
        crafted_vault.tp_dir / "blocks",
        artifacts_dir=crafted_vault.tmp / "artifacts",
    )
    assert calls == [("good.md#1", "normal block words here\n")]
    assert stats == {"generated": 1, "skipped": len(crafted_vault.crafted), "errors": 0}
