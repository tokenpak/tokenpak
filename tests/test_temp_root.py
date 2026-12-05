"""Where pytest puts this suite's temporary folders (see tests/conftest.py).

When /dev/shm is a writable folder and the runner has not chosen a place, a
run gets its own pytest temporary root there and removes it at exit. A place
that the runner chose (PYTEST_DEBUG_TEMPROOT or --basetemp) is used as given
and kept. Without a usable /dev/shm the system temporary folder is used as
before.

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
from pathlib import Path

import pytest

# Each case starts a child pytest process.
pytestmark = pytest.mark.timeout(120)

REPO = Path(__file__).resolve().parents[1]
CHILD_TEST = "tests/test_temp_root.py::test_child_reports_temp_root"
REPORT_ENV = "TOKENPAK_TEST_TEMP_ROOT_REPORT"
ACTION_ENV = "TOKENPAK_TEST_TEMP_ROOT_ACTION"
TEMP_ROOT_ENV = "PYTEST_DEBUG_TEMPROOT"
SHM = Path("/dev/shm")
SHM_WRITABLE = SHM.is_dir() and os.access(SHM, os.W_OK)
ROOT_PREFIX = "tokenpak-pytest-root-"
PLUGIN = "temp_root_case_plugin"

needs_shm = pytest.mark.skipif(not SHM_WRITABLE, reason="needs a writable /dev/shm")


def _own_roots(pid: int) -> list[str]:
    """The pytest temporary roots that the conftest of process ``pid`` made."""
    if not SHM.is_dir():
        return []
    return sorted(str(path) for path in SHM.glob(f"{ROOT_PREFIX}{pid}-*"))


def _force_remove(path: Path) -> None:
    """Remove a leftover of a failed case, also folders left read-only."""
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
        "gettempdir": tempfile.gettempdir(),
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
            (locked / "outside-link").symlink_to(
                os.environ["TOKENPAK_TEST_TEMP_ROOT_OUTSIDE"], target_is_directory=True
            )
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
    Path(report).write_text(json.dumps(result), encoding="utf-8")


@pytest.fixture
def child_pids():
    """Pids of the child runs of a case; a root that one left is removed after the case."""
    pids: list[int] = []
    yield pids
    for pid in pids:
        for leftover in _own_roots(pid):
            _force_remove(Path(leftover))


def _run_child(
    tmp_path: Path,
    child_pids: list[int],
    *,
    env: dict[str, str] | None = None,
    args: tuple[str, ...] = (),
    plugin: str | None = None,
    action: str = "",
) -> dict:
    report = tmp_path / "report.json"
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
        plugin_dir = tmp_path / "plugin"
        plugin_dir.mkdir()
        (plugin_dir / f"{PLUGIN}.py").write_text(textwrap.dedent(plugin), encoding="utf-8")
        child_env["PYTHONPATH"] = os.pathsep.join(
            part for part in (str(plugin_dir), child_env.get("PYTHONPATH")) if part
        )
        args = ("-p", PLUGIN, *args)
    child_env.update(env or {})
    with subprocess.Popen(
        [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", *args, CHILD_TEST],
        cwd=REPO,
        env=child_env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    ) as proc:
        child_pids.append(proc.pid)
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


def _assert_system_temp(result: dict) -> None:
    assert result["env_present"] is False
    assert result["own_roots"] == []
    assert _under(result["tmp_path"], result["gettempdir"])


def test_tmp_path_is_in_memory_when_dev_shm_is_writable(tmp_path, child_pids):
    result = _run_child(tmp_path, child_pids)
    if not SHM_WRITABLE:
        _assert_system_temp(result)
        return
    root = result["env"]
    assert result["own_roots"] == [root]
    assert Path(root).parent == SHM
    assert _under(result["tmp_path"], root)
    assert _under(result["tmp_path"], SHM)
    # The run removes its own root at exit.
    assert not os.path.lexists(root)


@needs_shm
def test_root_is_removed_when_a_test_left_read_only_folders(tmp_path, child_pids):
    if os.geteuid() == 0:
        pytest.skip("root can remove read-only folders without changing them")
    result = _run_child(tmp_path, child_pids, action="read-only")
    assert result["own_roots"] == [result["env"]]
    assert not os.path.lexists(result["env"])


@needs_shm
def test_cleanup_leaves_folders_outside_the_root(tmp_path, child_pids):
    if os.geteuid() == 0:
        pytest.skip("root can remove read-only folders without changing them")
    outside = tmp_path / "outside"
    (outside / "inner").mkdir(parents=True)
    (outside / "inner" / "keep.txt").write_text("keep\n")
    outside.chmod(0o750)
    (outside / "inner").chmod(0o550)
    try:
        result = _run_child(
            tmp_path,
            child_pids,
            action="link",
            env={"TOKENPAK_TEST_TEMP_ROOT_OUTSIDE": str(outside)},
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
        if os.path.basename(os.fspath(path)) == "locked-a" and mode == 0o700:
            raise PermissionError(13, "Permission denied", os.fspath(path))
        return _chmod(path, mode, *args, **kwargs)


    os.chmod = chmod
"""


@needs_shm
def test_cleanup_goes_on_after_a_folder_it_cannot_open(tmp_path, child_pids):
    if os.geteuid() == 0:
        pytest.skip("root can remove read-only folders without changing them")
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


@pytest.mark.parametrize("with_basetemp", [False, True], ids=["env", "env-and-basetemp"])
def test_runner_temp_root_is_used_and_kept(tmp_path, child_pids, with_basetemp):
    runner_root = tmp_path / "runner-root"
    runner_root.mkdir()
    basetemp = tmp_path / "runner-basetemp"
    args = (f"--basetemp={basetemp}",) if with_basetemp else ()
    result = _run_child(tmp_path, child_pids, env={TEMP_ROOT_ENV: str(runner_root)}, args=args)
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
        result = _run_child(tmp_path, child_pids, args=(option,))
    else:
        result = _run_child(tmp_path, child_pids, env={"PYTEST_ADDOPTS": option})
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
    result = _run_child(tmp_path, child_pids, args=(f"--basetemp={basetemp}",), plugin=plugin)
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


@pytest.mark.parametrize(
    "plugin",
    [
        NO_SHM_PLUGIN,
        READ_ONLY_SHM_PLUGIN,
        FAILED_MKDTEMP_PLUGIN.replace("{code}", "ENOSPC"),
        FAILED_MKDTEMP_PLUGIN.replace("{code}", "EACCES"),
        FAILED_MKDTEMP_PLUGIN.replace("{code}", "EROFS"),
    ],
    ids=["no-dev-shm", "read-only-dev-shm", "full-dev-shm", "denied", "read-only-file-system"],
)
def test_system_temp_folder_without_a_usable_dev_shm(tmp_path, child_pids, plugin):
    result = _run_child(tmp_path, child_pids, plugin=plugin)
    _assert_system_temp(result)
