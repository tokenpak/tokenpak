# SPDX-License-Identifier: Apache-2.0
"""HTTP servers of the tests that bind without a name lookup."""

from __future__ import annotations

from http.server import HTTPServer
from socketserver import TCPServer, ThreadingMixIn


class LoopbackHTTPServer(HTTPServer):
    """``HTTPServer`` asks for the name of its address before it listens.

    Where the computer cannot resolve its own name, as on GitHub's macOS
    runners, the first such lookup of a process takes about 35 seconds.
    """

    def server_bind(self) -> None:
        TCPServer.server_bind(self)
        self.server_name, self.server_port = self.server_address[:2]


class ThreadingLoopbackHTTPServer(ThreadingMixIn, LoopbackHTTPServer):
    daemon_threads = True
