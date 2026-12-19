# SPDX-License-Identifier: Apache-2.0
"""Programs start and stay readable when standard output has an old code page.

Windows gives a pipe, a file and ``NUL`` the code page of the system and the
error rule ``surrogateescape``. ``PYTHONIOENCODING`` gives the same on POSIX.
"""

from __future__ import annotations

import io
import os
import socket
import subprocess
import sys
import time
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace

import pytest

from tokenpak import _cli_core, _console
from tokenpak.core.runtime.lifecycle import probe_health

WINDOWS = "cp1252:surrogateescape"
ENCODINGS = [WINDOWS, ""] if os.name == "nt" else [WINDOWS]  # Empty: what the system gives.


def _environment(home: Path, encoding: str, port: int = 1) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith(("TOKENPAK", "PYTHON"))}
    env |= {"HOME": str(home), "USERPROFILE": str(home), "TOKENPAK_HOME": str(home)}
    env |= {"TOKENPAK_PORT": str(port), "PYTHONPATH": str(Path(__file__).parents[1])}
    return {**env, **({"PYTHONIOENCODING": encoding} if encoding else {})}


@pytest.mark.parametrize("module", ["tokenpak.proxy", "tokenpak.proxy.server"])
@pytest.mark.parametrize("encoding", ENCODINGS)
def test_the_proxy_starts_with_its_output_in_a_file(tmp_path, module, encoding):
    """`tokenpak start` and `setup` start these modules. They ended at the start banner."""
    with socket.socket() as free:
        free.bind(("127.0.0.1", 0))
        port = free.getsockname()[1]
    said = tmp_path / "said.txt"
    with said.open("wb") as file:
        proxy = subprocess.Popen(
            [sys.executable, "-m", module],
            env=_environment(tmp_path, encoding, port),
            stdin=subprocess.DEVNULL,
            stdout=file,
            stderr=file,
        )
    try:
        deadline = time.monotonic() + 30
        while not (answer := probe_health(port))[0] and proxy.poll() is None:
            assert time.monotonic() < deadline
            time.sleep(0.1)
        text = said.read_text(encoding="utf-8", errors="replace")
        assert answer[0], text
    finally:
        proxy.kill()
        if answer[0]:  # On Windows, the program of a virtual environment starts a second one.
            try:
                os.kill(answer[1]["pid"], 9)
            except OSError:
                pass
        proxy.wait()
    assert "TokenPak Proxy" in text
    if encoding:
        assert "+====" in text and "\\u25" not in text


@pytest.mark.parametrize("encoding", ENCODINGS)
@pytest.mark.parametrize("command", ["", "--help", "serve --help", "status", "doctor", "strat"])
def test_commands_print_on_such_an_output(tmp_path, command, encoding):
    """The text before a command runs counts too: menu, help and typing errors."""
    result = subprocess.run(
        [sys.executable, "-m", "tokenpak", *command.split()],
        env=_environment(tmp_path, encoding),
        stdin=subprocess.DEVNULL,
        capture_output=True,
        timeout=60,
    )
    assert result.stdout + result.stderr
    assert b"UnicodeEncodeError" not in result.stderr


@pytest.fixture
def out(monkeypatch):
    def replace(encoding: str, errors: str) -> io.TextIOWrapper:
        stream = io.TextIOWrapper(io.BytesIO(), encoding=encoding, errors=errors, newline="")
        monkeypatch.setattr(sys, "stdout", stream)
        return stream

    return replace


@pytest.mark.parametrize("errors", ["strict", "surrogateescape"])
def test_a_character_that_is_missing_gets_a_plain_form(out, errors):
    stream = out("cp1252", errors)
    with _console.console_output(machine=False):
        print("📦 café — ═ ✓ 東 \udc80", end="")
        print("\n\t🔥 a\\📦b ✨✨ ⊆ 🔥", end="")  # Only a decoration gets the "*".
    assert stream.errors == errors
    stream.flush()
    said = stream.buffer.getvalue().decode("cp1252")
    assert said == (
        "* café — = OK \\u6771 \\udc80\n\t* a\\\\U0001f4e6b \\u2728\\u2728 \\u2286 \\U0001f525"
    )


def test_a_reader_that_is_gone_gives_no_error_of_the_helper(monkeypatch):
    class Gone(io.RawIOBase):
        present = False

        def writable(self):
            return True

        def write(self, data):
            if not self.present:
                raise OSError(22, "Invalid argument")
            return len(data)

    reader = Gone()
    stream = io.TextIOWrapper(io.BufferedWriter(reader), encoding="cp1252", errors="strict")
    monkeypatch.setattr(sys, "stdout", stream)
    with _console.console_output(machine=False):
        print("text")
    with pytest.raises(OSError):  # Python reports it at the end of the program.
        stream.flush()
    reader.present = True


@pytest.mark.parametrize(
    ("words", "exact"),
    [
        ("status --minimal", False),
        ("report --markdown", False),
        ("config doctor --quiet", False),
        ("template show x", False),
        ("template use x", True),
        ("status --json", True),
        ("telemetry export --format csv", True),
    ],
)
def test_only_output_for_programs_is_exact(words, exact):
    args = _cli_core.build_parser().parse_args(words.split())
    assert _cli_core._exact_output_requested(args) is exact


@pytest.mark.parametrize(
    ("words", "exact"),
    [("", False), ("--json", True), ("--format json", True), ("--out=csv", True)],
)
def test_a_plugin_command_prints_exact_data(out, monkeypatch, words, exact):
    stream = out("cp1252", "surrogateescape")

    def command(_words):
        print("✓")

    entry = SimpleNamespace(load=lambda: command)
    monkeypatch.setattr(_cli_core, "_discover_plugin_commands", lambda: {"extra": entry})
    with _console.console_output(machine=False):
        with pytest.raises(UnicodeEncodeError) if exact else nullcontext():
            assert _cli_core._dispatch_plugin_command("extra", words.split()) == 0
    stream.flush()
    assert stream.buffer.getvalue().strip() == (b"" if exact else b"OK")


def test_messages_of_commands_with_exact_output(tmp_path):
    env = _environment(tmp_path, WINDOWS)
    for words in ("template use x --var y", f"goals export -o {tmp_path / 'goals.json'}"):
        result = subprocess.run(
            [sys.executable, "-m", "tokenpak", *words.split()],
            env=env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=60,
        )
        assert result.returncode == 0, result.stderr


def test_machine_output_inside_a_readable_command_stays_strict(out):
    stream = out("cp1252", "surrogateescape")
    with _console.console_output(machine=False):
        with _console.console_output(machine=True), pytest.raises(UnicodeEncodeError):
            stream.write("✓")
        assert stream.write("✓") == 1
    assert stream.errors == "surrogateescape"


@pytest.mark.parametrize(
    ("encoding", "errors"), [("utf-8", "surrogateescape"), ("cp1252", "replace")]
)
def test_other_streams_keep_their_setting(out, encoding, errors):
    stream = out(encoding, errors)
    _console.keep_readable()
    assert stream.errors == errors


def test_a_closed_or_foreign_stream_is_left_alone(out, monkeypatch):
    stream = out("cp1252", "strict")
    with _console.console_output(machine=False):
        stream.close()
    monkeypatch.setattr(sys, "stdout", io.StringIO())
    with _console.console_output(machine=False):
        print("✓")
    monkeypatch.setattr(sys, "stdout", None)  # `pythonw`
    with _console.console_output(machine=False):
        print("✓")
