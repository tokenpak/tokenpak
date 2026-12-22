"""
TokenPak Live Monitor Dashboard Server.
Serves the static HTML dashboard and a /api proxy endpoint.
"""

import glob
import html
import json
import os
import pathlib
import socketserver
import urllib.request
from http.server import BaseHTTPRequestHandler, HTTPServer
from typing import Optional

from tokenpak import _json_output, _paths, _proxy_url
from tokenpak.core import _local_http_guard

DEFAULT_PORT = 8767
PROXY_URL = os.environ.get("TOKENPAK_PROXY_URL", "http://127.0.0.1:8766")
LOGS_DIR = str(_paths.write_home() / "logs")
DASHBOARD_HTML = pathlib.Path(__file__).parent / "dashboard.html"
_MOST_ERRORS = 1000


def _fetch_stats() -> dict[str, object]:
    """Fetch live stats from the running proxy."""
    try:
        url = f"{_proxy_url.proxy_base_url()}/stats"
        request = urllib.request.Request(url)
        for name, value in _local_http_guard._client_headers(url).items():
            request.add_unredirected_header(name, value)  # Only for the proxy itself.
        with urllib.request.urlopen(request, timeout=3) as r:
            decoded: object = json.loads(r.read())
            if isinstance(decoded, dict):
                return {str(key): value for key, value in decoded.items()}
            return {"error": "Proxy stats response was not an object"}
    except Exception as e:
        return {"error": str(e)}


def _fetch_errors(limit: int = 100, model_filter: Optional[str] = None) -> list[dict[str, object]]:
    """Read recent errors from ~/.tokenpak/logs/errors-*.jsonl"""
    entries: list[dict[str, object]] = []
    pattern = os.path.join(LOGS_DIR, "errors-*.jsonl")
    files = sorted(glob.glob(pattern), reverse=True)[:3]  # last 3 days
    for fpath in files:
        try:
            with open(fpath, encoding="utf-8", errors="replace") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        decoded: object = json.loads(line)
                        if not isinstance(decoded, dict):
                            continue
                        entry = {str(key): value for key, value in decoded.items()}
                        if model_filter:
                            ctx = entry.get("context", {})
                            if not isinstance(ctx, dict) or ctx.get("model") != model_filter:
                                continue
                        entries.append(entry)
                    except json.JSONDecodeError:
                        pass
        except OSError:
            pass
    # newest first, capped
    entries.sort(key=lambda item: str(item.get("timestamp", "")), reverse=True)
    return entries[:limit]


class MonitorHandler(BaseHTTPRequestHandler):
    """Simple HTTP handler for the monitor dashboard."""

    def log_message(self, fmt: str, *args: object) -> None:
        pass  # suppress server logs

    def do_GET(self) -> None:
        refused = _local_http_guard._refusal(
            [
                (name.encode("latin-1"), value.encode("latin-1"))
                for name, value in self.headers.items()
            ],
            self.client_address[0],
        )
        path = self.path.partition("?")[0]
        if refused is not None:
            self._json_response(json.loads(refused.body()), refused.status)
        elif path in ("/", "/index.html"):
            self._serve_dashboard()
        elif path == "/api/stats":
            self._api_stats()
        elif path == "/api/errors":
            self._api_errors()
        else:
            self.send_error(404, "Not Found")

    def _serve_dashboard(self) -> None:
        link = html.escape(f"{_proxy_url.proxy_base_url()}/dashboard")
        page = DASHBOARD_HTML.read_text(encoding="utf-8")
        content = page.replace("{{ proxy_dashboard }}", link).encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(content)))
        self.end_headers()
        self.wfile.write(content)

    def _api_stats(self) -> None:
        data = _fetch_stats()
        self._json_response(data)

    def _api_errors(self) -> None:
        from urllib.parse import parse_qs, urlparse

        parsed = urlparse(self.path)
        qs = parse_qs(parsed.query)
        text = qs.get("limit", ["100"])[0]
        limit = int(text) if text.isascii() and text.isdigit() and len(text) < 6 else 0
        if not 1 <= limit <= _MOST_ERRORS:
            message = f"limit must be a number from 1 to {_MOST_ERRORS}"
            self._json_response({"error": {"type": "bad_limit", "message": message}}, 400)
            return
        model = qs.get("model", [None])[0]
        entries = _fetch_errors(limit=limit, model_filter=model)
        self._json_response({"errors": entries, "count": len(entries)})

    def _json_response(self, data: object, status: int = 200) -> None:
        body = _json_output.dumps(data, default=str).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


class ThreadedHTTPServer(socketserver.ThreadingMixIn, HTTPServer):
    daemon_threads = True

    def server_bind(self) -> None:
        # ``HTTPServer`` looks up the name of the address, which can block for a long time.
        socketserver.TCPServer.server_bind(self)
        self.server_name, self.server_port = str(self.server_address[0]), self.server_address[1]


def run(port: int = DEFAULT_PORT) -> None:
    """Start the monitor server (blocking)."""
    server = ThreadedHTTPServer(("127.0.0.1", port), MonitorHandler)
    print(f"TokenPak Monitor → http://localhost:{port}/")
    print("Press Ctrl+C to stop.")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopped.")
    finally:
        server.server_close()
