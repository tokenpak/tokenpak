#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Loopback-only preview server for the disposable two-revision Codex fixture site.

Serves only the selected revision directory (revisions/rev-a or revisions/rev-b)
on 127.0.0.1. Refuses non-loopback host binds and never exposes parent folders.
"""

from __future__ import annotations

import argparse
import datetime as dt
import functools
import json
import os
import signal
import sys
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

SITE_ROOT = Path(__file__).resolve().parent
REVISIONS: dict[str, dict[str, Any]] = {
    "A": {
        "dir": SITE_ROOT / "revisions" / "rev-a",
        "title": "Local Studio Preview Fixture",
        "marker": "REV-A-BASELINE-20261222",
    },
    "B": {
        "dir": SITE_ROOT / "revisions" / "rev-b",
        "title": "Local Studio Preview Fixture",
        "marker": "REV-B-EDITED-20261222",
    },
}


class PreviewHandler(SimpleHTTPRequestHandler):
    """Serve only the selected revision directory plus /api/meta and /health."""

    def __init__(self, *args: Any, meta: dict[str, Any], **kwargs: Any) -> None:
        self._meta = meta
        super().__init__(*args, **kwargs)

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        return

    def _send_json(self, code: int, payload: dict[str, Any]) -> None:
        raw = json.dumps(payload).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self) -> None:  # noqa: N802
        path = self.path.split("?", 1)[0]
        if path == "/api/meta":
            self._send_json(200, self._meta)
            return
        if path == "/health":
            self._send_json(
                200,
                {
                    "status": "ok",
                    "revision": self._meta["revision"],
                    "marker": self._meta["marker"],
                },
            )
            return
        # Reject any path that escapes the selected revision root.
        translated = Path(self.translate_path(self.path)).resolve()
        root = Path(self.directory).resolve()
        if translated != root and root not in translated.parents:
            self.send_error(403, "Forbidden")
            return
        super().do_GET()


class PreviewServer(ThreadingHTTPServer):
    # On Windows, address reuse lets two servers have the same port at the same time.
    allow_reuse_address = os.name != "nt"


def create_server(
    revision: str = "B",
    *,
    host: str = "127.0.0.1",
    port: int = 0,
    owner: str = "pilot",
) -> tuple[ThreadingHTTPServer, dict[str, Any]]:
    """Create a loopback-only HTTP server for the requested fixture revision."""
    if host not in ("127.0.0.1", "localhost"):
        raise ValueError("Refusing non-loopback host binding; use 127.0.0.1.")
    if revision not in REVISIONS:
        raise ValueError(f"Unsupported revision: {revision!r}")
    if isinstance(port, bool) or not isinstance(port, int) or port < 0 or port > 65535:
        raise ValueError(f"Invalid loopback port: {port!r}")

    spec = REVISIONS[revision]
    rev_dir = Path(spec["dir"])
    if not rev_dir.is_dir():
        raise FileNotFoundError(f"Revision directory missing: {rev_dir}")

    started_at = dt.datetime.now(dt.timezone.utc).isoformat()
    meta: dict[str, Any] = {
        "revision": revision,
        "title": spec["title"],
        "marker": spec["marker"],
        "pid": os.getpid(),
        "started_at": started_at,
        "owner": owner,
        "mode": "live-loopback",
        "directory": str(rev_dir),
    }

    handler_cls = functools.partial(PreviewHandler, directory=str(rev_dir), meta=meta)
    server = PreviewServer(("127.0.0.1", port), handler_cls)
    bound_port = int(server.server_address[1])
    meta["port"] = bound_port
    meta["url"] = f"http://127.0.0.1:{bound_port}/"
    return server, meta


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Codex preview fixture loopback-only server")
    parser.add_argument("--revision", choices=("A", "B"), default="B")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=0)
    parser.add_argument("--owner", default="pilot")
    parser.add_argument("--ready-file", default="")
    args = parser.parse_args(argv)

    try:
        server, meta = create_server(
            args.revision,
            host=args.host,
            port=args.port,
            owner=args.owner,
        )
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    except FileNotFoundError as exc:
        print(str(exc), file=sys.stderr)
        return 1

    if args.ready_file:
        ready_path = Path(args.ready_file)
        ready_path.parent.mkdir(parents=True, exist_ok=True)
        ready_path.write_text(json.dumps(meta, indent=2), encoding="utf-8")

    print(json.dumps(meta), flush=True)

    def _shutdown(_signum: int, _frame: Any) -> None:
        # Handlers run on the thread that is inside serve_forever(). Calling
        # server.shutdown() from it would wait on itself, so unwind instead.
        raise KeyboardInterrupt

    signal.signal(signal.SIGINT, _shutdown)
    signal.signal(signal.SIGTERM, _shutdown)
    try:
        server.serve_forever(poll_interval=0.2)
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
