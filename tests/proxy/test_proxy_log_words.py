# SPDX-License-Identifier: Apache-2.0
"""The log of the proxy names no query and no header, at each log level.

``tokenpak setup --start`` sends it to ``proxy-startup.log`` for the whole life of the proxy.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

from tests._profile_env import isolated_profile

ROOT = Path(__file__).resolve().parents[2]

# Each entry point makes the server. The probe goes on from there, with a provider on this
# computer. A program that uses ``start_proxy`` can have its own log level.
PROBE = """
import argparse, logging, os, sys, threading
from http.server import BaseHTTPRequestHandler, HTTPServer
import hpack, httpx
from tokenpak import _cli_core
from tokenpak.proxy import server

class Provider(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.send_header("X-Note", "word-of-the-answer")
        self.send_header("Content-Length", "0")
        self.end_headers()
    def log_message(self, *_):
        pass

class Started(BaseException):
    pass

class Server(server.ProxyServer):
    def __init__(self, **options):
        super().__init__(**options)
        raise Started  # So it never listens.

server.ProxyServer = Server
entry = sys.argv.pop()
if entry != "main":
    level = os.environ.get("TOKENPAK_LOG_LEVEL", "warning").upper()
    logging.basicConfig(level=level, format="%(levelname)s %(name)s: %(message)s")
try:
    if entry == "main":
        server.main()
    elif entry == "start_proxy":
        server.start_proxy(port=1)
    else:
        _cli_core.cmd_serve(argparse.Namespace(port=1))
except Started:
    print("the server was made")
provider = HTTPServer(("127.0.0.1", 0), Provider)
threading.Thread(target=provider.serve_forever, daemon=True).start()
with httpx.Client(trust_env=False) as client:
    client.get(f"http://127.0.0.1:{provider.server_port}/v1?note=word-of-the-address")
hpack.Decoder().decode(hpack.Encoder().encode([("x-note", "word-of-the-stream")]))
for level in ("debug", "info", "warning", "error"):
    getattr(logging.getLogger("tokenpak.proxy"), level)("own line: %s", level)
    getattr(logging.getLogger("httpx"), level)("library line: %s", level)
"""


@pytest.mark.parametrize("entry", ["main", "start_proxy", "serve"])
@pytest.mark.parametrize(
    ("level", "own", "library"),
    [
        ("debug", ["debug", "info", "warning", "error"], ["warning", "error"]),
        ("info", ["info", "warning", "error"], ["warning", "error"]),
        (None, ["warning", "error"], ["warning", "error"]),
        ("error", ["error"], ["error"]),
    ],
)
def test_the_log_has_no_words_of_a_request_or_an_answer(
    tmp_path, entry, level, own, library
) -> None:
    env = {**isolated_profile(tmp_path), "TOKENPAK_HOME": str(tmp_path), "PYTHONUTF8": "1"}
    if level:
        env["TOKENPAK_LOG_LEVEL"] = level
    done = subprocess.run(
        [sys.executable, "-c", PROBE, "--port", "1", entry],
        capture_output=True,
        encoding="utf-8",
        cwd=ROOT,
        env=env,
        timeout=120,
    )
    assert done.returncode == 0, done.stderr[-2000:]
    log = done.stdout + done.stderr
    assert "the server was made" in log
    assert [word for word in ("address", "answer", "stream") if f"word-of-the-{word}" in log] == []
    for source, levels in (("own", own), ("library", library)):
        lines = [line.rpartition(" ")[2] for line in log.splitlines() if f"{source} line: " in line]
        assert lines == levels
