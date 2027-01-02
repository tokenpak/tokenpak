"""
Agent Registry — Multi-agent coordination.

Persistent registry of agents with heartbeat-based liveness tracking.
Agents register on startup, send heartbeats, and are auto-expired when stale.

Storage: ~/.tokenpak/agents.json (atomic writes, chmod 600)

Each update holds a lock file (``.agent-registry.lock``) in the registry's
directory, and in the directory of the file a symlink points to, across the
whole load, change and save. A snapshot is valid as a whole or damaged as a
whole: reads treat a damaged snapshot as empty, ``list_all(strict=True)`` and
``list_active(strict=True)`` raise ``ValueError`` for it, and updates refuse
it with ``ValueError`` and leave its bytes unchanged.
"""

from __future__ import annotations

import errno
import json
import math
import os
import sys
import tempfile
import time
import uuid
from contextlib import ExitStack, contextmanager
from dataclasses import asdict, dataclass, field, fields
from pathlib import Path
from typing import Any, Callable, Dict, Iterator, List, Optional, Tuple, TypeVar

from tokenpak import _paths

# Default paths
REGISTRY_PATH = _paths.write_home() / "agents.json"
DEFAULT_EXPIRE_SECONDS = 30 * 60  # 30 minutes

# Short fixed names, so a registry file name of any valid length still leaves
# room for the lock and staging names in the same directory.
_LOCK_NAME = ".agent-registry.lock"
_STAGING_PREFIX = ".agent-registry-"
_STAGING_SUFFIX = ".tmp"
_LOCK_TIMEOUT_SECONDS = 30.0
# Another process (a reader, an indexer or antivirus) can hold the file open
# briefly on Windows, which makes a replace fail with WinError 5 or 32 and an
# open fail with EACCES (the C runtime reports no WinError for it). Retry
# those for a bounded time.
_SHARING_RETRY_SECONDS = 5.0
_WINDOWS_SHARING_ERRORS = frozenset({None, 5, 32})
_LOCK_BUSY_ERRNOS = frozenset(
    {errno.EACCES, errno.EAGAIN, errno.EWOULDBLOCK, getattr(errno, "EDEADLOCK", errno.EDEADLK)}
)

_T = TypeVar("_T")


@dataclass
class AgentInfo:
    """Information about a registered agent."""

    agent_id: str
    name: str
    hostname: str
    capabilities: Dict[str, Any] = field(default_factory=dict)
    registered_at: float = field(default_factory=time.time)
    last_heartbeat: float = field(default_factory=time.time)
    status: str = "active"  # active, busy, draining
    current_task: Optional[str] = None
    metadata: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "AgentInfo":
        return cls(**data)

    def is_stale(self, expire_seconds: int = DEFAULT_EXPIRE_SECONDS) -> bool:
        """Check if agent hasn't sent heartbeat within expire window."""
        return (time.time() - self.last_heartbeat) > expire_seconds

    def heartbeat_age_seconds(self) -> float:
        """Seconds since last heartbeat."""
        return time.time() - self.last_heartbeat


# Every TokenPak version writes all nine fields (the schema has not changed
# since the registry was added), so a stored record must carry each of them.
_RECORD_FIELDS = frozenset(item.name for item in fields(AgentInfo))
_TEXT_FIELDS = ("agent_id", "name", "hostname", "status")
_OBJECT_FIELDS = ("capabilities", "metadata")
_TIMESTAMP_FIELDS = ("registered_at", "last_heartbeat")


def _reject_duplicate_keys(pairs: List[Tuple[str, Any]]) -> Dict[str, Any]:
    """Build a JSON object, refusing a key that appears twice."""
    result: Dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate key {key!r}")
        result[key] = value
    return result


def _check_timestamp(key: str, name: str, value: object) -> None:
    """Accept a finite, non-negative int or float that converts to a float."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"agent {key!r}: {name} must be a number, not {type(value).__name__}")
    try:
        number = float(value)
    except OverflowError as exc:
        raise ValueError(f"agent {key!r}: {name} is too large") from exc
    if not math.isfinite(number) or number < 0:
        raise ValueError(f"agent {key!r}: {name} must be a finite, non-negative number")


def _agent_from_record(key: str, record: object) -> AgentInfo:
    """Validate one stored record before it can reach a decision or a rewrite.

    Accepts a JSON object with exactly the nine ``AgentInfo`` fields: text for
    ``agent_id`` (equal to the record's key), ``name``, ``hostname`` and
    ``status`` (any text, as ``heartbeat`` accepts any status); text or null
    for ``current_task``; objects for ``capabilities`` and ``metadata``; and
    timestamps as checked by :func:`_check_timestamp`. Everything else is
    refused with ``ValueError``.
    """
    if not isinstance(record, dict):
        raise ValueError(f"agent {key!r}: record must be an object, not {type(record).__name__}")
    missing = sorted(_RECORD_FIELDS - record.keys())
    unknown = sorted(str(name) for name in record.keys() - _RECORD_FIELDS)
    if missing or unknown:
        raise ValueError(f"agent {key!r}: missing fields {missing}, unknown fields {unknown}")
    for name in _TEXT_FIELDS:
        if not isinstance(record[name], str):
            raise ValueError(f"agent {key!r}: {name} must be text")
    if record["agent_id"] != key:
        raise ValueError(f"agent {key!r}: agent_id {record['agent_id']!r} does not match its key")
    if record["current_task"] is not None and not isinstance(record["current_task"], str):
        raise ValueError(f"agent {key!r}: current_task must be text or null")
    for name in _OBJECT_FIELDS:
        if not isinstance(record[name], dict):
            raise ValueError(f"agent {key!r}: {name} must be an object")
    for name in _TIMESTAMP_FIELDS:
        _check_timestamp(key, name, record[name])
    return AgentInfo.from_dict(record)


def _parse_snapshot(raw: bytes) -> Dict[str, AgentInfo]:
    """Decode a whole snapshot or raise ``ValueError`` naming the damage."""
    data = json.loads(raw.decode("utf-8-sig"), object_pairs_hook=_reject_duplicate_keys)
    if not isinstance(data, dict):
        raise ValueError(f"expected an object of agents, not {type(data).__name__}")
    return {key: _agent_from_record(key, record) for key, record in data.items()}


def _retry_sharing(action: Callable[[], _T]) -> _T:
    """Run ``action``, retrying Windows sharing violations for a bounded time."""
    deadline = time.monotonic() + _SHARING_RETRY_SECONDS
    delay = 0.002
    while True:
        try:
            return action()
        except PermissionError as exc:
            if (
                sys.platform != "win32"
                or getattr(exc, "winerror", None) not in _WINDOWS_SHARING_ERRORS
                or time.monotonic() >= deadline
            ):
                raise
        time.sleep(delay)
        delay = min(delay * 2, 0.05)


def _try_lock(fd: int) -> None:
    """Take a non-blocking exclusive lock on ``fd`` or raise ``OSError``."""
    if sys.platform == "win32":
        import msvcrt

        os.lseek(fd, 0, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
    else:
        import fcntl

        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)


def _unlock(fd: int) -> None:
    if sys.platform == "win32":
        import msvcrt

        os.lseek(fd, 0, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
    else:
        import fcntl

        fcntl.flock(fd, fcntl.LOCK_UN)


@contextmanager
def _directory_lock(directory: Path) -> Iterator[None]:
    """Hold the registry lock of ``directory`` across processes and threads.

    The operating system releases the lock when its holder exits, so a crashed
    writer cannot leave the registry locked.
    """
    lock_path = directory / _LOCK_NAME
    fd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        deadline = time.monotonic() + _LOCK_TIMEOUT_SECONDS
        delay = 0.001
        while True:
            try:
                _try_lock(fd)
                break
            except OSError as exc:
                if exc.errno not in _LOCK_BUSY_ERRNOS:
                    raise
                if time.monotonic() >= deadline:
                    raise TimeoutError(
                        f"Timed out after {_LOCK_TIMEOUT_SECONDS:.0f} s waiting for the "
                        f"agent registry lock {lock_path}"
                    ) from exc
            time.sleep(delay)
            delay = min(delay * 2, 0.02)
        try:
            yield
        finally:
            _unlock(fd)
    finally:
        os.close(fd)


def _fsync_directory(directory: Path) -> None:
    """Persist a rename on POSIX; Windows has no directory handle to sync."""
    if sys.platform == "win32":
        return
    try:
        fd = os.open(directory, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


class AgentRegistry:
    """
    Persistent agent registry with heartbeat tracking.

    Usage:
        registry = AgentRegistry()
        agent_id = registry.register("worker", "agent-2", {"gpu": False, "memory_gb": 4})
        registry.heartbeat(agent_id)
        agents = registry.list_active()
        registry.deregister(agent_id)
    """

    def __init__(
        self,
        path: Optional[Path] = None,
        expire_seconds: int = DEFAULT_EXPIRE_SECONDS,
    ):
        self.path = path or REGISTRY_PATH
        self.expire_seconds = expire_seconds
        self._ensure_dir()

    def _ensure_dir(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)

    def _read(self, path: Path) -> Dict[str, AgentInfo]:
        """Read a snapshot; a missing or blank file is a new registry.

        An earlier save that was not flushed to disk could leave an empty
        file after a crash, which earlier releases read as no agents.
        """
        try:
            raw = _retry_sharing(path.read_bytes)
        except FileNotFoundError:
            return {}
        # Windows PowerShell 5.1 writes a UTF-8 byte order mark even for an empty string.
        if not raw.removeprefix(b"\xef\xbb\xbf").strip():
            return {}
        return _parse_snapshot(raw)

    def _load(self, *, strict: bool = False) -> Dict[str, AgentInfo]:
        """Read for queries: a damaged snapshot reads as empty unless ``strict``."""
        try:
            return self._read(self.path)
        except ValueError as exc:
            if strict:
                raise ValueError(f"Agent registry is damaged: {self.path}: {exc}") from exc
            return {}

    @contextmanager
    def _update(self) -> Iterator[Tuple[Path, Dict[str, AgentInfo]]]:
        """Lock, then load the snapshot that the caller changes and saves.

        The lock is taken in the configured directory before any link is
        resolved, and again in the directory of the resolved file, so every
        path to one registry file is serialized. Updates write through a
        symlinked registry file instead of replacing the link.
        """
        with ExitStack() as stack:
            stack.enter_context(_directory_lock(self.path.parent))
            target = Path(os.path.realpath(self.path))
            if os.path.normcase(str(target.parent)) != os.path.normcase(
                os.path.realpath(self.path.parent)
            ):
                stack.enter_context(_directory_lock(target.parent))
            try:
                agents = self._read(target)
            except ValueError as exc:
                raise ValueError(
                    f"Cannot update unreadable agent registry: {self.path}: {exc}"
                ) from exc
            yield target, agents

    def _save(self, agents: Dict[str, AgentInfo], target: Optional[Path] = None) -> None:
        """Save registry to disk atomically and durably with secure permissions."""
        destination = target if target is not None else Path(os.path.realpath(self.path))
        records = {k: v.to_dict() for k, v in agents.items()}
        # Refuse a value the loader would refuse, such as a status that is not
        # text, so one bad argument cannot make the whole registry unreadable.
        for key, record in records.items():
            _agent_from_record(key, record)
        payload = json.dumps(records, indent=2).encode()
        # json.dumps turns keys such as 1 and "1" into the same text, which
        # the loader then refuses as a duplicate. Read the payload back first.
        _parse_snapshot(payload)
        # Each writer owns its staging file. Close it before replacing the
        # previous snapshot because Windows cannot rename over an open file.
        fd, staged = tempfile.mkstemp(
            prefix=_STAGING_PREFIX, suffix=_STAGING_SUFFIX, dir=destination.parent
        )
        try:
            with os.fdopen(fd, "wb") as stream:
                stream.write(payload)
                stream.flush()
                os.fsync(stream.fileno())
            os.chmod(staged, 0o600)
            _retry_sharing(lambda: os.replace(staged, destination))
        except BaseException:
            try:
                os.unlink(staged)
            except OSError:
                pass
            raise
        _fsync_directory(destination.parent)

    def register(
        self,
        name: str,
        hostname: str,
        capabilities: Optional[Dict[str, Any]] = None,
        agent_id: Optional[str] = None,
        metadata: Optional[Dict[str, Any]] = None,
    ) -> str:
        """
        Register a new agent or update existing one.

        Returns the agent_id.
        """
        with self._update() as (target, agents):
            # Generate ID if not provided
            if agent_id is None:
                agent_id = str(uuid.uuid4())[:8]

            # Check for existing agent with same name+hostname
            for existing_id, info in agents.items():
                if info.name == name and info.hostname == hostname:
                    # Update existing registration
                    agent_id = existing_id
                    break

            agents[agent_id] = AgentInfo(
                agent_id=agent_id,
                name=name,
                hostname=hostname,
                capabilities=capabilities or {},
                metadata=metadata or {},
            )

            self._save(agents, target)
        return agent_id

    def deregister(self, agent_id: str) -> bool:
        """Remove an agent from registry. Returns True if found and removed."""
        with self._update() as (target, agents):
            if agent_id not in agents:
                return False
            del agents[agent_id]
            self._save(agents, target)
            return True

    def get(self, agent_id: str) -> Optional[AgentInfo]:
        """Get agent by ID. A damaged registry has no agents, as in ``list_all``."""
        agents = self._load()
        return agents.get(agent_id)

    def heartbeat(
        self, agent_id: str, status: Optional[str] = None, current_task: Optional[str] = None
    ) -> bool:
        """
        Update agent heartbeat timestamp.
        Optionally update status and current task.
        Returns True if agent exists.
        """
        with self._update() as (target, agents):
            if agent_id not in agents:
                return False

            agents[agent_id].last_heartbeat = time.time()
            if status is not None:
                agents[agent_id].status = status
            if current_task is not None:
                agents[agent_id].current_task = current_task

            self._save(agents, target)
            return True

    def list_all(self, *, strict: bool = False) -> List[AgentInfo]:
        """List all registered agents (including stale).

        A damaged registry lists no agents, or raises ``ValueError`` when
        ``strict`` is true.
        """
        return list(self._load(strict=strict).values())

    def list_active(self, *, strict: bool = False) -> List[AgentInfo]:
        """List only active (non-stale) agents; ``strict`` as in :meth:`list_all`."""
        agents = self._load(strict=strict)
        return [a for a in agents.values() if not a.is_stale(self.expire_seconds)]

    def prune_stale(self) -> int:
        """Remove stale agents. Returns count removed."""
        with self._update() as (target, agents):
            original_count = len(agents)
            agents = {k: v for k, v in agents.items() if not v.is_stale(self.expire_seconds)}
            self._save(agents, target)
            return original_count - len(agents)

    def find_by_name(self, name: str) -> List[AgentInfo]:
        """Find agents by name."""
        return [a for a in self._load().values() if a.name == name]

    def find_by_hostname(self, hostname: str) -> List[AgentInfo]:
        """Find agents by hostname."""
        return [a for a in self._load().values() if a.hostname == hostname]

    def clear(self) -> int:
        """Remove all agents. Returns count removed."""
        with self._update() as (target, agents):
            count = len(agents)
            self._save({}, target)
            return count


# Module-level singleton for convenience
_default_registry: Optional[AgentRegistry] = None


def get_registry() -> AgentRegistry:
    """Get the default registry instance."""
    global _default_registry
    if _default_registry is None:
        _default_registry = AgentRegistry()
    return _default_registry
