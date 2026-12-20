# SPDX-License-Identifier: Apache-2.0
"""Tests for PEP 668-tolerant ``tokenpak update`` package upgrade.

``_pip_upgrade_tokenpak`` must retry into the user site with
``--break-system-packages`` when a plain ``pip install`` is refused on an
externally-managed interpreter (PEP 668), and must defer to ``pipx upgrade``
when running inside a pipx-managed venv. All cases keep CI offline — no real
pip invocation happens (``subprocess.run`` is always mocked).
"""

import subprocess

import pytest

from tokenpak import _cli_core
from tokenpak._python_spawn import python_module_command
from tokenpak.core.runtime import _installation, update_pending

PEP668_STDERR = (
    "error: externally-managed-environment\n\n"
    "× This environment is externally managed\n"
    "╰─> To install Python packages system-wide, try apt install ...\n"
)


@pytest.fixture
def with_pip(monkeypatch):
    """An installation of pip. The environment of these tests can be one of uv."""
    monkeypatch.setattr(_installation, "manager", lambda: "pip")
    monkeypatch.setattr(_installation, "_is_checkout", lambda: False)


def upgrade():
    return _cli_core._pip_upgrade_tokenpak(_installation.update_command("999.0.0"), verbose=False)


class _FakeProc:
    def __init__(self, returncode, stdout="", stderr=""):
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr


def test_pep668_retries_with_break_system_packages(monkeypatch, with_pip):
    calls = []
    monkeypatch.setattr(_cli_core.sys, "prefix", "/usr")
    monkeypatch.setattr(_cli_core.sys, "base_prefix", "/usr")
    monkeypatch.setattr(_cli_core, "_tokenpak_is_user_install", lambda: False)

    def fake_run(cmd, **kwargs):
        calls.append(cmd)
        if "--break-system-packages" in cmd:
            return _FakeProc(0)
        return _FakeProc(1, stderr=PEP668_STDERR)

    monkeypatch.setattr(subprocess, "run", fake_run)
    ok, method, detail = upgrade()

    assert ok is True
    assert method == "pip-bsp"
    assert len(calls) == 2
    # First attempt is plain; only the retry carries --break-system-packages.
    assert "--break-system-packages" not in calls[0]
    assert "--break-system-packages" in calls[1]
    assert "--user" in calls[1]
    # Always targets the running interpreter and the tokenpak package.
    command = python_module_command("pip")
    assert command[0] == _cli_core.sys.executable
    assert calls[1][: len(command)] == command
    assert calls[1][-1] == "tokenpak"


def test_clean_success_no_retry(monkeypatch, with_pip):
    calls = []

    def fake_run(cmd, **kwargs):
        calls.append(cmd)
        return _FakeProc(0)

    monkeypatch.setattr(subprocess, "run", fake_run)
    ok, method, detail = upgrade()

    assert ok is True
    assert method == "pip"
    assert len(calls) == 1
    assert "--break-system-packages" not in calls[0]


def test_pipx_install_uses_pipx_instead_of_venv_pip(monkeypatch):
    monkeypatch.setattr(_installation.sys, "prefix", "/home/u/.local/pipx/venvs/tokenpak")
    monkeypatch.setattr(_installation.sys, "orig_argv", ["python", "-m", "tokenpak"])
    monkeypatch.setattr(_installation, "_is_checkout", lambda: False)
    monkeypatch.setattr("shutil.which", lambda name: "/usr/bin/pipx")
    calls = []

    def fake_run(cmd, **kwargs):
        calls.append(cmd)
        return _FakeProc(0)

    monkeypatch.setattr(subprocess, "run", fake_run)
    ok, method, detail = upgrade()

    assert ok is True
    assert method == "pipx"
    assert calls == [["/usr/bin/pipx", "upgrade", "tokenpak"]]


def test_pipx_missing_and_failure_are_reported(monkeypatch):
    monkeypatch.setattr(_installation.sys, "prefix", "/home/u/.local/pipx/venvs/tokenpak")
    monkeypatch.setattr(_installation.sys, "orig_argv", ["python", "-m", "tokenpak"])
    monkeypatch.setattr(_installation, "_is_checkout", lambda: False)
    monkeypatch.setattr("shutil.which", lambda name: None)
    assert upgrade() == (
        False,
        "pipx",
        "pipx executable not found on PATH",
    )

    monkeypatch.setattr("shutil.which", lambda name: "/usr/bin/pipx")
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda *a, **k: _FakeProc(1, stderr="pipx failed"),
    )
    assert upgrade() == (
        False,
        "pipx",
        "pipx failed",
    )


def test_non_pep668_failure_surfaces_detail(monkeypatch, with_pip):
    def fake_run(cmd, **kwargs):
        return _FakeProc(1, stderr="ERROR: Could not find a version that satisfies ...")

    monkeypatch.setattr(subprocess, "run", fake_run)
    ok, method, detail = upgrade()

    assert ok is False
    assert method == "pip"
    assert "Could not find a version" in detail


def test_explicit_update_returns_nonzero_on_package_manager_failure(monkeypatch, with_pip):
    # A staged or installed update would short-circuit before the package manager runs.
    monkeypatch.setattr(update_pending, "detect", update_pending.PendingUpdate)
    monkeypatch.setattr(_cli_core, "_fetch_latest_pypi_version", lambda timeout: "999.0.0")
    monkeypatch.setattr(_cli_core, "_get_proxy_version", lambda: {"error": "not running"})
    monkeypatch.setattr(
        _cli_core,
        "_pip_upgrade_tokenpak",
        lambda _upgrade: (False, "pip", "install failed"),
    )

    args = type(
        "Args",
        (),
        {"check": False, "force": False, "core_only": False, "dry_run": False},
    )()
    assert _cli_core.cmd_update(args) == 1


def test_user_install_detection(monkeypatch, tmp_path):
    import site

    import tokenpak as _tp

    monkeypatch.setattr(site, "getuserbase", lambda: str(tmp_path / ".local"))
    monkeypatch.setattr(
        _tp, "__file__", str(tmp_path / ".local" / "lib" / "tokenpak" / "__init__.py")
    )
    assert _cli_core._tokenpak_is_user_install() is True

    monkeypatch.setattr(_tp, "__file__", "/usr/lib/python3/dist-packages/tokenpak/__init__.py")
    assert _cli_core._tokenpak_is_user_install() is False
