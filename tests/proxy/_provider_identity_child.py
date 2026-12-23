# SPDX-License-Identifier: Apache-2.0
"""One proxy process for one provider configuration.

Usage: ``python _provider_identity_child.py SPEC.json``. The spec holds the
``config.yaml`` text, the requests to send and the output file. The process
reads the configuration as ``tokenpak start`` does, starts the shipping
``ProxyServer`` and sends each request to it. Every upstream is a loopback
fake. A request for another host is redirected to the ``builtin`` fake, with
its real address in ``x-fake-original-url``; any other outbound connection is
refused. ``{A}`` and ``{B}`` in the spec are the ports of two provider fakes.
"""

from __future__ import annotations

import http.client
import json
import os
import socket
import sqlite3
import sys
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

LOOPBACK = {"127.0.0.1", "localhost", "::1", None, ""}
SENT: list[dict] = []
BLOCKED: list[str] = []
ADAPTERS: list[str] = []
FAILING: dict[str, int] = {}
HELD: dict[str, threading.Event] = {}


def _fake(name: str) -> int:
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args: object) -> None:
            return

        def _answer(self) -> None:
            body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
            SENT.append(
                {
                    "upstream": name,
                    "path": self.path,
                    "headers": {k.lower(): v for k, v in self.headers.items()},
                    "body": body.decode("utf-8", "replace"),
                }
            )
            if name in HELD:
                HELD[name].wait(30)
            if "/messages" in self.path:
                payload = {
                    "id": "msg_1",
                    "type": "message",
                    "role": "assistant",
                    "model": "m",
                    "content": [{"type": "text", "text": "ok"}],
                    "usage": {"input_tokens": 200, "output_tokens": 45},
                }
            else:
                payload = {
                    "id": "chatcmpl_1",
                    "object": "chat.completion",
                    "model": "m",
                    "choices": [{"index": 0, "message": {"role": "assistant", "content": "ok"}}],
                    "usage": {"prompt_tokens": 120, "completion_tokens": 30, "total_tokens": 150},
                }
            raw = json.dumps(payload).encode()
            self.send_response(FAILING.get(name, 200))
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        do_GET = do_POST = _answer  # noqa: N815

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server.server_address[1]


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _close_the_network(builtin_port: int) -> None:
    real_getaddrinfo, real_connect = socket.getaddrinfo, socket.socket.connect

    def getaddrinfo(host, *args, **kwargs):
        name = host.decode() if isinstance(host, bytes) else host
        if name not in LOOPBACK:
            BLOCKED.append(name)
            raise OSError("outbound network is closed in this fixture")
        return real_getaddrinfo(host, *args, **kwargs)

    def connect(sock, address):
        if isinstance(address, tuple) and address[0] not in LOOPBACK:
            BLOCKED.append(str(address[0]))
            raise OSError("outbound network is closed in this fixture")
        return real_connect(sock, address)

    socket.getaddrinfo, socket.socket.connect = getaddrinfo, connect

    import httpx

    real_handle = httpx.HTTPTransport.handle_request

    def handle_request(transport, request):
        if request.url.host not in LOOPBACK:
            request.headers["x-fake-original-url"] = str(request.url)
            request.url = request.url.copy_with(scheme="http", host="127.0.0.1", port=builtin_port)
        return real_handle(transport, request)

    httpx.HTTPTransport.handle_request = handle_request


class _VaultIndex:
    available = True

    def compile_injection(self, query, **_kwargs):
        return "[VAULT-CTX] fixture block", 5, ["notes/fixture.md"]


def main() -> None:
    spec = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
    ports = {"A": _fake("alpha"), "B": _fake("beta")}
    builtin_port = _fake("builtin")
    proxy_port = _free_port()

    def fill(text: str) -> str:
        for key, value in {**ports, "P": proxy_port}.items():
            text = text.replace("{%s}" % key, str(value))
        return text

    config_path = Path(os.environ["TOKENPAK_HOME"]) / "config.yaml"
    config_path.parent.mkdir(parents=True, exist_ok=True)
    config_path.write_text(fill(spec["config"]), encoding="utf-8")
    _close_the_network(builtin_port)

    from tokenpak.proxy import config, server, vault_bridge
    from tokenpak.proxy.adapters import utils

    real_detect = utils._detect_adapter

    def detect(*args, **kwargs):
        adapter = real_detect(*args, **kwargs)
        ADAPTERS.append(adapter.source_format)
        return adapter

    utils._detect_adapter = detect
    vault_bridge.set_vault_index_override(_VaultIndex())

    def send(item: dict, session: str) -> tuple[int, str]:
        headers = {k: fill(v) for k, v in item.get("headers", {}).items()}
        headers.setdefault("Host", f"127.0.0.1:{proxy_port}")
        headers["X-TokenPak-Session"] = session
        body = json.dumps(item["body"]).encode() if "body" in item else None
        if body is not None:
            headers["Content-Type"] = "application/json"
        conn = http.client.HTTPConnection("127.0.0.1", proxy_port, timeout=40)
        try:
            conn.request(item.get("method", "POST"), fill(item["path"]), body=body, headers=headers)
            response = conn.getresponse()
            return response.status, response.read().decode("utf-8", "replace")
        except (ConnectionAbortedError, ConnectionResetError) as error:
            # The proxy refuses some requests before it reads the body. If the
            # body arrives later, Windows can drop the answer. No test takes 0
            # as an answer; what reached a provider is still recorded.
            return 0, repr(error)
        finally:
            conn.close()

    changes: list[str] = []

    def hook(body, _model, _trace):
        # Runs after the route is planned and before the request is forwarded.
        if changes:
            config_path.write_text(fill(changes.pop()), encoding="utf-8")
        return body, 10, 10, 0

    proxy = server.ProxyServer(host="127.0.0.1", port=proxy_port, request_hook=hook)
    proxy.request_hook = hook
    proxy.start(blocking=False)
    results = []
    try:
        for index, item in enumerate(spec["requests"]):
            del SENT[:], ADAPTERS[:], BLOCKED[:]
            FAILING.clear()
            FAILING.update(item.get("failing", {}))
            if "change_config" in item:
                changes.append(item["change_config"])
            # One home can have the ledger of an earlier process, so the id is new.
            session = f"fixture-{index}-{uuid.uuid4().hex}"
            method = item.get("method", "POST")
            held = None
            if "while_held" in item:
                # Another request of this session waits at its provider until
                # the result of this one is known.
                name, other = item["while_held"]
                HELD[name] = threading.Event()
                held = threading.Thread(target=send, args=(other, session), daemon=True)
                held.start()
                give_up = time.monotonic() + 30
                while not SENT and time.monotonic() < give_up:
                    time.sleep(0.01)
                assert SENT, "the held request did not reach its provider"
            try:
                status, raw = send(item, session)
            finally:
                if held is not None:
                    HELD.pop(name).set()
                    held.join(40)
            # The client has its answer before the proxy records the outcome of
            # the provider, so the next request waits for the end of this one.
            assert proxy.shutdown.wait_for_drain(30), "the request did not end"
            row = receipt = None
            deadline = time.monotonic() + (3.0 if SENT and method == "POST" else 0.3)
            while time.monotonic() < deadline and (row is None or receipt is None):
                receipt = getattr(proxy, "get_session_receipt", lambda _s: None)(session)
                if proxy.monitor is not None:
                    db = sqlite3.connect(str(proxy.monitor.db_path))
                    db.row_factory = sqlite3.Row
                    try:
                        found = db.execute(
                            "SELECT * FROM requests WHERE session_id = ?", (session,)
                        ).fetchone()
                        row = dict(found) if found else row
                    except sqlite3.OperationalError:
                        pass
                    finally:
                        db.close()
                time.sleep(0.05)
            results.append(
                {
                    "label": item["label"],
                    "status": status,
                    "response": raw[:1000],
                    "sent": list(SENT),
                    "blocked": list(BLOCKED),
                    "adapters": list(ADAPTERS),
                    "plan_provider": receipt.route_plan.provider if receipt else None,
                    "credential_class": receipt.route_plan.credential_class if receipt else None,
                    "connection_class": receipt.connection_class if receipt else None,
                    "row": row,
                    "registered": [p.name for p in config.REGISTERED_CUSTOM_PROVIDERS],
                }
            )
    finally:
        proxy.stop()
    Path(spec["out"]).write_text(
        json.dumps({"ports": ports, "proxy_port": proxy_port, "results": results}, default=str),
        encoding="utf-8",
    )


if __name__ == "__main__":
    main()
