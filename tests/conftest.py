"""
Pytest configuration for the tokenpak test suite.

Env-dependency markers (exclude these for a hermetic developer run):
  needs_proxy           — starts or connects to a real tokenpak ProxyServer/subprocess
  needs_webhook         — requires a live external API key (e.g. ANTHROPIC_API_KEY)
  needs_internal_alerts — requires tokenpak._internal.alerts (internal-only module)
  needs_cali_env        — requires a specific dev-host layout (/home/<user>/tokenpak)
  needs_fast_host       — timing-sensitive benchmark assertions; fail on slow/shared hosts

Hermetic developer run:
  pytest -m 'not needs_proxy and not needs_webhook and not needs_internal_alerts \\
             and not needs_cali_env and not needs_fast_host' --tb=short -q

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
import os as _os
import shutil as _shutil
import tempfile as _tempfile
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
# memory as well. Many tests create SQLite files there and commit with forced
# syncs; in the system temporary folder each of those is a small synchronous
# disk write, which slows the suite and adds load to a busy disk. When
# /dev/shm is a writable folder that allows running programs (tests run
# programs they write to ``tmp_path``), this run gets its own root there
# through PYTEST_DEBUG_TEMPROOT, which pytest reads when it makes its first
# test folder. Each test still gets its own folder below that root. The root
# is removed at exit, and a root that a killed run left behind is removed by
# the next run: the owning run holds a lock on a file in its root while it
# lives.
#
# The runner's choice wins: when PYTEST_DEBUG_TEMPROOT is in the environment
# (even empty), it is left to pytest, and when --basetemp is given, the root
# made here is removed before any test (see ``pytest_configure`` below). Either
# one keeps the folders of a failed run. TMPDIR, which other programs read
# too, is not such a choice; set PYTEST_DEBUG_TEMPROOT=$TMPDIR for that, or
# when /dev/shm is too small for a run. Without a usable /dev/shm, pytest uses
# the system temporary folder as before.
_TEMP_ROOT_ENV = "PYTEST_DEBUG_TEMPROOT"
_TEMP_ROOT_PREFIX = "tokenpak-pytest-root-"
_TEMP_ROOT_LOCK = ".tokenpak-run.lock"
# An unlocked root is left alone while its lock file is younger than this,
# which covers the moment between making a root and locking it.
_TEMP_ROOT_GRACE_SECONDS = 60
_OWN_TEMP_ROOT = None
_TEMP_ROOT_LOCK_FD = None
_TEMP_ROOT_CONFIGURED = False


def _remove_temp_root(root, owner_pid):
    """Remove a temporary root, also folders a test left read-only."""
    if _os.getpid() != owner_pid:
        # A forked child that runs exit handlers must leave its parent's root.
        return
    _shutil.rmtree(root, ignore_errors=True)
    if not _os.path.lexists(root):
        return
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


def _remove_stale_temp_roots(fcntl):
    """Remove the roots of this user's earlier runs that ended without exit handlers."""
    import stat as _stat
    import time

    for entry in list(_os.scandir(_shm)):
        if not entry.name.startswith(_TEMP_ROOT_PREFIX):
            continue
        try:
            if not entry.is_dir(follow_symlinks=False):
                continue
            if entry.stat(follow_symlinks=False).st_uid != _os.getuid():
                continue
            # A folder without the lock file was not made here; it stays.
            fd = _os.open(
                _os.path.join(entry.path, _TEMP_ROOT_LOCK),
                _os.O_RDONLY | _os.O_NOFOLLOW | _os.O_NONBLOCK,
            )
        except OSError:
            continue
        try:
            lock = _os.fstat(fd)
            if not _stat.S_ISREG(lock.st_mode):
                continue  # only a plain file is a lock made here
            if time.time() - lock.st_mtime < _TEMP_ROOT_GRACE_SECONDS:
                continue
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                continue  # its run is still going
            _remove_temp_root(entry.path, _os.getpid())
        finally:
            _os.close(fd)


def _make_temp_root():
    """Make and lock this run's root in /dev/shm; raise when that is not possible."""
    import fcntl

    if _os.statvfs(_shm).f_flag & getattr(_os, "ST_NOEXEC", 0):
        raise OSError("/dev/shm does not allow running programs")
    _remove_stale_temp_roots(fcntl)
    root = _tempfile.mkdtemp(prefix=f"{_TEMP_ROOT_PREFIX}{_os.getpid()}-", dir=_shm)
    try:
        fd = _os.open(_os.path.join(root, _TEMP_ROOT_LOCK), _os.O_RDWR | _os.O_CREAT | _os.O_EXCL)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            _os.close(fd)
            raise
    except OSError:
        _remove_temp_root(root, _os.getpid())
        raise
    return root, fd


if _TEMP_ROOT_ENV not in _os.environ and _shm.is_dir() and _os.access(_shm, _os.W_OK):
    try:
        _OWN_TEMP_ROOT, _TEMP_ROOT_LOCK_FD = _make_temp_root()
    except (ImportError, OSError):
        _OWN_TEMP_ROOT = None
    else:
        _os.environ[_TEMP_ROOT_ENV] = _OWN_TEMP_ROOT
        _atexit.register(_remove_temp_root, _OWN_TEMP_ROOT, _os.getpid())


def pytest_configure(config):
    """With the runner's --basetemp, drop this run's unused temporary root."""
    global _TEMP_ROOT_CONFIGURED
    if _TEMP_ROOT_CONFIGURED:
        # A pytest.main() run inside a test must not touch the outer run's root.
        return
    _TEMP_ROOT_CONFIGURED = True
    if _OWN_TEMP_ROOT is None or config.option.basetemp is None:
        return
    if _os.environ.get(_TEMP_ROOT_ENV) == _OWN_TEMP_ROOT:
        del _os.environ[_TEMP_ROOT_ENV]
    _remove_temp_root(_OWN_TEMP_ROOT, _os.getpid())


_os.environ["HOME"] = str(_FAKE_HOME)
# Windows equivalent — harmless elsewhere.
_os.environ["USERPROFILE"] = str(_FAKE_HOME)
for _name in tuple(_os.environ):
    if (
        _name.startswith("TOKENPAK_")
        and not _name.startswith("TOKENPAK_TEST_")
        and _name not in {"TOKENPAK_SNAPSHOT_GEN", "TOKENPAK_RENDER_PROBE"}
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


@pytest.fixture(scope="session", autouse=True)
def _isolate_user_home():
    """Expose the import-time fake home (see module-level block above)."""
    yield _FAKE_HOME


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
