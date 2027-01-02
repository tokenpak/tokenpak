"""
Pytest configuration for the tokenpak test suite.

Env-dependency markers (exclude these for a hermetic developer run):
  needs_proxy           — starts or connects to a real tokenpak ProxyServer/subprocess
  needs_webhook         — requires a live external API key (e.g. ANTHROPIC_API_KEY)
  needs_internal_alerts — requires tokenpak._internal.alerts (internal-only module)
  needs_fast_host       — timing-sensitive benchmark assertions; fail on slow/shared hosts

Hermetic developer run:
  pytest -m 'not needs_proxy and not needs_webhook and not needs_internal_alerts \\
             and not needs_fast_host' --tb=short -q

See tests/TEST-ENV-MATRIX.md for the full dependency matrix.

Taxonomy markers (Std 02 §13 + Std 30 §5, ratified 2026-05-09):
  oss       — public OSS surface (default for tests/)
  optional  — requires a named optional extra (tests/optional/)
  internal  — internal / Pro / closed-source surface (tests/_internal/)
  legacy    — historical-compat tests (tests/legacy/)

Auto-applied by `_taxonomy_marker_for_path` based on test directory. Explicit
@pytest.mark.<taxonomy> overrides only when it matches the directory; mismatches
fail collection with a teaching error message.
"""

import sqlite3

import pytest

# Std 30 §5 / Std 02 §13 — directory -> taxonomy marker mapping
TAXONOMY_DIR_RULES = (
    ("tests/_internal/", "internal"),
    ("tests/optional/", "optional"),
    ("tests/legacy/", "legacy"),
)
TAXONOMY_DEFAULT = "oss"
TAXONOMY_NAMES = frozenset({"oss", "optional", "internal", "legacy"})


def pytest_addoption(parser):
    """Add custom pytest options"""
    parser.addoption(
        "--update-baselines",
        action="store_true",
        default=False,
        help="Update baseline compression ratios (use after intentional changes)",
    )


# ---------------------------------------------------------------------------
# User-home isolation — applied at conftest IMPORT time, not in a fixture.
#
# Without this, any code path that resolves ``Path.home()`` /
# ``os.path.expanduser("~")`` (monitor.db, retry_events.jsonl, companion
# journal.db, lock registries, ...) silently pollutes the real
# ``~/.tokenpak`` / ``~/.tpk`` of whoever runs the suite.
#
# Why import time and not a session fixture: pytest imports test modules —
# and, transitively, product modules — during COLLECTION, which happens
# before any session fixture runs. Modules that bake ``Path.home()`` into
# module-level constants (e.g. codex skills_installer targets,
# orchestration retry paths) would capture the REAL home while tests later
# compare against the redirected one. Setting the env here, before any
# collection import, keeps import-time constants and runtime resolution
# consistent.
#
# Scope and limits:
#   - Remove the runner's ``TOKENPAK_`` variables except test switches.
#     Leave ``TOKENPAK_HOME`` unset so suites that monkeypatch ``Path.home()``
#     exercise the documented fallback order.
#   - Tests that monkeypatch HOME / ``Path.home()`` themselves still win:
#     per-test patches override this process-scoped value.
# ---------------------------------------------------------------------------
import atexit as _atexit
import functools as _functools
import os as _os
import shutil as _shutil
import socketserver as _socketserver
import sys as _sys
import tempfile as _tempfile
from hashlib import sha256 as _sha256
from json import dumps as _dumps
from json import loads as _loads
from pathlib import Path as _Path

_REAL_HOME = _Path(_os.path.expanduser("~"))
# Prefer tmpfs (/dev/shm) for the fake home when available: SQLite state
# files created there (monitor.db schema migration alone issues ~20
# ALTER TABLE fsyncs) stay in memory, so a loaded host disk cannot push
# per-test setup past the global 30s timeout. Fall back to system tmp.
_shm = _Path("/dev/shm")
if _shm.is_dir() and _os.access(_shm, _os.W_OK):
    _FAKE_HOME = _Path(_tempfile.mkdtemp(prefix="tokenpak-test-home-", dir=_shm))
else:
    _FAKE_HOME = _Path(_tempfile.mkdtemp(prefix="tokenpak-test-home-"))
_atexit.register(_shutil.rmtree, _FAKE_HOME, ignore_errors=True)

# Pytest's own temporary folders (``tmp_path``, ``tmp_path_factory``) go to
# memory as well: SQLite commits there do not force small writes to disk.
# Wait for pytest_configure so pytest has resolved --basetemp from the CLI,
# PYTEST_ADDOPTS and its supported configuration files. A runner's basetemp
# or PYTEST_DEBUG_TEMPROOT (even empty) prevents creating an automatic root.
# TMPDIR is not such an override; use PYTEST_DEBUG_TEMPROOT=$TMPDIR or
# --basetemp when /dev/shm is too small or crowded for the run.
#
# Each run owns only the fresh root it creates. Normal exit removes it,
# including read-only test folders. An abrupt kill can leave that root;
# later runs never sweep it, since it may now hold retained artifacts.
# Children inherit the root and do not own it. Without a writable /dev/shm
# that allows running programs, pytest uses its usual system temp folder.
_TEMP_ROOT_ENV = "PYTEST_DEBUG_TEMPROOT"
_TEMP_ROOT_PREFIX = "tokenpak-pytest-root-"


def _remove_temp_root(root, owner_pid, identity):
    """Remove only this process's original root, without following links."""
    if _os.getpid() != owner_pid:
        # A forked child that runs exit handlers must leave its parent's root.
        return

    def still_owned():
        try:
            info = _os.lstat(root)
        except OSError:
            return False
        return (info.st_dev, info.st_ino) == identity and not _os.path.islink(root)

    if not still_owned():
        return
    _shutil.rmtree(root, ignore_errors=True)
    if not still_owned():
        return
    try:
        _os.chmod(root, 0o700)
    except OSError:
        pass
    for dirpath, dirnames, _filenames in _os.walk(root):
        for name in dirnames:
            path = _os.path.join(dirpath, name)
            # A link can point outside the root; only the root's own folders change.
            if not _os.path.islink(path):
                try:
                    _os.chmod(path, 0o700)
                except OSError:
                    pass
    _shutil.rmtree(root, ignore_errors=True)


@pytest.hookimpl(trylast=True)
def pytest_warning_recorded(warning_message):
    """Release the object that a ``ResourceWarning`` names.

    pytest keeps each warning until the end of the run. Python 3.13 warns about each SQLite
    connection that nobody closed, so all of them stayed open: thousands of files.
    """
    warning_message.source = None


# ---------------------------------------------------------------------------
# A failure report never shows a complete key.
#
# Many tests build a synthetic key at run time. pytest puts such a value into the
# test ID and into the explanation of a failed assertion, and both land in CI logs.
# Whoever reads that log in an AI client has the text in the conversation, and the
# DLP scan of TokenPak then stops each request. So the same scan decides here.
# ---------------------------------------------------------------------------
@_functools.cache
def _key_scan():
    """The scan as it is before a test replaces a part of it, with no setting of the caller."""
    from tokenpak.security.dlp import DLPScanner

    return DLPScanner("block-keys", pii_email=False).scan


def _keys_in(text):
    """Where *text* has a complete key, the last one first. A mask never breaks a report."""
    try:
        found = [(key.start, key.end) for key in _key_scan()(text) if key._is_key]
    except Exception:  # Also without the package.
        return []
    return sorted(found, reverse=True)


def _without_keys(value):
    """*value* with each key masked. The parts of a pytest report keep their types."""
    if isinstance(value, str):
        left = len(value)
        for start, end in _keys_in(value):
            if start < left:
                value = f"{value[:start]}<key>{value[min(end, left) :]}"
                left = start
        return value
    if isinstance(value, list) and value and all(isinstance(line, str) for line in value):
        # A key can have several lines. Those of a native traceback have their own line ends.
        end = "" if value[0].endswith("\n") else "\n"
        masked = _without_keys(text := end.join(value))
        return value if masked == text else masked.split(end) if end else [masked]
    if isinstance(value, (list, tuple)):
        return type(value)(_without_keys(part) for part in value)
    if type(value).__module__ == "_pytest._code.code":
        for name, part in vars(value).items():
            object.__setattr__(value, name, _without_keys(part))
    return value


def pytest_make_parametrize_id(val, argname):
    """Name a key of a parametrized test by its argument and a short hash."""
    text = val.decode("latin-1") if isinstance(val, bytes) else val
    if not isinstance(text, str) or not _keys_in(text):
        return None
    return f"{argname}-key-{_sha256(text.encode('utf-8', 'replace')).hexdigest()[:8]}"


@pytest.hookimpl(hookwrapper=True, tryfirst=True)
def pytest_runtest_makereport():
    """Mask the finished report, so that the terminal and the XML file get the same text."""
    report = (yield).get_result()
    for name in ("longrepr", "sections", "wasxfail"):
        if hasattr(report, name):
            setattr(report, name, _without_keys(getattr(report, name)))


@pytest.hookimpl(tryfirst=True)
def pytest_configure(config):
    """Create a fresh automatic root only after pytest resolves runner overrides."""
    # The inherited environment also makes nested pytest runs non-owners.
    if config.option.basetemp is not None or _TEMP_ROOT_ENV in _os.environ:
        return
    if not (_shm.is_dir() and _os.access(_shm, _os.W_OK)):
        return
    try:
        if _os.statvfs(_shm).f_flag & getattr(_os, "ST_NOEXEC", 0):
            return
        root = _tempfile.mkdtemp(prefix=f"{_TEMP_ROOT_PREFIX}{_os.getpid()}-", dir=_shm)
    except (AttributeError, OSError):
        return
    try:
        info = _os.lstat(root)
    except OSError:
        # Identity could not be established. Leave the root alone and let
        # pytest use its normal destination, without installing cleanup.
        return
    _os.environ[_TEMP_ROOT_ENV] = root
    _atexit.register(_remove_temp_root, root, _os.getpid(), (info.st_dev, info.st_ino))


_os.environ["HOME"] = str(_FAKE_HOME)
# Windows equivalent — harmless elsewhere.
_os.environ["USERPROFILE"] = str(_FAKE_HOME)
for _name in tuple(_os.environ):
    if (
        _name.startswith("TOKENPAK_")
        and not _name.startswith("TOKENPAK_TEST_")
        and _name not in {"TOKENPAK_SNAPSHOT_GEN", "TOKENPAK_RENDER_PROBE", "TOKENPAK_REALCLIENT"}
    ):
        del _os.environ[_name]

# Keep read-mostly tool/model caches warm: libraries honouring XDG
# (huggingface, torch, ...) would otherwise re-download into the fake
# home. Only set when the runner has not chosen its own location.
if "XDG_CACHE_HOME" not in _os.environ and (_REAL_HOME / ".cache").is_dir():
    _os.environ["XDG_CACHE_HOME"] = str(_REAL_HOME / ".cache")

# Preserve user-site packages for subprocess children. Redirecting HOME hides
# the real ``~/.local``, so a ``pip install --user``-installed dependency (e.g.
# watchdog) becomes unimportable in HOME-redirected subprocesses — which can
# hang hook/CLI subprocess tests. Point PYTHONUSERBASE at the real home's
# ``.local`` (mirrors the XDG_CACHE_HOME carve-out above) so user-site stays on
# ``sys.path`` for children while ~/.tokenpak state remains isolated.
if "PYTHONUSERBASE" not in _os.environ and (_REAL_HOME / ".local").is_dir():
    _os.environ["PYTHONUSERBASE"] = str(_REAL_HOME / ".local")

# ---------------------------------------------------------------------------
# No test talks to a proxy that the user runs.
#
# ``status``, ``savings``, ``doctor`` and other commands ask the proxy on the
# default port. Where the user runs one, the tests sent requests to it, and
# their results depended on its answers. So if something listens on that port
# before the tests start, each connection to it is refused, as on a computer
# without a proxy. This covers ``socket`` connections of this process and of
# the Python programs that it starts. On a computer without a live proxy, as in
# CI, nothing changes.
# ---------------------------------------------------------------------------
_DEFAULT_PROXY_PORT = 8766


def _refuse_live_proxy(port):
    """Refuse a port that another program uses. Return whether one does."""
    import socket

    try:
        socket.create_connection(("127.0.0.1", port), timeout=0.5).close()
    except OSError:
        return False
    from tests._no_live_proxy import sitecustomize

    sitecustomize.refuse(port)
    return True


_refuse_live_proxy(_DEFAULT_PROXY_PORT)


# ---------------------------------------------------------------------------
# ``shutdown()`` of a loopback server waits for the next poll of its loop. The
# default of 0.5 seconds was most of the time of many tests, because each starts
# and stops a proxy and an upstream. The poll only looks for that stop: a request
# wakes the loop at once. A test that names an interval keeps it.
# ---------------------------------------------------------------------------
_socketserver.BaseServer.serve_forever.__defaults__ = (0.02,)


@pytest.fixture(scope="session", autouse=True)
def _isolate_user_home():
    """Expose the import-time fake home (see module-level block above)."""
    yield _FAKE_HOME


@pytest.fixture(scope="session", autouse=True)
def _no_private_term_list():
    """No test loads the real private term list.

    ``scripts/release_gate/private_terms.py`` finds it in the environment or in the Git
    folder. A test that needs a list sets one with invented terms. ``PRIVATE_TERMS_SCANNER_FILE``
    keeps the name of the real file for a scanner that a test starts as a separate process.
    """
    with pytest.MonkeyPatch.context() as patch:
        if real := _os.environ.get("PRIVATE_TERMS_FILE"):
            patch.setenv("PRIVATE_TERMS_SCANNER_FILE", real)
        patch.delenv("PRIVATE_TERMS", raising=False)
        patch.setenv("PRIVATE_TERMS_FILE", str(_FAKE_HOME / "no-private-terms"))
        yield


@pytest.fixture(autouse=True)
def _nothing_changes_a_shared_body():
    """Fail the test when code changes the parsed body that all readers of a request share."""
    try:
        from tokenpak.core import shared_json
    except ModuleNotFoundError as error:
        # Some CI tests run pytest on a small stand-in ``tokenpak`` package with this file.
        # Only a missing ``tokenpak.core`` means that; any other import error fails the test.
        if error.name != "tokenpak.core":
            raise
        shared_json = None
    if shared_json is None:
        yield
        return

    changed = []

    def check(function):
        def checked(*args, **kwargs):
            result = function(*args, **kwargs)
            note()
            return result

        return checked

    def note():
        for body, value, _ in shared_json._kept.bodies or ():
            try:
                same = _dumps(value) == _dumps(_loads(body))
            except RecursionError:
                continue
            if not same:
                changed.append(body[:200])

    def forget(original=shared_json.forget):
        note()
        original()

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(shared_json, "read", check(shared_json.read))
        patch.setattr(shared_json, "forget", forget)
        yield
    assert not changed, f"code changed the shared value of {changed[0]!r}"


@pytest.fixture(autouse=True)
def _isolate_tokenpak_variables():
    """Undo each ``TOKENPAK_`` variable that the test, or a command that it ran, left behind.

    ``tokenpak serve --profile`` writes ``TOKENPAK_PROFILE`` for its own process. In a test,
    that is the process of all tests. ``monkeypatch.delenv`` does not undo it when the
    variable was absent before.
    """
    before = {name: value for name, value in _os.environ.items() if name.startswith("TOKENPAK_")}
    yield
    for name in [name for name in _os.environ if name.startswith("TOKENPAK_")]:
        if name not in before:
            del _os.environ[name]
    _os.environ.update(before)


@pytest.fixture(autouse=True)
def _isolate_config_cache():
    """Start with an empty cache and undo even direct changes to the override."""
    config_loader = _sys.modules.get("tokenpak.core.config_loader")
    with pytest.MonkeyPatch.context() as patch:
        if config_loader is not None:
            patch.setattr(config_loader, "_config", None)
            patch.setattr(config_loader, "_load_error", None)

        override = _os.environ.get("TOKENPAK_CONFIG")
        # Register the original value even if the key is absent at setup.
        patch.setenv("TOKENPAK_CONFIG", override if override is not None else "")
        if override is None:
            patch.delenv("TOKENPAK_CONFIG")
        yield


@pytest.fixture(autouse=True)
def _isolate_proxy_health():
    """A failure in one test does not make the proxy of the next one degraded."""
    modules = _sys.modules
    with pytest.MonkeyPatch.context() as patch:
        if circuits := modules.get("tokenpak.proxy.circuit_breaker"):
            patch.setattr(circuits, "_registry", None)
            patch.setattr(circuits, "_rl_registry", None)
        if degradation := modules.get("tokenpak.proxy.degradation"):
            patch.setattr(degradation, "_tracker", degradation.DegradationTracker())
        if monitor := modules.get("tokenpak.proxy.monitor"):
            patch.setattr(monitor, "_DB_LAST_DROP", None)
        yield


@pytest.fixture
def close_companion_stores():
    """Close each database that a journal or budget store of the test opened.

    A store keeps its connection for its lifetime and has no method to close it. A store
    that a reference cycle holds keeps its files open until a later garbage collection.
    """
    from tokenpak.companion.budget.tracker import BudgetTracker
    from tokenpak.companion.journal.store import JournalStore

    opened = []

    def tracked(connect):
        def open_and_note(store):
            connection = connect(store)
            opened.append((store, connection))
            return connection

        return open_and_note

    with pytest.MonkeyPatch.context() as patch:
        for store_class in (BudgetTracker, JournalStore):
            patch.setattr(store_class, "_connect", tracked(store_class._connect))
        yield
    for store, connection in opened:
        try:
            connection.close()
        except sqlite3.ProgrammingError:  # Only its own thread can close it.
            continue
        if store._write_conn is connection:
            store._write_conn = None  # A store that lives on opens a new one.


def _taxonomy_marker_for_path(nodeid: str) -> str:
    """Return the expected taxonomy marker name for a given test nodeid path."""
    for prefix, marker in TAXONOMY_DIR_RULES:
        if nodeid.startswith(prefix):
            return marker
    return TAXONOMY_DEFAULT


def pytest_collection_modifyitems(config, items):
    """Auto-apply taxonomy markers based on test file path.

    Per Std 30 §5 (R5) + Std 02 §13. Every collected test gets exactly one
    taxonomy marker. Explicit @pytest.mark.<taxonomy> markers are honored
    when they match the directory; mismatches fail collection.

    This avoids per-file edits across hundreds of test files (decision D8 in
    `2026-05-09-release-gate-trust-hardening-decisions.md`).
    """
    failures = []
    for item in items:
        # nodeid looks like "tests/path/test_foo.py::test_bar"
        nodeid = item.nodeid
        expected = _taxonomy_marker_for_path(nodeid)

        # Inspect existing taxonomy markers on the item
        explicit = {m.name for m in item.iter_markers() if m.name in TAXONOMY_NAMES}

        if not explicit:
            # No explicit taxonomy marker — auto-apply directory default
            item.add_marker(pytest.mark.__getattr__(expected))
        elif len(explicit) == 1:
            (got,) = tuple(explicit)
            if got != expected:
                failures.append(
                    f"{nodeid}: explicit @pytest.mark.{got} conflicts with "
                    f"directory-derived marker @pytest.mark.{expected} "
                    f"(rule: tests/_internal/->internal, tests/optional/->optional, "
                    f"tests/legacy/->legacy, otherwise->oss; see Std 02 §13)"
                )
        else:
            failures.append(
                f"{nodeid}: multiple taxonomy markers {sorted(explicit)} — "
                f"per Std 30 §5, every test MUST carry exactly one"
            )

    if failures:
        # Emit collectively as a single collection-time failure
        raise pytest.UsageError(
            "Taxonomy marker validation failed (Std 02 §13 + Std 30 §5):\n  "
            + "\n  ".join(failures[:20])
            + (f"\n  ... and {len(failures) - 20} more" if len(failures) > 20 else "")
        )
