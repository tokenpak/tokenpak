# SPDX-License-Identifier: Apache-2.0
"""Refuse connections to the proxy that the user runs. See ``tests/conftest.py``.

Python loads a module of this name when it starts, so each Python program that a
test starts does the same.
"""

import errno
import os
import socket
import subprocess
import sys

#: No ``TOKENPAK_`` name, because ``doctor`` reports the ones that it does not know.
PORTS_ENV = "NO_LIVE_PROXY_PORTS"
_FOLDER = os.path.dirname(os.path.abspath(__file__))
_ports: set[int] = set()


def _listed(env) -> set[int]:
    return set(map(int, filter(None, env.get(PORTS_ENV, "").split(","))))


def refuse(*ports: int) -> None:
    """Answer each connection to these ports as if nothing listens there."""
    if not _ports:
        _install()
    _ports.update(ports)


def _install() -> None:
    connect, connect_ex = socket.socket.connect, socket.socket.connect_ex
    start = subprocess.Popen.__init__

    def blocked(address: object) -> bool:
        return isinstance(address, tuple) and len(address) > 1 and address[1] in _ports

    def guarded_connect(self, address):
        if blocked(address):
            raise ConnectionRefusedError(errno.ECONNREFUSED, "a test may not use a live proxy")
        return connect(self, address)

    def guarded_connect_ex(self, address):
        return errno.ECONNREFUSED if blocked(address) else connect_ex(self, address)

    def guarded_start(self, *args, **options):
        # Many tests give a program an environment of its own. A program that
        # loaded this module at its start can load it again as a test module.
        env = os.environ if options.get("env") is None else options["env"]
        path = os.pathsep.join(filter(None, (_FOLDER, env.get("PYTHONPATH"))))
        ports = ",".join(map(str, sorted(_ports | _listed(env))))
        options["env"] = {**env, PORTS_ENV: ports, "PYTHONPATH": path}
        start(self, *args, **options)

    socket.socket.connect = guarded_connect
    socket.socket.connect_ex = guarded_connect_ex
    subprocess.Popen.__init__ = guarded_start
    if sys.platform == "win32":
        # The usual event loop on Windows connects without ``socket.connect``.
        from asyncio.windows_events import IocpProactor

        overlapped = IocpProactor.connect

        def guarded_overlapped(self, client, address):
            if blocked(address):
                raise ConnectionRefusedError(errno.ECONNREFUSED, "a test may not use a live proxy")
            return overlapped(self, client, address)

        IocpProactor.connect = guarded_overlapped


if _listed(os.environ):
    refuse(*_listed(os.environ))
