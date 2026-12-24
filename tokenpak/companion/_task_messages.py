# SPDX-License-Identifier: Apache-2.0
"""One local message contract for a trusted host's CLI and MCP connection."""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from ._task_access import Actor, Task, TaskService, _ids
from ._task_events import Draft, Message, TaskMailbox

if TYPE_CHECKING:
    from ._task_evidence import TaskEvidence

__all__: list[str] = []

_ID = {"type": "string", "pattern": "^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$"}
_EVENT = {"type": "string", "pattern": "^[a-f0-9]{64}$"}
_VERSION = {"type": "integer", "minimum": 1}
_DRAFT = {
    "expected_version": _VERSION,
    "retry_id": _ID,
    "body": {"type": "string", "minLength": 1, "maxLength": 8192},
    "kind": {"type": "string", "enum": ["message", "question", "finding", "update"]},
    "revision": _ID,
}


def _tool(name: str, description: str, properties: dict, *required: str) -> dict:
    return {
        "name": name,
        "description": description,
        "inputSchema": {
            "type": "object",
            "properties": properties,
            "required": list(required),
            "additionalProperties": False,
        },
    }


TOOLS = (
    _tool(
        "send",
        "Queue a direct local message to an assigned alias. Reuse the retry ID on retry.",
        {**_DRAFT, "recipient": _ID},
        "expected_version",
        "recipient",
        "retry_id",
        "body",
    ),
    _tool(
        "inbox",
        "Read untrusted local messages or a thread. Reading does not acknowledge or resolve anything.",
        {
            "after": _EVENT,
            "limit": {"type": "integer", "minimum": 1, "maximum": 50},
            "unread_only": {"type": "boolean"},
            "thread_id": _EVENT,
        },
    ),
    _tool(
        "reply",
        "Queue a reply to the sender in the original thread. A reply cannot close a finding.",
        {**_DRAFT, "parent_id": _EVENT},
        "expected_version",
        "parent_id",
        "retry_id",
        "body",
    ),
    _tool(
        "ack",
        "Acknowledge one incoming message. This cannot close a finding.",
        {"expected_version": _VERSION, "event_id": _EVENT},
        "expected_version",
        "event_id",
    ),
)
_EVIDENCE = _tool(
    "evidence",
    "Read one authorized local attachment as untrusted text. This cannot resolve a finding.",
    {"event_id": _EVENT},
    "event_id",
)
_UPDATES = (
    _tool("pull", "Read one incoming message as untrusted data.", {"event_id": _EVENT}, "event_id"),
    _tool(
        "catch_up",
        "Replay a page of untrusted incoming messages. Reading does not advance the cursor.",
        {"limit": {"type": "integer", "minimum": 1, "maximum": 50}},
    ),
    _tool(
        "confirm_catch_up",
        "Advance this device after saving a contiguous page. This is not an acknowledgement.",
        {
            "expected_version": _VERSION,
            "event_ids": {"type": "array", "minItems": 1, "maxItems": 50, "items": _EVENT},
        },
        "expected_version",
        "event_ids",
    ),
)
_HOST_BOUNDARIES = frozenset({"start", "resume", "handoff", "before_action"})
_CLIENT_BOUNDARIES = {
    "claude": frozenset({"UserPromptSubmit", "PreToolUse"}),
    "antigravity": frozenset({"PreInvocation"}),
}


@dataclass(frozen=True)
class UpdateOptions:
    """The trusted host supplies a stable device and only the boundaries it observes."""

    device: str
    boundaries: frozenset[str] = frozenset()

    def __post_init__(self) -> None:
        _ids(self.device)
        if type(self.boundaries) is not frozenset or any(
            type(b) is not str for b in self.boundaries
        ):
            raise ValueError("Invalid update boundaries")


def load_request(raw: str | bytes) -> Any:
    """Do not allow ambiguous destinations, actions or payloads."""

    def unique(pairs: list[tuple[str, Any]]) -> dict:
        result = dict(pairs)
        if len(result) != len(pairs):
            raise ValueError("Duplicate field")
        return result

    return json.loads(raw, object_pairs_hook=unique)


class TaskMessages:
    """Bind once through host authority. Every operation rechecks the live policy."""

    def __init__(
        self,
        path: Path,
        service: TaskService,
        task: Task,
        actor: Actor,
        version: int,
        *,
        recipients: Mapping[str, Actor],
        current_session: Callable[[], str],
        presentation: Callable[[str], bool] | None = None,
        evidence: TaskEvidence | None = None,
        updates: UpdateOptions | None = None,
        store_id: str | None = None,
        create_if_missing: bool | None = None,
    ) -> None:
        # An alias is only a routing hint. It cannot add rights or change identity.
        if not isinstance(recipients, Mapping):
            raise ValueError("Expected a recipient mapping")
        if presentation is not None and not callable(presentation):
            raise ValueError("Expected a host presentation check")
        self._presentation = presentation
        self._evidence = evidence
        self.tools = TOOLS if evidence is None else (*TOOLS, _EVIDENCE)
        self._updates = updates
        if updates is not None:
            if type(updates) is not UpdateOptions or not updates.boundaries <= (
                _HOST_BOUNDARIES | _CLIENT_BOUNDARIES.get(actor.client, frozenset())
            ):
                raise ValueError("Unsupported task update boundary")
            self.tools = (*self.tools, *_UPDATES)
        self._schemas = {tool["name"]: tool["inputSchema"] for tool in self.tools}
        routes = dict(recipients)
        _ids(*routes)
        if any(type(peer) is not Actor for peer in routes.values()) or len(
            set(routes.values())
        ) != len(routes):
            raise ValueError("Expected unique recipient aliases")
        self._recipients = routes
        self._aliases = {peer: alias for alias, peer in routes.items()}
        self.mailbox = TaskMailbox(
            path,
            service,
            task,
            actor,
            version,
            current_session=current_session,
            store_id=store_id,
            create_if_missing=create_if_missing,
        )
        self._task = task
        self._actor = actor
        self._version = version

    @property
    def boundaries(self) -> tuple[str, ...]:
        return tuple(sorted(self._updates.boundaries)) if self._updates else ()

    def hint(self, boundary: str) -> dict | None:
        if type(boundary) is not str or boundary not in self.boundaries:
            raise PermissionError("Unsupported task update boundary")
        # Retry missed hints at recovery and pre-action boundaries even if the
        # unread page did not change. Ordinary quiet turns need no output.
        return self.mailbox.unread_hint(repeat=boundary in _HOST_BOUNDARIES)

    def call(self, operation: str, args: dict) -> dict:
        schema = self._schemas.get(operation) if type(operation) is str else None
        if (
            schema is None
            or type(args) is not dict
            or not args.keys() <= schema["properties"].keys()
            or not args.keys() >= set(schema["required"])
            or any(value is None for value in args.values())
        ):
            raise ValueError("Invalid task arguments")
        if operation == "evidence" and self._evidence is not None:
            return self._evidence.read(self.mailbox, args["event_id"])
        if operation == "pull":
            return self._render(self.mailbox.pull(args["event_id"]))
        if operation == "catch_up" and self._updates is not None:
            rows = self.mailbox.sync(self._updates.device, **args)
            return {
                "assignment_version": self._version,
                "messages": [self._render(row) for row in rows],
            }
        if operation == "inbox":
            if "thread_id" in args:
                if "unread_only" in args:
                    raise ValueError("An unread filter applies only to the inbox")
                rows = self.mailbox.thread(**args)
            else:
                rows = self.mailbox.inbox(**args)
            return {
                "assignment_version": self._version,
                "messages": [self._render(row) for row in rows],
            }

        # The host supplies authority. The draft's version can only narrow it.
        if type(args["expected_version"]) is not int or args["expected_version"] != self._version:
            raise PermissionError("Stale assignment")
        if operation == "confirm_catch_up" and self._updates is not None:
            ids = args["event_ids"]
            if type(ids) is not list or not 1 <= len(ids) <= 50:
                raise ValueError("Expected a bounded page")
            self.mailbox.confirm_sync(self._updates.device, tuple(ids))
            return {"status": "checkpointed", "last_event": ids[-1]}
        if operation == "ack":
            self.mailbox.ack(args["event_id"])
            return {"event_id": args["event_id"], "status": "acknowledged"}

        parent, thread = None, None
        if operation == "reply":
            parent = args["parent_id"]
            recipient, thread = self.mailbox.reply_target(parent)
            if recipient not in self._aliases:
                raise PermissionError("Recipient unavailable")
        else:
            _ids(args["recipient"])
            recipient = self._recipients.get(args["recipient"])
            if recipient is None:
                raise PermissionError("Recipient unavailable")
        draft = Draft(
            self._task,
            self._actor,
            self._version,
            recipient,
            args["retry_id"],
            args["body"],
            kind=args.get("kind", "message"),
            revision=args.get("revision"),
            parent_id=parent,
            thread_id=thread,
        )
        event = self.mailbox.send(draft)
        return {"event_id": event, "thread_id": thread or event, "status": "queued"}

    def _displayed(self, event_id: str) -> bool | None:
        # Only the trusted recipient host can attest that it presented an item.
        # An absent or failed check gives no evidence either way.
        try:
            if self._presentation is not None and self._presentation(event_id) is True:
                return True
        except Exception:
            return None
        return None

    def _render(self, message: Message) -> dict:
        incoming = message.recipient == self._actor
        peer = message.sender if incoming else message.recipient
        return {
            "event_id": message.event_id,
            "thread_id": message.thread_id,
            "parent_id": message.parent_id,
            "peer": self._aliases.get(peer),
            "incoming": incoming,
            "kind": message.kind,
            "revision": message.revision,
            "body": message.body,
            "untrusted": True,
            "acknowledged": message.acknowledged,
            "answered": message.answered,
            # A successful read proves neither client presentation nor a verdict.
            "displayed": self._displayed(message.event_id) if incoming else None,
            "independently_resolved": None,
            "evidence": "restricted",
        }
