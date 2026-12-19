# SPDX-License-Identifier: Apache-2.0
"""The tests do not talk to a proxy that the user runs."""

import os
import socket
import subprocess
import sys
from pathlib import Path

import pytest

TESTS = Path(__file__).parent

PROBE = """
import os, subprocess, sys
sys.path.insert(0, sys.argv[1])
from tests import conftest
print(conftest._refuse_live_proxy(int(sys.argv[2])))
CONNECT = '''
import socket, sys
for port in map(int, sys.argv[1:]):
    with socket.socket() as client:
        print("open" if client.connect_ex(("127.0.0.1", port)) == 0 else "refused")
    try:
        socket.create_connection(("127.0.0.1", port), timeout=5).close()
        print("open")
    except ConnectionRefusedError:
        print("refused")
'''
own = {k: v for k, v in os.environ.items() if not k.startswith(("TOKENPAK", "PYTHONPATH"))}
sys.argv[1:] = sys.argv[3:]
exec(CONNECT)
sys.stdout.flush()
for env in (None, own, {**own, "PYTHONPATH": "elsewhere"}):
    subprocess.run([sys.executable, "-c", CONNECT, *sys.argv[1:]], env=env, check=True)
"""


@pytest.fixture
def ports():
    """A port where a program of the user listens, and the port of a test."""
    with socket.create_server(("127.0.0.1", 0)) as live:
        with socket.create_server(("127.0.0.1", 0)) as own:
            yield live.getsockname()[1], own.getsockname()[1]


def probe(live, ports):
    """Whether something listens on ``live``, and then the answers of both ports."""
    done = subprocess.run(
        [sys.executable, "-c", PROBE, str(TESTS.parent), str(live), *map(str, ports)],
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert done.returncode == 0, done.stderr
    found, *answers = done.stdout.split()
    return found, answers


def test_a_test_and_its_programs_cannot_reach_a_live_proxy(ports):
    answers = ["refused", "refused", "open", "open"]
    assert probe(ports[0], ports) == ("True", answers * 4)


def test_without_a_live_proxy_nothing_changes(ports):
    with socket.create_server(("127.0.0.1", 0)) as closed:
        free = closed.getsockname()[1]
    assert probe(free, ports) == ("False", ["open"] * 16)


@pytest.mark.parametrize("folder", ["tests", "tokenpak/tests"])
def test_each_test_tree_is_isolated_when_it_runs_alone(folder, tmp_path):
    code = (
        "import os, sys; sys.path.insert(0, sys.argv[1]);"
        "__import__(sys.argv[2]);"
        "print(os.path.expanduser('~')); print('TOKENPAK_HOME' in os.environ)"
    )
    module = folder.replace("/", ".") + ".conftest"
    done = subprocess.run(
        [sys.executable, "-c", code, str(TESTS.parent), module],
        env={**os.environ, "TOKENPAK_HOME": str(tmp_path)},
        capture_output=True,
        text=True,
        timeout=60,
    )
    home, setting = done.stdout.split()
    assert "tokenpak-test-home-" in home and setting == "False", done.stderr
