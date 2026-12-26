#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""MCP stdio server for the tokenpak companion.

Implements the MCP protocol (JSON-RPC 2.0 over stdio) without external
dependencies.  Claude Code starts this as a child process via --mcp-config.

Usage::

    # Started automatically by `tokenpak claude` launcher
    # Or manually for testing:
    python3 -m tokenpak.companion.mcp.server
"""

from __future__ import annotations

import json
import os
import queue
import sys
import threading
from collections.abc import Mapping
from typing import TYPE_CHECKING as _TYPE_CHECKING
from typing import Any

import tokenpak

from .tools import TOOLS, CompanionState, active_tools, current_session_id

if _TYPE_CHECKING:
    from collections.abc import Callable, Mapping
    from pathlib import Path
    from typing import TextIO

    from tokenpak.companion._task_access import Actor, Task, TaskService, TaskSession
    from tokenpak.companion._task_discovery import SharedSummary, TaskDiscovery
    from tokenpak.companion._task_evidence import TaskEvidence
    from tokenpak.companion._task_messages import TaskMessages, UpdateOptions
    from tokenpak.companion.codex._statusline import CodexFooter

_NO_METHOD = -32601
_BAD_REQUEST = -32600
_BAD_PARAMS = -32602
_INTERNAL_ERROR = -32603

_PROTOCOL_VERSIONS = ("2024-11-05", "2025-06-18")

#: The footer for Codex: ``1`` offers it, ``0`` does not. Else the name of the client decides.
_FOOTER_SWITCH = "TOKENPAK_CODEX_STATUSLINE"
_CODEX_CLIENT = "codex-mcp-client"
_FOOTER_STATE = "com.openai/codex-statusline-state"
_FOOTER_URI = "ui://tokenpak/footer"
#: Not in ``TOOLS``: no other client can use it, and each tool costs input tokens.
_FOOTER_TOOL = {
    "name": "tokenpak_statusline",
    "title": "TokenPak status line",
    "description": "Show the TokenPak fields in the Codex footer.",
    "inputSchema": {"type": "object", "properties": {}},
    "_meta": {"openai/ui": {"entrypoints": [{"type": "statusline", "resourceUri": _FOOTER_URI}]}},
}

#: More calls than this wait in the pipe of the client.
_MAX_WAITING_CALLS = 64

_stdout_lock = threading.Lock()


def _send(obj: dict[str, Any]) -> None:
    """Write a JSON-RPC response to stdout. Two threads answer, so one line goes out at a time."""
    line = json.dumps(obj) + "\n"
    with _stdout_lock:
        sys.stdout.write(line)
        sys.stdout.flush()


def _reply(req_id: int | str, result: dict[str, Any]) -> None:
    _send({"jsonrpc": "2.0", "id": req_id, "result": result})


def _refuse(req_id: int | str | None, code: int, message: str) -> None:
    _send({"jsonrpc": "2.0", "id": req_id, "error": {"code": code, "message": message}})


def _footer_offered(client: str) -> bool:
    """If this client gets the Codex footer. A variable of Codex in the environment is no proof.

    A Claude Code that runs inside Codex inherits each variable, also the switch.
    """
    switch = os.environ.get(_FOOTER_SWITCH, "").strip().lower()
    if switch in ("0", "false", "no", "off"):
        return False
    if switch in ("1", "true", "yes", "on"):
        return not client or "codex" in client.lower()
    return client == _CODEX_CLIENT


def _handle_initialize(req_id: int | str, params: Mapping[str, Any], footer: bool) -> None:
    wanted = params.get("protocolVersion")
    _reply(
        req_id,
        {
            "protocolVersion": wanted if wanted in _PROTOCOL_VERSIONS else _PROTOCOL_VERSIONS[0],
            "capabilities": {"tools": {}, "resources": {}} if footer else {"tools": {}},
            "serverInfo": {
                "name": "tokenpak-companion",
                "version": "0.1.0",
            },
        },
    )


def _handle_tools_list(req_id: int | str, state: CompanionState, footer: bool = False) -> None:
    # Advertised schemas ride every model request; the lean profile thins
    # the list to core tools. Dispatch stays unfiltered (see ToolDef.core).
    tools: list[dict[str, Any]] = [
        {
            "name": t.name,
            "description": t.description,
            "inputSchema": t.input_schema,
        }
        for t in active_tools(state.config.profile)
    ]
    _reply(req_id, {"tools": [*tools, _FOOTER_TOOL] if footer else tools})


def _handle_tools_call(req_id: int | str, params: dict[str, Any], state: CompanionState) -> None:
    tool_name = params.get("name", "")
    args = params.get("arguments", {})
    state.call_count += 1

    # Bind the live session id from the pre_send hook marker before each
    # dispatch. The hook (a separate process) writes the marker; this is how
    # the long-lived MCP server learns the active session for journal_write,
    # journal_read, and session_info. Refreshed per call so /clear (new
    # session id) is picked up without restarting the server.
    _sid = current_session_id()
    from tokenpak.status.binding import ENV

    if _sid or os.environ.get(ENV):
        state.session_id = _sid

    # Find the tool
    tool = None
    for t in TOOLS:
        if t.name == tool_name:
            tool = t
            break

    if tool is None:
        _refuse(req_id, _NO_METHOD, f"Unknown tool: {tool_name}")
        return

    try:
        result_text = tool.handler(state, args)
    except (Exception, SystemExit) as e:  # An exit would end only the thread of the tools.
        result_text = json.dumps({"error": str(e)})

    _reply(req_id, {"content": [{"type": "text", "text": result_text}]})


class _Connection:
    """The client at the other end of stdin and stdout.

    A tool can take minutes, and Codex gives up a footer that does not answer in five
    seconds. So one thread runs the tools, in the order of the calls, and the thread that
    reads stdin answers the rest at once.

    A tool that starts a program must give it its own stdin, for example ``DEVNULL``. On
    Windows, a program waits if it shares the stdin that this server reads.
    """

    def __init__(self, state: CompanionState) -> None:
        from tokenpak.status.binding import ENV

        self._state = state
        self._discovery: TaskDiscovery | None = None
        self._messages: TaskMessages | None = None
        self._closed = False
        self._aborted = False
        self._launch_dir = os.environ.get(ENV, "")
        self._footer_on = _footer_offered("")
        self._footer: CodexFooter | None = None
        self._calls: queue.Queue[tuple[int | str, dict[str, Any]] | None] = queue.Queue(
            _MAX_WAITING_CALLS
        )
        self._worker: threading.Thread | None = None

    def bind_task(
        self, service: TaskService, task: Task, actor: Actor, version: int
    ) -> TaskSession:
        """Bind a trusted service caller separately from the client's JSON-RPC methods."""
        return service.bind(task, actor, version, current_session=self._session_check(actor))

    def _session_check(self, actor: Actor) -> Callable[[], str]:
        from tokenpak.status.binding import ENV

        # Ordinary tools also support a shared marker and cached session. A
        # task binding requires a live marker scoped to this original launch.
        live = True

        def current_session() -> str:
            nonlocal live
            live = (
                live
                and bool(self._launch_dir)
                and os.path.isabs(self._launch_dir)
                and os.environ.get(ENV) == self._launch_dir
                and current_session_id() == actor.session
                and not self._closed
            )
            return actor.session if live else ""

        return current_session

    @classmethod
    def for_discovery(
        cls,
        state: CompanionState,
        service: TaskService,
        task: Task,
        actor: Actor,
        version: int,
        source: Callable[[], tuple[SharedSummary, ...]],
        *,
        independent_review: bool = True,
    ) -> _Connection:
        """A dedicated local connection with no access to any personal tool."""
        from tokenpak.companion._task_discovery import TaskDiscovery

        connection = cls(state)
        session = connection.bind_task(service, task, actor, version)
        connection._discovery = TaskDiscovery(session, source, independent_review)
        return connection

    @classmethod
    def for_messaging(
        cls,
        state: CompanionState,
        service: TaskService,
        task: Task,
        actor: Actor,
        version: int,
        source: Callable[[], tuple[SharedSummary, ...]],
        *,
        path: Path,
        recipients: Mapping[str, Actor],
        presentation: Callable[[str], bool] | None = None,
        evidence: TaskEvidence | None = None,
        updates: UpdateOptions | None = None,
        independent_review: bool = True,
        store_id: str | None = None,
        create_if_missing: bool | None = None,
    ) -> _Connection:
        """Only the host can create this dedicated local task connection."""
        from tokenpak.companion._task_discovery import TaskDiscovery
        from tokenpak.companion._task_messages import TaskMessages

        connection = cls(state)
        messages = TaskMessages(
            path,
            service,
            task,
            actor,
            version,
            recipients=recipients,
            current_session=connection._session_check(actor),
            presentation=presentation,
            evidence=evidence,
            updates=updates,
            store_id=store_id,
            create_if_missing=create_if_missing,
        )
        connection._discovery = TaskDiscovery(messages.mailbox.session, source, independent_review)
        connection._messages = messages
        return connection

    def task_update_boundaries(self) -> tuple[str, ...]:
        """Report only configured local opportunities. No hooks are installed here."""
        return self._messages.boundaries if self._messages is not None else ()

    def task_hint(self, boundary: str) -> dict | None:
        """A host pull at a supported boundary, never a wakeup or action clearance."""
        if self._messages is None:
            raise PermissionError("Task updates are unavailable")
        return self._messages.hint(boundary)

    def task_cli(
        self, argv: list[str], *, stdin: TextIO | None = None, stdout: TextIO | None = None
    ) -> int:
        """Run one local command under the same binding as the task tools."""
        from tokenpak.companion.task_cli import main as task_command

        return task_command(argv, commands=self._messages, stdin=stdin, stdout=stdout)

    def task_digest(self, boundary: str, *, after: str | None = None) -> dict:
        """Called by the trusted host at start, resume or compaction."""
        if self._discovery is None:
            raise PermissionError("Task discovery is unavailable")
        return self._discovery.digest(boundary, after=after)

    def _answer_task(self, req_id: int | str, method: str, params: dict[str, Any]) -> None:
        from tokenpak.companion._task_discovery import TOOLS as discovery_tools

        tools = list(discovery_tools)
        if self._messages is not None:
            tools.extend(self._messages.tools)

        if method == "initialize":
            _handle_initialize(req_id, params, False)
        elif method == "ping":
            _reply(req_id, {})
        elif method == "tools/list":
            _reply(req_id, {"tools": tools})
        elif method == "tools/call" and self._discovery is not None:
            name = params.get("name")
            args = params.get("arguments", {})
            if not isinstance(name, str) or name not in {tool["name"] for tool in tools}:
                _refuse(req_id, _NO_METHOD, "Unknown task tool")
                return
            if not isinstance(args, dict):
                _refuse(req_id, _BAD_PARAMS, "Invalid task arguments")
                return
            try:
                if name in {tool["name"] for tool in discovery_tools}:
                    result = self._discovery.call(name, args)
                elif self._messages is not None and params.keys() <= {"name", "arguments", "_meta"}:
                    result = self._messages.call(name, args)
                else:
                    raise ValueError("Invalid task arguments")
                text = json.dumps(result)
            except Exception:
                # Never reflect data, internal paths or audit errors to a client.
                _refuse(req_id, _INTERNAL_ERROR, "Task context unavailable")
                return
            _reply(req_id, {"content": [{"type": "text", "text": text}]})
        else:
            _refuse(req_id, _NO_METHOD, "Unknown task method")

    def receive(self, line: bytes | str) -> None:
        """Handle one line of stdin. A wrong line never ends the server."""
        try:
            if self._messages is not None:
                from tokenpak.companion._task_messages import load_request

                request = load_request(line)
            else:
                request = json.loads(line)
        except (ValueError, RecursionError):  # Also a number with too many digits.
            # Request text and parser exception details may contain private content.
            print("tokenpak-companion-mcp JSON parse error", file=sys.stderr, flush=True)
            return
        if not isinstance(request, dict):
            _refuse(None, _BAD_REQUEST, "Invalid request")
            return
        if "id" not in request:
            return  # A notification. It never gets an answer.
        req_id, method = request["id"], request.get("method")
        if type(req_id) not in (int, str):
            _refuse(None, _BAD_REQUEST, "Invalid request")
            return
        if not isinstance(method, str):
            _refuse(req_id, _BAD_REQUEST, "Invalid request")
            return
        params = request.get("params")
        if params is None:  # Some clients write ``null`` for "no parameters".
            params = {}
        if not isinstance(params, dict):
            _refuse(req_id, _BAD_PARAMS, "Invalid params")
            return
        try:
            self._answer(req_id, method, params)
        except Exception as error:
            print(
                f"tokenpak-companion-mcp internal error: {type(error).__name__}",
                file=sys.stderr,
                flush=True,
            )
            _refuse(req_id, _INTERNAL_ERROR, "Internal error")

    def close(self, *, wait: bool = True) -> None:
        """Drain calls at EOF. A broken or interrupted input must not block shutdown."""
        self._closed = True
        if self._worker is None:
            return
        if wait:
            self._calls.put(None)
            self._worker.join()
        else:
            # Wake an idle daemon. A full queue already wakes it, and the
            # worker will exit before handling the next call.
            self._aborted = True
            try:
                self._calls.put_nowait(None)
            except queue.Full:
                pass

    def _answer(self, req_id: int | str, method: str, params: dict[str, Any]) -> None:
        if self._discovery is not None:
            self._answer_task(req_id, method, params)
            return
        if method == "initialize":
            client = params.get("clientInfo")
            name = client.get("name") if isinstance(client, dict) else None
            self._footer_on = _footer_offered(name if isinstance(name, str) else "")
            _handle_initialize(req_id, params, self._footer_on)
        elif method == "ping":
            _reply(req_id, {})
        elif method == "tools/list":
            _handle_tools_list(req_id, self._state, self._footer_on)
        elif method == "tools/call":
            self._call(req_id, params)
        elif self._footer_on and method == "resources/list":
            resource = {"uri": _FOOTER_URI, "name": "footer", "mimeType": "application/json"}
            _reply(req_id, {"resources": [resource]})
        elif self._footer_on and method == "resources/templates/list":
            _reply(req_id, {"resourceTemplates": []})
        elif self._footer_on and method == "resources/read":
            self._read_footer(req_id, params)
        else:
            _refuse(req_id, _NO_METHOD, f"Method not found: {method}")

    def _call(self, req_id: int | str, params: dict[str, Any]) -> None:
        if params.get("arguments") is None:
            params = {**params, "arguments": {}}
        if not isinstance(params.get("name"), str) or not isinstance(params["arguments"], dict):
            _refuse(req_id, _BAD_PARAMS, "Invalid params")
            return
        if self._footer_on and params["name"] == _FOOTER_TOOL["name"]:
            text = f"The status line resource is {_FOOTER_URI}."
            _reply(req_id, {"content": [{"type": "text", "text": text}]})
            return
        if self._worker is None:
            worker = threading.Thread(target=self._run_calls, name="tokenpak-tools", daemon=True)
            worker.start()
            self._worker = worker
        self._calls.put((req_id, params))

    def _run_calls(self) -> None:
        while (call := self._calls.get()) is not None:
            if self._aborted:
                return
            req_id, params = call
            try:
                _handle_tools_call(req_id, params, self._state)
            except BaseException:
                # The result is no JSON, or the client is gone. The next call must still run.
                try:
                    _refuse(req_id, _INTERNAL_ERROR, "Internal error")
                except (OSError, ValueError):
                    pass

    def _read_footer(self, req_id: int | str, params: dict[str, Any]) -> None:
        if params.get("uri") != _FOOTER_URI:
            _refuse(req_id, _BAD_PARAMS, "Unknown resource")
            return
        if self._footer is None:
            from tokenpak.companion.codex._statusline import CodexFooter

            self._footer = CodexFooter()
        meta = params.get("_meta")
        state = meta.get(_FOOTER_STATE) if isinstance(meta, dict) else None
        tree = self._footer.render(state)
        content = {"uri": _FOOTER_URI, "mimeType": "application/json", "text": json.dumps(tree)}
        _reply(req_id, {"contents": [content]})


def main() -> None:
    """MCP server main loop — read JSON-RPC from stdin, dispatch, respond."""
    connection = _Connection(CompanionState())
    try:
        print(f"tokenpak-companion-mcp v{tokenpak.__version__} ready", file=sys.stderr, flush=True)

        # The protocol is UTF-8. The text mode of Windows would read it as cp1252.
        for line in getattr(sys.stdin, "buffer", sys.stdin):
            if line.strip():
                connection.receive(line)
    except BaseException:
        connection.close(wait=False)
        raise
    connection.close()


if __name__ == "__main__":
    main()
