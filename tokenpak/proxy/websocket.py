"""
tokenpak.proxy.websocket — WebSocket proxy handler for the TokenPak proxy.

Provides a /ws endpoint on WS_PORT (default 8767) that:
  - Accepts JSON requests over WebSocket
  - Applies TokenPak compression pipeline
  - Forwards to Anthropic upstream with streaming
  - Streams SSE chunks back as text frames

Extracted from tokenpak/runtime/proxy.py during the proxy modularization.
"""

import asyncio
import http.client
import json
import logging
import os
import ssl
import threading
from contextlib import suppress
from typing import Any, Callable, Dict
from urllib.parse import urlparse

from tokenpak.core import shared_json
from tokenpak.proxy.config import (
    COMPILATION_MODE,
    UPSTREAM_ROUTES,
    UPSTREAM_TIMEOUT,
    WS_MAX_CONNECTIONS,
    WS_PORT,
)
from tokenpak.proxy.headers import filter_anthropic_headers
from tokenpak.proxy.passthrough import _classify_route
from tokenpak.proxy.proxy_auth import _is_proxy_credential
from tokenpak.proxy.route_policy import is_byte_exact_request
from tokenpak.proxy.session_forecast_injection import scrub_request_body
from tokenpak.proxy.url_credentials import (
    credential_vendor_mismatch,
    has_duplicate_auth_headers,
)

# ---------------------------------------------------------------------------
# Active connection tracking
# ---------------------------------------------------------------------------

_ws_active_connections: int = 0
_ws_active_connections_lock = threading.Lock()


def _strip_ws_handshake_and_proxy_headers(
    raw_items: list[tuple[str, str]],
) -> list[tuple[str, str]]:
    """Strip WebSocket handshake, Connection-nominated, and local proxy auth headers."""
    nominated: set[str] = set()
    drop_all_auth = False
    for name, value in raw_items:
        lower = name.lower()
        if lower == "connection":
            for token in value.split(","):
                tok = token.strip().lower()
                if tok:
                    nominated.add(tok)
        elif lower == "authorization" and _is_proxy_credential(value):
            drop_all_auth = True
    cleaned: list[tuple[str, str]] = []
    for name, value in raw_items:
        lower = name.lower()
        if (
            lower.startswith("sec-websocket-")
            or lower in ("origin", "upgrade", "connection")
            or lower in nominated
        ):
            continue
        if lower == "authorization" and drop_all_auth:
            continue
        cleaned.append((name, value))
    return cleaned


# ---------------------------------------------------------------------------
# Handler
# ---------------------------------------------------------------------------

CompactRequest = Callable[[bytes], tuple[bytes, int, int, int]]


async def _ws_handler(websocket: Any, compact_request_body: CompactRequest) -> None:
    """Handle a single WebSocket connection: receive JSON, compress, proxy to Anthropic, stream back.

    Args:
        websocket: The WebSocket connection object (websockets library).
        compact_request_body: Callable from runtime/proxy.py that applies the compression pipeline.
    """
    global _ws_active_connections

    # Check path — only /ws is supported
    req_path = "/"
    try:
        req_path = websocket.request.path
    except Exception:
        pass
    if req_path != "/ws":
        await websocket.close(1008, "Not found")
        return

    # Enforce max connections
    with _ws_active_connections_lock:
        if _ws_active_connections >= WS_MAX_CONNECTIONS:
            await websocket.close(1008, "Too many connections")
            return
        _ws_active_connections += 1

    try:
        # Receive request JSON from client
        try:
            raw = await asyncio.wait_for(websocket.recv(), timeout=30.0)
        except asyncio.TimeoutError:
            await websocket.close(1008, "Receive timeout")
            return

        raw_bytes = scrub_request_body(raw.encode("utf-8") if isinstance(raw, str) else bytes(raw))
        try:
            req_data = json.loads(raw_bytes)
        except (json.JSONDecodeError, UnicodeDecodeError):
            await websocket.close(1003, "Invalid JSON")
            return

        # Resolve Anthropic upstream
        upstream_base = UPSTREAM_ROUTES.get("anthropic-messages", "https://api.anthropic.com")
        parsed_up = urlparse(upstream_base)
        upstream_host = parsed_up.netloc or "api.anthropic.com"
        upstream_path = "/v1/messages"

        raw_ws_items: list[tuple[str, str]] = []
        try:
            hdrs = websocket.request.headers
            pair_iter = hdrs.raw_items() if hasattr(hdrs, "raw_items") else hdrs.items()
            for hname, hval in pair_iter:
                raw_ws_items.append((str(hname), str(hval)))
        except Exception:
            pass

        dup_auth = has_duplicate_auth_headers(raw_ws_items)
        if dup_auth:
            await websocket.close(1008, f"Duplicate authentication header: {dup_auth}")
            return

        cleaned_ws_items = _strip_ws_handshake_and_proxy_headers(raw_ws_items)
        ws_headers: Dict[str, str] = {}
        for hname, hval in cleaned_ws_items:
            if hname.lower() == "anthropic-beta" and any(
                k.lower() == "anthropic-beta" for k in ws_headers
            ):
                existing_key = next(k for k in ws_headers if k.lower() == "anthropic-beta")
                ws_headers[existing_key] = f"{ws_headers[existing_key]},{hval}"
            else:
                ws_headers[hname] = hval

        vendor_mismatch = credential_vendor_mismatch(
            ws_headers, "anthropic", target_url=upstream_base + upstream_path
        )
        if vendor_mismatch:
            await websocket.close(1008, vendor_mismatch[:120])
            return

        ws_route = _classify_route(upstream_path, ws_headers)
        ws_comp_mode = os.environ.get("TOKENPAK_COMPILATION_MODE", COMPILATION_MODE)
        ws_byte_exact = is_byte_exact_request(
            route=ws_route,
            headers=ws_headers,
            target_url=upstream_base + upstream_path,
            compilation_mode=ws_comp_mode,
        )

        # Outbound DLP enforcement (mirrors HTTP proxy fail-closed policy).
        dlp_mode = ""
        if os.environ.get("TOKENPAK_DLP_ENABLED", "1") != "0":
            dlp_findings: list[Any] = []
            dlp_refused: list[Any] = []
            dlp_hint = ""
            dlp_failed = False
            dlp_invalid_mode = False
            # Nothing of a scanner error is kept: its text can quote the request.
            # The log and the close come after this try, so that no traceback of
            # theirs shows the error.
            try:
                from tokenpak.security.dlp import (
                    DLPScanner,
                    _warn_findings,
                    resolve_dlp_mode,
                )

                dlp_mode = resolve_dlp_mode(read_config_file=True)
                if raw_bytes:
                    dlp = DLPScanner(dlp_mode)
                    dlp_mode = dlp.mode
                    dlp_text = raw_bytes.decode(shared_json.encoding(raw_bytes), "replace")
                    if dlp_mode == "redact" and not ws_byte_exact:
                        redacted, dlp_findings = dlp._redact_and_check(dlp_text)
                        dlp_refused = dlp_findings
                        if redacted != dlp_text:
                            raw_bytes = redacted.encode("utf-8")
                            req_data = json.loads(raw_bytes)
                    else:
                        dlp_findings = dlp.scan_request_text(dlp_text)
                        dlp_refused, dlp_hint = dlp._refusals(dlp_text, dlp_findings)
            except Exception as exc:
                dlp_failed = True
                if type(exc).__name__ == "InvalidDLPModeError":
                    dlp_invalid_mode = True
            if dlp_invalid_mode:
                await websocket.close(1008, "Invalid or empty DLP mode (fail-closed)")
                return
            if dlp_failed and dlp_mode != "warn":
                await websocket.close(1008, "DLP scanner error (fail-closed)")
                return
            if dlp_findings and not dlp_failed:
                # A log handler that fails does not change what happens to the request.
                with suppress(Exception):
                    _warn_findings(
                        logging.getLogger(__name__),
                        dlp_findings,
                        action="detected on websocket route; request blocked"
                        if dlp_refused
                        else "detected in outbound request",
                        hint="" if dlp_refused else dlp_hint,
                    )
                if dlp_refused:
                    reason = "Blocked by DLP policy"
                    if dlp_mode == "block-keys":  # At most 123 bytes.
                        reason = (
                            f"DLP: {dlp_refused[0].rule_id}, nothing sent. It stays in the "
                            "conversation: remove it, start a new one or set TOKENPAK_DLP_MODE"
                        )
                    await websocket.close(1008, reason)
                    return

        if ws_byte_exact:
            # Byte-exact route (Claude Code, Anthropic OAuth, transparent mode):
            # forward inbound bytes untouched — never re-serialize or compact.
            compressed_body = raw_bytes
        else:
            # Force streaming
            req_data["stream"] = True
            body_bytes: bytes = json.dumps(req_data).encode()

            # Apply TokenPak compression pipeline (sync — run in thread executor)
            loop = asyncio.get_event_loop()
            try:
                compressed_body, _sent, _orig, _prot = await loop.run_in_executor(
                    None, compact_request_body, body_bytes
                )
            except Exception:
                compressed_body = body_bytes
            if dlp_mode not in ("", "warn") and compressed_body != body_bytes:
                # The compression step can add text. As over HTTP, the last scan reads what goes out.
                try:
                    final_dlp = DLPScanner(dlp_mode)
                    final_text = compressed_body.decode("utf-8")
                    if dlp_mode == "redact":
                        redacted, left = final_dlp._redact_and_check(final_text)
                        refuse = bool(left) or redacted != final_text
                    else:
                        found = final_dlp.scan_request_text(final_text)
                        refuse = bool(final_dlp._refusals(final_text, found)[0])
                except Exception:
                    refuse = True
                if refuse:
                    await websocket.close(
                        1008, "DLP policy: blocked after compression, nothing sent"
                    )
                    return

        loop = asyncio.get_event_loop()

        # Forward headers: preserve anthropic-* / x-claude-code-* prefixes and auth,
        # stripping hop-by-hop, proxy-auth, WebSocket upgrade, and TokenPak-internal headers.
        client_has_auth = any(k.lower() in ("x-api-key", "authorization") for k in ws_headers)
        filtered = filter_anthropic_headers(
            ws_headers,
            route=ws_route,
            client_has_auth=client_has_auth,
        )
        fwd_headers: Dict[str, str] = {
            "Content-Type": "application/json",
            "anthropic-version": "2023-06-01",
        }
        fwd_headers.update(filtered)
        fwd_headers["Content-Length"] = str(len(compressed_body))
        fwd_headers["Host"] = upstream_host

        # Connect to upstream and stream SSE back (sync — run in executor)
        def _connect_upstream() -> tuple[http.client.HTTPSConnection, http.client.HTTPResponse]:
            ctx = ssl.create_default_context()
            conn = http.client.HTTPSConnection(upstream_host, timeout=UPSTREAM_TIMEOUT, context=ctx)
            conn.request("POST", upstream_path, body=compressed_body, headers=fwd_headers)
            return conn, conn.getresponse()

        try:
            conn, resp = await loop.run_in_executor(None, _connect_upstream)
        except Exception as exc:
            await websocket.close(1011, f"Upstream connection failed: {str(exc)[:100]}")
            return

        # Non-2xx: close with error code 1011
        if resp.status >= 400:
            try:
                err_body = await loop.run_in_executor(None, resp.read)
                await websocket.send(err_body.decode("utf-8", errors="replace"))
            except Exception:
                pass
            await websocket.close(1011, f"Upstream error {resp.status}")
            return

        # Stream SSE chunks back as text frames
        while True:
            chunk = await loop.run_in_executor(None, resp.read, 4096)
            if not chunk:
                break
            try:
                await websocket.send(chunk.decode("utf-8", errors="replace"))
            except Exception:
                break  # client disconnected

        await websocket.close(1000, "Done")

    except Exception as exc:
        try:
            await websocket.close(1011, str(exc)[:123])
        except Exception:
            pass
    finally:
        with _ws_active_connections_lock:
            _ws_active_connections -= 1


# ---------------------------------------------------------------------------
# Server startup
# ---------------------------------------------------------------------------


def start_ws_server(
    compact_request_body: CompactRequest,
    host: str = "127.0.0.1",
) -> "threading.Thread | None":
    """Start the asyncio WebSocket server in a daemon thread on WS_PORT.

    Args:
        compact_request_body: The compression callable from runtime/proxy.py.
        host: Bind host for the WebSocket listener. Defaults to loopback
            (mirrors ``ProxyServer.__init__``'s safe default) so this server
            is never accidentally exposed off-host.

    Returns:
        The daemon thread running the WS server, or None if websockets not installed.
    """
    try:
        from websockets.asyncio.server import serve as ws_serve
    except ImportError:
        print(
            "[ws] websockets library not installed — WebSocket server disabled. Run: pip install websockets>=12.0"
        )
        return None

    async def _serve() -> None:
        async def _handler(ws: Any) -> None:
            await _ws_handler(ws, compact_request_body)

        try:
            async with ws_serve(_handler, host, WS_PORT, reuse_address=True):
                print(f"[ws] TokenPak WebSocket server ready — host={host} port={WS_PORT}")
                await asyncio.Future()  # run until cancelled
        except Exception as exc:
            print(f"[ws] WebSocket server error: {exc}")

    def _run() -> None:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        try:
            loop.run_until_complete(_serve())
        except Exception:
            pass

    t = threading.Thread(target=_run, daemon=True, name="tokenpak-ws-server")
    t.start()
    return t


__all__ = [
    "UPSTREAM_ROUTES",
    "UPSTREAM_TIMEOUT",
    "WS_MAX_CONNECTIONS",
    "WS_PORT",
    "start_ws_server",
]
