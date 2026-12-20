# SPDX-License-Identifier: Apache-2.0
"""The live view of ``tokenpak prove`` never installs a program."""

from __future__ import annotations

import subprocess

from tokenpak.prove import display


def test_no_program_starts_when_tmux_is_missing(monkeypatch, tmp_path):
    started = []

    def record(command, *_args, **_options):
        started.append(command)
        return subprocess.CompletedProcess(command, 0, stdout="", stderr="")

    # Each package manager is present, tmux and the terminal programs are not.
    managers = {"sudo", "apt-get", "dnf", "pacman", "brew"}
    monkeypatch.setattr(display.shutil, "which", lambda name: name if name in managers else None)
    monkeypatch.setattr(subprocess, "run", record)
    monkeypatch.setattr(subprocess, "Popen", record)
    for name in ("TMUX", "DISPLAY", "WAYLAND_DISPLAY"):
        monkeypatch.delenv(name, raising=False)
    view = display.LiveDisplay(tmp_path / "a" / "a.log", tmp_path / "b" / "b.log")
    assert view.start() is None
    monkeypatch.setenv("TMUX", "socket")
    monkeypatch.setenv("DISPLAY", ":0")
    assert view.start() is None
    view.stop()
    assert started == []
