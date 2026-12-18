"""Where pytest puts this suite's temporary folders (see tests/conftest.py).

When /dev/shm is a writable folder that allows running programs and the
runner has not chosen a place, a run gets its own pytest temporary root there
and removes it at exit; a root that a killed run left is kept by later
runs. A place that the runner chose (PYTEST_DEBUG_TEMPROOT or --basetemp) is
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
import shlex
import shutil
import stat
import subprocess
import sys
import sysconfig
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
ROOTS_ENV = "TOKENPAK_TEST_TEMP_ROOT_CREATED"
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
    except (AttributeError, OSError):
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


def _force_remove(path: Path) -> None:
    """Remove a leftover of a case, also folders left read-only."""
    if os.path.islink(path):
        path.unlink()
        return
    if not path.exists():
        return
    path.chmod(0o700)
    for dirpath, dirnames, _ in os.walk(path):
        for name in dirnames:
            child = os.path.join(dirpath, name)
            if not os.path.islink(child):
                os.chmod(child, 0o700)
    shutil.rmtree(path, ignore_errors=True)


def _under(path: str | Path, parent: str | Path) -> bool:
    return Path(path).resolve().is_relative_to(Path(parent).resolve())


def _backdate(path: str | Path) -> None:
    then = time.time() - AN_HOUR_AGO
    os.utime(path, (then, then))


def _record_child_root(path: Path) -> None:
    info = path.lstat()
    with Path(os.environ[ROOTS_ENV]).open("a", encoding="utf-8") as handle:
        handle.write(json.dumps([str(path), info.st_dev, info.st_ino]) + "\n")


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
        "created_roots": [
            json.loads(line)[0]
            for line in Path(os.environ[ROOTS_ENV]).read_text(encoding="utf-8").splitlines()
        ],
        "gettempdir": tempfile.gettempdir(),
        "home": os.environ.get("HOME"),
    }
    action = os.environ.get(ACTION_ENV, "")
    if action == "read-only-root":
        Path(os.environ[TEMP_ROOT_ENV]).chmod(0o500)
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
    if action in {
        "replace-root-link",
        "replace-root-folder",
        "remove-root",
        "replace-during-cleanup",
    }:
        root = Path(os.environ[TEMP_ROOT_ENV])
        moved = root.with_name(root.name + "-moved")
        result["moved_root"] = str(moved)
        if action == "replace-during-cleanup":
            original_rmtree = shutil.rmtree

            def rmtree(path, *args, **kwargs):
                if os.fspath(path) == str(root) and not root.is_symlink():
                    root.rename(moved)
                    _record_child_root(moved)
                    root.symlink_to(os.environ[OUTSIDE_ENV], target_is_directory=True)
                    _record_child_root(root)
                    return
                return original_rmtree(path, *args, **kwargs)

            shutil.rmtree = rmtree
        else:
            root.rename(moved)
            _record_child_root(moved)
            if action == "replace-root-link":
                root.symlink_to(os.environ[OUTSIDE_ENV], target_is_directory=True)
                _record_child_root(root)
            elif action == "replace-root-folder":
                root.mkdir()
                _record_child_root(root)
                (root / "keep.txt").write_text("replacement\n")
    partial = Path(report + ".part")
    partial.write_text(json.dumps(result), encoding="utf-8")
    os.replace(partial, report)
    if action == "wait":
        # Stay alive, holding the root, until the case releases or kills this run.
        deadline = time.monotonic() + 60
        while not os.path.exists(os.environ[RELEASE_ENV]) and time.monotonic() < deadline:
            time.sleep(0.05)


def _cleanup_child_roots(reports: list[Path]) -> None:
    """Clean only recorded creations, never older roots with a reused PID."""
    for report in reports:
        if not report.is_file():
            continue
        for line in report.read_text(encoding="utf-8").splitlines():
            name, device, inode = json.loads(line)
            path = Path(name)
            try:
                info = path.lstat()
            except FileNotFoundError:
                continue
            if (info.st_dev, info.st_ino) == (device, inode):
                _force_remove(path)


@pytest.fixture
def child_roots():
    """Exact roots created by child runs; clean leftovers after each case."""
    reports: list[Path] = []
    yield reports
    _cleanup_child_roots(reports)


@pytest.fixture
def planted():
    """Folders that a case puts into /dev/shm; removed after the case."""
    paths: list[Path] = []
    yield paths
    for path in paths:
        _force_remove(path)


def _start_child(
    workdir: Path,
    child_roots: list[Path],
    *,
    env: dict[str, str] | None = None,
    args: tuple[str, ...] = (),
    plugin: str | None = None,
    action: str = "",
    console: bool = False,
) -> tuple[subprocess.Popen, Path]:
    workdir.mkdir(parents=True, exist_ok=True)
    report = workdir / "report.json"
    roots_report = workdir / "created-roots.jsonl"
    child_env = {
        key: value
        for key, value in os.environ.items()
        # The child gets only the runner settings that a case gives it.
        if key not in {TEMP_ROOT_ENV, "PYTEST_ADDOPTS", "PYTEST_PLUGINS"}
    }
    child_env[REPORT_ENV] = str(report)
    child_env[ROOTS_ENV] = str(roots_report)
    if action:
        child_env[ACTION_ENV] = action
    bootstrap = f"""
        import json
        import os
        import tempfile

        # Windows console scripts and virtual environments can start Python
        # through one or two launchers. Report the interpreter PID independently
        # over the subprocess pipe to validate the JSON file that it produced.
        def pytest_terminal_summary(terminalreporter):
            terminalreporter.write_line(f"temp-root interpreter pid={{os.getpid()}}")


        _root_lstat = os.lstat
        _roots_report = {str(roots_report)!r}
        try:
            with open(_roots_report, "a", encoding="utf-8"):
                pass
        except OSError as error:
            raise RuntimeError("cannot record child temp roots") from error
    """
    tracker = f"""
        _root_mkdtemp = tempfile.mkdtemp

        def tracked_mkdtemp(*args, **kwargs):
            path = _root_mkdtemp(*args, **kwargs)
            if kwargs.get("prefix", "").startswith({ROOT_PREFIX!r}):
                try:
                    info = _root_lstat(path)
                    with open(_roots_report, "a", encoding="utf-8") as handle:
                        handle.write(json.dumps([path, info.st_dev, info.st_ino]) + "\\n")
                except OSError as error:
                    raise RuntimeError("cannot record child temp roots") from error
            return path

        tempfile.mkdtemp = tracked_mkdtemp
    """
    plugin = "\n".join(textwrap.dedent(part) for part in (bootstrap, plugin or "", tracker))
    plugin_dir = workdir / "plugin"
    plugin_dir.mkdir()
    (plugin_dir / f"{PLUGIN}.py").write_text(textwrap.dedent(plugin), encoding="utf-8")
    child_env["PYTHONPATH"] = os.pathsep.join(
        part for part in (str(plugin_dir), child_env.get("PYTHONPATH")) if part
    )
    args = ("-p", PLUGIN, *args)
    child_env.update(env or {})
    proc = subprocess.Popen(
        [
            *(
                [
                    str(
                        Path(sysconfig.get_path("scripts"))
                        / ("pytest.exe" if os.name == "nt" else "pytest")
                    )
                ]
                if console
                else [sys.executable, "-m", "pytest"]
            ),
            "-q",
            "-p",
            "no:cacheprovider",
            *args,
            CHILD_TEST,
        ],
        cwd=REPO,
        env=child_env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    child_roots.append(roots_report)
    return proc, report


def _finish_child(proc: subprocess.Popen, report: Path) -> dict:
    with proc:
        try:
            out, err = proc.communicate(timeout=100)
        except subprocess.TimeoutExpired:
            proc.kill()
            raise
    assert proc.returncode == 0, out + err
    assert "Exception ignored in atexit callback" not in err, err
    assert "1 passed" in out, out
    result = json.loads(report.read_text(encoding="utf-8"))
    assert f"temp-root interpreter pid={result['pid']}" in out.splitlines(), out
    if os.name != "nt":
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


def _run_child(workdir: Path, child_roots: list[Path], **kwargs) -> dict:
    return _finish_child(*_start_child(workdir, child_roots, **kwargs))


def test_child_report_write_failure_is_not_silenced(tmp_path, child_roots):
    blocked = tmp_path / "report.json.part"
    blocked.mkdir()
    proc, _ = _start_child(tmp_path, child_roots)
    with proc:
        out, err = proc.communicate(timeout=100)
    assert proc.returncode == 1, out + err
    assert "IsADirectoryError" in out or "PermissionError" in out


@needs_shm
@pytest.mark.parametrize("phase", ["initial", "append"])
def test_child_root_record_write_failure_is_not_silenced(tmp_path, child_roots, phase):
    record = tmp_path / "created-roots.jsonl"
    created = tmp_path / "known-creation"
    existing = set(SHM.glob(f"{ROOT_PREFIX}*"))
    plugin = None
    if phase == "initial":
        record.mkdir()
    else:
        plugin = f"""
            from pathlib import Path
            _before_record_failure = tempfile.mkdtemp
            def create_then_block_record(*args, **kwargs):
                path = _before_record_failure(*args, **kwargs)
                if kwargs.get("prefix", "").startswith({ROOT_PREFIX!r}):
                    Path({str(created)!r}).write_text(path, encoding="utf-8")
                    Path(_roots_report).unlink()
                    Path(_roots_report).mkdir()
                return path
            tempfile.mkdtemp = create_then_block_record

            def pytest_configure(config):
                tempfile.mkdtemp(prefix=f"{ROOT_PREFIX}{{os.getpid()}}-record-probe-", dir={str(SHM)!r})
        """
    proc, _ = _start_child(tmp_path, child_roots, plugin=plugin)
    try:
        with proc:
            out, err = proc.communicate(timeout=100)
        assert proc.returncode != 0, out + err
        assert "cannot record child temp roots" in out + err
        if phase == "initial":
            assert not (set(map(Path, _own_roots(proc.pid))) - existing)
    finally:
        if created.is_file():
            _force_remove(Path(created.read_text(encoding="utf-8")))


@needs_shm
def test_child_cleanup_keeps_a_retained_root_with_reused_pid(tmp_path, child_roots):
    retained_report = tmp_path / "retained-path"
    plugin = f"""
        from pathlib import Path
        retained = Path(tempfile.mkdtemp(prefix=f"{ROOT_PREFIX}{{os.getpid()}}-retained-", dir={str(SHM)!r}))
        (retained / "keep.txt").write_text("retained")
        Path({str(retained_report)!r}).write_text(str(retained), encoding="utf-8")
    """
    try:
        _run_child(tmp_path / "child", child_roots, plugin=plugin)
        retained = Path(retained_report.read_text(encoding="utf-8"))
        _cleanup_child_roots(child_roots)
        assert (retained / "keep.txt").read_text() == "retained"
    finally:
        if retained_report.is_file():
            _force_remove(Path(retained_report.read_text(encoding="utf-8")))


@pytest.mark.parametrize("replacement", [False, True], ids=["read-only", "replacement"])
def test_child_cleanup_uses_recorded_identity(tmp_path, replacement):
    root = tmp_path / "created"
    root.mkdir()
    info = root.lstat()
    report = tmp_path / "created-roots.jsonl"
    report.write_text(json.dumps([str(root), info.st_dev, info.st_ino]) + "\n", encoding="utf-8")
    if replacement:
        root.rename(tmp_path / "original")
        root.mkdir()
    (root / "keep.txt").write_text("data")
    root.chmod(0o500)
    try:
        _cleanup_child_roots([report])
        if replacement:
            assert (root / "keep.txt").read_text() == "data"
        else:
            assert not root.exists()
    finally:
        if root.exists():
            root.chmod(0o700)


def _assert_system_temp(result: dict) -> None:
    assert result["env_present"] is False
    assert result["own_roots"] == []
    assert _under(result["tmp_path"], result["gettempdir"])


@pytest.mark.parametrize("console", [False, True], ids=["module", "console"])
def test_tmp_path_is_in_memory_when_dev_shm_is_usable(tmp_path, child_roots, console):
    result = _run_child(tmp_path, child_roots, console=console)
    if not SHM_USABLE:
        _assert_system_temp(result)
        return
    root = result["env"]
    assert result["created_roots"] == [root]
    assert result["own_roots"] == [root]
    assert Path(root).parent == SHM
    assert _under(result["tmp_path"], root)
    assert _under(result["tmp_path"], SHM)
    # The run removes only its own root at exit.
    assert not os.path.lexists(root)


@needs_shm
@not_as_root
def test_root_is_removed_when_a_test_left_read_only_folders(tmp_path, child_roots):
    result = _run_child(tmp_path, child_roots, action="read-only")
    assert result["own_roots"] == [result["env"]]
    assert not os.path.lexists(result["env"])


@needs_shm
@not_as_root
@pytest.mark.parametrize("refused", [False, True], ids=["writable-again", "chmod-refused"])
def test_cleanup_of_a_read_only_root(tmp_path, child_roots, refused):
    plugin = """
        import os
        _chmod = os.chmod
        def chmod(path, mode, *args, **kwargs):
            if isinstance(path, str) and os.path.basename(path).startswith("tokenpak-pytest-root-") and mode == 0o700:
                raise PermissionError("root chmod refused")
            return _chmod(path, mode, *args, **kwargs)
        os.chmod = chmod
    """
    result = _run_child(
        tmp_path, child_roots, action="read-only-root", plugin=plugin if refused else None
    )
    root = Path(result["env"])
    if refused:
        assert root.is_dir()
        root.chmod(0o700)
    else:
        assert not root.exists()


@needs_shm
@not_as_root
def test_cleanup_leaves_folders_outside_the_root(tmp_path, child_roots):
    outside = tmp_path / "outside"
    (outside / "inner").mkdir(parents=True)
    (outside / "inner" / "keep.txt").write_text("keep\n")
    outside.chmod(0o750)
    (outside / "inner").chmod(0o550)
    try:
        result = _run_child(
            tmp_path / "child", child_roots, action="link", env={OUTSIDE_ENV: str(outside)}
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
def test_cleanup_goes_on_after_a_folder_it_cannot_open(tmp_path, child_roots):
    result = _run_child(tmp_path, child_roots, action="chmod-fails", plugin=REFUSED_CHMOD_PLUGIN)
    # The folder that stayed read-only is left; everything else is removed.
    assert (Path(result["tmp_path"]) / "locked-a" / "state.db").is_file()
    assert not os.path.lexists(result["locked_b"])


@needs_shm
@pytest.mark.skipif(not hasattr(os, "fork"), reason="needs os.fork")
def test_forked_child_leaves_the_root_of_its_parent(tmp_path, child_roots):
    result = _run_child(tmp_path, child_roots, action="fork")
    assert result["root_kept_after_fork"] is True
    assert not os.path.lexists(result["env"])


@needs_shm
def test_nested_run_with_basetemp_leaves_the_outer_root(tmp_path, child_roots):
    result = _run_child(tmp_path, child_roots, action="nested")
    assert result["nested_exit"] == 0
    assert result["root_kept_after_nested"] is True
    assert result["env_after_nested"] == result["env"]
    assert not os.path.lexists(result["env"])


@needs_shm
@pytest.mark.parametrize(
    "action", ["replace-root-link", "replace-root-folder", "remove-root", "replace-during-cleanup"]
)
def test_cleanup_keeps_a_replacement_at_its_original_path(tmp_path, child_roots, action):
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "keep.txt").write_text("outside\n")
    (outside / "inner").mkdir(mode=0o550)
    result = _run_child(
        tmp_path / "child", child_roots, action=action, env={OUTSIDE_ENV: str(outside)}
    )
    root = Path(result["env"])
    if action in {"replace-root-link", "replace-during-cleanup"}:
        assert root.is_symlink()
    elif action == "replace-root-folder":
        assert (root / "keep.txt").read_text() == "replacement\n"
    else:
        assert not root.exists()
    assert (outside / "keep.txt").read_text() == "outside\n"
    assert stat.S_IMODE((outside / "inner").stat().st_mode) == 0o550
    assert Path(result["moved_root"]).is_dir()


@needs_shm
def test_root_of_a_killed_run_is_kept_by_the_next_run(tmp_path, child_roots):
    proc, report = _start_child(
        tmp_path / "killed", child_roots, action="wait", env={RELEASE_ENV: str(tmp_path / "never")}
    )
    killed = _wait_for_report(proc, report)
    try:
        proc.kill()
        proc.communicate()
        root = killed["env"]
        # No exit handler ran, so the root is still there.
        assert os.path.isdir(root)
        following = _run_child(tmp_path / "next", child_roots)
        assert (Path(killed["tmp_path"]) / "marker.txt").is_file()
        assert following["own_roots"] == [following["env"]]
    finally:
        _force_remove(Path(killed["home"]))
    _cleanup_child_roots(child_roots)
    assert not os.path.lexists(root)


@needs_shm
def test_root_of_a_running_run_is_kept(tmp_path, child_roots):
    release = tmp_path / "release"
    proc, report = _start_child(
        tmp_path / "running", child_roots, action="wait", env={RELEASE_ENV: str(release)}
    )
    try:
        running = _wait_for_report(proc, report)
        root = running["env"]
        other = _run_child(tmp_path / "other", child_roots)
        assert os.path.isdir(root)
        # The other run passed over the held root and still went to memory.
        assert other["own_roots"] == [other["env"]]
    finally:
        release.touch()
    _finish_child(proc, report)
    assert not os.path.lexists(root)


def _plant(planted: list[Path]) -> Path:
    """Retained legacy root with the old, unlocked regular lock file."""
    folder = Path(tempfile.mkdtemp(prefix=f"{ROOT_PREFIX}planted-", dir=SHM))
    planted.append(folder)
    locked = folder / "pytest-of-someone" / "locked"
    locked.mkdir(parents=True)
    (locked / "state.db").write_bytes(b"x")
    locked.chmod(0o500)
    lock_path = folder / LOCK_NAME
    lock_path.touch()
    _backdate(lock_path)
    return folder


@needs_shm
@not_as_root
def test_next_run_leaves_a_link_named_like_a_root(tmp_path, child_roots, planted):
    target = tmp_path / "target"
    (target / "inner").mkdir(parents=True)
    (target / LOCK_NAME).touch()
    _backdate(target / LOCK_NAME)
    (target / "inner").chmod(0o550)
    link = SHM / f"{ROOT_PREFIX}planted-link-{os.getpid()}-{tmp_path.name}"
    link.symlink_to(target, target_is_directory=True)
    planted.append(link)
    try:
        result = _run_child(tmp_path / "child", child_roots)
        assert result["own_roots"] == [result["env"]]
        assert link.is_symlink()
        assert (target / LOCK_NAME).is_file()
        assert stat.S_IMODE((target / "inner").stat().st_mode) == 0o550
    finally:
        (target / "inner").chmod(0o700)


@pytest.mark.parametrize("with_basetemp", [False, True], ids=["env", "env-and-basetemp"])
def test_runner_temp_root_is_used_and_kept(tmp_path, child_roots, with_basetemp):
    runner_root = tmp_path / "runner-root"
    runner_root.mkdir()
    basetemp = tmp_path / "runner-basetemp"
    args = (f"--basetemp={basetemp}",) if with_basetemp else ()
    result = _run_child(
        tmp_path / "child", child_roots, env={TEMP_ROOT_ENV: str(runner_root)}, args=args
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


@pytest.mark.parametrize(
    "form",
    [
        "option",
        "PYTEST_ADDOPTS",
        "pytest.ini",
        "tox.ini",
        "setup.cfg",
        "pyproject.toml",
        "pytest.toml",
    ],
)
def test_runner_basetemp_is_used_and_kept(tmp_path, child_roots, form):
    basetemp = tmp_path / "runner basetemp"
    option = f"--basetemp={basetemp}"
    attempts = tmp_path / "automatic-root-attempts"
    plugin = f"""
        import tempfile
        from pathlib import Path

        _mkdtemp = tempfile.mkdtemp

        def mkdtemp(*args, **kwargs):
            if kwargs.get("prefix", "").startswith("{ROOT_PREFIX}"):
                Path({str(attempts)!r}).touch()
            return _mkdtemp(*args, **kwargs)

        tempfile.mkdtemp = mkdtemp
    """
    args = ()
    env = {}
    if form == "option":
        args = ("--basetemp", str(basetemp))
    elif form == "PYTEST_ADDOPTS":
        env = {"PYTEST_ADDOPTS": shlex.quote(option)}
    else:
        config = tmp_path / form
        if form in {"pyproject.toml", "pytest.toml"}:
            section = "tool.pytest.ini_options" if form == "pyproject.toml" else "pytest"
            config.write_text(f"[{section}]\naddopts = [{json.dumps(option)}]\n", encoding="utf-8")
        else:
            section = "tool:pytest" if form == "setup.cfg" else "pytest"
            config.write_text(f"[{section}]\naddopts = {shlex.quote(option)}\n", encoding="utf-8")
        args = ("-c", str(config))
    result = _run_child(tmp_path / "child", child_roots, args=args, env=env, plugin=plugin)
    child_tmp = Path(result["tmp_path"])
    assert _under(child_tmp, basetemp)
    assert (child_tmp / "marker.txt").is_file()
    # No unused automatic root was created, even briefly.
    assert not attempts.exists()
    assert result["env_present"] is False
    assert result["own_roots"] == []


@needs_shm
@pytest.mark.parametrize("override", ["default", "env", "basetemp", "addopts", "config"])
def test_retained_old_root_survives_subsequent_runs(tmp_path, child_roots, planted, override):
    retained = _plant(planted)
    sentinel = retained / "pytest-of-someone" / "locked" / "state.db"
    args = ()
    env = {}
    if override == "env":
        env[TEMP_ROOT_ENV] = str(retained)
    elif override in {"basetemp", "addopts", "config"}:
        # Reuse a previous automatic root for retained artifacts. Pytest owns
        # only this explicit child basetemp; its siblings must survive.
        option = f"--basetemp={retained / 'explicit-child'}"
        if override == "basetemp":
            args = (option,)
        elif override == "addopts":
            env["PYTEST_ADDOPTS"] = option
        else:
            config = tmp_path / "pytest.ini"
            config.write_text(f"[pytest]\naddopts = {option}\n", encoding="utf-8")
            args = ("-c", str(config))
    result = _run_child(tmp_path / "first", child_roots, args=args, env=env)
    assert sentinel.read_bytes() == b"x"
    kept_marker = Path(result["tmp_path"]) / "marker.txt"
    if override != "default":
        assert kept_marker.is_file()
    following = _run_child(tmp_path / "next", child_roots)
    assert sentinel.read_bytes() == b"x"
    if override != "default":
        assert kept_marker.is_file()
    if following["env"] is not None:
        assert not os.path.lexists(following["env"])
    else:
        _assert_system_temp(following)


def test_basetemp_keeps_a_value_another_plugin_set(tmp_path, child_roots):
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
        tmp_path / "child", child_roots, args=(f"--basetemp={basetemp}",), plugin=plugin
    )
    assert result["env"] == str(other)
    assert result["own_roots"] == []
    assert _under(result["tmp_path"], basetemp)


def test_blank_runner_value_is_left_to_pytest(tmp_path, child_roots):
    result = _run_child(tmp_path, child_roots, env={TEMP_ROOT_ENV: ""})
    assert result["env_present"] is True
    assert result["env"] == ""
    assert result["own_roots"] == []
    # pytest reads a blank value as unset and uses the system temporary folder.
    assert _under(result["tmp_path"], result["gettempdir"])


@pytest.mark.skipif(os.name == "nt", reason="POSIX byte paths")
@pytest.mark.parametrize("override", ["env", "basetemp"])
def test_runner_byte_path_is_used_and_kept(tmp_path, child_roots, override):
    root = tmp_path / "runner-\udcff"
    root.mkdir()
    result = _run_child(
        tmp_path / "child",
        child_roots,
        env={TEMP_ROOT_ENV: str(root)} if override == "env" else {},
        args=(f"--basetemp={root}",) if override == "basetemp" else (),
    )
    assert _under(result["tmp_path"], root)
    assert (Path(result["tmp_path"]) / "marker.txt").is_file()
    assert result["own_roots"] == []


@needs_shm
def test_identity_failure_uses_system_temp_without_removing_unknown_root(tmp_path, child_roots):
    plugin = """
        import os
        _lstat = os.lstat
        def lstat(path, *args, **kwargs):
            if isinstance(path, str) and os.path.basename(path).startswith("tokenpak-pytest-root-"):
                raise PermissionError("identity unavailable")
            return _lstat(path, *args, **kwargs)
        os.lstat = lstat
    """
    result = _run_child(tmp_path, child_roots, plugin=plugin)
    assert not result["env_present"]
    assert _under(result["tmp_path"], result["gettempdir"])
    assert len(result["own_roots"]) == 1
    assert Path(result["own_roots"][0]).is_dir()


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

    _statvfs = getattr(os, "statvfs", None)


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

    _statvfs = getattr(os, "statvfs", None)


    def statvfs(path):
        if isinstance(path, (str, os.PathLike)) and os.fspath(path) == "/dev/shm":
            raise OSError(errno.EIO, os.strerror(errno.EIO))
        return _statvfs(path)


    os.statvfs = statvfs
"""

NO_STATVFS_PLUGIN = """
    import os
    if hasattr(os, "statvfs"):
        del os.statvfs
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
        NOEXEC_SHM_PLUGIN,
        FAILED_STATVFS_PLUGIN,
        NO_STATVFS_PLUGIN,
        FAILED_MKDTEMP_PLUGIN.replace("{code}", "ENOSPC"),
        FAILED_MKDTEMP_PLUGIN.replace("{code}", "EACCES"),
    ],
    ids=[
        "no-dev-shm",
        "read-only-dev-shm",
        "noexec-dev-shm",
        "statvfs-fails",
        "no-statvfs",
        "root-not-made-ENOSPC",
        "root-not-made-EACCES",
    ],
)
@pytest.mark.parametrize("console", [False, True], ids=["module", "console"])
def test_system_temp_folder_without_a_usable_dev_shm(tmp_path, child_roots, plugin, console):
    result = _run_child(tmp_path, child_roots, plugin=plugin, console=console)
    # A root that could not be completed is not left behind either.
    _assert_system_temp(result)
