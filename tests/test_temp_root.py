"""Where pytest puts this suite's temporary folders (see tests/conftest.py).

When /dev/shm is a writable folder that allows running programs and the
runner has not chosen a place, a run gets its own pytest temporary root there
and removes it at exit; a root that a killed run left is removed by the next
run. A place that the runner chose (PYTEST_DEBUG_TEMPROOT or --basetemp) is
used as given and kept. Without a usable /dev/shm the system temporary folder
is used as before.

Each case starts a child pytest process through the normal entry point
(``python -m pytest``), so tests/conftest.py is imported as in a real run.
The child runs ``test_child_reports_temp_root`` below, which reports where
its ``tmp_path`` went; in a normal run that test skips.
"""

from __future__ import annotations

import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import textwrap
import time
from pathlib import Path

import pytest

# Each case starts a child pytest process.
pytestmark = pytest.mark.timeout(120)

REPO = Path(__file__).resolve().parents[1]
CHILD_TEST = "tests/test_temp_root.py::test_child_reports_temp_root"
REPORT_ENV = "TOKENPAK_TEST_TEMP_ROOT_REPORT"
ACTION_ENV = "TOKENPAK_TEST_TEMP_ROOT_ACTION"
RELEASE_ENV = "TOKENPAK_TEST_TEMP_ROOT_RELEASE"
OUTSIDE_ENV = "TOKENPAK_TEST_TEMP_ROOT_OUTSIDE"
TEMP_ROOT_ENV = "PYTEST_DEBUG_TEMPROOT"
SHM = Path("/dev/shm")
ROOT_PREFIX = "tokenpak-pytest-root-"
LOCK_NAME = ".tokenpak-run.lock"
PLUGIN = "temp_root_case_plugin"
AN_HOUR_AGO = 3600


def _shm_usable() -> bool:
    """The conftest's own rule: a writable /dev/shm that allows running programs."""
    if not (SHM.is_dir() and os.access(SHM, os.W_OK)):
        return False
    try:
        return not os.statvfs(SHM).f_flag & getattr(os, "ST_NOEXEC", 0)
    except OSError:
        return False


SHM_USABLE = _shm_usable()
needs_shm = pytest.mark.skipif(
    not SHM_USABLE, reason="needs a writable /dev/shm that allows running programs"
)
not_as_root = pytest.mark.skipif(
    hasattr(os, "geteuid") and os.geteuid() == 0,
    reason="root removes read-only folders without changing them",
)


def _own_roots(pid: int) -> list[str]:
    """The pytest temporary roots that the conftest of process ``pid`` made."""
    if not SHM.is_dir():
        return []
    return sorted(str(path) for path in SHM.glob(f"{ROOT_PREFIX}{pid}-*"))


def _lock_fds() -> int | None:
    """How many open descriptors of this process point at a root's lock file."""
    fd_dir = Path("/proc/self/fd")
    if not fd_dir.is_dir():
        return None
    count = 0
    for name in os.listdir(fd_dir):
        try:
            target = os.readlink(fd_dir / name)
        except OSError:
            continue
        count += LOCK_NAME in target
    return count


def _force_remove(path: Path) -> None:
    """Remove a leftover of a case, also folders left read-only."""
    if os.path.islink(path):
        path.unlink()
        return
    if not path.exists():
        return
    for dirpath, dirnames, _ in os.walk(path):
        for name in dirnames:
            child = os.path.join(dirpath, name)
            if not os.path.islink(child):
                os.chmod(child, 0o700)
    shutil.rmtree(path, ignore_errors=True)


def _under(path: str | Path, parent: str | Path) -> bool:
    return Path(path).resolve().is_relative_to(Path(parent).resolve())


def _backdate(path: str | Path, seconds: float = AN_HOUR_AGO) -> None:
    then = time.time() - seconds
    os.utime(path, (then, then))


def test_child_reports_temp_root(tmp_path):
    """Child side of the cases below: report this run's temporary root."""
    report = os.environ.get(REPORT_ENV)
    if not report:
        pytest.skip("runs only in the child pytest process that a case below starts")
    (tmp_path / "marker.txt").write_text("written by the child run\n")
    result = {
        "pid": os.getpid(),
        "tmp_path": str(tmp_path),
        "env_present": TEMP_ROOT_ENV in os.environ,
        "env": os.environ.get(TEMP_ROOT_ENV),
        "own_roots": _own_roots(os.getpid()),
        "lock_fds": _lock_fds(),
        "gettempdir": tempfile.gettempdir(),
        "home": os.environ.get("HOME"),
    }
    action = os.environ.get(ACTION_ENV, "")
    if action in {"read-only", "link"}:
        # Folders that a test made read-only, which a plain rmtree cannot empty.
        locked = tmp_path / "locked"
        (locked / "inner").mkdir(parents=True)
        (locked / "inner" / "state.db").write_bytes(b"x")
        (locked / "inner").chmod(0)
        if action == "link":
            # A link in a folder that the first removal cannot empty.
            (locked / "outside-link").symlink_to(os.environ[OUTSIDE_ENV], target_is_directory=True)
        locked.chmod(0o500)
    if action == "chmod-fails":
        # Two read-only folders; the plugin of the case refuses to open up the first.
        for name in ("locked-a", "locked-b"):
            locked = tmp_path / name
            locked.mkdir()
            (locked / "state.db").write_bytes(b"x")
            locked.chmod(0o500)
        result["locked_b"] = str(tmp_path / "locked-b")
    if action == "fork":
        pid = os.fork()
        if pid == 0:
            # A forked child that leaves through the exit handlers it inherited.
            try:
                import atexit

                atexit._run_exitfuncs()
            finally:
                os._exit(0)
        os.waitpid(pid, 0)
        result["root_kept_after_fork"] = os.path.isdir(os.environ[TEMP_ROOT_ENV])
    if action == "nested":
        # A pytest.main() run inside a test, with its own --basetemp.
        outer_root = os.environ[TEMP_ROOT_ENV]
        saved = {key: os.environ.pop(key) for key in (REPORT_ENV, ACTION_ENV)}
        try:
            os.environ[REPORT_ENV] = str(Path(report).with_name("inner-report.json"))
            code = pytest.main(
                ["-q", "-p", "no:cacheprovider", f"--basetemp={tmp_path / 'inner'}", CHILD_TEST]
            )
        finally:
            os.environ.update(saved)
        result["nested_exit"] = int(code)
        result["root_kept_after_nested"] = os.path.isdir(outer_root)
        result["env_after_nested"] = os.environ.get(TEMP_ROOT_ENV)
    partial = Path(report + ".part")
    partial.write_text(json.dumps(result), encoding="utf-8")
    os.replace(partial, report)
    if action == "wait":
        # Stay alive, holding the root, until the case releases or kills this run.
        deadline = time.monotonic() + 60
        while not os.path.exists(os.environ[RELEASE_ENV]) and time.monotonic() < deadline:
            time.sleep(0.05)


@pytest.fixture
def child_pids():
    """Pids of the child runs of a case; a root that one left is removed after the case."""
    pids: list[int] = []
    yield pids
    for pid in pids:
        for leftover in _own_roots(pid):
            _force_remove(Path(leftover))


@pytest.fixture
def planted():
    """Folders that a case puts into /dev/shm; removed after the case."""
    paths: list[Path] = []
    yield paths
    for path in paths:
        _force_remove(path)


def _start_child(
    workdir: Path,
    child_pids: list[int],
    *,
    env: dict[str, str] | None = None,
    args: tuple[str, ...] = (),
    plugin: str | None = None,
    action: str = "",
) -> tuple[subprocess.Popen, Path]:
    workdir.mkdir(parents=True, exist_ok=True)
    report = workdir / "report.json"
    child_env = {
        key: value
        for key, value in os.environ.items()
        # The child gets only the runner settings that a case gives it.
        if key not in {TEMP_ROOT_ENV, "PYTEST_ADDOPTS", "PYTEST_PLUGINS"}
    }
    child_env[REPORT_ENV] = str(report)
    if action:
        child_env[ACTION_ENV] = action
    if plugin is not None:
        plugin_dir = workdir / "plugin"
        plugin_dir.mkdir()
        (plugin_dir / f"{PLUGIN}.py").write_text(textwrap.dedent(plugin), encoding="utf-8")
        child_env["PYTHONPATH"] = os.pathsep.join(
            part for part in (str(plugin_dir), child_env.get("PYTHONPATH")) if part
        )
        args = ("-p", PLUGIN, *args)
    child_env.update(env or {})
    proc = subprocess.Popen(
        [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", *args, CHILD_TEST],
        cwd=REPO,
        env=child_env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    child_pids.append(proc.pid)
    return proc, report


def _finish_child(proc: subprocess.Popen, report: Path) -> dict:
    with proc:
        try:
            out, err = proc.communicate(timeout=100)
        except subprocess.TimeoutExpired:
            proc.kill()
            raise
    assert proc.returncode == 0, out + err
    assert "1 passed" in out, out
    result = json.loads(report.read_text(encoding="utf-8"))
    assert result["pid"] == proc.pid
    return result


def _wait_for_report(proc: subprocess.Popen, report: Path) -> dict:
    deadline = time.monotonic() + 60
    while not report.exists():
        if proc.poll() is not None:
            out, err = proc.communicate()
            pytest.fail(f"child run ended before its report: {out}{err}")
        assert time.monotonic() < deadline, "no report from the child run"
        time.sleep(0.05)
    return json.loads(report.read_text(encoding="utf-8"))


def _run_child(workdir: Path, child_pids: list[int], **kwargs) -> dict:
    return _finish_child(*_start_child(workdir, child_pids, **kwargs))


def _assert_system_temp(result: dict) -> None:
    assert result["env_present"] is False
    assert result["own_roots"] == []
    assert result["lock_fds"] in (0, None)
    assert _under(result["tmp_path"], result["gettempdir"])


def test_tmp_path_is_in_memory_when_dev_shm_is_usable(tmp_path, child_pids):
    result = _run_child(tmp_path, child_pids)
    if not SHM_USABLE:
        _assert_system_temp(result)
        return
    root = result["env"]
    assert result["own_roots"] == [root]
    assert Path(root).parent == SHM
    assert _under(result["tmp_path"], root)
    assert _under(result["tmp_path"], SHM)
    # The run holds the lock of its root while it lives ...
    assert result["lock_fds"] == 1
    # ... and removes the root at exit.
    assert not os.path.lexists(root)


@needs_shm
@not_as_root
def test_root_is_removed_when_a_test_left_read_only_folders(tmp_path, child_pids):
    result = _run_child(tmp_path, child_pids, action="read-only")
    assert result["own_roots"] == [result["env"]]
    assert not os.path.lexists(result["env"])


@needs_shm
@not_as_root
def test_cleanup_leaves_folders_outside_the_root(tmp_path, child_pids):
    outside = tmp_path / "outside"
    (outside / "inner").mkdir(parents=True)
    (outside / "inner" / "keep.txt").write_text("keep\n")
    outside.chmod(0o750)
    (outside / "inner").chmod(0o550)
    try:
        result = _run_child(
            tmp_path / "child", child_pids, action="link", env={OUTSIDE_ENV: str(outside)}
        )
        assert not os.path.lexists(result["env"])
        assert stat.S_IMODE(outside.stat().st_mode) == 0o750
        assert stat.S_IMODE((outside / "inner").stat().st_mode) == 0o550
        assert (outside / "inner" / "keep.txt").read_text() == "keep\n"
    finally:
        (outside / "inner").chmod(0o700)


REFUSED_CHMOD_PLUGIN = """
    import os

    _chmod = os.chmod


    def chmod(path, mode, *args, **kwargs):
        name = os.path.basename(os.fspath(path)) if isinstance(path, (str, os.PathLike)) else ""
        if name == "locked-a" and mode == 0o700:
            raise PermissionError(13, "Permission denied", os.fspath(path))
        return _chmod(path, mode, *args, **kwargs)


    os.chmod = chmod
"""


@needs_shm
@not_as_root
def test_cleanup_goes_on_after_a_folder_it_cannot_open(tmp_path, child_pids):
    result = _run_child(tmp_path, child_pids, action="chmod-fails", plugin=REFUSED_CHMOD_PLUGIN)
    # The folder that stayed read-only is left; everything else is removed.
    assert (Path(result["tmp_path"]) / "locked-a" / "state.db").is_file()
    assert not os.path.lexists(result["locked_b"])


@needs_shm
@pytest.mark.skipif(not hasattr(os, "fork"), reason="needs os.fork")
def test_forked_child_leaves_the_root_of_its_parent(tmp_path, child_pids):
    result = _run_child(tmp_path, child_pids, action="fork")
    assert result["root_kept_after_fork"] is True
    assert not os.path.lexists(result["env"])


@needs_shm
def test_nested_run_with_basetemp_leaves_the_outer_root(tmp_path, child_pids):
    result = _run_child(tmp_path, child_pids, action="nested")
    assert result["nested_exit"] == 0
    assert result["root_kept_after_nested"] is True
    assert result["env_after_nested"] == result["env"]
    assert not os.path.lexists(result["env"])


@needs_shm
def test_root_of_a_killed_run_is_removed_by_the_next_run(tmp_path, child_pids):
    proc, report = _start_child(
        tmp_path / "killed", child_pids, action="wait", env={RELEASE_ENV: str(tmp_path / "never")}
    )
    killed = _wait_for_report(proc, report)
    try:
        proc.kill()
        proc.communicate()
        root = killed["env"]
        # No exit handler ran, so the root is still there.
        assert os.path.isdir(root)
        _backdate(Path(root) / LOCK_NAME)
        following = _run_child(tmp_path / "next", child_pids)
        assert not os.path.lexists(root)
        assert following["own_roots"] == [following["env"]]
    finally:
        _force_remove(Path(killed["home"]))


@needs_shm
def test_root_of_a_running_run_is_kept(tmp_path, child_pids):
    release = tmp_path / "release"
    proc, report = _start_child(
        tmp_path / "running", child_pids, action="wait", env={RELEASE_ENV: str(release)}
    )
    try:
        running = _wait_for_report(proc, report)
        root = running["env"]
        _backdate(Path(root) / LOCK_NAME)
        other = _run_child(tmp_path / "other", child_pids)
        assert os.path.isdir(root)
        # The other run passed over the held root and still went to memory.
        assert other["own_roots"] == [other["env"]]
    finally:
        release.touch()
    _finish_child(proc, report)
    assert not os.path.lexists(root)


def _plant(planted: list[Path], *, lock: str, age: float, prefix: str = ROOT_PREFIX) -> Path:
    """A folder in /dev/shm shaped like a root that a run left behind."""
    folder = Path(tempfile.mkdtemp(prefix=f"{prefix}planted-", dir=SHM))
    planted.append(folder)
    locked = folder / "pytest-of-someone" / "locked"
    locked.mkdir(parents=True)
    (locked / "state.db").write_bytes(b"x")
    locked.chmod(0o500)
    lock_path = folder / LOCK_NAME
    if lock == "file":
        lock_path.touch()
    elif lock == "fifo":
        os.mkfifo(lock_path)
    elif lock == "folder":
        lock_path.mkdir()
    elif lock == "link":
        (folder / "real-lock").touch()
        lock_path.symlink_to(folder / "real-lock")
    if lock != "none":
        _backdate(lock_path, age)
    return folder


@needs_shm
@not_as_root
def test_next_run_removes_a_stale_root(tmp_path, child_pids, planted):
    stale = _plant(planted, lock="file", age=AN_HOUR_AGO)
    result = _run_child(tmp_path, child_pids)
    assert not os.path.lexists(stale)
    assert result["own_roots"] == [result["env"]]


OTHER_USER_PLUGIN = """
    import os
    import time

    # As the conftest sees them at import: another user's folders, an hour
    # later. The planted lock file is new, so other runs on the machine leave
    # it alone. pytest checks the real owner of its own folders later, so
    # configure restores both.
    _getuid = os.getuid
    _time = time.time
    os.getuid = lambda: _getuid() + 1
    time.time = lambda: _time() + 3600


    def pytest_configure(config):
        os.getuid = _getuid
        time.time = _time
"""


@needs_shm
@pytest.mark.parametrize(
    ("lock", "age", "prefix", "plugin"),
    [
        ("none", AN_HOUR_AGO, ROOT_PREFIX, None),
        ("file", 0, ROOT_PREFIX, None),
        ("file", AN_HOUR_AGO, "tokenpak-pytest-other-", None),
        ("file", 0, ROOT_PREFIX, OTHER_USER_PLUGIN),
        ("fifo", AN_HOUR_AGO, ROOT_PREFIX, None),
        ("folder", AN_HOUR_AGO, ROOT_PREFIX, None),
        ("link", AN_HOUR_AGO, ROOT_PREFIX, None),
    ],
    ids=[
        "no-lock-file",
        "lock-file-just-made",
        "other-name",
        "other-user",
        "lock-is-a-fifo",
        "lock-is-a-folder",
        "lock-is-a-link",
    ],
)
def test_next_run_keeps_folders_that_are_not_stale_roots(
    tmp_path, child_pids, planted, lock, age, prefix, plugin
):
    folder = _plant(planted, lock=lock, age=age, prefix=prefix)
    result = _run_child(tmp_path, child_pids, plugin=plugin)
    assert (folder / "pytest-of-someone" / "locked" / "state.db").is_file()
    # The folder was looked at and passed over; the run still went to memory.
    assert result["own_roots"] == [result["env"]]


@needs_shm
@not_as_root
def test_next_run_leaves_a_link_named_like_a_root(tmp_path, child_pids, planted):
    target = tmp_path / "target"
    (target / "inner").mkdir(parents=True)
    (target / LOCK_NAME).touch()
    _backdate(target / LOCK_NAME)
    (target / "inner").chmod(0o550)
    link = SHM / f"{ROOT_PREFIX}planted-link-{os.getpid()}-{tmp_path.name}"
    link.symlink_to(target, target_is_directory=True)
    planted.append(link)
    try:
        result = _run_child(tmp_path / "child", child_pids)
        assert result["own_roots"] == [result["env"]]
        assert link.is_symlink()
        assert (target / LOCK_NAME).is_file()
        assert stat.S_IMODE((target / "inner").stat().st_mode) == 0o550
    finally:
        (target / "inner").chmod(0o700)


@pytest.mark.parametrize("with_basetemp", [False, True], ids=["env", "env-and-basetemp"])
def test_runner_temp_root_is_used_and_kept(tmp_path, child_pids, with_basetemp):
    runner_root = tmp_path / "runner-root"
    runner_root.mkdir()
    basetemp = tmp_path / "runner-basetemp"
    args = (f"--basetemp={basetemp}",) if with_basetemp else ()
    result = _run_child(
        tmp_path / "child", child_pids, env={TEMP_ROOT_ENV: str(runner_root)}, args=args
    )
    assert result["env"] == str(runner_root)
    assert result["own_roots"] == []
    child_tmp = Path(result["tmp_path"])
    if with_basetemp:
        assert _under(child_tmp, basetemp)
        assert list(runner_root.iterdir()) == []
    else:
        assert _under(child_tmp, runner_root)
    # Nothing of the runner's place is removed at exit.
    assert (child_tmp / "marker.txt").is_file()
    assert runner_root.is_dir()


@pytest.mark.parametrize("form", ["option", "PYTEST_ADDOPTS"])
def test_runner_basetemp_is_used_and_kept(tmp_path, child_pids, form):
    basetemp = tmp_path / "runner-basetemp"
    option = f"--basetemp={basetemp}"
    if form == "option":
        result = _run_child(tmp_path / "child", child_pids, args=(option,))
    else:
        result = _run_child(tmp_path / "child", child_pids, env={"PYTEST_ADDOPTS": option})
    child_tmp = Path(result["tmp_path"])
    assert _under(child_tmp, basetemp)
    assert (child_tmp / "marker.txt").is_file()
    # The run's own root is dropped before any test, so children of the run
    # do not inherit it either.
    assert result["env_present"] is False
    assert result["own_roots"] == []


def test_basetemp_keeps_a_value_another_plugin_set(tmp_path, child_pids):
    other = tmp_path / "other-root"
    other.mkdir()
    plugin = f"""
        import os

        import pytest


        @pytest.hookimpl(tryfirst=True)
        def pytest_configure(config):
            os.environ["{TEMP_ROOT_ENV}"] = {str(other)!r}
    """
    basetemp = tmp_path / "runner-basetemp"
    result = _run_child(
        tmp_path / "child", child_pids, args=(f"--basetemp={basetemp}",), plugin=plugin
    )
    assert result["env"] == str(other)
    assert result["own_roots"] == []
    assert _under(result["tmp_path"], basetemp)


def test_blank_runner_value_is_left_to_pytest(tmp_path, child_pids):
    result = _run_child(tmp_path, child_pids, env={TEMP_ROOT_ENV: ""})
    assert result["env_present"] is True
    assert result["env"] == ""
    assert result["own_roots"] == []
    # pytest reads a blank value as unset and uses the system temporary folder.
    assert _under(result["tmp_path"], result["gettempdir"])


NO_SHM_PLUGIN = """
    import pathlib

    _is_dir = pathlib.Path.is_dir


    def is_dir(self, *args, **kwargs):
        if str(self) == "/dev/shm":
            return False
        return _is_dir(self, *args, **kwargs)


    pathlib.Path.is_dir = is_dir
    pathlib.PosixPath.is_dir = is_dir
"""

READ_ONLY_SHM_PLUGIN = """
    import os

    _access = os.access


    def access(path, mode, *args, **kwargs):
        if isinstance(path, (str, os.PathLike)) and os.fspath(path) == "/dev/shm":
            if mode & os.W_OK:
                return False
        return _access(path, mode, *args, **kwargs)


    os.access = access
"""

NOEXEC_SHM_PLUGIN = """
    import os
    import types

    _statvfs = os.statvfs


    def statvfs(path):
        result = _statvfs(path)
        if isinstance(path, (str, os.PathLike)) and os.fspath(path) == "/dev/shm":
            return types.SimpleNamespace(f_flag=result.f_flag | os.ST_NOEXEC)
        return result


    os.statvfs = statvfs
"""

FAILED_STATVFS_PLUGIN = """
    import errno
    import os

    _statvfs = os.statvfs


    def statvfs(path):
        if isinstance(path, (str, os.PathLike)) and os.fspath(path) == "/dev/shm":
            raise OSError(errno.EIO, os.strerror(errno.EIO))
        return _statvfs(path)


    os.statvfs = statvfs
"""

FAILED_LISTING_PLUGIN = """
    import errno
    import os

    _scandir = os.scandir


    def scandir(path="."):
        if isinstance(path, (str, os.PathLike)) and os.fspath(path) == "/dev/shm":
            raise OSError(errno.EACCES, os.strerror(errno.EACCES))
        return _scandir(path)


    os.scandir = scandir
"""

NO_FCNTL_PLUGIN = """
    import sys

    sys.modules["fcntl"] = None
"""

FAILED_MKDTEMP_PLUGIN = """
    import errno
    import os
    import tempfile

    _mkdtemp = tempfile.mkdtemp


    def mkdtemp(suffix=None, prefix=None, dir=None):
        if prefix is not None and str(prefix).startswith("tokenpak-pytest-root-"):
            raise OSError(errno.{code}, os.strerror(errno.{code}))
        return _mkdtemp(suffix, prefix, dir)


    tempfile.mkdtemp = mkdtemp
"""

FAILED_LOCK_FILE_PLUGIN = """
    import errno
    import os

    _open = os.open


    def open_(path, flags, *args, **kwargs):
        name = os.path.basename(os.fspath(path)) if isinstance(path, (str, os.PathLike)) else ""
        if name == ".tokenpak-run.lock" and flags & os.O_CREAT:
            raise OSError(errno.ENOSPC, os.strerror(errno.ENOSPC))
        return _open(path, flags, *args, **kwargs)


    os.open = open_
"""

FAILED_FLOCK_PLUGIN = """
    import errno
    import fcntl
    import os


    def flock(fd, operation):
        raise OSError(errno.ENOLCK, os.strerror(errno.ENOLCK))


    fcntl.flock = flock
"""


@pytest.mark.parametrize(
    "plugin",
    [
        NO_SHM_PLUGIN,
        READ_ONLY_SHM_PLUGIN,
        NOEXEC_SHM_PLUGIN,
        FAILED_STATVFS_PLUGIN,
        FAILED_LISTING_PLUGIN,
        NO_FCNTL_PLUGIN,
        FAILED_MKDTEMP_PLUGIN.replace("{code}", "ENOSPC"),
        FAILED_MKDTEMP_PLUGIN.replace("{code}", "EACCES"),
        FAILED_LOCK_FILE_PLUGIN,
        FAILED_FLOCK_PLUGIN,
    ],
    ids=[
        "no-dev-shm",
        "read-only-dev-shm",
        "noexec-dev-shm",
        "statvfs-fails",
        "listing-fails",
        "no-fcntl",
        "root-not-made-ENOSPC",
        "root-not-made-EACCES",
        "lock-file-not-made",
        "lock-not-taken",
    ],
)
def test_system_temp_folder_without_a_usable_dev_shm(tmp_path, child_pids, plugin):
    result = _run_child(tmp_path, child_pids, plugin=plugin)
    # A root that could not be completed is not left behind either.
    _assert_system_temp(result)
