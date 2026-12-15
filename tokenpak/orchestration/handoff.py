"""tokenpak.orchestration.handoff — Context handoff between agents.

Allows agents to pass context references, summaries, and next steps
to each other. Handoffs are stored as JSON in ``<tokenpak_home>/handoffs/``.

Public API:
    manager = HandoffManager()
    handoff = manager.create_handoff(
        from_agent="planner",
        to_agent="reviewer",
        context_refs=[ContextRef(type="file", path="/path/to/file")],
        what_was_done="Implemented X",
        whats_next="Review Y",
    )
    handoff = manager.receive_handoff(handoff.id)   # validate refs
    handoff = manager.apply_handoff(handoff.id)     # load context, mark applied
    manager.expire_stale()                          # auto-expire past TTL
    handoffs = manager.list_handoffs(to_agent="reviewer")
"""

from __future__ import annotations

import json
import os
import threading
import time
import uuid
from copy import deepcopy
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Iterable, List, Mapping, Optional, TypeAlias, Union, cast

from tokenpak import _paths
from tokenpak.core._limits import check_text
from tokenpak.tip._fields import string_list

DEFAULT_HANDOFF_DIR = _paths.write_home() / "handoffs"
DEFAULT_TTL_HOURS = 24
# Optional allowlist of agent IDs. Empty by default so any non-empty agent name
# is accepted unless configured via TOKENPAK_REGISTERED_AGENTS or
# HandoffManager(allowed_agents=...).
REGISTERED_AGENTS: set[str] = {
    a.strip() for a in os.environ.get("TOKENPAK_REGISTERED_AGENTS", "").split(",") if a.strip()
}

JsonValue: TypeAlias = Union[
    None,
    bool,
    int,
    float,
    str,
    list["JsonValue"],
    dict[str, "JsonValue"],
]
JsonObject: TypeAlias = dict[str, JsonValue]


def _text(value: object, field: str, *, empty: bool = False) -> str:
    if not isinstance(value, str) or (not empty and not value.strip()):
        raise ValueError(f"{field} must be {'a string' if empty else 'a non-empty string'}")
    check_text(value, field)
    return value


def _timestamp(value: object, field: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not 0 <= value < 2**53:
        raise ValueError(f"{field} must be a finite, non-negative number below 2**53")
    return float(value)


def _metadata(value: object) -> JsonObject:
    if not isinstance(value, Mapping):
        raise ValueError("metadata must be an object")
    return deepcopy(dict(value))


class HandoffStatus(str, Enum):
    PENDING = "pending"  # created, not yet received
    RECEIVED = "received"  # validated and acknowledged
    APPLIED = "applied"  # context loaded into working set
    EXPIRED = "expired"  # TTL passed without being applied
    INVALID = "invalid"  # refs could not be validated


@dataclass
class ContextRef:
    """A single context reference passed in a handoff."""

    type: str  # "file", "note", "url", "snippet", "task"
    path: str  # path, URL, or identifier
    description: str = ""
    valid: Optional[bool] = None  # set during receive_handoff validation

    def to_dict(self) -> JsonObject:
        return {
            "type": self.type,
            "path": self.path,
            "description": self.description,
            "valid": self.valid,
        }

    @classmethod
    def from_dict(cls, d: Mapping[str, JsonValue]) -> "ContextRef":
        if not isinstance(d, Mapping):
            raise ValueError("context_refs must contain objects")
        valid = d.get("valid")
        if valid is not None and not isinstance(valid, bool):
            raise ValueError("context_refs.valid must be a boolean or null")
        return cls(
            type=_text(d.get("type"), "context_refs.type"),
            path=_text(d.get("path"), "context_refs.path"),
            description=_text(d.get("description", ""), "description", empty=True),
            valid=valid,
        )


@dataclass
class Handoff:
    """A context handoff record."""

    id: str
    from_agent: str
    to_agent: str
    context_refs: List[ContextRef] = field(default_factory=list)
    status: HandoffStatus = HandoffStatus.PENDING
    created_at: float = field(default_factory=time.time)
    expires_at: float = field(default_factory=lambda: time.time() + DEFAULT_TTL_HOURS * 3600)
    received_at: Optional[float] = None
    applied_at: Optional[float] = None

    # Compact summary auto-generated from the fields below
    summary: str = ""

    # Structured summary fields
    what_was_done: str = ""
    whats_next: str = ""
    relevant_files: List[str] = field(default_factory=list)
    metadata: JsonObject = field(default_factory=dict)

    def to_dict(self) -> JsonObject:
        return {
            "id": self.id,
            "from_agent": self.from_agent,
            "to_agent": self.to_agent,
            "context_refs": [ref.to_dict() for ref in self.context_refs],
            "status": self.status.value,
            "created_at": self.created_at,
            "expires_at": self.expires_at,
            "received_at": self.received_at,
            "applied_at": self.applied_at,
            "summary": self.summary,
            "what_was_done": self.what_was_done,
            "whats_next": self.whats_next,
            "relevant_files": list(self.relevant_files),
            "metadata": deepcopy(self.metadata),
        }

    @classmethod
    def from_dict(cls, d: Mapping[str, JsonValue]) -> "Handoff":
        if not isinstance(d, Mapping):
            raise ValueError("Handoff must be an object")
        refs_raw = d.get("context_refs", [])
        if not isinstance(refs_raw, list):
            raise ValueError("context_refs must be a list")
        created = _timestamp(d.get("created_at", time.time()), "created_at")
        return cls(
            id=_text(d.get("id"), "id"),
            from_agent=_text(d.get("from_agent"), "from_agent"),
            to_agent=_text(d.get("to_agent"), "to_agent"),
            context_refs=[ContextRef.from_dict(cast(JsonObject, ref)) for ref in refs_raw],
            status=HandoffStatus(cast(str, d.get("status", "pending"))),
            created_at=created,
            expires_at=_timestamp(
                d.get("expires_at", created + DEFAULT_TTL_HOURS * 3600), "expires_at"
            ),
            received_at=_timestamp(d["received_at"], "received_at")
            if d.get("received_at") is not None
            else None,
            applied_at=_timestamp(d["applied_at"], "applied_at")
            if d.get("applied_at") is not None
            else None,
            summary=_text(d.get("summary", ""), "summary", empty=True),
            what_was_done=_text(d.get("what_was_done", ""), "what_was_done", empty=True),
            whats_next=_text(d.get("whats_next", ""), "whats_next", empty=True),
            relevant_files=list(string_list(d, "relevant_files")),
            metadata=_metadata(d.get("metadata", {})),
        )

    def is_expired(self) -> bool:
        return time.time() >= self.expires_at

    def ttl_remaining_s(self) -> float:
        return max(0.0, self.expires_at - time.time())


def _generate_summary(what_was_done: str, whats_next: str, relevant_files: List[str]) -> str:
    """Auto-generate a compact summary from structured fields."""
    parts = []
    if what_was_done:
        parts.append(f"Done: {what_was_done}")
    if whats_next:
        parts.append(f"Next: {whats_next}")
    if relevant_files:
        file_list = ", ".join(relevant_files[:5])
        if len(relevant_files) > 5:
            file_list += f" (+{len(relevant_files) - 5} more)"
        parts.append(f"Files: {file_list}")
    return " | ".join(parts) if parts else "(no summary)"


class HandoffManager:
    """Manage context handoffs between agents."""

    def __init__(
        self,
        handoff_dir: Optional[Path] = None,
        allowed_agents: Optional[Iterable[str]] = None,
    ):
        self.handoff_dir = Path(handoff_dir) if handoff_dir else DEFAULT_HANDOFF_DIR
        self.handoff_dir.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self.allowed_agents: Optional[set[str]] = (
            {str(a).strip() for a in allowed_agents if str(a).strip()}
            if allowed_agents is not None
            else None
        )

    def _path_for(self, handoff_id: str) -> Path:
        if not handoff_id or Path(handoff_id).name != handoff_id:
            raise ValueError("handoff_id must be a single record name")
        return self.handoff_dir / f"{handoff_id}.json"

    def _save(self, handoff: Handoff) -> None:
        from tokenpak.vault._atomic import _atomic_write

        payload = json.dumps(
            handoff.to_dict(), ensure_ascii=False, allow_nan=False, separators=(",", ":")
        )
        _atomic_write(self._path_for(handoff.id), payload.encode("utf-8"))

    def _load(self, handoff_id: str) -> Optional[Handoff]:
        try:
            raw = self._path_for(handoff_id).read_text(encoding="utf-8")
            handoff = Handoff.from_dict(json.loads(raw))
            return handoff if handoff.id == handoff_id else None
        except (FileNotFoundError, ValueError, KeyError, TypeError, RecursionError):
            return None

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def create_handoff(
        self,
        from_agent: str,
        to_agent: str,
        context_refs: Optional[List[ContextRef]] = None,
        what_was_done: str = "",
        whats_next: str = "",
        relevant_files: Optional[List[str]] = None,
        ttl_hours: float = DEFAULT_TTL_HOURS,
        metadata: Optional[Mapping[str, JsonValue]] = None,
    ) -> Handoff:
        """Create a new handoff and persist it to disk.

        Raises:
            ValueError: if from_agent or to_agent are empty or disallowed by
                ``allowed_agents`` / ``REGISTERED_AGENTS`` when configured.
        """
        if not isinstance(from_agent, str) or not from_agent.strip():
            raise ValueError("from_agent must be a non-empty string")
        if not isinstance(to_agent, str) or not to_agent.strip():
            raise ValueError("to_agent must be a non-empty string")

        allowlist = self.allowed_agents if self.allowed_agents is not None else REGISTERED_AGENTS
        if allowlist:
            if from_agent not in allowlist:
                raise ValueError(
                    f"Unknown from_agent '{from_agent}'. Registered: {sorted(allowlist)}"
                )
            if to_agent not in allowlist:
                raise ValueError(f"Unknown to_agent '{to_agent}'. Registered: {sorted(allowlist)}")

        refs = deepcopy(context_refs or [])
        if not isinstance(refs, list) or not all(isinstance(ref, ContextRef) for ref in refs):
            raise ValueError("context_refs must be a list of ContextRef objects")
        files = list(
            string_list(
                {"relevant_files": [] if relevant_files is None else relevant_files},
                "relevant_files",
            )
        )
        now = time.time()
        ttl = _timestamp(ttl_hours, "ttl_hours")
        expires = _timestamp(now + ttl * 3600, "ttl_hours")
        handoff = Handoff(
            id=str(uuid.uuid4()),
            from_agent=from_agent,
            to_agent=to_agent,
            context_refs=refs,
            status=HandoffStatus.PENDING,
            created_at=now,
            expires_at=expires,
            what_was_done=what_was_done,
            whats_next=whats_next,
            relevant_files=files,
            summary=_generate_summary(what_was_done, whats_next, files),
            metadata=_metadata({} if metadata is None else metadata),
        )
        self._save(handoff)
        return handoff

    def receive_handoff(self, handoff_id: str) -> Handoff:
        """Check file references without changing an existing receipt's timestamp."""
        with self._lock:
            return self._transition(handoff_id, apply=False)

    def apply_handoff(self, handoff_id: str) -> Handoff:
        """Recheck references and record application in a single write.

        The caller loads the files. The manager records the decision only.
        A record previously marked invalid must be received again after repair.
        """
        with self._lock:
            return self._transition(handoff_id, apply=True)

    def _transition(self, handoff_id: str, *, apply: bool) -> Handoff:
        handoff = self._load(handoff_id)
        if handoff is None:
            raise FileNotFoundError(f"Handoff '{handoff_id}' not found")
        if handoff.status == HandoffStatus.APPLIED:
            return handoff
        if handoff.is_expired() or handoff.status == HandoffStatus.EXPIRED:
            if handoff.status != HandoffStatus.EXPIRED:
                handoff.status = HandoffStatus.EXPIRED
                self._save(handoff)
            raise ValueError(f"Handoff '{handoff_id}' has expired")
        if apply and handoff.status == HandoffStatus.INVALID:
            raise ValueError(f"Handoff '{handoff_id}' has invalid refs — cannot apply")

        previous = handoff.status
        for ref in handoff.context_refs:
            ref.valid = ref.type != "file" or Path(ref.path).is_file()
        valid = all(ref.valid for ref in handoff.context_refs)
        handoff.status = HandoffStatus.RECEIVED if valid else HandoffStatus.INVALID
        if previous != handoff.status or handoff.received_at is None:
            handoff.received_at = time.time()
        elif not apply and valid:
            return handoff
        if apply and valid:
            handoff.status = HandoffStatus.APPLIED
            handoff.applied_at = time.time()
        self._save(handoff)
        if apply and not valid:
            raise ValueError(f"Handoff '{handoff_id}' has invalid refs — cannot apply")
        return handoff

    def expire_stale(self) -> int:
        """Expire all handoffs that have passed their TTL. Returns count expired."""
        expired = 0
        for p in self.handoff_dir.glob("*.json"):
            with self._lock:
                h = self._load(p.stem)
                if (
                    h is not None
                    and h.status not in (HandoffStatus.APPLIED, HandoffStatus.EXPIRED)
                    and h.is_expired()
                ):
                    h.status = HandoffStatus.EXPIRED
                    self._save(h)
                    expired += 1
        return expired

    def list_handoffs(
        self,
        to_agent: Optional[str] = None,
        from_agent: Optional[str] = None,
        status: Optional[HandoffStatus] = None,
    ) -> List[Handoff]:
        """List handoffs, optionally filtered by agent or status."""
        results = []
        for p in self.handoff_dir.glob("*.json"):
            h = self._load(p.stem)
            if h is None:
                continue
            if to_agent and h.to_agent != to_agent:
                continue
            if from_agent and h.from_agent != from_agent:
                continue
            if status and h.status != status:
                continue
            results.append(h)
        results.sort(
            key=lambda h: (h.applied_at or h.received_at or h.created_at, h.id), reverse=True
        )
        return results

    def get_handoff(self, handoff_id: str) -> Optional[Handoff]:
        """Get a single handoff by ID."""
        return self._load(handoff_id)


# ---------------------------------------------------------------------------
# TokenPak — high-level block container for agent-to-agent context exchange
# ---------------------------------------------------------------------------


@dataclass
class HandoffBlock:
    """A single content block inside a TokenPak.

    Attributes:
        type:     Semantic type label, e.g. "memory", "evidence", "task_state".
        id:       Unique identifier within the pack.
        content:  Text content.
        metadata: Optional key/value metadata.
    """

    type: str
    id: str
    content: str
    metadata: JsonObject = field(default_factory=dict)

    def __post_init__(self) -> None:
        _text(self.type, "type")
        _text(self.id, "id")
        _text(self.content, "content", empty=True)
        self.metadata = _metadata(self.metadata)

    def to_dict(self) -> JsonObject:
        return self._fields(detach=True)

    def _fields(self, *, detach: bool) -> JsonObject:
        return {
            "type": self.type,
            "id": self.id,
            "content": self.content,
            "metadata": deepcopy(self.metadata) if detach else self.metadata,
        }

    @classmethod
    def from_dict(cls, d: Mapping[str, JsonValue]) -> "HandoffBlock":
        if not isinstance(d, Mapping):
            raise ValueError("block must be an object")
        return cls(
            type=cast(str, d.get("type")),
            id=cast(str, d.get("id")),
            content=cast(str, d.get("content")),
            metadata=cast(JsonObject, d.get("metadata", {})),
        )


class TokenPak:
    """A lightweight container of :class:`HandoffBlock` objects.

    Designed for passing structured context between agents.

    Example::

        pack = TokenPak()
        pack.add(HandoffBlock(type="memory", id="task_state", content=state))
        pack.add(HandoffBlock(type="evidence", id="findings", content=research))
        prompt = pack.to_prompt()

    """

    def __init__(self, blocks: Optional[List[HandoffBlock]] = None):
        self._blocks: List[HandoffBlock] = list(blocks or [])

    # ------------------------------------------------------------------
    # Mutation
    # ------------------------------------------------------------------

    def add(self, block: HandoffBlock) -> "TokenPak":
        """Append a block to the pack. Returns self for chaining."""
        self._blocks.append(block)
        return self

    def remove(self, block_id: str) -> bool:
        """Remove a block by id. Returns True if found and removed."""
        before = len(self._blocks)
        self._blocks = [b for b in self._blocks if b.id != block_id]
        return len(self._blocks) < before

    # ------------------------------------------------------------------
    # Access
    # ------------------------------------------------------------------

    def get(self, block_id: str) -> Optional[HandoffBlock]:
        """Return the first block with the given id, or None."""
        for b in self._blocks:
            if b.id == block_id:
                return b
        return None

    def blocks_by_type(self, block_type: str) -> List[HandoffBlock]:
        """Return all blocks with the given type."""
        return [b for b in self._blocks if b.type == block_type]

    @property
    def blocks(self) -> List[HandoffBlock]:
        return list(self._blocks)

    def __len__(self) -> int:
        return len(self._blocks)

    # ------------------------------------------------------------------
    # Serialization
    # ------------------------------------------------------------------

    def to_dict(self) -> JsonObject:
        return {"blocks": [b.to_dict() for b in self._blocks]}

    @classmethod
    def from_dict(cls, d: Mapping[str, JsonValue]) -> "TokenPak":
        if not isinstance(d, Mapping) or not isinstance(d.get("blocks"), list):
            raise ValueError("pack.blocks must be a list")
        blocks = []
        for index, block in enumerate(cast(list[JsonValue], d["blocks"])):
            try:
                blocks.append(HandoffBlock.from_dict(cast(JsonObject, block)))
            except ValueError as exc:
                raise ValueError(f"pack.blocks[{index}].{exc}") from exc
        return cls(blocks=blocks)

    # ------------------------------------------------------------------
    # Prompt rendering
    # ------------------------------------------------------------------

    def to_prompt(self) -> str:
        """Render all blocks as a structured prompt string.

        Each block is rendered as::

            === <TYPE> [<id>] ===
            <content>

        """
        if not self._blocks:
            return ""
        parts = []
        for block in self._blocks:
            header = f"=== {block.type.upper()} [{block.id}] ==="
            parts.append(f"{header}\n{block.content}")
        return "\n\n".join(parts)


# ---------------------------------------------------------------------------
# Wire format for Handoff  — extends Handoff with pack + to_wire/from_wire
# ---------------------------------------------------------------------------


class HandoffWire:
    """JSON-serialisable wire representation of a :class:`Handoff` + :class:`TokenPak`.

    Usage::

        wire_obj = HandoffWire(pack=pack, from_agent="research", to_agent="writer")
        wire_str = wire_obj.to_wire()

        wire_obj2 = HandoffWire.from_wire(wire_str)
        context   = wire_obj2.pack.to_prompt()

    This is intentionally separate from :class:`HandoffManager` (file-based
    persistence) — the wire format is for direct in-process or network passing.
    """

    VERSION = "tokpak-handoff:1"

    def __init__(
        self,
        pack: TokenPak,
        from_agent: str,
        to_agent: str,
        summary: str = "",
        metadata: Optional[Mapping[str, JsonValue]] = None,
        handoff_id: Optional[str] = None,
    ):
        if not isinstance(pack, TokenPak):
            raise ValueError("pack must be a handoff TokenPak")
        self.pack = pack
        self.from_agent = _text(from_agent, "from_agent")
        self.to_agent = _text(to_agent, "to_agent")
        self.summary = _text(summary, "summary", empty=True)
        self.metadata = _metadata({} if metadata is None else metadata)
        self.id = _text(handoff_id, "id") if handoff_id is not None else str(uuid.uuid4())
        self.created_at = time.time()

    def to_wire(self) -> str:
        """Serialise to a JSON string (the "wire" format)."""
        try:
            return json.dumps(self._payload(detach=False), allow_nan=False, separators=(",", ":"))
        except (TypeError, ValueError, RecursionError) as exc:
            raise ValueError("Invalid wire format: expected portable JSON data") from exc

    @classmethod
    def from_wire(cls, wire: str) -> "HandoffWire":
        """Deserialise from JSON wire string.

        Raises:
            ValueError: if the version header is missing or unrecognised.
        """
        try:
            payload = cast(JsonObject, json.loads(wire))
        except (TypeError, ValueError, RecursionError) as exc:
            raise ValueError(f"Invalid wire format: {exc}") from exc

        if not isinstance(payload, dict):
            raise ValueError("Invalid wire format: expected an object")
        version = payload.get("version")
        if version != cls.VERSION:
            raise ValueError(f"Unrecognised wire version: {version!r}")
        obj = cls(
            pack=TokenPak.from_dict(cast(JsonObject, payload.get("pack"))),
            from_agent=_text(payload.get("from_agent"), "from_agent"),
            to_agent=_text(payload.get("to_agent"), "to_agent"),
            summary=_text(payload.get("summary", ""), "summary", empty=True),
            metadata=cast(JsonObject, payload.get("metadata", {})),
            handoff_id=cast(Optional[str], payload.get("id")),
        )
        if "created_at" in payload:
            obj.created_at = _timestamp(payload["created_at"], "created_at")
        return obj

    def to_dict(self) -> JsonObject:
        """Return a detached mapping without encoding and decoding the whole pack."""
        return self._payload(detach=True)

    def _payload(self, *, detach: bool) -> JsonObject:
        """Only an escaping mapping needs an independent copy of nested metadata."""
        return {
            "version": self.VERSION,
            "id": self.id,
            "from_agent": self.from_agent,
            "to_agent": self.to_agent,
            "summary": self.summary,
            "metadata": deepcopy(self.metadata) if detach else self.metadata,
            "created_at": self.created_at,
            "pack": {"blocks": [block._fields(detach=detach) for block in self.pack.blocks]},
        }


__all__ = [
    "ContextRef",
    "DEFAULT_TTL_HOURS",
    "Handoff",
    "HandoffBlock",
    "HandoffManager",
    "HandoffStatus",
    "HandoffWire",
    "REGISTERED_AGENTS",
    "TokenPak",
]
