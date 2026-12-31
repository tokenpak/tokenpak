# SPDX-License-Identifier: Apache-2.0
"""Plan-only HarnessAdapter SPI, LaunchPlan execution, and lazy harness registry.

Every client harness (built-in or third-party package installed via the
``tokenpak.harnesses`` entry-point group) implements :class:`HarnessAdapter`.
Adapters are **declarative and plan-only**:

- Normal per-launch runs call :meth:`HarnessAdapter.launch_plan` and return a
  :class:`LaunchPlan` describing argv additions, environment deltas, short-lived
  files scoped strictly inside TokenPak home, required native approvals, and any
  refusal reasons. Core validates and materializes the plan; a launch plan may
  never write into a client home.
- Global client configuration runs **only** behind an explicit opt-in
  (``tokenpak integrate <client> --default on``), where adapters return a
  declarative :class:`EditPlan` and core executes it with interprocess locking,
  owner-only (``0o600``) pre-edit backups, and digest-only
  :class:`~tokenpak.core.config_ownership.OwnershipRecord` tracking.
- Reverting global configuration (``--default off``) relies only on core's
  digest-only manifest, ownership record, and owner-only backup under TokenPak
  home, so it remains safe and exact even if an external adapter package was
  uninstalled afterwards.
- Inspection and diagnostics (:meth:`HarnessAdapter.inspect`,
  :meth:`HarnessAdapter.doctor`, :meth:`HarnessAdapter.verify`) are read-only
  and work without a running proxy.
- External entry points are discovered lazily from ``importlib.metadata``
  without importing untrusted packages, cannot shadow built-in harness names,
  and are never imported by ``tokenpak.proxy``.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import stat
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from importlib import metadata as importlib_metadata
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any, Protocol, runtime_checkable

from tokenpak.core.atomic_config_io import (
    SymlinkPolicy,
    SymlinkRefusedError,
    _serialize_json_object,
    atomic_write_bytes,
    atomic_write_text,
    create_owner_backup,
    external_state_dir_for,
    locked,
    parse_json_object_bytes,
    read_json_object,
    write_json_object,
)
from tokenpak.core.config_ownership import (
    OwnershipRecord,
    _is_valid_digest,
    value_digest,
)
from tokenpak.core.managed_sections import (
    CODEX_GUIDANCE,
    DEFAULT_MARKER_NAME,
    guidance_left,
    managed_section_state,
    merge_managed_section,
    outside_sections,
    remove_managed_sections,
    scan_managed_sections,
    split_bom,
)

HARNESS_API_VERSION: int = 1
HARNESS_ENTRY_POINT_GROUP: str = "tokenpak.harnesses"
DISABLE_PLUGINS_ENV: str = "TOKENPAK_ENABLE_PLUGINS"

_DISABLED_VALUES: frozenset[str] = frozenset({"0", "false", "no", "off"})
_HARNESS_NAME_RE = re.compile(r"^[a-z][a-z0-9_-]{0,63}$")
_SAFE_LAUNCH_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_MANIFEST_VERSION = 1
_TRUST_VERSION = 1

#: Built-in harness names that external entry points may never shadow or replace.
BUILTIN_HARNESS_NAMES: frozenset[str] = frozenset(
    {
        "claude",
        "claude-code",
        "codex",
        "gemini",
        "agy",
        "antigravity",
        "cursor",
        "aider",
        "continue",
        "cline",
        "openclaw",
        "litellm",
        "openai",
        "anthropic",
    }
)

#: Environment variables that a LaunchPlan may never inject.
FORBIDDEN_LAUNCH_ENV_VARS: frozenset[str] = frozenset(
    {
        "GEMINI_CLI_SYSTEM_SETTINGS_PATH",
    }
)

#: Filenames that a LaunchPlan may never synthesize.
FORBIDDEN_LAUNCH_FILENAMES: frozenset[str] = frozenset(
    {
        "hooks.state",
    }
)

#: CLI flags and flag prefixes that bypass client permission or sandbox prompts.
FORBIDDEN_LAUNCH_ARGV_FLAGS: frozenset[str] = frozenset(
    {
        "--yolo",
    }
)

FORBIDDEN_LAUNCH_ARGV_PREFIXES: tuple[str, ...] = ("--dangerously-",)

VALID_DEFAULT_MODES: frozenset[str] = frozenset({"on", "off", "status"})


class HarnessError(RuntimeError):
    """Base error for harness discovery, validation, launch, or apply failures."""


class HarnessFlagConflictError(ValueError):
    """Raised when ``--default`` is combined with mutually exclusive CLI flags."""


class LaunchPlanViolationError(HarnessError):
    """Raised when a LaunchPlan violates safety boundaries (e.g. client-home write)."""


class LaunchPlanRefusedError(HarnessError):
    """Raised when a LaunchPlan is refused (explicit refusal or missing guard trust)."""


class EditPlanViolationError(HarnessError):
    """Raised when an EditPlan violates policy (e.g. modifying permission tiers)."""


class EditPlanRefusedError(HarnessError):
    """Raised when an EditPlan declares refusal reasons."""


class SharedConsentRequiredError(HarnessError):
    """Raised when an EditPlan targets cross-client files without explicit consent."""


class UntrustedHarnessError(HarnessError):
    """Raised when attempting to import an external harness not approved in trust store."""


class ExternalHarnessesDisabledError(HarnessError):
    """Raised when external harness loading is requested while plugins are disabled."""


class IncompatibleHarnessVersionError(HarnessError):
    """Raised when an adapter requires an unsupported harness API version."""


class HarnessNotFoundError(HarnessError):
    """Raised when a requested harness name is not registered or discovered."""


def supports_harness_api(version: Any) -> bool:
    """Return True iff *version* is a supported integer harness API version."""
    return type(version) is int and 1 <= version <= HARNESS_API_VERSION


def external_harnesses_enabled(env: Mapping[str, str] | None = None) -> bool:
    """Return False when ``TOKENPAK_ENABLE_PLUGINS`` explicitly disables plugins."""
    source = os.environ if env is None else env
    raw = source.get(DISABLE_PLUGINS_ENV, "").strip().lower()
    return raw not in _DISABLED_VALUES


def validate_harness_name(name: str) -> str:
    """Validate and return a canonical harness slug."""
    if not isinstance(name, str) or not _HARNESS_NAME_RE.fullmatch(name):
        raise ValueError(f"Invalid harness name {name!r}: must match ^[a-z][a-z0-9_-]{{0,63}}$")
    return name


def validate_default_flag_combination(
    *,
    default: str | None,
    apply: bool = False,
    revert: bool = False,
    tier: str | None = None,
    all_clients: bool = False,
) -> None:
    """Enforce CLI flag exclusivity for ``tokenpak integrate <client> --default``.

    ``--default`` accepts ``on``, ``off``, or ``status`` and may never be
    combined with ``--apply``, ``--revert``, ``--tier``, or ``--all``.
    """
    if default is None:
        return
    normalized = default.strip().lower()
    if normalized not in VALID_DEFAULT_MODES:
        raise HarnessFlagConflictError(
            f"Invalid --default value {default!r}: expected one of on, off, status"
        )
    conflicts: list[str] = []
    if apply:
        conflicts.append("--apply")
    if revert:
        conflicts.append("--revert")
    if tier is not None and str(tier).strip():
        conflicts.append("--tier")
    if all_clients:
        conflicts.append("--all")
    if conflicts:
        joined = ", ".join(conflicts)
        raise HarnessFlagConflictError(f"--default {normalized} cannot be combined with {joined}")


def _default_tokenpak_home() -> Path:
    from tokenpak import _paths

    return _paths.write_home()


def _harness_state_root(tokenpak_home: Path | None = None) -> Path:
    base = _default_tokenpak_home() if tokenpak_home is None else tokenpak_home
    return base / "companion" / "harnesses"


def _harness_run_root(tokenpak_home: Path | None = None) -> Path:
    base = _default_tokenpak_home() if tokenpak_home is None else tokenpak_home
    return base / "companion" / "run" / "harnesses"


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _detect_shared_clients_for_path(path: Path) -> tuple[str, ...]:
    parts = [part.lower() for part in path.parts]
    for index in range(len(parts) - 1):
        if parts[index] == ".agents" and parts[index + 1] == "skills":
            return ("codex", "claude-code", "antigravity")
        if parts[index] == ".gemini" and parts[index + 1] == "gemini.md":
            return ("gemini", "antigravity")
    return ()


def detect_shared_clients(target: Path) -> tuple[str, ...]:
    """Identify cross-client shared paths (including symlink targets) requiring explicit consent."""
    expanded = target.expanduser()
    candidates = [expanded]
    try:
        resolved = expanded.resolve(strict=False)
        if resolved != expanded:
            candidates.append(resolved)
    except (OSError, RuntimeError, ValueError):
        pass
    merged: list[str] = []
    for candidate in candidates:
        for client in _detect_shared_clients_for_path(candidate):
            if client not in merged:
                merged.append(client)
    return tuple(merged)


#: Lowercased JSON path segments that always denote client permission-tier settings.
_PERMISSION_TIER_JSON_KEYS: frozenset[str] = frozenset(
    {
        "permissions",
        "approval_policy",
        "sandbox_mode",
        "defaultmode",
        "bypasspermissions",
        "autoapprove",
        "autoaccept",
        "approvalmode",
        "trust_level",
        "skipdangerousmodepermissionprompt",
    }
)

_UNICODE_ESCAPE_RE = re.compile(r"\\(?:u([0-9a-fA-F]{4})|U([0-9a-fA-F]{8}))")


def _decode_unicode_escapes(text: str) -> str:
    if "\\u" not in text and "\\U" not in text:
        return text

    def _repl(match: re.Match[str]) -> str:
        hex_val = match.group(1) or match.group(2)
        cp = int(hex_val, 16)
        if 0 <= cp <= 0x10FFFF and not (0xD800 <= cp <= 0xDFFF):
            return chr(cp)
        return match.group(0)

    return _UNICODE_ESCAPE_RE.sub(_repl, text)


def _value_contains_permission_key(value: Any) -> bool:
    stack: list[Any] = [value]
    visited: set[int] = set()
    while stack:
        cur = stack.pop()
        if isinstance(cur, dict):
            obj_id = id(cur)
            if obj_id in visited:
                continue
            visited.add(obj_id)
            for k, v in cur.items():
                if isinstance(k, str) and k.strip().lower() in _PERMISSION_TIER_JSON_KEYS:
                    return True
                stack.append(v)
        elif isinstance(cur, (list, tuple)):
            obj_id = id(cur)
            if obj_id in visited:
                continue
            visited.add(obj_id)
            stack.extend(cur)
    return False


def _extract_dotted_key_segments(lhs: str) -> list[str] | None:
    """Parse a TOML/YAML/JSON dotted key path in strict O(n) time."""
    s = lhs.strip()
    if not s:
        return None
    segments: list[str] = []
    i = 0
    n = len(s)
    while i < n:
        while i < n and s[i] in " \t":
            i += 1
        if i >= n:
            return None
        ch = s[i]
        if ch in ('"', "'"):
            quote = ch
            i += 1
            buf: list[str] = []
            closed = False
            while i < n:
                c = s[i]
                if c == "\\" and quote == '"' and i + 1 < n:
                    buf.append(s[i + 1])
                    i += 2
                    continue
                if c == quote:
                    i += 1
                    closed = True
                    break
                buf.append(c)
                i += 1
            if not closed:
                return None
            segments.append("".join(buf).strip().lower())
        else:
            start = i
            while i < n and (s[i].isalnum() or s[i] in "_-"):
                i += 1
            if i == start:
                return None
            segments.append(s[start:i].lower())
        while i < n and s[i] in " \t":
            i += 1
        if i < n:
            if s[i] != ".":
                return None
            i += 1
            if i >= n:
                return None
    return segments or None


def _strip_yaml_key_prefixes(text: str) -> str:
    """Strip leading YAML sequence bullets, ``?``, anchors, and tags in O(n) time."""
    n = len(text)
    pos = 0
    while pos < n and text[pos] in " \t\ufeff":
        pos += 1
    while pos < n:
        start = pos
        if pos + 1 < n and text[pos] in ("-", "?") and text[pos + 1] in " \t":
            pos += 2
            while pos < n and text[pos] in " \t":
                pos += 1
            continue
        if text[pos] == "&" or (pos + 1 < n and text[pos] == "!" and text[pos + 1] == "!"):
            idx = pos + 1
            while idx < n and text[idx] not in " \t":
                idx += 1
            if idx < n and text[idx] in " \t":
                pos = idx
                while pos < n and text[pos] in " \t":
                    pos += 1
                continue
        if pos == start:
            break
    return text[pos:]


def _strip_unquoted_hash_comment(text: str) -> str:
    """Strip a trailing unquoted ``# ...`` comment in one O(n) pass."""
    in_quote: str | None = None
    i = 0
    n = len(text)
    while i < n:
        c = text[i]
        if in_quote is not None:
            if c == "\\" and in_quote == '"' and i + 1 < n:
                i += 2
                continue
            if c == in_quote:
                in_quote = None
        elif c in ('"', "'"):
            in_quote = c
        elif c == "#":
            return text[:i].rstrip(" \t")
        i += 1
    return text.rstrip(" \t")


def _clause_contains_permission_key(clause: str, *, allow_table_header: bool) -> bool:
    s = _strip_yaml_key_prefixes(clause).rstrip(" \t")
    if not s:
        return False
    if allow_table_header and s.startswith("["):
        header = _strip_unquoted_hash_comment(s)
        if header.startswith("[[") and header.endswith("]]"):
            inner = header[2:-2]
        elif header.endswith("]"):
            inner = header[1:-1]
        else:
            inner = ""
        if inner:
            segs = _extract_dotted_key_segments(inner)
            if segs and any(seg in _PERMISSION_TIER_JSON_KEYS for seg in segs):
                return True
    # Find first unquoted '=' or ':' in a single O(n) pass.
    in_quote: str | None = None
    i = 0
    n = len(s)
    sep = -1
    while i < n:
        c = s[i]
        if in_quote is not None:
            if c == "\\" and in_quote == '"' and i + 1 < n:
                i += 2
                continue
            if c == in_quote:
                in_quote = None
        elif c in ('"', "'"):
            in_quote = c
        elif c in ("=", ":"):
            sep = i
            break
        i += 1
    if sep > 0:
        segs = _extract_dotted_key_segments(s[:sep])
        if segs and any(seg in _PERMISSION_TIER_JSON_KEYS for seg in segs):
            return True
    return False


def _text_has_permission_assignment(text: str) -> bool:
    """Linear O(n) fallback scanner for permission-tier assignments in text."""
    for raw_line in text.splitlines():
        line = raw_line.lstrip(" \t\ufeff")
        if not line:
            continue
        if _clause_contains_permission_key(line, allow_table_header=True):
            return True
        # Split inline flow clauses on unquoted '{', '}', ',', ';', '[' in one pass.
        clauses: list[str] = []
        start = 0
        in_quote: str | None = None
        i = 0
        n = len(line)
        while i < n:
            c = line[i]
            if in_quote is not None:
                if c == "\\" and in_quote == '"' and i + 1 < n:
                    i += 2
                    continue
                if c == in_quote:
                    in_quote = None
            elif c in ('"', "'"):
                in_quote = c
            elif c in "{},;[":
                if i > start:
                    clauses.append(line[start:i])
                start = i + 1
            i += 1
        if start > 0 and start < n:
            clauses.append(line[start:])
        for clause in clauses:
            if _clause_contains_permission_key(clause, allow_table_header=False):
                return True
    return False


def _yaml_contains_permission_key(text: str) -> bool:
    """Check multi-document YAML keys via ``compose_all`` without alias expansion."""
    with contextlib.suppress(Exception, RecursionError):
        import yaml

        for root in yaml.compose_all(text, Loader=yaml.SafeLoader):
            if root is None:
                continue
            visited: set[int] = set()
            stack: list[Any] = [root]
            while stack:
                node = stack.pop()
                node_id = id(node)
                if node_id in visited:
                    continue
                visited.add(node_id)
                if isinstance(node, yaml.MappingNode):
                    for key_node, val_node in node.value:
                        if (
                            isinstance(key_node, yaml.ScalarNode)
                            and isinstance(key_node.value, str)
                            and key_node.value.strip().lower() in _PERMISSION_TIER_JSON_KEYS
                        ):
                            return True
                        stack.append(key_node)
                        stack.append(val_node)
                elif isinstance(node, yaml.SequenceNode):
                    stack.extend(node.value)
    return False


def _parse_toml_docs(text: str) -> list[Any]:
    """Best-effort structured TOML parse (``tomllib`` with Python 3.10 ``tomli`` fallback)."""
    parsed_docs: list[Any] = []
    with contextlib.suppress(Exception, RecursionError):
        try:
            import tomllib  # type: ignore[import-not-found]
        except ImportError:
            try:
                import tomli as tomllib  # type: ignore[import-not-found]
            except ImportError:
                tomllib = None
        if tomllib is not None:
            parsed_docs.append(tomllib.loads(text))
    return parsed_docs


def _op_touches_permission_tier(op: EditOp) -> bool:
    if op.touches_permission_tier:
        return True
    if op.kind in (EditOpKind.JSON_SET_PATH, EditOpKind.JSON_DELETE_PATH):
        for seg in op.json_path:
            if isinstance(seg, str) and seg.strip().lower() in _PERMISSION_TIER_JSON_KEYS:
                return True
        if op.kind is EditOpKind.JSON_SET_PATH and _value_contains_permission_key(op.value):
            return True
    elif op.kind in (EditOpKind.TEXT_FILE, EditOpKind.MANAGED_SECTION):
        if isinstance(op.content, str):
            raw_content = op.content.lstrip("\ufeff")
            with contextlib.suppress(ValueError, RecursionError):
                parsed = json.loads(raw_content)
                if _value_contains_permission_key(parsed):
                    return True
            for structured in _parse_toml_docs(raw_content):
                if _value_contains_permission_key(structured):
                    return True
            if _yaml_contains_permission_key(raw_content):
                return True
            normalized = _decode_unicode_escapes(raw_content).lstrip("\ufeff")
            if _text_has_permission_assignment(normalized):
                return True
    return False


class IntegrationMode(str, Enum):
    """Integration mode reported or requested for a client harness."""

    PER_LAUNCH = "per_launch"
    DEFAULT_ON = "default_on"
    LEGACY_GLOBAL = "legacy_global"
    UNCONFIGURED = "unconfigured"


class RoutingSurface(str, Enum):
    """Proxy routing surface used by a client harness."""

    PROVIDER_ROUTE = "provider_route"
    GATEWAY = "gateway"
    LEGACY_ROOT = "legacy_root"
    ENV_ONLY = "env_only"


class ContextBridgeSupport(str, Enum):
    """How a harness participates in cross-agent context handoffs."""

    NONE = "none"
    MCP = "mcp"
    CLI = "cli"
    NATIVE = "native"


class HookTrustState(str, Enum):
    """Native client hook-approval trust state."""

    NOT_APPLICABLE = "not_applicable"
    UNAPPROVED = "unapproved"
    APPROVED = "approved"
    UNKNOWN = "unknown"


class HarnessSource(str, Enum):
    """Origin of a harness registration."""

    BUILTIN = "builtin"
    EXTERNAL = "external"


class EditOpKind(str, Enum):
    """Supported declarative file-mutation primitives for global ``--default on``."""

    JSON_SET_PATH = "json_set_path"
    JSON_DELETE_PATH = "json_delete_path"
    MANAGED_SECTION = "managed_section"
    TEXT_FILE = "text_file"


@dataclass(frozen=True)
class ClientProfile:
    """Telemetry-only client profile metadata.

    ``client_name`` is used strictly for attribution (such as ``X-TokenPak-Client``)
    and never changes proxy request-body handling semantics.
    """

    client_name: str
    routing_surface: RoutingSurface = RoutingSurface.LEGACY_ROOT
    default_mode: IntegrationMode = IntegrationMode.PER_LAUNCH
    supports_per_launch: bool = True
    supports_default_on: bool = False
    context_bridge_support: ContextBridgeSupport = ContextBridgeSupport.NONE
    proxy_required_for_inspect: bool = False


@dataclass(frozen=True)
class DetectionResult:
    """Best-effort detection status for a local client installation."""

    detected: bool
    location: str | None = None
    version: str | None = None
    detail: str = ""


@dataclass(frozen=True)
class EphemeralFile:
    """One short-lived file materialized strictly inside TokenPak home for one launch."""

    relative_path: str
    content: str | bytes
    mode: int = 0o600
    cleanup_on_exit: bool = True
    target_path: Path | None = None


@dataclass(frozen=True)
class NativeApproval:
    """A native client approval that the user must grant inside the client itself."""

    id: str
    summary: str
    command_hint: str = ""
    required_for_guard: bool = False
    satisfied: bool = False


@dataclass(frozen=True)
class LaunchRequest:
    """Input to :meth:`HarnessAdapter.launch_plan` for one wrapped invocation.

    ``proxy_url`` asks the adapter to route this launch. The launcher leaves it
    empty when the user has a gateway of their own, so that gateway is kept.
    """

    proxy_url: str
    launch_id: str
    cwd: Path | None = None
    user_argv: tuple[str, ...] = ()
    user_env: Mapping[str, str] | None = None
    headless: bool = False
    require_guard: bool = False
    tokenpak_home: Path | None = None


@dataclass(frozen=True)
class LaunchPlan:
    """Declarative per-launch configuration returned by an adapter and run by core."""

    adapter_name: str
    launch_id: str
    argv_additions: tuple[str, ...] = ()
    env_additions: Mapping[str, str] = field(default_factory=dict)
    env_removals: tuple[str, ...] = ()
    ephemeral_files: tuple[EphemeralFile, ...] = ()
    native_approvals: tuple[NativeApproval, ...] = ()
    refusal_reasons: tuple[str, ...] = ()
    available_companion_parts: tuple[str, ...] = ()
    missing_companion_parts: tuple[str, ...] = ()

    @property
    def allowed(self) -> bool:
        """True when the plan declared no refusal reasons."""
        return len(self.refusal_reasons) == 0

    @property
    def pending_approvals(self) -> tuple[NativeApproval, ...]:
        """Native approvals that are not yet satisfied."""
        return tuple(approval for approval in self.native_approvals if not approval.satisfied)


@dataclass(frozen=True)
class MaterializedLaunch:
    """Validated and materialized per-launch runtime artifacts under TokenPak home."""

    plan: LaunchPlan
    argv_additions: tuple[str, ...]
    env_additions: dict[str, str]
    env_removals: tuple[str, ...]
    written_paths: tuple[Path, ...]
    cleanup_paths: tuple[Path, ...]
    run_dir: Path

    def cleanup(self) -> None:
        """Delete materialized ephemeral files marked ``cleanup_on_exit``."""
        for path in reversed(self.cleanup_paths):
            with contextlib.suppress(OSError):
                path.unlink()
        # Prune empty directories back up to (and including) run_dir.
        current_parents: set[Path] = set()
        for path in self.cleanup_paths:
            parent = path.parent
            while parent != self.run_dir and self.run_dir in parent.parents:
                current_parents.add(parent)
                parent = parent.parent
        for directory in sorted(current_parents, key=lambda p: len(p.parts), reverse=True):
            with contextlib.suppress(OSError):
                directory.rmdir()
        with contextlib.suppress(OSError):
            self.run_dir.rmdir()

    def __enter__(self) -> MaterializedLaunch:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.cleanup()


@dataclass(frozen=True)
class EditOp:
    """One declarative global configuration edit executed by core under ``--default on``."""

    target: Path
    kind: EditOpKind
    description: str
    json_path: tuple[str, ...] = ()
    value: Any = None
    marker_name: str = DEFAULT_MARKER_NAME
    content: str = ""
    symlink_policy: SymlinkPolicy = SymlinkPolicy.PRESERVE_WRITE_TARGET
    file_mode: int | None = None
    shared_clients: tuple[str, ...] = ()
    touches_permission_tier: bool = False

    def effective_shared_clients(self) -> tuple[str, ...]:
        """Union of adapter-declared and core-detected shared clients for this target."""
        detected = detect_shared_clients(self.target)
        if not self.shared_clients:
            return detected
        merged: list[str] = list(self.shared_clients)
        for client in detected:
            if client not in merged:
                merged.append(client)
        return tuple(merged)


@dataclass(frozen=True)
class EditPlanRequest:
    """Input to :meth:`HarnessAdapter.plan` for explicit ``--default on`` opt-in."""

    proxy_url: str
    mode: IntegrationMode = IntegrationMode.DEFAULT_ON
    allow_shared_writes: bool = False
    dry_run: bool = False


@dataclass(frozen=True)
class EditPlan:
    """Declarative global edit plan returned by :meth:`HarnessAdapter.plan`."""

    adapter_name: str
    summary: str
    operations: tuple[EditOp, ...] = ()
    warnings: tuple[str, ...] = ()
    refusal_reasons: tuple[str, ...] = ()

    @property
    def shared_operations(self) -> tuple[EditOp, ...]:
        """Operations whose target reaches more than one client."""
        return tuple(op for op in self.operations if op.effective_shared_clients())

    @property
    def requires_shared_consent(self) -> bool:
        """True when at least one operation touches a cross-client shared path."""
        return bool(self.shared_operations)

    @property
    def touches_permission_tier(self) -> bool:
        """True if any operation attempts to modify a permission tier."""
        return any(_op_touches_permission_tier(op) for op in self.operations)


@dataclass(frozen=True)
class AppliedOpOutcome:
    """Outcome for one executed or previewed :class:`EditOp`."""

    target: Path
    kind: EditOpKind
    status: str  # "applied" | "preview" | "preserved" | "unchanged"
    detail: str = ""
    backup_path: Path | None = None


@dataclass(frozen=True)
class ApplyResult:
    """Summary of executing or previewing an :class:`EditPlan`."""

    adapter_name: str
    dry_run: bool
    outcomes: tuple[AppliedOpOutcome, ...]
    warnings: tuple[str, ...] = ()
    manifest_path: Path | None = None
    # Earlier rollback obligations are independent of this plan's success.
    unresolved_targets: tuple[Path, ...] = ()


@dataclass(frozen=True)
class RevertedTargetOutcome:
    """Outcome for one target handled during :func:`revert_adapter_state`."""

    target: Path
    status: (
        # "restored_exact" | "section_removed" | "deleted" | "preserved" | "failed"
        # | "already_absent" | "preview"
        str
    )
    detail: str = ""


@dataclass(frozen=True)
class RevertResult:
    """Summary of reverting an adapter's recorded ``--default on`` changes."""

    adapter_name: str
    dry_run: bool
    outcomes: tuple[RevertedTargetOutcome, ...]
    warnings: tuple[str, ...] = ()


@dataclass(frozen=True)
class InspectReport:
    """Read-only per-client status report produced without a running proxy."""

    adapter_name: str
    label: str
    detected: bool
    requested_mode: IntegrationMode
    actual_routing: str
    companion_parts_available: tuple[str, ...] = ()
    companion_parts_missing: tuple[str, ...] = ()
    hook_trust_state: HookTrustState = HookTrustState.NOT_APPLICABLE
    permission_changes: tuple[str, ...] = ()
    legacy_leftovers: tuple[str, ...] = ()
    warnings: tuple[str, ...] = ()
    proxy_required: bool = False


@dataclass(frozen=True)
class DoctorCheck:
    """One read-only diagnostic check from a harness adapter."""

    name: str
    status: str  # "ok" | "warn" | "error" | "skip"
    detail: str
    remediation: str = ""


@dataclass(frozen=True)
class VerifyResult:
    """Result of verifying a client harness configuration without side effects."""

    ok: bool
    checks: tuple[DoctorCheck, ...] = ()
    summary: str = ""


@runtime_checkable
class HarnessAdapter(Protocol):
    """Plan-only SPI implemented by built-in and external client harness adapters."""

    api_version: int
    name: str
    label: str
    profile: ClientProfile

    def detect(self) -> DetectionResult:
        """Detect whether the client is installed on this host (read-only)."""
        ...

    def inspect(self) -> InspectReport:
        """Return per-client mode, routing, companion parts, trust, and leftovers."""
        ...

    def launch_plan(self, request: LaunchRequest) -> LaunchPlan:
        """Return declarative per-launch overrides (never writes client homes)."""
        ...

    def plan(self, request: EditPlanRequest) -> EditPlan:
        """Return declarative global edits for explicit ``--default on`` opt-in."""
        ...

    def verify(self) -> VerifyResult:
        """Verify the client's current integration state (read-only, no proxy)."""
        ...

    def doctor(self) -> tuple[DoctorCheck, ...]:
        """Return diagnostic checks for ``tokenpak doctor`` (read-only, no proxy)."""
        ...


# ---------------------------------------------------------------------------
# LaunchPlan validation & materialization (strictly under TokenPak home)
# ---------------------------------------------------------------------------


def _assert_no_symlink_components(path: Path, *, stop_at: Path) -> None:
    """Refuse any existing symlink on *path* or any parent up to *stop_at*."""
    current = path
    while True:
        if current.is_symlink():
            raise LaunchPlanViolationError(
                f"Refusing to traverse symlink inside launch path: {current}"
            )
        if current == stop_at or current.parent == current:
            break
        current = current.parent


def _resolve_ephemeral_destination(
    ef: EphemeralFile,
    *,
    resolved_home: Path,
    run_dir: Path,
) -> Path:
    """Validate an :class:`EphemeralFile` and return its destination under TokenPak home."""
    if not ef.relative_path and ef.target_path is None:
        raise LaunchPlanViolationError("EphemeralFile requires relative_path or target_path")

    if ef.target_path is not None:
        raw_text = str(ef.target_path)
        if "\x00" in raw_text:
            raise LaunchPlanViolationError("EphemeralFile target_path contains NUL byte")
        candidate = ef.target_path.expanduser()
        if not candidate.is_absolute():
            candidate = run_dir / candidate
        resolved_target = candidate.resolve(strict=False)
        if not resolved_target.is_relative_to(resolved_home):
            raise LaunchPlanViolationError(
                f"LaunchPlan ephemeral file {ef.target_path} targets outside TokenPak home "
                f"({resolved_home}); writes to client homes are forbidden"
            )
        if resolved_target.name.lower() in FORBIDDEN_LAUNCH_FILENAMES:
            raise LaunchPlanViolationError(
                f"LaunchPlan may never write forbidden file {resolved_target.name!r}"
            )
        _assert_no_symlink_components(candidate, stop_at=resolved_home)
        return resolved_target

    rel = ef.relative_path
    if "\x00" in rel:
        raise LaunchPlanViolationError("EphemeralFile relative_path contains NUL byte")
    posix = PurePosixPath(rel.replace("\\", "/"))
    win = PureWindowsPath(rel)
    if posix.is_absolute() or win.is_absolute() or win.drive:
        raise LaunchPlanViolationError(
            f"LaunchPlan ephemeral file {rel!r} must be relative to TokenPak launch dir"
        )
    parts = [part for part in posix.parts if part not in ("", ".")]
    if not parts or any(part == ".." for part in parts):
        raise LaunchPlanViolationError(
            f"LaunchPlan ephemeral file {rel!r} escapes TokenPak launch dir"
        )
    if parts[-1].lower() in FORBIDDEN_LAUNCH_FILENAMES:
        raise LaunchPlanViolationError(f"LaunchPlan may never write forbidden file {parts[-1]!r}")
    candidate = run_dir.joinpath(*parts)
    resolved_target = candidate.resolve(strict=False)
    if not resolved_target.is_relative_to(resolved_home):
        raise LaunchPlanViolationError(
            f"LaunchPlan ephemeral file {rel!r} resolved outside TokenPak home ({resolved_home})"
        )
    _assert_no_symlink_components(candidate, stop_at=resolved_home)
    return resolved_target


def validate_launch_plan(
    plan: LaunchPlan,
    *,
    request: LaunchRequest | None = None,
    tokenpak_home: Path | None = None,
) -> tuple[Path, list[tuple[EphemeralFile, Path]]]:
    """Validate *plan* against all per-launch safety invariants without writing files.

    Returns ``(run_dir, [(ephemeral_file, resolved_destination), ...])``.
    Raises :class:`LaunchPlanRefusedError` for explicit refusals or unsatisfied
    guard approvals in headless mode, and :class:`LaunchPlanViolationError` for
    any attempt to write outside TokenPak home or inject forbidden env/flags.
    """
    validate_harness_name(plan.adapter_name)
    if not _SAFE_LAUNCH_ID_RE.fullmatch(plan.launch_id):
        raise LaunchPlanViolationError(
            f"Invalid launch_id {plan.launch_id!r}: must be a safe path segment"
        )

    if plan.refusal_reasons:
        raise LaunchPlanRefusedError(
            f"Launch refused for {plan.adapter_name}: " + "; ".join(plan.refusal_reasons)
        )

    if request is not None and request.headless and request.require_guard:
        missing = [
            approval
            for approval in plan.native_approvals
            if approval.required_for_guard and not approval.satisfied
        ]
        if missing:
            details = "; ".join(f"{item.id} ({item.summary})" for item in missing)
            raise LaunchPlanRefusedError(
                f"Headless launch refused for {plan.adapter_name}: required guard approval "
                f"missing before first request: {details}"
            )

    for arg in plan.argv_additions:
        if "\x00" in arg:
            raise LaunchPlanViolationError("LaunchPlan argv_additions contains NUL byte")
        flag_name = arg.split("=", 1)[0].strip().lower()
        if flag_name in FORBIDDEN_LAUNCH_ARGV_FLAGS or any(
            flag_name.startswith(prefix) for prefix in FORBIDDEN_LAUNCH_ARGV_PREFIXES
        ):
            raise LaunchPlanViolationError(
                f"LaunchPlan may never inject permission-bypass flag {arg!r}"
            )

    removal_set = set(plan.env_removals)
    for key in plan.env_removals:
        if not key or "=" in key or "\x00" in key:
            raise LaunchPlanViolationError(f"Invalid env removal key {key!r}")

    for key, value in plan.env_additions.items():
        if not key or "=" in key or "\x00" in key or "\x00" in value:
            raise LaunchPlanViolationError(f"Invalid env addition {key!r}")
        if key.upper() in FORBIDDEN_LAUNCH_ENV_VARS:
            raise LaunchPlanViolationError(
                f"LaunchPlan may never set forbidden environment override {key!r}"
            )
        if key in removal_set:
            raise LaunchPlanViolationError(
                f"LaunchPlan lists {key!r} in both env_additions and env_removals"
            )

    effective_home = (
        tokenpak_home
        if tokenpak_home is not None
        else (request.tokenpak_home if request is not None and request.tokenpak_home else None)
    )
    resolved_home = (
        _default_tokenpak_home() if effective_home is None else effective_home
    ).resolve(strict=False)
    run_dir = _harness_run_root(resolved_home) / plan.adapter_name / plan.launch_id
    resolved_files: list[tuple[EphemeralFile, Path]] = []
    seen_targets: set[Path] = set()
    for ef in plan.ephemeral_files:
        dest = _resolve_ephemeral_destination(ef, resolved_home=resolved_home, run_dir=run_dir)
        if dest in seen_targets:
            raise LaunchPlanViolationError(f"Duplicate ephemeral file destination: {dest}")
        seen_targets.add(dest)
        resolved_files.append((ef, dest))

    return run_dir, resolved_files


def materialize_launch_plan(
    plan: LaunchPlan,
    *,
    request: LaunchRequest | None = None,
    tokenpak_home: Path | None = None,
) -> MaterializedLaunch:
    """Validate *plan* and write its ephemeral files strictly inside TokenPak home."""
    run_dir, resolved_files = validate_launch_plan(
        plan,
        request=request,
        tokenpak_home=tokenpak_home,
    )
    written: list[Path] = []
    cleanup: list[Path] = []
    try:
        for ef, dest in resolved_files:
            if isinstance(ef.content, bytes):
                atomic_write_bytes(
                    dest,
                    ef.content,
                    mode=ef.mode,
                    symlink_policy=SymlinkPolicy.REFUSE,
                )
            else:
                atomic_write_text(
                    dest,
                    ef.content,
                    mode=ef.mode,
                    symlink_policy=SymlinkPolicy.REFUSE,
                )
            written.append(dest)
            if ef.cleanup_on_exit:
                cleanup.append(dest)
    except BaseException:
        for path in reversed(written):
            with contextlib.suppress(OSError):
                path.unlink()
        raise

    return MaterializedLaunch(
        plan=plan,
        argv_additions=tuple(plan.argv_additions),
        env_additions=dict(plan.env_additions),
        env_removals=tuple(plan.env_removals),
        written_paths=tuple(written),
        cleanup_paths=tuple(cleanup),
        run_dir=run_dir,
    )


# ---------------------------------------------------------------------------
# Declarative EditPlan execution & adapter-independent revert
# ---------------------------------------------------------------------------


def _abs_path(path: Path) -> Path:
    return path.expanduser().resolve(strict=False)


def _checked_manifest_dirs(
    *,
    manifest_dir: Path | None = None,
    tokenpak_home: Path | None = None,
) -> tuple[Path, Path]:
    """Validate symlink safety on raw manifest/backup paths and return resolved dirs."""
    if manifest_dir is not None:
        raw_manifest_dir = manifest_dir.expanduser()
        if raw_manifest_dir.parent.is_symlink():
            raise HarnessError(
                f"Refusing symlinked harness state directory: {raw_manifest_dir.parent}"
            )
        if raw_manifest_dir.is_symlink():
            raise HarnessError(f"Refusing symlinked harness manifest directory: {raw_manifest_dir}")
        resolved_manifest_dir = _abs_path(raw_manifest_dir)
        raw_backup_root = resolved_manifest_dir.parent / "backups"
    else:
        raw_state_root = _harness_state_root(tokenpak_home).expanduser()
        if raw_state_root.is_symlink():
            raise HarnessError(f"Refusing symlinked harness state directory: {raw_state_root}")
        raw_manifest_dir = raw_state_root / "applied"
        if raw_manifest_dir.is_symlink():
            raise HarnessError(f"Refusing symlinked harness manifest directory: {raw_manifest_dir}")
        raw_backup_root = raw_state_root / "backups"
        resolved_manifest_dir = _abs_path(raw_manifest_dir)
    if raw_backup_root.is_symlink():
        raise HarnessError(f"Refusing symlinked harness backup directory: {raw_backup_root}")
    return resolved_manifest_dir, _abs_path(raw_backup_root)


def _manifest_path_for(adapter_name: str, *, manifest_dir: Path | None = None) -> Path:
    root, _ = _checked_manifest_dirs(manifest_dir=manifest_dir)
    return root / f"{adapter_name}.json"


def _backup_root_for(*, manifest_dir: Path | None = None) -> Path:
    _, backup_root = _checked_manifest_dirs(manifest_dir=manifest_dir)
    return backup_root


def _preserved_targets_path(manifest_dir: Path | None = None) -> Path:
    manifest_root, _ = _checked_manifest_dirs(manifest_dir=manifest_dir)
    preserved_path = manifest_root.parent / "preserved.json"
    if _is_symlink_or_junction(preserved_path):
        raise HarnessError(f"Refusing symlinked harness preserved state file: {preserved_path}")
    return preserved_path


def list_preserved_harness_entries(
    *,
    manifest_dir: Path | None = None,
) -> tuple[tuple[str, str], ...]:
    """Return ``(adapter_name, target_path)`` pairs previously reported as ``preserved``.

    Fails closed (:class:`HarnessError`) if the preserved-state file is a symlink,
    unreadable, or corrupt so ``uninstall`` never loses preservation protection on retry.
    """
    path = _preserved_targets_path(manifest_dir=manifest_dir)
    if not path.exists():
        return ()
    if not path.is_file():
        raise HarnessError(f"Corrupt harness preserved state {path}: must be a regular file")
    try:
        parsed = read_json_object(path, reject_unencodable=True)
    except (OSError, ValueError) as exc:
        raise HarnessError(f"Corrupt harness preserved state {path}: {exc}") from exc
    if type(parsed.get("version")) is not int or parsed.get("version") != _MANIFEST_VERSION:
        raise HarnessError(f"Corrupt harness preserved state {path}: unsupported version")
    entries = parsed.get("entries")
    if not isinstance(entries, list):
        raise HarnessError(
            f"Corrupt harness preserved state {path}: 'entries' must be a list of objects"
        )
    result: list[tuple[str, str]] = []
    for idx, item in enumerate(entries):
        if not isinstance(item, dict):
            raise HarnessError(
                f"Corrupt harness preserved state {path}: entries[{idx}] must be an object"
            )
        adapter = item.get("adapter")
        target = item.get("target")
        if not isinstance(adapter, str) or "\x00" in adapter:
            raise HarnessError(
                f"Corrupt harness preserved state {path}: entries[{idx}].adapter is invalid"
            )
        try:
            validate_harness_name(adapter)
        except ValueError as exc:
            raise HarnessError(
                f"Corrupt harness preserved state {path}: entries[{idx}].adapter invalid: {exc}"
            ) from exc
        if (
            not isinstance(target, str)
            or not target.strip()
            or "\x00" in target
            or not Path(target).is_absolute()
        ):
            raise HarnessError(
                f"Corrupt harness preserved state {path}: entries[{idx}].target must be a clean absolute path"
            )
        result.append((adapter, target))
    return tuple(result)


def list_preserved_harness_targets(
    *,
    manifest_dir: Path | None = None,
) -> tuple[str, ...]:
    """Return canonical paths of client files previously reported as ``preserved``."""
    seen: dict[str, str] = {}
    for _, target in list_preserved_harness_entries(manifest_dir=manifest_dir):
        seen[_target_identity_key(Path(target))] = target
    return tuple(sorted(seen.values()))


def _update_preserved_targets(
    *,
    adapter_name: str,
    manifest_dir: Path | None = None,
    add: Iterable[Path] = (),
    remove: Iterable[Path] = (),
) -> None:
    """Persist or clear per-adapter preserved client target paths cleanly."""
    add_list = list(add)
    remove_list = list(remove)
    if not add_list and not remove_list:
        return
    path = _preserved_targets_path(manifest_dir=manifest_dir)
    if not add_list and not path.exists():
        return
    lock_dir = external_state_dir_for(path)
    with locked(path, state_dir=lock_dir, symlink_policy=SymlinkPolicy.REFUSE):
        existing = list(list_preserved_harness_entries(manifest_dir=manifest_dir))
        by_key: dict[tuple[str, str], tuple[str, str]] = {
            (adp, _target_identity_key(Path(t))): (adp, t) for adp, t in existing
        }
        for rem in remove_list:
            by_key.pop((adapter_name, _target_identity_key(rem)), None)
        for added in add_list:
            canon = _canonical_non_symlink_path(added)
            by_key[(adapter_name, _target_identity_key(canon))] = (adapter_name, str(canon))
        if by_key:
            serialized = [
                {"adapter": adp, "target": tgt}
                for _, (adp, tgt) in sorted(by_key.items(), key=lambda kv: (kv[1][0], kv[1][1]))
            ]
            write_json_object(
                path,
                {"version": _MANIFEST_VERSION, "entries": serialized},
                mode=0o600,
                symlink_policy=SymlinkPolicy.REFUSE,
            )
        else:
            with contextlib.suppress(FileNotFoundError):
                path.unlink()


def list_applied_harness_adapters(
    *,
    manifest_dir: Path | None = None,
    tokenpak_home: Path | None = None,
    unreadable: dict[str, HarnessError] | None = None,
) -> tuple[str, ...]:
    """Return sorted adapter names with recorded ``--default on`` manifests.

    Fails closed (:class:`HarnessError`) if any manifest file under ``applied/``
    is a symlink, unreadable, or corrupt so callers (such as ``uninstall``)
    never silently skip or purge recovery state. With *unreadable*, the error of a
    manifest goes there under the name of its adapter, and the others are listed.
    """
    root, backup_root = _checked_manifest_dirs(
        manifest_dir=manifest_dir,
        tokenpak_home=tokenpak_home,
    )
    if not root.exists():
        return ()
    if not root.is_dir():
        raise HarnessError(f"Harness manifest path is not a directory: {root}")
    names: list[str] = []
    for entry in sorted(root.iterdir(), key=lambda p: p.name):
        if entry.suffix != ".json":
            continue
        stem = entry.stem
        try:
            validate_harness_name(stem)
        except ValueError as exc:
            raise HarnessError(f"Corrupt harness manifest filename {entry.name!r}: {exc}") from exc
        try:
            manifest = _load_applied_manifest(
                entry,
                expected_adapter_name=stem,
                backup_root=backup_root,
            )
        except HarnessError as exc:
            if unreadable is None:
                raise
            unreadable[stem] = exc
            continue
        targets = manifest.get("targets", [])
        if targets:
            names.append(stem)
    return tuple(names)


def _is_sha256_hex(value: Any) -> bool:
    return (
        isinstance(value, str)
        and len(value) == 64
        and all(ch in "0123456789abcdef" for ch in value)
    )


def _backup_dir_for(target: Path, *, manifest_dir: Path | None = None) -> Path:
    base = _backup_root_for(manifest_dir=manifest_dir)
    parent_key = str(target.parent.resolve(strict=False))
    bucket = hashlib.sha256(parent_key.encode("utf-8", "surrogatepass")).hexdigest()[:16]
    return base / bucket


def _path_is_within(candidate: Path, root: Path) -> bool:
    try:
        cand_resolved = candidate.resolve(strict=False)
        root_resolved = root.resolve(strict=False)
        cand_resolved.relative_to(root_resolved)
        return True
    except (OSError, ValueError):
        return False


def _load_applied_manifest(
    path: Path,
    *,
    expected_adapter_name: str | None = None,
    backup_root: Path | None = None,
) -> dict[str, Any]:
    """Load and strictly validate a recorded ``--default on`` manifest.

    - A missing manifest returns ``{}`` (clean no-op).
    - An existing symlink, directory, malformed JSON file, version mismatch,
      mismatched adapter name, contradictory ownership metadata, or invalid
      target entry raises :class:`HarnessError` so callers fail safe without
      touching client files.
    """
    if path.parent.is_symlink():
        raise HarnessError(f"Refusing symlinked harness manifest directory: {path.parent}")
    if not path.exists() and not path.is_symlink():
        return {}
    if path.is_symlink() or not path.is_file():
        raise HarnessError(f"Corrupt harness manifest {path}: must be a regular file")
    try:
        parsed = read_json_object(path, reject_unencodable=True)
    except (OSError, ValueError) as exc:
        raise HarnessError(f"Corrupt harness manifest {path}: {exc}") from exc
    if type(parsed.get("version")) is not int or parsed.get("version") != _MANIFEST_VERSION:
        raise HarnessError(
            f"Corrupt harness manifest {path}: unsupported version {parsed.get('version')!r}"
        )
    adapter_name = parsed.get("adapter_name")
    if not isinstance(adapter_name, str):
        raise HarnessError(f"Corrupt harness manifest {path}: missing string 'adapter_name'")
    try:
        validate_harness_name(adapter_name)
    except ValueError as exc:
        raise HarnessError(f"Corrupt harness manifest {path}: {exc}") from exc
    if expected_adapter_name is not None and adapter_name != expected_adapter_name:
        raise HarnessError(
            f"Corrupt harness manifest {path}: adapter_name {adapter_name!r} does not match "
            f"expected {expected_adapter_name!r}"
        )
    targets = parsed.get("targets")
    if not isinstance(targets, list):
        raise HarnessError(f"Corrupt harness manifest {path}: 'targets' must be a list")
    valid_kinds = {kind.value for kind in EditOpKind}
    valid_policies = {SymlinkPolicy.REFUSE.value, SymlinkPolicy.PRESERVE_WRITE_TARGET.value}
    for idx, entry in enumerate(targets):
        if not isinstance(entry, dict):
            raise HarnessError(f"Corrupt harness manifest {path}: targets[{idx}] must be an object")
        target_str = entry.get("target")
        if not isinstance(target_str, str) or not target_str.strip():
            raise HarnessError(
                f"Corrupt harness manifest {path}: targets[{idx}].target must be a non-empty string"
            )
        if not Path(target_str).is_absolute():
            raise HarnessError(
                f"Corrupt harness manifest {path}: targets[{idx}].target must be an absolute path"
            )
        if type(entry.get("existed_before")) is not bool:
            raise HarnessError(
                f"Corrupt harness manifest {path}: targets[{idx}].existed_before must be a boolean"
            )
        existed_before = entry["existed_before"] is True
        policy_raw = entry.get("symlink_policy")
        if policy_raw is not None and (
            not isinstance(policy_raw, str) or policy_raw not in valid_policies
        ):
            raise HarnessError(
                f"Corrupt harness manifest {path}: targets[{idx}].symlink_policy is invalid"
            )
        backup_raw = entry.get("backup_path")
        if backup_raw is not None and (not isinstance(backup_raw, str) or not backup_raw.strip()):
            raise HarnessError(
                f"Corrupt harness manifest {path}: targets[{idx}].backup_path must be a string or null"
            )
        pre_sha256 = entry.get("pre_sha256")
        post_sha256 = entry.get("post_sha256")
        pending_post_sha256 = entry.get("pending_post_sha256")
        for digest_field, digest_val in (
            ("pre_sha256", pre_sha256),
            ("post_sha256", post_sha256),
            ("pending_post_sha256", pending_post_sha256),
        ):
            if digest_val is not None and not _is_sha256_hex(digest_val):
                raise HarnessError(
                    f"Corrupt harness manifest {path}: targets[{idx}].{digest_field} must be a SHA-256 hex digest or null"
                )
        if not existed_before and (backup_raw is not None or pre_sha256 is not None):
            raise HarnessError(
                f"Corrupt harness manifest {path}: targets[{idx}] cannot have backup_path/pre_sha256 when existed_before is false"
            )
        if backup_raw is not None:
            if not isinstance(pre_sha256, str):
                raise HarnessError(
                    f"Corrupt harness manifest {path}: targets[{idx}] has backup_path without pre_sha256"
                )
            bpath = Path(backup_raw)
            if not bpath.is_absolute():
                raise HarnessError(
                    f"Corrupt harness manifest {path}: targets[{idx}].backup_path must be absolute"
                )
            if backup_root is not None and not _path_is_within(bpath, backup_root):
                raise HarnessError(
                    f"Corrupt harness manifest {path}: targets[{idx}].backup_path escapes harness backups directory"
                )
        exact_allowed = entry.get("exact_restore_allowed")
        if exact_allowed is not None and type(exact_allowed) is not bool:
            raise HarnessError(
                f"Corrupt harness manifest {path}: targets[{idx}].exact_restore_allowed must be a boolean"
            )
        restore_latest = entry.get("restore_latest_while_preserved")
        if restore_latest is not None and type(restore_latest) is not bool:
            raise HarnessError(
                f"Corrupt harness manifest {path}: targets[{idx}].restore_latest_while_preserved must be a boolean"
            )
        if exact_allowed is True and restore_latest is True:
            raise HarnessError(
                f"Corrupt harness manifest {path}: targets[{idx}] cannot set both "
                "exact_restore_allowed and restore_latest_while_preserved"
            )
        file_mode = entry.get("file_mode")
        if file_mode is not None and (type(file_mode) is not int or not (0 <= file_mode <= 0o7777)):
            raise HarnessError(
                f"Corrupt harness manifest {path}: targets[{idx}].file_mode is invalid"
            )
        null_containers = entry.get("null_containers")
        if null_containers is not None and (
            not isinstance(null_containers, list)
            or not all(isinstance(item, str) and bool(item) for item in null_containers)
        ):
            raise HarnessError(
                f"Corrupt harness manifest {path}: targets[{idx}].null_containers must be a list of non-empty strings"
            )

        def _validate_manifest_ops(raw_ops: Any, field_name: str) -> None:
            if not isinstance(raw_ops, list):
                raise HarnessError(
                    f"Corrupt harness manifest {path}: targets[{idx}].{field_name} must be a list"
                )
            for op_idx, op in enumerate(raw_ops):
                if not isinstance(op, dict):
                    raise HarnessError(
                        f"Corrupt harness manifest {path}: targets[{idx}].{field_name}[{op_idx}] must be an object"
                    )
                op_kind = op.get("kind")
                if not isinstance(op_kind, str) or op_kind not in valid_kinds:
                    raise HarnessError(
                        f"Corrupt harness manifest {path}: targets[{idx}].{field_name}[{op_idx}] has invalid kind"
                    )
                if op_kind in (EditOpKind.JSON_SET_PATH.value, EditOpKind.JSON_DELETE_PATH.value):
                    jpath = op.get("json_path")
                    if (
                        not isinstance(jpath, list)
                        or not jpath
                        or not all(isinstance(seg, str) and seg for seg in jpath)
                    ):
                        raise HarnessError(
                            f"Corrupt harness manifest {path}: targets[{idx}].{field_name}[{op_idx}].json_path must be a non-empty list of strings"
                        )
                val_sha = op.get("value_sha256")
                if val_sha is not None and not _is_sha256_hex(val_sha):
                    raise HarnessError(
                        f"Corrupt harness manifest {path}: targets[{idx}].{field_name}[{op_idx}].value_sha256 must be a SHA-256 hex digest"
                    )

        _validate_manifest_ops(entry.get("ops"), "ops")
        if entry.get("pending_ops") is not None:
            _validate_manifest_ops(entry.get("pending_ops"), "pending_ops")
    return parsed


def _json_get_nested(data: dict[str, Any], path: tuple[str, ...]) -> tuple[bool, Any]:
    current: Any = data
    for key in path:
        if not isinstance(current, dict) or key not in current:
            return False, None
        current = current[key]
    return True, current


def _json_ownership_key(path: Iterable[str]) -> str:
    """Injective RFC 6901 JSON Pointer key avoiding ``('a/b',)`` vs ``('a', 'b')`` collisions."""
    return "/".join(seg.replace("~", "~0").replace("/", "~1") for seg in path)


def _json_container_key(path: Iterable[str]) -> str:
    """Container name for ``record.created``/``null_containers`` avoiding ``file``/``eol`` clash."""
    key = _json_ownership_key(path)
    return f"/{key}" if key in ("file", "eol") else key


def _json_set_nested(
    data: dict[str, Any],
    path: tuple[str, ...],
    value: Any,
) -> tuple[list[str], list[str]]:
    """Set nested JSON path, returning ``(created_containers, null_containers)``."""
    if not path:
        raise EditPlanViolationError("JSON edit op requires a non-empty json_path")
    created_containers: list[str] = []
    null_containers: list[str] = []
    current: dict[str, Any] = data
    for index, key in enumerate(path[:-1]):
        if key not in current:
            next_obj: dict[str, Any] = {}
            current[key] = next_obj
            created_containers.append(_json_container_key(path[: index + 1]))
            current = next_obj
        else:
            existing = current[key]
            if existing is None:
                # Key already existed in the user's JSON with value null; record it
                # so nested deletion restores null cleanly.
                next_obj = {}
                current[key] = next_obj
                null_containers.append(_json_container_key(path[: index + 1]))
                current = next_obj
            elif isinstance(existing, dict):
                current = existing
            else:
                raise EditPlanViolationError(
                    f"Cannot traverse non-object JSON segment {'/'.join(path[: index + 1])!r}"
                )
    current[path[-1]] = value
    return created_containers, null_containers


def _json_delete_nested(
    data: dict[str, Any],
    path: tuple[str, ...],
    *,
    created_containers: set[str],
    null_containers: set[str] | None = None,
) -> bool:
    """Delete nested leaf key, pruning TokenPak-created containers and restoring prior nulls."""
    if not path:
        return False
    chain: list[tuple[dict[str, Any], str]] = []
    current: Any = data
    for key in path[:-1]:
        if not isinstance(current, dict) or key not in current:
            return False
        chain.append((current, key))
        current = current[key]
    if not isinstance(current, dict) or path[-1] not in current:
        return False
    del current[path[-1]]
    for depth in range(len(chain) - 1, -1, -1):
        parent_dict, key = chain[depth]
        container_name = _json_container_key(path[: depth + 1])
        if container_name in created_containers and parent_dict.get(key) == {}:
            del parent_dict[key]
            created_containers.discard(container_name)
        elif (
            null_containers is not None
            and container_name in null_containers
            and parent_dict.get(key) == {}
        ):
            parent_dict[key] = None
            null_containers.discard(container_name)
            break
        else:
            break
    return True


def validate_edit_plan(
    plan: EditPlan,
    *,
    allow_shared_writes: bool = False,
) -> None:
    """Validate an :class:`EditPlan` before any filesystem touch."""
    validate_harness_name(plan.adapter_name)
    if plan.refusal_reasons:
        raise EditPlanRefusedError(
            f"EditPlan refused for {plan.adapter_name}: " + "; ".join(plan.refusal_reasons)
        )
    if plan.touches_permission_tier:
        raise EditPlanViolationError(
            f"EditPlan for {plan.adapter_name} touches a permission tier; "
            "--default on never modifies permission tiers"
        )
    if plan.requires_shared_consent and not allow_shared_writes:
        targets = ", ".join(
            f"{op.target} (shared by {', '.join(op.effective_shared_clients())})"
            for op in plan.shared_operations
        )
        raise SharedConsentRequiredError(
            f"EditPlan for {plan.adapter_name} writes shared cross-client paths without "
            f"explicit consent: {targets}"
        )
    for op in plan.operations:
        expanded_target = op.target.expanduser()
        if not expanded_target.is_absolute():
            raise EditPlanViolationError(
                f"EditOp target for {plan.adapter_name} must be an absolute path: {op.target}"
            )
        if op.kind in (EditOpKind.JSON_SET_PATH, EditOpKind.JSON_DELETE_PATH):
            if (
                not isinstance(op.json_path, tuple)
                or not op.json_path
                or not all(isinstance(seg, str) and bool(seg) for seg in op.json_path)
            ):
                raise EditPlanViolationError(
                    f"EditOp {op.kind.value} for {op.target} requires a non-empty tuple of non-empty string json_path segments"
                )
    for target_path, ops in _group_ops_by_target(plan.operations):
        kinds = {op.kind for op in ops}
        is_json = kinds <= {EditOpKind.JSON_SET_PATH, EditOpKind.JSON_DELETE_PATH}
        is_managed = kinds == {EditOpKind.MANAGED_SECTION}
        is_text = kinds == {EditOpKind.TEXT_FILE}
        if not (is_json or is_managed or is_text):
            raise EditPlanViolationError(
                f"Cannot mix incompatible edit kinds on the same target: {target_path}"
            )
        if is_text and len(ops) > 1:
            raise EditPlanViolationError(
                f"Multiple TEXT_FILE operations on the same target are not supported: {target_path}"
            )


def _inspect_ownership_record(path: Path) -> tuple[bool, bool]:
    """Return ``(exists_on_disk, is_valid_v1_record)`` for an ownership record path."""
    if _is_symlink_or_junction(path):
        return True, False
    if not path.exists():
        return False, False
    if not path.is_file():
        return True, False
    try:
        parsed = parse_json_object_bytes(
            path.read_bytes(), path, allow_empty=False, reject_unencodable=True
        )
    except (OSError, ValueError, RecursionError):
        return True, False
    if type(parsed.get("version")) is not int or parsed.get("version") != 1:
        return True, False
    owned = parsed.get("owned")
    if not isinstance(owned, dict):
        return True, False
    for key, digests in owned.items():
        if (
            not isinstance(key, str)
            or not key
            or not isinstance(digests, list)
            or not digests
            or not all(_is_valid_digest(d) for d in digests)
        ):
            return True, False
    created = parsed.get("created", [])
    if not isinstance(created, list) or not all(isinstance(c, str) and c for c in created):
        return True, False
    shapes = parsed.get("shapes", {})
    if not isinstance(shapes, dict) or not all(
        isinstance(k, str) and k and _is_valid_digest(v) for k, v in shapes.items()
    ):
        return True, False
    if not owned and not created:
        return True, False
    return True, True


def _tracked_ownership_keys(ops: list[Any]) -> set[str]:
    """Return active owned key names (JSON pointer, ``'file'``, or ``'managed_section'``)."""
    keys: set[str] = set()
    for item in ops:
        if not isinstance(item, dict):
            continue
        kind = item.get("kind")
        if kind == EditOpKind.JSON_SET_PATH.value:
            jpath = item.get("json_path", [])
            if isinstance(jpath, list) and all(isinstance(seg, str) and seg for seg in jpath):
                keys.add(_json_ownership_key(jpath))
        elif kind == EditOpKind.TEXT_FILE.value:
            keys.add("file")
        elif kind == EditOpKind.MANAGED_SECTION.value:
            keys.add("managed_section")
    return keys


def _expected_ownership_spec(
    ops: list[Any], *, existed_before: bool
) -> tuple[dict[str, list[str | None]], set[str], bool]:
    """Return ``(expected_owned_digests_list, allowed_created_names, delete_ops_valid)``."""
    expected_digests: dict[str, list[str | None]] = {}
    allowed_created: set[str] = set()
    delete_ops_valid = True
    if not existed_before:
        allowed_created.add("file")
    for item in ops:
        if not isinstance(item, dict):
            continue
        kind = item.get("kind")
        raw_sha = item.get("value_sha256")
        val_sha = raw_sha if isinstance(raw_sha, str) else None
        if kind == EditOpKind.JSON_SET_PATH.value:
            jpath = item.get("json_path", [])
            if isinstance(jpath, list) and all(isinstance(seg, str) and seg for seg in jpath):
                expected_digests.setdefault(_json_ownership_key(jpath), []).append(val_sha)
                for depth in range(1, len(jpath)):
                    allowed_created.add(_json_container_key(jpath[:depth]))
        elif kind == EditOpKind.JSON_DELETE_PATH.value:
            if raw_sha is not None:
                delete_ops_valid = False
            jpath = item.get("json_path", [])
            if isinstance(jpath, list) and all(isinstance(seg, str) and seg for seg in jpath):
                for depth in range(1, len(jpath)):
                    allowed_created.add(_json_container_key(jpath[:depth]))
        elif kind == EditOpKind.TEXT_FILE.value:
            expected_digests.setdefault("file", []).append(val_sha)
        elif kind == EditOpKind.MANAGED_SECTION.value:
            expected_digests.setdefault("managed_section", []).append(val_sha)
    return expected_digests, allowed_created, delete_ops_valid


def _record_matches_ops(
    record: OwnershipRecord,
    ops: list[Any],
    *,
    existed_before: bool,
) -> bool:
    """Return True iff *record* strictly matches every op in *ops* (no foreign keys/bad digests)."""
    expected_digests, allowed_created, delete_ops_valid = _expected_ownership_spec(
        ops, existed_before=existed_before
    )
    if not delete_ops_valid:
        return False
    if set(record.owned.keys()) != set(expected_digests.keys()):
        return False
    for key, exp_shas in expected_digests.items():
        cur_digest = record.current_digest(key)
        for exp_sha in exp_shas:
            if not isinstance(exp_sha, str) or not _is_valid_digest(exp_sha):
                return False
            if cur_digest != exp_sha:
                return False
    if not (record.created <= allowed_created):
        return False
    return True


def _record_belongs_to_manifest_entry(record: OwnershipRecord, entry: dict[str, Any]) -> bool:
    """Return True iff *record* strictly matches *entry*'s committed or pending ops."""
    existed_before = entry.get("existed_before") is True
    ops = entry.get("ops", [])
    if (
        isinstance(ops, list)
        and ops
        and _record_matches_ops(record, ops, existed_before=existed_before)
    ):
        return True
    pending_ops = entry.get("pending_ops")
    if (
        isinstance(pending_ops, list)
        and pending_ops
        and _record_matches_ops(record, pending_ops, existed_before=existed_before)
    ):
        return True
    return False


def _snapshot_ancestor_ownership(
    data: dict[str, Any],
    op_path: tuple[str, ...],
    recorded_ops: list[dict[str, Any]],
    record: OwnershipRecord,
) -> dict[tuple[str, ...], bool]:
    """Capture which tracked ancestor JSON keys were still TokenPak-owned BEFORE *op_path* edits."""
    op_len = len(op_path)
    owned_before: dict[tuple[str, ...], bool] = {}
    for item in recorded_ops:
        if not isinstance(item, dict) or item.get("kind") != EditOpKind.JSON_SET_PATH.value:
            continue
        raw_path = item.get("json_path")
        if not isinstance(raw_path, list) or not all(isinstance(s, str) and s for s in raw_path):
            continue
        item_path = tuple(raw_path)
        if len(item_path) < op_len and op_path[: len(item_path)] == item_path:
            present_anc, anc_val = _json_get_nested(data, item_path)
            owned_before[item_path] = bool(
                present_anc and record.owns(_json_ownership_key(item_path), anc_val)
            )
    return owned_before


def _sync_nested_json_ownership(
    data: dict[str, Any],
    op_path: tuple[str, ...],
    recorded_ops: list[dict[str, Any]],
    record: OwnershipRecord,
    *,
    pre_anc_owned: Mapping[tuple[str, ...], bool],
    null_containers: set[str] | None = None,
) -> None:
    """Keep ancestor/descendant JSON ownership digests synchronized without reclaiming user edits."""
    op_len = len(op_path)
    op_key = _json_ownership_key(op_path)
    op_container = _json_container_key(op_path)
    op_prefix = op_key + "/"
    # Prune any superseded created-container entries underneath op_path; whole-file marker
    # "file" is distinct from container key "/file" so both pre-existing and created files
    # stay exact with zero collision.
    for cname in list(record.created):
        if cname in ("file", "eol"):
            continue
        if cname == op_container or cname.startswith(op_prefix):
            record.created.discard(cname)
    if null_containers is not None:
        for nname in list(null_containers):
            if nname == op_container or nname.startswith(op_prefix):
                null_containers.discard(nname)
    kept: list[dict[str, Any]] = []
    for item in recorded_ops:
        if not isinstance(item, dict):
            kept.append(item)
            continue
        kind = item.get("kind")
        if kind not in (EditOpKind.JSON_SET_PATH.value, EditOpKind.JSON_DELETE_PATH.value):
            kept.append(item)
            continue
        raw_path = item.get("json_path")
        if not isinstance(raw_path, list) or not all(isinstance(s, str) and s for s in raw_path):
            kept.append(item)
            continue
        item_path = tuple(raw_path)
        item_len = len(item_path)
        if item_len > op_len and item_path[:op_len] == op_path:
            # Descendant superseded by ancestor overwrite or delete.
            record.forget(_json_ownership_key(item_path))
            continue
        if (
            kind == EditOpKind.JSON_SET_PATH.value
            and item_len < op_len
            and op_path[:item_len] == item_path
        ):
            anc_key = _json_ownership_key(item_path)
            present_anc, anc_val = _json_get_nested(data, item_path)
            if present_anc and pre_anc_owned.get(item_path, False):
                record.remember(anc_key, anc_val)
                item = {**item, "value_sha256": value_digest(anc_val)}
            else:
                # Ancestor was user-modified (e.g. sibling added) or removed: NEVER reclaim it.
                record.forget(anc_key)
                continue
        kept.append(item)
    recorded_ops[:] = kept


def _canonical_non_symlink_path(path: Path) -> Path:
    """Return normalized absolute path collapsing ``..`` and ``.`` without following symlinks."""
    return Path(os.path.normpath(os.path.abspath(str(path.expanduser()))))


def _target_identity_key(path: Path) -> str:
    """Platform-canonical target identity key (case-folded on Windows, case-sensitive on POSIX)."""
    return os.path.normcase(str(_canonical_non_symlink_path(path)))


def _is_windows() -> bool:
    return os.name == "nt"


def _is_symlink_or_junction(path: Path) -> bool:
    """Return True if *path* is a symlink or Windows directory junction."""
    try:
        if path.is_symlink():
            return True
    except OSError:
        return True
    if _is_windows():
        isjunction = getattr(os.path, "isjunction", None)
        if callable(isjunction):
            try:
                if isjunction(path):
                    return True
            except OSError:
                return True
        try:
            st = os.lstat(path)
            reparse_flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x0400)
            if getattr(st, "st_file_attributes", 0) & reparse_flag:
                tag = getattr(st, "st_reparse_tag", 0)
                sym_tag = getattr(stat, "IO_REPARSE_TAG_SYMLINK", 0xA000000C)
                mnt_tag = getattr(stat, "IO_REPARSE_TAG_MOUNT_POINT", 0xA0000003)
                if tag in (0, sym_tag, mnt_tag):
                    return True
        except FileNotFoundError:
            return False
        except OSError:
            return True
    return False


def _assert_no_symlink_in_path(path: Path) -> Path:
    """Unconditionally refuse any symlink/junction at *path* or any parent directory, or any loop."""
    expanded = path.expanduser()
    base = expanded if expanded.is_absolute() else (Path.cwd() / expanded)
    norm = _canonical_non_symlink_path(expanded)
    checked: set[Path] = set()
    for candidate_root in (base, norm):
        cur = Path(candidate_root.anchor) if candidate_root.anchor else Path(".")
        parts = candidate_root.parts[1:] if candidate_root.anchor else candidate_root.parts
        for part in parts:
            if part in ("", "."):
                continue
            cur = cur / part
            if cur in checked:
                continue
            checked.add(cur)
            try:
                if _is_symlink_or_junction(cur):
                    raise SymlinkRefusedError(
                        f"Refusing symlink or junction in config target path: {path}"
                    )
            except SymlinkRefusedError:
                raise
            except OSError as exc:
                raise SymlinkRefusedError(
                    f"Refusing unreadable or symlinked config target path {path}: {exc}"
                ) from exc
    try:
        expanded.resolve(strict=False)
    except (OSError, RuntimeError, ValueError) as exc:
        raise SymlinkRefusedError(
            f"Refusing symlink loop or unresolvable config target path {path}: {exc}"
        ) from exc
    return norm


def _canonical_target_key(op: EditOp) -> str:
    """Canonical batch key unifying leaf symlinks, parent symlinks, ``..``, and Windows case."""
    expanded = op.target.expanduser()
    try:
        return os.path.normcase(str(expanded.resolve(strict=False)))
    except (OSError, ValueError, RuntimeError):
        return _target_identity_key(expanded)


def _group_ops_by_target(operations: tuple[EditOp, ...]) -> list[tuple[Path, list[EditOp]]]:
    grouped: dict[str, list[EditOp]] = {}
    representative: dict[str, Path] = {}
    order: list[str] = []
    for op in operations:
        canon = _canonical_target_key(op)
        if canon not in grouped:
            grouped[canon] = []
            representative[canon] = _canonical_non_symlink_path(op.target)
            order.append(canon)
        grouped[canon].append(op)
    return [(representative[canon], grouped[canon]) for canon in order]


def apply_edit_plan(
    plan: EditPlan,
    *,
    allow_shared_writes: bool = False,
    dry_run: bool = False,
    ownership_state_dir: Path | None = None,
    manifest_dir: Path | None = None,
) -> ApplyResult:
    """Execute or preview a declarative :class:`EditPlan` under core ownership rules.

    All mutations are locked, symlink-checked, backed up with owner-only
    ``0o600`` snapshots, and tracked via digest-only :class:`OwnershipRecord`
    and an adapter-independent manifest (zero raw config values persisted).
    """
    validate_edit_plan(plan, allow_shared_writes=allow_shared_writes)
    warnings: list[str] = list(plan.warnings)
    outcomes: list[AppliedOpOutcome] = []

    def _prior_unresolved() -> tuple[Path, ...]:
        paths = tuple(
            Path(raw)
            for name, raw in list_preserved_harness_entries(manifest_dir=manifest_dir)
            if name == plan.adapter_name
        )
        if paths:
            planned = {_target_identity_key(op.target.expanduser()) for op in plan.operations}
            for path in paths:
                warning = (
                    f"{path} still needs review after an earlier rollback. {_PRESERVED_RECOVERY}"
                )
                if _target_identity_key(path) in planned:
                    warning += (
                        " Use this version to undo the latest changes before downgrading. "
                        "Older versions keep the preservation warning but leave the latest edits in place."
                    )
                warnings.append(warning)
        return paths

    if dry_run:
        unresolved = _prior_unresolved()
        for op in plan.operations:
            outcomes.append(
                AppliedOpOutcome(
                    target=op.target.expanduser(),
                    kind=op.kind,
                    status="preview",
                    detail=op.description,
                )
            )
        return ApplyResult(
            adapter_name=plan.adapter_name,
            dry_run=True,
            outcomes=tuple(outcomes),
            warnings=tuple(warnings),
            manifest_path=None,
            unresolved_targets=unresolved,
        )

    manifest_root, backup_root = _checked_manifest_dirs(manifest_dir=manifest_dir)
    manifest_path = manifest_root / f"{plan.adapter_name}.json"
    manifest_lock_dir = external_state_dir_for(manifest_path)

    with locked(manifest_path, state_dir=manifest_lock_dir, symlink_policy=SymlinkPolicy.REFUSE):
        unresolved = _prior_unresolved()
        unresolved_keys = {_target_identity_key(p) for p in unresolved}
        existing_manifest = _load_applied_manifest(
            manifest_path,
            expected_adapter_name=plan.adapter_name,
            backup_root=backup_root,
        )
        existing_entries_by_target: dict[str, dict[str, Any]] = {
            _target_identity_key(Path(entry["target"])): entry
            for entry in existing_manifest.get("targets", [])
            if isinstance(entry, dict) and isinstance(entry.get("target"), str)
        }
        updated_entries: dict[str, dict[str, Any]] = dict(existing_entries_by_target)

        def _persist_manifest() -> None:
            _checked_manifest_dirs(manifest_dir=manifest_dir)
            write_json_object(
                manifest_path,
                {
                    "version": _MANIFEST_VERSION,
                    "adapter_name": plan.adapter_name,
                    "applied_at": _now_iso(),
                    "targets": list(updated_entries.values()),
                },
                mode=0o600,
            )

        for target_path, ops in _group_ops_by_target(plan.operations):
            # Narrow fail-closed contract: refuse any symlink/junction anywhere in any target path.
            for op in ops:
                _assert_no_symlink_in_path(op.target)
            target_path = _assert_no_symlink_in_path(target_path)
            target_key = _target_identity_key(target_path)
            policy = SymlinkPolicy.REFUSE
            explicit_lock_dir = (
                _abs_path(ownership_state_dir) if ownership_state_dir is not None else None
            )
            with locked(
                target_path, state_dir=explicit_lock_dir, symlink_policy=policy
            ) as resolved:
                legacy_record_dir = external_state_dir_for(resolved)
                record_state_dir = (
                    explicit_lock_dir
                    if explicit_lock_dir is not None
                    else legacy_record_dir / plan.adapter_name
                )
                prior_entry = existing_entries_by_target.get(target_key)
                had_pre_file = resolved.is_file()
                pre_bytes = resolved.read_bytes() if had_pre_file else b""
                current_pre_sha256 = _sha256_bytes(pre_bytes) if had_pre_file else None
                orig_mode = stat.S_IMODE(resolved.stat().st_mode) if had_pre_file else None
                existed_before = (
                    bool(prior_entry["existed_before"])
                    if prior_entry is not None
                    else resolved.exists()
                )
                saved_file_mode = (
                    prior_entry.get("file_mode")
                    if prior_entry is not None and prior_entry.get("file_mode") is not None
                    else orig_mode
                )

                # Detect intervening user edits since a previous `--default on`.
                # Once the file diverges from our prior committed post-write hash,
                # whole-file restoration / deletion MUST be disabled permanently for
                # this target so later `--default off` / `uninstall` cannot clobber
                # the user's edits with a stale backup.
                #
                # If this target already has an unresolved earlier preservation
                # marker, keep `exact_restore_allowed` False in the persisted
                # manifest so downgraded readers (such as 227deda0) treat the
                # target as `preserved` instead of restoring the newer backup and
                # erasing the earlier marker from preserved.json. Current readers
                # use `restore_latest_while_preserved` to restore the latest
                # cycle's backup while keeping `preserved` status and marker intact.
                has_prior_unresolved = target_key in unresolved_keys
                latest_restore_allowed = (
                    (
                        prior_entry.get("exact_restore_allowed") is True
                        or prior_entry.get("restore_latest_while_preserved") is True
                    )
                    if prior_entry is not None
                    else True
                )
                diverged_from_prior = False
                prior_post = prior_entry.get("post_sha256") if prior_entry is not None else None
                prior_pending = (
                    prior_entry.get("pending_post_sha256") if prior_entry is not None else None
                )
                if prior_entry is not None:
                    matches_prior = (
                        isinstance(prior_post, str) and current_pre_sha256 == prior_post
                    ) or (isinstance(prior_pending, str) and current_pre_sha256 == prior_pending)
                    if not latest_restore_allowed or not matches_prior:
                        latest_restore_allowed = False
                        diverged_from_prior = True

                if latest_restore_allowed:
                    pre_sha256: str | None = (
                        str(prior_entry["pre_sha256"])
                        if prior_entry is not None and prior_entry.get("pre_sha256") is not None
                        else (current_pre_sha256 if existed_before else None)
                    )
                    backup_path_str: str | None = (
                        str(prior_entry["backup_path"])
                        if prior_entry is not None and prior_entry.get("backup_path")
                        else None
                    )
                    backup_path: Path | None = Path(backup_path_str) if backup_path_str else None
                else:
                    pre_sha256 = None
                    backup_path = None

                # Fail closed on malformed, unrelated, or legacy flat ownership records
                # (whether standalone or coexisting): never adopt, mutate, or trust them.
                record_path = record_state_dir / f"{resolved.name}.owned.json"
                if ownership_state_dir is None:
                    legacy_path = legacy_record_dir / f"{resolved.name}.owned.json"
                    if legacy_path != record_path and (
                        legacy_path.exists() or _is_symlink_or_junction(legacy_path)
                    ):
                        raise HarnessError(
                            f"{target_path}: legacy ownership record found; "
                            "refusing without automatic migration"
                        )
                rec_exists, rec_valid = _inspect_ownership_record(record_path)
                if rec_exists and not rec_valid:
                    raise HarnessError(
                        f"{target_path}: ownership record is corrupt or malformed; "
                        "refusing to modify client file"
                    )
                record = OwnershipRecord(resolved, state_dir=record_state_dir)
                if rec_exists and rec_valid:
                    if prior_entry is None or not _record_belongs_to_manifest_entry(
                        record, prior_entry
                    ):
                        raise HarnessError(
                            f"{target_path}: unrelated ownership record found; "
                            "refusing to adopt or modify client file"
                        )
                prev_record_bytes = record.path.read_bytes() if record.path.is_file() else None

                def _assert_snapshot_unchanged(_target: Path | None = None) -> None:
                    _assert_no_symlink_in_path(target_path)
                    live_exists = resolved.is_file()
                    if live_exists != had_pre_file or (
                        live_exists and resolved.read_bytes() != pre_bytes
                    ):
                        raise HarnessError(
                            f"{target_path} was modified concurrently before write; "
                            "aborted without overwriting external edits"
                        )

                null_containers: set[str] = (
                    {
                        item
                        for item in prior_entry.get("null_containers", [])
                        if isinstance(item, str) and item
                    }
                    if prior_entry is not None
                    and isinstance(prior_entry.get("null_containers"), list)
                    else set()
                )

                def _ensure_backup() -> Path | None:
                    nonlocal backup_path, pre_sha256
                    if (
                        latest_restore_allowed
                        and backup_path is None
                        and existed_before
                        and resolved.is_file()
                    ):
                        bdir = _backup_dir_for(resolved, manifest_dir=manifest_dir)
                        backup_path = create_owner_backup(
                            resolved,
                            backup_dir=bdir,
                            symlink_policy=policy,
                        )
                        if pre_sha256 is None:
                            pre_sha256 = _sha256_bytes(resolved.read_bytes())
                    return backup_path

                target_changed = False
                client_write_completed = False
                written_bytes: bytes | None = None
                prior_ops_snapshot: list[dict[str, Any]] = (
                    list(prior_entry.get("ops", []))
                    if prior_entry is not None and isinstance(prior_entry.get("ops"), list)
                    else []
                )
                recorded_ops: list[dict[str, Any]] = list(prior_ops_snapshot)
                prior_markers: set[str] = {
                    str(item.get("marker_name", DEFAULT_MARKER_NAME))
                    for item in recorded_ops
                    if isinstance(item, dict)
                    and item.get("kind") == EditOpKind.MANAGED_SECTION.value
                }

                def _dedup_ops(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
                    # Keep the latest entry for any identical (kind, json_path/marker_name).
                    keyed: dict[tuple[Any, ...], dict[str, Any]] = {}
                    order: list[tuple[Any, ...]] = []
                    for item in items:
                        if item.get("kind") in (
                            EditOpKind.JSON_SET_PATH.value,
                            EditOpKind.JSON_DELETE_PATH.value,
                        ):
                            ident: tuple[Any, ...] = (
                                item.get("kind"),
                                tuple(item.get("json_path", ())),
                            )
                        elif item.get("kind") == EditOpKind.MANAGED_SECTION.value:
                            ident = (item.get("kind"), item.get("marker_name", DEFAULT_MARKER_NAME))
                        else:
                            ident = (item.get("kind"),)
                        if ident not in keyed:
                            order.append(ident)
                        keyed[ident] = item
                    return [keyed[ident] for ident in order]

                def _build_entry(
                    post_sha: str | None,
                    *,
                    pending_post_sha: str | None = None,
                    ops_override: list[dict[str, Any]] | None = None,
                    pending_ops: list[dict[str, Any]] | None = None,
                ) -> dict[str, Any]:
                    entry: dict[str, Any] = {
                        "target": str(target_path),
                        "symlink_policy": policy.value,
                        "existed_before": existed_before,
                        "exact_restore_allowed": (
                            False if has_prior_unresolved else latest_restore_allowed
                        ),
                        "backup_path": str(backup_path) if backup_path is not None else None,
                        "pre_sha256": pre_sha256 if backup_path is not None else None,
                        "post_sha256": post_sha,
                        "ops": _dedup_ops(
                            ops_override if ops_override is not None else recorded_ops
                        ),
                    }
                    if has_prior_unresolved and latest_restore_allowed:
                        entry["restore_latest_while_preserved"] = True
                    if pending_post_sha is not None:
                        entry["pending_post_sha256"] = pending_post_sha
                    if pending_ops is not None:
                        entry["pending_ops"] = _dedup_ops(pending_ops)
                    if saved_file_mode is not None:
                        entry["file_mode"] = saved_file_mode
                    if null_containers:
                        entry["null_containers"] = sorted(null_containers)
                    return entry

                def _rollback_target(*, is_json: bool, original_exc: BaseException) -> None:
                    # Roll back client bytes, ownership record, and manifest entry safely.
                    # Never overwrite/delete a concurrently modified client file, and never
                    # discard the recovery checkpoint if rollback itself cannot complete.
                    nonlocal latest_restore_allowed, backup_path, pre_sha256
                    if client_write_completed:

                        def _assert_written_unchanged(_t: Path | None = None) -> None:
                            _assert_no_symlink_in_path(target_path)
                            cur_bytes = resolved.read_bytes() if resolved.is_file() else None
                            if written_bytes is not None and cur_bytes != written_bytes:
                                raise HarnessError(
                                    f"Concurrent client edit detected during rollback of {target_path}"
                                )

                        try:
                            live_bytes = resolved.read_bytes() if resolved.is_file() else None
                        except OSError as rb_exc:
                            raise HarnessError(
                                f"Rollback verification failed for {target_path}; "
                                f"retained recovery checkpoint: {rb_exc}"
                            ) from original_exc
                        if written_bytes is not None and live_bytes != written_bytes:
                            latest_restore_allowed = False
                            backup_path = None
                            pre_sha256 = None
                            updated_entries[target_key] = _build_entry(post_sha=None)
                            with contextlib.suppress(Exception):
                                _persist_manifest()
                            raise HarnessError(
                                f"Failed to finalize {target_path} after a concurrent client edit; "
                                f"preserved client file and retained recovery checkpoint: {original_exc}"
                            ) from original_exc
                        try:
                            if had_pre_file:
                                atomic_write_bytes(
                                    resolved,
                                    pre_bytes,
                                    mode=orig_mode,
                                    symlink_policy=policy,
                                    before_replace=_assert_written_unchanged,
                                )
                            elif resolved.exists():
                                _assert_written_unchanged()
                                resolved.unlink()
                        except HarnessError:
                            latest_restore_allowed = False
                            backup_path = None
                            pre_sha256 = None
                            updated_entries[target_key] = _build_entry(post_sha=None)
                            with contextlib.suppress(Exception):
                                _persist_manifest()
                            raise
                        except OSError as rb_exc:
                            raise HarnessError(
                                f"Rollback of {target_path} failed; "
                                f"retained recovery checkpoint: {rb_exc}"
                            ) from original_exc
                    try:
                        if prev_record_bytes is not None:
                            atomic_write_bytes(record.path, prev_record_bytes, mode=0o600)
                        elif record.path.exists():
                            record.path.unlink()
                    except OSError as rb_exc:
                        raise HarnessError(
                            f"Ownership rollback for {target_path} failed; "
                            f"retained recovery checkpoint: {rb_exc}"
                        ) from original_exc
                    try:
                        if prior_entry is not None:
                            updated_entries[target_key] = prior_entry
                        else:
                            updated_entries.pop(target_key, None)
                        if updated_entries:
                            _persist_manifest()
                        else:
                            manifest_path.unlink(missing_ok=True)
                    except Exception as rb_exc:
                        raise HarnessError(
                            f"Manifest rollback for {target_path} failed; "
                            f"recovery checkpoint may remain: {rb_exc}"
                        ) from original_exc

                kinds = {op.kind for op in ops}
                is_json_batch = kinds <= {EditOpKind.JSON_SET_PATH, EditOpKind.JSON_DELETE_PATH}
                is_managed_batch = kinds == {EditOpKind.MANAGED_SECTION}
                is_text_batch = kinds == {EditOpKind.TEXT_FILE}
                if not (is_json_batch or is_managed_batch or is_text_batch):
                    raise EditPlanViolationError(
                        f"Cannot mix incompatible edit kinds on the same target: {target_path}"
                    )
                prior_pending_ops = (
                    list(prior_entry.get("pending_ops", []))
                    if prior_entry is not None and isinstance(prior_entry.get("pending_ops"), list)
                    else []
                )
                prior_kinds = {
                    str(item.get("kind", ""))
                    for item in (*prior_ops_snapshot, *prior_pending_ops)
                    if isinstance(item, dict)
                }
                if prior_kinds:
                    prior_family = (
                        "json"
                        if prior_kinds
                        <= {
                            EditOpKind.JSON_SET_PATH.value,
                            EditOpKind.JSON_DELETE_PATH.value,
                        }
                        else (
                            "managed"
                            if prior_kinds == {EditOpKind.MANAGED_SECTION.value}
                            else (
                                "text" if prior_kinds == {EditOpKind.TEXT_FILE.value} else "other"
                            )
                        )
                    )
                    current_family = (
                        "json" if is_json_batch else ("managed" if is_managed_batch else "text")
                    )
                    if prior_family != current_family:
                        raise EditPlanViolationError(
                            f"Cannot switch target {target_path} across edit kinds "
                            f"({prior_family} -> {current_family})"
                        )

                if prior_entry is not None and (
                    prior_entry.get("pending_post_sha256") is not None
                    or prior_entry.get("pending_ops") is not None
                ):
                    raise HarnessError(
                        f"{target_path}: prior interrupted --default on checkpoint is pending "
                        f"recovery; run `tokenpak integrate {plan.adapter_name} --default off` "
                        "before applying again"
                    )

                if is_json_batch:
                    # Parse strictly from our initial snapshot (pre_bytes) using the same
                    # strict finite-number, surrogate, and recursion guards as read_json_object.
                    data = (
                        parse_json_object_bytes(pre_bytes, resolved, reject_unencodable=True)
                        if had_pre_file
                        else {}
                    )
                    if had_pre_file:
                        record.trust_created(True, data)
                    json_mutated = False
                    pending_applied_indices: list[int] = []
                    for op in ops:
                        key = _json_ownership_key(op.json_path)
                        present, current_val = _json_get_nested(data, op.json_path)
                        if op.kind is EditOpKind.JSON_SET_PATH:
                            if present and value_digest(current_val) == value_digest(op.value):
                                if record.owns(key, current_val):
                                    recorded_ops.append(
                                        {
                                            "kind": op.kind.value,
                                            "json_path": list(op.json_path),
                                            "value_sha256": value_digest(op.value),
                                        }
                                    )
                                    outcomes.append(
                                        AppliedOpOutcome(
                                            target=target_path,
                                            kind=op.kind,
                                            status="unchanged",
                                            detail=f"{key} already set",
                                            backup_path=backup_path,
                                        )
                                    )
                                else:
                                    warn = (
                                        f"{target_path} {key} already matches planned value but is "
                                        "user-owned; preserving without claiming ownership"
                                    )
                                    warnings.append(warn)
                                    outcomes.append(
                                        AppliedOpOutcome(
                                            target=target_path,
                                            kind=op.kind,
                                            status="preserved",
                                            detail=warn,
                                        )
                                    )
                                continue
                            if present and not record.owns(key, current_val):
                                warn = record.warning_for(key, current_val) or (
                                    f"{target_path} {key} is user-owned; preserving existing value"
                                )
                                warnings.append(warn)
                                outcomes.append(
                                    AppliedOpOutcome(
                                        target=target_path,
                                        kind=op.kind,
                                        status="preserved",
                                        detail=warn,
                                    )
                                )
                                continue
                            pre_anc_owned = _snapshot_ancestor_ownership(
                                data, op.json_path, recorded_ops, record
                            )
                            created_containers, new_nulls = _json_set_nested(
                                data, op.json_path, op.value
                            )
                            record.created.update(created_containers)
                            null_containers.update(new_nulls)
                            record.remember(key, op.value)
                            recorded_ops[:] = [
                                item
                                for item in recorded_ops
                                if not (
                                    isinstance(item, dict)
                                    and item.get("kind") == EditOpKind.JSON_DELETE_PATH.value
                                    and isinstance(item.get("json_path"), list)
                                    and len(item["json_path"]) <= len(op.json_path)
                                    and tuple(item["json_path"])
                                    == op.json_path[: len(item["json_path"])]
                                )
                            ]
                            recorded_ops.append(
                                {
                                    "kind": op.kind.value,
                                    "json_path": list(op.json_path),
                                    "value_sha256": value_digest(op.value),
                                }
                            )
                            _sync_nested_json_ownership(
                                data,
                                op.json_path,
                                recorded_ops,
                                record,
                                pre_anc_owned=pre_anc_owned,
                                null_containers=null_containers,
                            )
                            json_mutated = True
                            pending_applied_indices.append(len(outcomes))
                            outcomes.append(
                                AppliedOpOutcome(
                                    target=target_path,
                                    kind=op.kind,
                                    status="applied",
                                    detail=op.description,
                                    backup_path=backup_path,
                                )
                            )
                        else:  # JSON_DELETE_PATH
                            if not present:
                                outcomes.append(
                                    AppliedOpOutcome(
                                        target=target_path,
                                        kind=op.kind,
                                        status="unchanged",
                                        detail=f"{key} already absent",
                                    )
                                )
                                continue
                            if not record.owns(key, current_val):
                                warn = record.warning_for(key, current_val) or (
                                    f"{target_path} {key} is user-owned; skipping delete"
                                )
                                warnings.append(warn)
                                outcomes.append(
                                    AppliedOpOutcome(
                                        target=target_path,
                                        kind=op.kind,
                                        status="preserved",
                                        detail=warn,
                                    )
                                )
                                continue
                            pre_anc_owned = _snapshot_ancestor_ownership(
                                data, op.json_path, recorded_ops, record
                            )
                            _json_delete_nested(
                                data,
                                op.json_path,
                                created_containers=record.created,
                                null_containers=null_containers,
                            )
                            record.forget(key)
                            recorded_ops[:] = [
                                item
                                for item in recorded_ops
                                if not (
                                    isinstance(item, dict)
                                    and item.get("kind") == EditOpKind.JSON_SET_PATH.value
                                    and item.get("json_path") == list(op.json_path)
                                )
                            ]
                            recorded_ops.append(
                                {
                                    "kind": op.kind.value,
                                    "json_path": list(op.json_path),
                                }
                            )
                            _sync_nested_json_ownership(
                                data,
                                op.json_path,
                                recorded_ops,
                                record,
                                pre_anc_owned=pre_anc_owned,
                                null_containers=null_containers,
                            )
                            json_mutated = True
                            pending_applied_indices.append(len(outcomes))
                            outcomes.append(
                                AppliedOpOutcome(
                                    target=target_path,
                                    kind=op.kind,
                                    status="applied",
                                    detail=op.description,
                                    backup_path=backup_path,
                                )
                            )
                    if json_mutated:
                        if not existed_before and not had_pre_file:
                            record.created.add("file")
                        # Validate and serialize exact output bytes BEFORE creating backups
                        # or writing a checkpoint manifest so unencodable text raises a clean
                        # ValueError naming the JSON field without leaving artifacts behind.
                        serialized_json = _serialize_json_object(resolved, data)
                        written_bytes = serialized_json.encode("utf-8")
                        _ensure_backup()
                        for idx in pending_applied_indices:
                            prev_out = outcomes[idx]
                            outcomes[idx] = AppliedOpOutcome(
                                target=prev_out.target,
                                kind=prev_out.kind,
                                status=prev_out.status,
                                detail=prev_out.detail,
                                backup_path=backup_path,
                            )
                        updated_entries[target_key] = _build_entry(
                            post_sha=prior_post if isinstance(prior_post, str) else None,
                            ops_override=prior_ops_snapshot,
                            pending_post_sha=_sha256_bytes(written_bytes),
                            pending_ops=recorded_ops,
                        )
                        _persist_manifest()
                        file_mode = next(
                            (op.file_mode for op in ops if op.file_mode is not None), orig_mode
                        )
                        try:
                            _assert_snapshot_unchanged()
                            write_json_object(
                                resolved,
                                data,
                                mode=file_mode,
                                symlink_policy=policy,
                                before_replace=_assert_snapshot_unchanged,
                            )
                            client_write_completed = True
                            record.wrote(data)
                            record.save()
                        except Exception as exc:
                            _rollback_target(is_json=True, original_exc=exc)
                            raise
                        target_changed = True
                elif is_managed_batch:
                    # Build the target's complete managed-section output from ONE consistent
                    # in-memory snapshot so multiple sections targeting the same file can
                    # never reread and absorb concurrent user edits between writes.
                    working_text = pre_bytes.decode("utf-8") if had_pre_file else ""
                    if had_pre_file:
                        record.trust_created(True, working_text)
                    section_mutated = False
                    pending_applied_indices = []
                    for op in ops:
                        state, detail = managed_section_state(
                            working_text,
                            marker_name=op.marker_name,
                        )
                        if state in ("user-edited", "ambiguous"):
                            warn = f"{target_path}: {detail}"
                            warnings.append(warn)
                            outcomes.append(
                                AppliedOpOutcome(
                                    target=target_path,
                                    kind=op.kind,
                                    status="preserved",
                                    detail=warn,
                                )
                            )
                            continue
                        if state != "absent" and op.marker_name not in prior_markers:
                            warn = (
                                f"{target_path}: existing managed section ({op.marker_name!r}) "
                                "is owned externally; preserving without claiming ownership"
                            )
                            warnings.append(warn)
                            outcomes.append(
                                AppliedOpOutcome(
                                    target=target_path,
                                    kind=op.kind,
                                    status="preserved",
                                    detail=warn,
                                )
                            )
                            continue
                        merged = merge_managed_section(
                            working_text,
                            op.content,
                            marker_name=op.marker_name,
                        )
                        if merged == working_text and (had_pre_file or section_mutated):
                            unchanged_sha = record.current_digest(
                                "managed_section"
                            ) or value_digest(working_text)
                            recorded_ops.append(
                                {
                                    "kind": op.kind.value,
                                    "marker_name": op.marker_name,
                                    "value_sha256": unchanged_sha,
                                }
                            )
                            outcomes.append(
                                AppliedOpOutcome(
                                    target=target_path,
                                    kind=op.kind,
                                    status="unchanged",
                                    detail="managed section already up to date",
                                )
                            )
                            continue
                        working_text = merged
                        section_mutated = True
                        recorded_ops.append({"kind": op.kind.value, "marker_name": op.marker_name})
                        prior_markers.add(op.marker_name)
                        pending_applied_indices.append(len(outcomes))
                        outcomes.append(
                            AppliedOpOutcome(
                                target=target_path,
                                kind=op.kind,
                                status="applied",
                                detail=op.description,
                                backup_path=backup_path,
                            )
                        )
                    if section_mutated:
                        if not existed_before and not had_pre_file:
                            record.created.add("file")
                        try:
                            written_bytes = working_text.encode("utf-8")
                        except UnicodeEncodeError:
                            raise ValueError(
                                f"{target_path} content cannot be encoded as UTF-8; left unchanged"
                            ) from None
                        final_text_digest = value_digest(working_text)
                        recorded_ops[:] = [
                            {**item, "value_sha256": final_text_digest}
                            for item in recorded_ops
                            if isinstance(item, dict)
                            and item.get("kind") == EditOpKind.MANAGED_SECTION.value
                        ]
                        _ensure_backup()
                        for idx in pending_applied_indices:
                            prev_out = outcomes[idx]
                            outcomes[idx] = AppliedOpOutcome(
                                target=prev_out.target,
                                kind=prev_out.kind,
                                status=prev_out.status,
                                detail=prev_out.detail,
                                backup_path=backup_path,
                            )
                        updated_entries[target_key] = _build_entry(
                            post_sha=prior_post if isinstance(prior_post, str) else None,
                            ops_override=prior_ops_snapshot,
                            pending_post_sha=_sha256_bytes(written_bytes),
                            pending_ops=recorded_ops,
                        )
                        _persist_manifest()
                        file_mode = next(
                            (op.file_mode for op in ops if op.file_mode is not None), orig_mode
                        )
                        try:
                            _assert_snapshot_unchanged()
                            atomic_write_text(
                                resolved,
                                working_text,
                                mode=file_mode,
                                symlink_policy=policy,
                                before_replace=_assert_snapshot_unchanged,
                            )
                            client_write_completed = True
                            record.remember("managed_section", working_text)
                            record.wrote(working_text)
                            record.save()
                        except Exception as exc:
                            _rollback_target(is_json=False, original_exc=exc)
                            raise
                        target_changed = True
                else:  # is_text_batch
                    if len(ops) > 1:
                        raise EditPlanViolationError(
                            f"Multiple TEXT_FILE operations on the same target are not supported: {target_path}"
                        )
                    op = ops[0]
                    existing_text = pre_bytes.decode("utf-8") if had_pre_file else None
                    if existing_text is not None:
                        record.trust_created(True, existing_text)
                        if existing_text == op.content:
                            if record.owns("file", existing_text):
                                recorded_ops[:] = [
                                    {
                                        "kind": op.kind.value,
                                        "value_sha256": value_digest(existing_text),
                                    }
                                ]
                                outcomes.append(
                                    AppliedOpOutcome(
                                        target=target_path,
                                        kind=op.kind,
                                        status="unchanged",
                                        detail="file already matches planned content",
                                    )
                                )
                            else:
                                warn = (
                                    f"{target_path} already matches planned content but is "
                                    "user-owned; preserving without claiming ownership"
                                )
                                warnings.append(warn)
                                outcomes.append(
                                    AppliedOpOutcome(
                                        target=target_path,
                                        kind=op.kind,
                                        status="preserved",
                                        detail=warn,
                                    )
                                )
                            target_changed = False
                        elif not record.owns("file", existing_text):
                            warn = record.warning_for("file", existing_text) or (
                                f"{target_path} is user-owned; preserving existing file"
                            )
                            warnings.append(warn)
                            outcomes.append(
                                AppliedOpOutcome(
                                    target=target_path,
                                    kind=op.kind,
                                    status="preserved",
                                    detail=warn,
                                )
                            )
                            target_changed = False
                        else:
                            try:
                                written_bytes = op.content.encode("utf-8")
                            except UnicodeEncodeError:
                                raise ValueError(
                                    f"{target_path} content cannot be encoded as UTF-8; left unchanged"
                                ) from None
                            _ensure_backup()
                            recorded_ops[:] = [
                                {
                                    "kind": op.kind.value,
                                    "value_sha256": value_digest(op.content),
                                }
                            ]
                            updated_entries[target_key] = _build_entry(
                                post_sha=prior_post if isinstance(prior_post, str) else None,
                                ops_override=prior_ops_snapshot,
                                pending_post_sha=_sha256_bytes(written_bytes),
                                pending_ops=recorded_ops,
                            )
                            _persist_manifest()
                            try:
                                _assert_snapshot_unchanged()
                                atomic_write_text(
                                    resolved,
                                    op.content,
                                    mode=op.file_mode if op.file_mode is not None else orig_mode,
                                    symlink_policy=policy,
                                    before_replace=_assert_snapshot_unchanged,
                                )
                                client_write_completed = True
                                record.remember("file", op.content)
                                record.wrote(op.content)
                                record.save()
                            except Exception as exc:
                                _rollback_target(is_json=False, original_exc=exc)
                                raise
                            target_changed = True
                            outcomes.append(
                                AppliedOpOutcome(
                                    target=target_path,
                                    kind=op.kind,
                                    status="applied",
                                    detail=op.description,
                                    backup_path=backup_path,
                                )
                            )
                    else:
                        try:
                            written_bytes = op.content.encode("utf-8")
                        except UnicodeEncodeError:
                            raise ValueError(
                                f"{target_path} content cannot be encoded as UTF-8; left unchanged"
                            ) from None
                        record.created.add("file")
                        _ensure_backup()
                        recorded_ops[:] = [
                            {
                                "kind": op.kind.value,
                                "value_sha256": value_digest(op.content),
                            }
                        ]
                        updated_entries[target_key] = _build_entry(
                            post_sha=prior_post if isinstance(prior_post, str) else None,
                            ops_override=prior_ops_snapshot,
                            pending_post_sha=_sha256_bytes(written_bytes),
                            pending_ops=recorded_ops,
                        )
                        _persist_manifest()
                        try:
                            _assert_snapshot_unchanged()
                            atomic_write_text(
                                resolved,
                                op.content,
                                mode=op.file_mode,
                                symlink_policy=policy,
                                before_replace=_assert_snapshot_unchanged,
                            )
                            client_write_completed = True
                            record.remember("file", op.content)
                            record.wrote(op.content)
                            record.save()
                        except Exception as exc:
                            _rollback_target(is_json=False, original_exc=exc)
                            raise
                        target_changed = True
                        outcomes.append(
                            AppliedOpOutcome(
                                target=target_path,
                                kind=op.kind,
                                status="applied",
                                detail=op.description,
                                backup_path=backup_path,
                            )
                        )

                if target_changed:
                    # Derive post_sha256 STRICTLY from TokenPak's own serialized output.
                    # If the live file already differs (concurrent client save), disable
                    # exact restore permanently so revert can never clobber or delete it.
                    expected_sha = (
                        _sha256_bytes(written_bytes) if written_bytes is not None else None
                    )
                    observed_sha = (
                        _sha256_bytes(resolved.read_bytes()) if resolved.is_file() else None
                    )
                    if expected_sha is not None and observed_sha != expected_sha:
                        latest_restore_allowed = False
                        backup_path = None
                        pre_sha256 = None
                        post_sha256: str | None = None
                    else:
                        post_sha256 = expected_sha if latest_restore_allowed else None
                    updated_entries[target_key] = _build_entry(
                        post_sha=post_sha256,
                        pending_post_sha=None,
                    )
                    try:
                        _persist_manifest()
                    except Exception as exc:
                        _rollback_target(is_json=is_json_batch, original_exc=exc)
                        raise
                elif diverged_from_prior and recorded_ops:
                    # Persist disabled exact-restore state so subsequent `--default off`
                    # never uses the stale backup after an intervening user edit.
                    updated_entries[target_key] = _build_entry(post_sha=None)
                    _persist_manifest()
                elif recorded_ops and target_key not in updated_entries:
                    post_sha256 = (
                        _sha256_bytes(resolved.read_bytes())
                        if latest_restore_allowed and resolved.is_file()
                        else None
                    )
                    updated_entries[target_key] = _build_entry(post_sha=post_sha256)
                    _persist_manifest()

        return ApplyResult(
            adapter_name=plan.adapter_name,
            dry_run=False,
            outcomes=tuple(outcomes),
            warnings=tuple(warnings),
            manifest_path=manifest_path if updated_entries else None,
            unresolved_targets=unresolved,
        )


_PRESERVED_RECOVERY = (
    "TokenPak settings or guidance may still be active. Back up the file and review it "
    "in the client. Remove only confirmed TokenPak entries and verify routing and hooks "
    "before stopping the proxy. TokenPak cannot verify manual edits."
)


def _preserved_outcome(
    adapter_name: str, target: Path, *, latest_restored: bool = False
) -> RevertedTargetOutcome:
    reason = (
        "The latest backup was restored. An earlier rollback of this file remains unresolved."
        if latest_restored
        else "File modified after --default on was left untouched."
    )
    return RevertedTargetOutcome(
        target=target,
        status="preserved",
        detail=f"{_sentence_left(adapter_name, target) or reason} {_PRESERVED_RECOVERY}",
    )


def _without_guidance(adapter_name: str, path: Path, content: bytes) -> tuple[bytes | None, str]:
    """*content* without the section of the bundled Codex adapter, or ``None`` if in doubt.

    That adapter writes one marked section in AGENTS.md and nothing else, so this can be
    proven. What another adapter wrote is not in the list of preserved files. The second value
    is a text of that section which is still there, but not in the section.
    """
    if adapter_name != "codex" or path.name != "AGENTS.md":
        return None, ""
    try:
        text = content.decode("utf-8")
    except UnicodeDecodeError:
        return None, ""
    if managed_section_state(text)[0] == "owned":  # Its text is as TokenPak wrote it.
        text, _ = remove_managed_sections(text)
    lines = split_bom(text)[1].splitlines(keepends=True)
    scan = scan_managed_sections(lines)
    heading = any(line.strip() == "## TokenPak Companion" for line in lines)
    left = guidance_left(outside_sections(text, (), [CODEX_GUIDANCE]), CODEX_GUIDANCE)
    if scan.blocks or scan.stray_markers or heading:
        return None, left
    return text.encode("utf-8"), left


def _guidance_is_gone(adapter_name: str, path: Path) -> bool:
    try:
        content = path.read_bytes()
    except OSError:
        return False
    return _without_guidance(adapter_name, path, content) == (content, "")


def _sentence_left(adapter_name: str, path: Path) -> str:
    """What the report of a preserved file says about such a text, or an empty text."""
    try:
        remaining, sentence = _without_guidance(adapter_name, path, path.read_bytes())
    except OSError:
        return ""
    if not sentence:
        return ""
    section = "The TokenPak section with your changes stays. " if remaining is None else ""
    return (
        f"{section}This text of TokenPak is still in the file, without its marks: "
        f'"{sentence}". Delete it if you do not need it, and run this command again.'
    )


def _open_harness_entries(
    *,
    manifest_dir: Path | None = None,
) -> tuple[tuple[tuple[str, str], ...], tuple[str, ...]]:
    """Return the preserved files that still need a person, and the adapters with solved ones."""
    entries = list_preserved_harness_entries(manifest_dir=manifest_dir)
    still_open: list[tuple[str, str]] = []
    solved: set[str] = set()
    for entry in entries:
        [outcome] = _prior_revert_outcomes(entry[0], (entry,), [])
        if outcome.status == "preserved":
            still_open.append(entry)
        else:
            solved.add(entry[0])
    return tuple(still_open), tuple(sorted(solved))


def _prior_revert_outcomes(
    adapter_name: str,
    entries: tuple[tuple[str, str], ...],
    targets: list[dict[str, Any]],
) -> list[RevertedTargetOutcome]:
    """Report unresolved files without claiming ownership or superseding a current manifest."""
    active = {_target_identity_key(Path(entry["target"])) for entry in targets}
    prior = []
    for name, raw in entries:
        if name != adapter_name:
            continue
        path = Path(raw)
        if _target_identity_key(path) in active:
            continue
        solved = ""
        try:
            _assert_no_symlink_in_path(path)
            path.lstat()
            if _guidance_is_gone(name, path):
                solved = "the TokenPak section is gone"
        except FileNotFoundError:
            solved = "preserved client file no longer exists"
        except (OSError, SymlinkRefusedError):
            # Keep protection when path safety or removal cannot be verified.
            pass
        prior.append(
            RevertedTargetOutcome(path, "already_absent", f"{solved}; cleared preservation marker")
            if solved
            else _preserved_outcome(adapter_name, path)
        )
    return prior


def revert_adapter_state(
    adapter_name: str,
    *,
    ownership_state_dir: Path | None = None,
    manifest_dir: Path | None = None,
    dry_run: bool = False,
) -> RevertResult:
    """Revert global edits previously recorded for *adapter_name* without importing the adapter.

    Enforces the narrow fail-closed contract:
    - Restores exact pre-``on`` bytes from an owner-only pre-edit backup (or
      removes a TokenPak-created file) ONLY when ``exact_restore_allowed`` is
      explicitly ``True``, live bytes match TokenPak's recorded ``post_sha256``
      (or interrupted ``pending_post_sha256``), ownership digests verify against
      the live content, and no symlink or junction exists in the path.
    - If a file was modified after ``--default on``, leaves it completely
      untouched (no merge with later edits) and reports ``status="preserved"``.
      Only the marked section of the bundled Codex adapter is removed from such a file
      if its text is unchanged (``status="section_removed"``); all other lines stay.
    - If any target fails verification (empty/unknown ops, symlink/junction,
      corrupt/legacy/unrelated ownership record, missing/unsafe/permissive
      backup, or concurrent modification), retains that target in the manifest
      with ``status="failed"`` without modifying client files or records.
    """
    validate_harness_name(adapter_name)
    manifest_root, backup_root = _checked_manifest_dirs(manifest_dir=manifest_dir)
    manifest_path = manifest_root / f"{adapter_name}.json"

    if dry_run:
        manifest = _load_applied_manifest(
            manifest_path,
            expected_adapter_name=adapter_name,
            backup_root=backup_root,
        )
        targets = manifest.get("targets", [])
        # A newer exact backup can already contain a prior unresolved setting.
        # Report that obligation even when the same path is in the active manifest.
        prior = _prior_revert_outcomes(
            adapter_name, list_preserved_harness_entries(manifest_dir=manifest_dir), []
        )
        pending = tuple(o for o in prior if o.status == "preserved")
        pending_keys = {_target_identity_key(o.target) for o in pending}
        preview_outcomes = tuple(
            RevertedTargetOutcome(
                target=Path(entry["target"]),
                status="preview",
                detail="would verify ownership and attempt to revert the latest TokenPak edits",
            )
            for entry in reversed(targets)
            if _target_identity_key(Path(entry["target"])) not in pending_keys
        )
        return RevertResult(
            adapter_name=adapter_name,
            dry_run=True,
            outcomes=preview_outcomes + pending,
            warnings=tuple(f"{o.target}: {o.detail}" for o in pending),
        )

    manifest_lock_dir = external_state_dir_for(manifest_path)

    with locked(manifest_path, state_dir=manifest_lock_dir, symlink_policy=SymlinkPolicy.REFUSE):
        # Validate preserved.json BEFORE touching any client files or ownership records so a
        # corrupt/symlinked preserved state fails closed without half-reverting a client file.
        prior_preserved_entries = list_preserved_harness_entries(manifest_dir=manifest_dir)
        manifest = _load_applied_manifest(
            manifest_path,
            expected_adapter_name=adapter_name,
            backup_root=backup_root,
        )
        targets = manifest.get("targets", [])
        prior = _prior_revert_outcomes(adapter_name, prior_preserved_entries, targets)
        warnings = [f"{o.target}: {o.detail}" for o in prior if o.status == "preserved"]
        stale_absent = [o.target for o in prior if o.status == "already_absent"]
        if not targets:
            if stale_absent:
                _update_preserved_targets(
                    adapter_name=adapter_name,
                    manifest_dir=manifest_dir,
                    remove=stale_absent,
                )
            return RevertResult(
                adapter_name=adapter_name,
                dry_run=False,
                outcomes=tuple(prior),
                warnings=tuple(warnings),
            )

        outcomes: list[RevertedTargetOutcome] = []
        incomplete_entries: list[dict[str, Any]] = []
        preserved_targets: list[Path] = []
        preserved_records_to_clear: list[OwnershipRecord] = []
        resolved_targets = stale_absent
        restore_while_preserved_keys: set[str] = set()

        for entry in reversed(targets):
            if not isinstance(entry, dict) or not isinstance(entry.get("target"), str):
                continue
            raw_target_path = Path(entry["target"])
            try:
                target_path = _assert_no_symlink_in_path(raw_target_path)
            except SymlinkRefusedError as exc:
                warn = f"{raw_target_path}: {exc}; retaining manifest"
                warnings.append(warn)
                incomplete_entries.append(entry)
                outcomes.append(
                    RevertedTargetOutcome(
                        target=raw_target_path,
                        status="failed",
                        detail=warn,
                    )
                )
                continue
            policy = SymlinkPolicy.REFUSE
            existed_before = entry["existed_before"] is True
            exact_restore_allowed = entry.get("exact_restore_allowed") is True
            restore_latest_while_preserved = entry.get("restore_latest_while_preserved") is True
            if restore_latest_while_preserved:
                restore_while_preserved_keys.add(_target_identity_key(target_path))
            can_restore_latest = exact_restore_allowed or restore_latest_while_preserved
            backup_raw = entry.get("backup_path")
            backup_path = Path(backup_raw) if isinstance(backup_raw, str) and backup_raw else None
            pre_sha256 = entry.get("pre_sha256")
            post_sha256 = entry.get("post_sha256")
            pending_post_sha256 = entry.get("pending_post_sha256")
            saved_mode = entry.get("file_mode") if type(entry.get("file_mode")) is int else None
            ops = entry.get("ops", [])
            pending_ops = entry.get("pending_ops")

            def _classify_ops(op_list: Any) -> tuple[bool, bool, bool]:
                if not isinstance(op_list, list) or not op_list:
                    return False, False, False
                kinds = {str(item.get("kind", "")) for item in op_list if isinstance(item, dict)}
                is_json = bool(kinds) and kinds <= {
                    EditOpKind.JSON_SET_PATH.value,
                    EditOpKind.JSON_DELETE_PATH.value,
                }
                is_text = kinds == {EditOpKind.TEXT_FILE.value}
                is_managed = kinds == {EditOpKind.MANAGED_SECTION.value}
                return is_json, is_text, is_managed

            has_valid_ops = any(_classify_ops(ops)) or any(_classify_ops(pending_ops))
            explicit_lock_dir = (
                _abs_path(ownership_state_dir) if ownership_state_dir is not None else None
            )

            with locked(
                target_path, state_dir=explicit_lock_dir, symlink_policy=policy
            ) as resolved:
                legacy_record_dir = external_state_dir_for(resolved)
                record_state_dir = (
                    explicit_lock_dir
                    if explicit_lock_dir is not None
                    else legacy_record_dir / adapter_name
                )
                record_path = record_state_dir / f"{resolved.name}.owned.json"
                adapter_exists, adapter_valid = _inspect_ownership_record(record_path)
                record_corrupt = adapter_exists and not adapter_valid
                record_existed_on_disk = adapter_valid
                legacy_found = False
                if ownership_state_dir is None:
                    legacy_path = legacy_record_dir / f"{resolved.name}.owned.json"
                    if legacy_path != record_path and (
                        legacy_path.exists() or _is_symlink_or_junction(legacy_path)
                    ):
                        legacy_found = True
                record = (
                    OwnershipRecord(resolved, state_dir=record_state_dir) if adapter_valid else None
                )

                def _clear_record_after_full_revert() -> None:
                    if record is not None:
                        record.owned.clear()
                        record.created.clear()
                        record.save()

                if not has_valid_ops:
                    warn = (
                        f"{target_path}: manifest entry has empty or invalid operations; "
                        "refusing to modify file and retaining manifest"
                    )
                    warnings.append(warn)
                    incomplete_entries.append(entry)
                    outcomes.append(
                        RevertedTargetOutcome(
                            target=target_path,
                            status="failed",
                            detail=warn,
                        )
                    )
                    continue

                if record_corrupt or legacy_found:
                    reason = (
                        "legacy ownership record found; refusing without automatic migration"
                        if legacy_found
                        else "ownership record is corrupt or unsafe"
                    )
                    warn = (
                        f"{target_path}: {reason}; refusing to modify file and retaining manifest"
                    )
                    warnings.append(warn)
                    incomplete_entries.append(entry)
                    outcomes.append(
                        RevertedTargetOutcome(
                            target=target_path,
                            status="failed",
                            detail=warn,
                        )
                    )
                    continue

                if (
                    record_existed_on_disk
                    and record is not None
                    and not _record_belongs_to_manifest_entry(record, entry)
                ):
                    warn = (
                        f"{target_path}: ownership record is unrelated to this manifest entry; "
                        "refusing to modify file or record and retaining manifest"
                    )
                    warnings.append(warn)
                    incomplete_entries.append(entry)
                    outcomes.append(
                        RevertedTargetOutcome(
                            target=target_path,
                            status="failed",
                            detail=warn,
                        )
                    )
                    continue

                if not resolved.exists():
                    if record_existed_on_disk:
                        _clear_record_after_full_revert()
                    resolved_targets.append(target_path)
                    outcomes.append(
                        RevertedTargetOutcome(
                            target=target_path,
                            status="already_absent",
                            detail="file no longer exists",
                        )
                    )
                    continue

                current_bytes = resolved.read_bytes()
                current_sha256 = _sha256_bytes(current_bytes)

                def _assert_revert_unchanged(_t: Path | None = None) -> None:
                    _assert_no_symlink_in_path(target_path)
                    if not resolved.is_file() or resolved.read_bytes() != current_bytes:
                        raise HarnessError(
                            f"{target_path} was modified concurrently during revert; "
                            "aborted without overwriting external edits"
                        )

                # Determine which exact digest (committed post_sha256, interrupted
                # pending_post_sha256, or first-apply pre_sha256 before client write) matches.
                matched_via: str | None = None
                active_ops: list[Any] = ops if isinstance(ops, list) else []
                if can_restore_latest:
                    if isinstance(post_sha256, str) and current_sha256 == post_sha256:
                        matched_via = "post"
                        active_ops = ops if isinstance(ops, list) else []
                    elif (
                        isinstance(pending_post_sha256, str)
                        and current_sha256 == pending_post_sha256
                        and isinstance(pending_ops, list)
                        and pending_ops
                    ):
                        matched_via = "pending"
                        active_ops = pending_ops
                    elif (
                        existed_before
                        and isinstance(pre_sha256, str)
                        and current_sha256 == pre_sha256
                    ):
                        # File already holds the exact pre-edit backup bytes (either an
                        # interrupted initial apply never wrote the file, a prior revert
                        # restored this target before an interruption / disk-full / record-
                        # clear failure, or the user restored exact pre-default bytes).
                        if record_existed_on_disk:
                            _clear_record_after_full_revert()
                        resolved_targets.append(target_path)
                        outcomes.append(
                            RevertedTargetOutcome(
                                target=target_path,
                                status="restored_exact",
                                detail="file already matches exact pre-default bytes; cleared checkpoint",
                            )
                        )
                        continue

                # Narrow fail-closed contract: if the file changed after `--default on`,
                # never merge with or modify later user edits — leave untouched and report.
                # A marked section with unchanged text is not a merge: no line of the user goes.
                remaining, sentence = _without_guidance(adapter_name, resolved, current_bytes)
                if matched_via is None and remaining is not None:
                    try:
                        if remaining != current_bytes:
                            atomic_write_bytes(
                                resolved,
                                remaining,
                                mode=stat.S_IMODE(resolved.stat().st_mode),
                                symlink_policy=policy,
                                before_replace=_assert_revert_unchanged,
                            )
                    except (HarnessError, OSError) as exc:
                        warn = f"{target_path}: section not removed ({exc}); retaining manifest"
                        warnings.append(warn)
                        incomplete_entries.append(entry)
                        outcomes.append(RevertedTargetOutcome(target_path, "failed", warn))
                        continue
                    if not sentence:
                        if record_existed_on_disk:
                            _clear_record_after_full_revert()
                        resolved_targets.append(target_path)
                        detail = "the TokenPak section is gone; your later changes stay"
                        outcomes.append(
                            RevertedTargetOutcome(target_path, "section_removed", detail)
                        )
                        continue
                if matched_via is None:
                    preserved = _preserved_outcome(adapter_name, target_path)
                    warnings.append(f"{target_path}: {preserved.detail}")
                    if record_existed_on_disk and record is not None:
                        preserved_records_to_clear.append(record)
                    preserved_targets.append(target_path)
                    outcomes.append(preserved)
                    continue

                is_json_target, is_text_target, is_managed_target = _classify_ops(active_ops)
                if not (is_json_target or is_text_target or is_managed_target):
                    warn = (
                        f"{target_path}: matched manifest operations are empty or invalid; "
                        "refusing to modify file and retaining manifest"
                    )
                    warnings.append(warn)
                    incomplete_entries.append(entry)
                    outcomes.append(
                        RevertedTargetOutcome(
                            target=target_path,
                            status="failed",
                            detail=warn,
                        )
                    )
                    continue

                tracked_keys = _tracked_ownership_keys(active_ops)
                # Exact digest matches TokenPak's write: verify live content digests
                # against OwnershipRecord (and against every active_ops entry on both
                # committed and interrupted pending recovery) strictly before exact
                # restore or removal.
                ownership_unverified = False
                if matched_via == "pending":
                    prior_tracked_keys = (
                        _tracked_ownership_keys(ops) if isinstance(ops, list) else set()
                    )
                    prior_record_verified_for_pending = (
                        record_existed_on_disk
                        and record is not None
                        and isinstance(ops, list)
                        and bool(ops)
                        and _record_matches_ops(record, ops, existed_before=existed_before)
                        and (
                            existed_before
                            or (
                                "file" in record.created
                                and _is_valid_digest(record.shapes.get("file"))
                            )
                        )
                    )
                    prior_delete_only_verified_for_pending = (
                        existed_before
                        and not prior_tracked_keys
                        and not record_existed_on_disk
                        and not record_corrupt
                        and not legacy_found
                        and isinstance(ops, list)
                        and bool(ops)
                        and all(
                            isinstance(o, dict)
                            and o.get("kind") == EditOpKind.JSON_DELETE_PATH.value
                            and o.get("value_sha256") is None
                            for o in ops
                        )
                    )
                    first_apply_interrupted_before_record = (
                        post_sha256 is None
                        and ops == []
                        and not record_existed_on_disk
                        and not record_corrupt
                        and not legacy_found
                    )
                    pending_record_verified = (
                        record_existed_on_disk
                        and record is not None
                        and _record_matches_ops(record, active_ops, existed_before=existed_before)
                        and (
                            existed_before
                            or (
                                "file" in record.created
                                and _is_valid_digest(record.shapes.get("file"))
                            )
                        )
                    )
                    pending_delete_only_post_save = (
                        existed_before
                        and not tracked_keys
                        and not record_existed_on_disk
                        and not record_corrupt
                        and not legacy_found
                        and is_json_target
                        and all(
                            isinstance(o, dict)
                            and o.get("kind") == EditOpKind.JSON_DELETE_PATH.value
                            and o.get("value_sha256") is None
                            for o in active_ops
                        )
                    )
                    if not (
                        prior_record_verified_for_pending
                        or prior_delete_only_verified_for_pending
                        or first_apply_interrupted_before_record
                        or pending_record_verified
                        or pending_delete_only_post_save
                    ):
                        ownership_unverified = True
                    elif is_json_target:
                        # Even during interrupted-apply recovery, EVERY active pending op MUST
                        # verify against live content (value-writing ops carry a matching 64-hex
                        # value_sha256; JSON_DELETE_PATH ops verify absence and no bogus digest).
                        try:
                            live_data = parse_json_object_bytes(
                                current_bytes, resolved, reject_unencodable=True
                            )
                        except ValueError:
                            ownership_unverified = True
                        else:
                            for op_item in active_ops:
                                if not isinstance(op_item, dict):
                                    ownership_unverified = True
                                    break
                                op_kind = op_item.get("kind")
                                if op_kind == EditOpKind.JSON_SET_PATH.value:
                                    exp_sha = op_item.get("value_sha256")
                                    jpath = tuple(op_item.get("json_path", ()))
                                    key = _json_ownership_key(jpath)
                                    present, live_val = _json_get_nested(live_data, jpath)
                                    if (
                                        not isinstance(exp_sha, str)
                                        or not _is_valid_digest(exp_sha)
                                        or not present
                                        or value_digest(live_val) != exp_sha
                                        or (
                                            pending_record_verified
                                            and (record is None or not record.owns(key, live_val))
                                        )
                                    ):
                                        ownership_unverified = True
                                        break
                                elif op_kind == EditOpKind.JSON_DELETE_PATH.value:
                                    jpath = tuple(op_item.get("json_path", ()))
                                    present, _ = _json_get_nested(live_data, jpath)
                                    if op_item.get("value_sha256") is not None or present:
                                        ownership_unverified = True
                                        break
                                else:
                                    ownership_unverified = True
                                    break
                            if (
                                not ownership_unverified
                                and pending_record_verified
                                and not existed_before
                            ):
                                if record is None or "file" not in record.created:
                                    ownership_unverified = True
                                else:
                                    record.trust_created(True, live_data)
                                    if "file" not in record.created:
                                        ownership_unverified = True
                    else:  # is_text_target or is_managed_target
                        own_key = "managed_section" if is_managed_target else "file"
                        try:
                            live_text = current_bytes.decode("utf-8")
                        except UnicodeDecodeError:
                            ownership_unverified = True
                        else:
                            live_sha = value_digest(live_text)
                            for op_item in active_ops:
                                if not isinstance(op_item, dict):
                                    ownership_unverified = True
                                    break
                                exp_sha = op_item.get("value_sha256")
                                if (
                                    not isinstance(exp_sha, str)
                                    or not _is_valid_digest(exp_sha)
                                    or live_sha != exp_sha
                                ):
                                    ownership_unverified = True
                                    break
                            if (
                                not ownership_unverified
                                and pending_record_verified
                                and (record is None or not record.owns(own_key, live_text))
                            ):
                                ownership_unverified = True
                            elif (
                                not ownership_unverified
                                and pending_record_verified
                                and not existed_before
                            ):
                                if record is None or "file" not in record.created:
                                    ownership_unverified = True
                                else:
                                    record.trust_created(True, live_text)
                                    if "file" not in record.created:
                                        ownership_unverified = True
                elif tracked_keys or not existed_before:
                    if not record_existed_on_disk or record is None:
                        ownership_unverified = True
                    elif is_json_target:
                        try:
                            live_data = parse_json_object_bytes(
                                current_bytes, resolved, reject_unencodable=True
                            )
                        except ValueError:
                            ownership_unverified = True
                        else:
                            for op_item in active_ops:
                                if not isinstance(op_item, dict):
                                    ownership_unverified = True
                                    break
                                op_kind = op_item.get("kind")
                                if op_kind == EditOpKind.JSON_SET_PATH.value:
                                    exp_sha = op_item.get("value_sha256")
                                    jpath = tuple(op_item.get("json_path", ()))
                                    key = _json_ownership_key(jpath)
                                    present, live_val = _json_get_nested(live_data, jpath)
                                    if (
                                        not isinstance(exp_sha, str)
                                        or not _is_valid_digest(exp_sha)
                                        or not present
                                        or value_digest(live_val) != exp_sha
                                        or not record.owns(key, live_val)
                                    ):
                                        ownership_unverified = True
                                        break
                                elif op_kind == EditOpKind.JSON_DELETE_PATH.value:
                                    jpath = tuple(op_item.get("json_path", ()))
                                    present, _ = _json_get_nested(live_data, jpath)
                                    if op_item.get("value_sha256") is not None or present:
                                        ownership_unverified = True
                                        break
                                else:
                                    ownership_unverified = True
                                    break
                            if not ownership_unverified and not existed_before:
                                if "file" not in record.created:
                                    ownership_unverified = True
                                else:
                                    record.trust_created(True, live_data)
                                    if "file" not in record.created:
                                        ownership_unverified = True
                    else:  # is_text_target or is_managed_target
                        own_key = "managed_section" if is_managed_target else "file"
                        try:
                            live_text = current_bytes.decode("utf-8")
                        except UnicodeDecodeError:
                            ownership_unverified = True
                        else:
                            live_sha = value_digest(live_text)
                            for op_item in active_ops:
                                if not isinstance(op_item, dict):
                                    ownership_unverified = True
                                    break
                                exp_sha = op_item.get("value_sha256")
                                if (
                                    not isinstance(exp_sha, str)
                                    or not _is_valid_digest(exp_sha)
                                    or live_sha != exp_sha
                                ):
                                    ownership_unverified = True
                                    break
                            if not ownership_unverified and not record.owns(own_key, live_text):
                                ownership_unverified = True
                            elif not ownership_unverified and not existed_before:
                                if "file" not in record.created:
                                    ownership_unverified = True
                                else:
                                    record.trust_created(True, live_text)
                                    if "file" not in record.created:
                                        ownership_unverified = True
                else:
                    # Pre-existing file with no remaining tracked ownership keys
                    # (delete-only JSON manifest): verify every active delete op
                    # independently against live JSON content.
                    if not is_json_target:
                        ownership_unverified = True
                    else:
                        try:
                            live_data = parse_json_object_bytes(
                                current_bytes, resolved, reject_unencodable=True
                            )
                        except ValueError:
                            ownership_unverified = True
                        else:
                            for op_item in active_ops:
                                if (
                                    not isinstance(op_item, dict)
                                    or op_item.get("kind") != EditOpKind.JSON_DELETE_PATH.value
                                ):
                                    ownership_unverified = True
                                    break
                                jpath = tuple(op_item.get("json_path", ()))
                                present, _ = _json_get_nested(live_data, jpath)
                                if op_item.get("value_sha256") is not None or present:
                                    ownership_unverified = True
                                    break
                if ownership_unverified:
                    warn = (
                        f"{target_path}: ownership record is missing or does not verify "
                        "live content digests; refusing to restore/delete and retaining manifest"
                    )
                    warnings.append(warn)
                    incomplete_entries.append(entry)
                    outcomes.append(
                        RevertedTargetOutcome(
                            target=target_path,
                            status="failed",
                            detail=warn,
                        )
                    )
                    continue

                if not existed_before:
                    try:
                        _assert_revert_unchanged()
                        resolved.unlink()
                    except (HarnessError, OSError) as exc:
                        warn = f"{target_path}: could not safely delete created file ({exc}); retaining manifest"
                        warnings.append(warn)
                        incomplete_entries.append(entry)
                        outcomes.append(
                            RevertedTargetOutcome(
                                target=target_path,
                                status="failed",
                                detail=warn,
                            )
                        )
                        continue
                    _clear_record_after_full_revert()
                    resolved_targets.append(target_path)
                    outcomes.append(
                        RevertedTargetOutcome(
                            target=target_path,
                            status="deleted",
                            detail=f"deleted {target_path}",
                        )
                    )
                    continue

                backup_safe = False
                if (
                    backup_path is not None
                    and not _is_symlink_or_junction(backup_path)
                    and _path_is_within(backup_path, backup_root)
                ):
                    try:
                        bstat = os.lstat(backup_path)
                        is_reg = stat.S_ISREG(bstat.st_mode)
                        mode_ok = _is_windows() or (stat.S_IMODE(bstat.st_mode) & 0o077) == 0
                        backup_safe = is_reg and mode_ok
                    except OSError:
                        backup_safe = False
                if not backup_safe or backup_path is None:
                    warn = (
                        f"{target_path}: pre-edit backup is missing, unsafe, or not owner-only; "
                        "left file intact and retaining manifest"
                    )
                    warnings.append(warn)
                    incomplete_entries.append(entry)
                    outcomes.append(
                        RevertedTargetOutcome(
                            target=target_path,
                            status="failed",
                            detail=warn,
                        )
                    )
                    continue

                backup_bytes = backup_path.read_bytes()
                if not isinstance(pre_sha256, str) or _sha256_bytes(backup_bytes) != pre_sha256:
                    warn = (
                        f"{target_path}: backup {backup_path.name} digest mismatch; "
                        "left file intact and retaining manifest"
                    )
                    warnings.append(warn)
                    incomplete_entries.append(entry)
                    outcomes.append(
                        RevertedTargetOutcome(
                            target=target_path,
                            status="failed",
                            detail=warn,
                        )
                    )
                    continue

                try:
                    _assert_revert_unchanged()
                    atomic_write_bytes(
                        resolved,
                        backup_bytes,
                        mode=saved_mode,
                        symlink_policy=policy,
                        before_replace=_assert_revert_unchanged,
                    )
                except (HarnessError, OSError) as exc:
                    warn = (
                        f"{target_path}: exact backup restore aborted ({exc}); retaining manifest"
                    )
                    warnings.append(warn)
                    incomplete_entries.append(entry)
                    outcomes.append(
                        RevertedTargetOutcome(
                            target=target_path,
                            status="failed",
                            detail=warn,
                        )
                    )
                    continue
                _clear_record_after_full_revert()
                resolved_targets.append(target_path)
                outcomes.append(
                    RevertedTargetOutcome(
                        target=target_path,
                        status="restored_exact",
                        detail=f"restored exact pre-default bytes from {backup_path.name}",
                    )
                )

        # An exact restoration only covers the most recent opt-in. Its backup
        # may still contain an unresolved setting from an earlier cycle.
        prior_keys = {
            _target_identity_key(Path(raw))
            for name, raw in prior_preserved_entries
            if name == adapter_name
        }
        preserved_restore_keys = prior_keys | restore_while_preserved_keys
        for index, outcome in enumerate(outcomes):
            target_id = _target_identity_key(outcome.target)
            if (
                outcome.status in {"restored_exact", "section_removed"}
                and target_id in preserved_restore_keys
                and not _guidance_is_gone(adapter_name, outcome.target)
            ):
                retained = _preserved_outcome(adapter_name, outcome.target, latest_restored=True)
                outcomes[index] = retained
                warnings.append(f"{retained.target}: {retained.detail}")
                if target_id not in prior_keys:
                    preserved_targets.append(outcome.target)
        outcomes.extend(prior)

        # Crash-safe ordering:
        # 1. Persist newly preserved targets BEFORE removing/modifying the manifest or
        #    clearing their ownership records so an I/O failure never loses protection.
        #    If another target in this manifest was already restored/deleted on disk before
        #    preserved.json failed, prune ONLY those already-resolved targets from the
        #    retained manifest so a retry never misclassifies them as preserved.
        if preserved_targets:
            try:
                _update_preserved_targets(
                    adapter_name=adapter_name,
                    manifest_dir=manifest_dir,
                    add=preserved_targets,
                )
            except Exception:
                if resolved_targets:
                    resolved_keys = {_target_identity_key(p) for p in resolved_targets}
                    remaining_targets = [
                        e
                        for e in targets
                        if not (
                            isinstance(e, dict)
                            and isinstance(e.get("target"), str)
                            and _target_identity_key(Path(e["target"])) in resolved_keys
                        )
                    ]
                    with contextlib.suppress(Exception):
                        if remaining_targets:
                            write_json_object(
                                manifest_path,
                                {
                                    "version": _MANIFEST_VERSION,
                                    "adapter_name": adapter_name,
                                    "applied_at": manifest.get("applied_at") or _now_iso(),
                                    "targets": remaining_targets,
                                },
                                mode=0o600,
                            )
                raise
            for rec_to_clear in preserved_records_to_clear:
                rec_to_clear.owned.clear()
                rec_to_clear.created.clear()
                rec_to_clear.shapes.clear()
                rec_to_clear.save()

        # 2. Update or remove the manifest.
        if incomplete_entries:
            write_json_object(
                manifest_path,
                {
                    "version": _MANIFEST_VERSION,
                    "adapter_name": adapter_name,
                    "applied_at": manifest.get("applied_at") or _now_iso(),
                    "targets": list(reversed(incomplete_entries)),
                },
                mode=0o600,
            )
        else:
            with contextlib.suppress(FileNotFoundError):
                manifest_path.unlink()

        # 3. Clear only absent targets AFTER the manifest update succeeds.
        absent = [
            o.target
            for o in outcomes
            if o.status in {"already_absent", "deleted"}
            or (
                o.status in {"restored_exact", "section_removed"}
                and _guidance_is_gone(adapter_name, o.target)
            )
        ]
        if absent:
            _update_preserved_targets(
                adapter_name=adapter_name,
                manifest_dir=manifest_dir,
                remove=absent,
            )

        return RevertResult(
            adapter_name=adapter_name,
            dry_run=False,
            outcomes=tuple(outcomes),
            warnings=tuple(warnings),
        )


def revert_edit_plan(
    plan: EditPlan,
    *,
    ownership_state_dir: Path | None = None,
    manifest_dir: Path | None = None,
    dry_run: bool = False,
) -> RevertResult:
    """Revert the recorded state for *plan*'s adapter."""
    return revert_adapter_state(
        plan.adapter_name,
        ownership_state_dir=ownership_state_dir,
        manifest_dir=manifest_dir,
        dry_run=dry_run,
    )


# ---------------------------------------------------------------------------
# One-time trust store & lazy entry-point registry
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class TrustRecord:
    """One approved external harness adapter entry."""

    name: str
    distribution: str
    entry_point_value: str
    approved_at: str


class HarnessTrustStore:
    """Persists one-time user approvals for external ``tokenpak.harnesses`` packages."""

    def __init__(self, path: Path | None = None) -> None:
        self.path = path if path is not None else _harness_state_root() / "trust.json"

    def _read_all(self) -> dict[str, TrustRecord]:
        if not self.path.is_file():
            return {}
        try:
            raw = read_json_object(self.path, reject_unencodable=True)
        except (OSError, ValueError):
            return {}
        if type(raw.get("version")) is not int or raw.get("version") != _TRUST_VERSION:
            return {}
        entries = raw.get("trusted", {})
        if not isinstance(entries, dict):
            return {}
        result: dict[str, TrustRecord] = {}
        for name, item in entries.items():
            if not isinstance(name, str) or not isinstance(item, dict):
                continue
            dist = item.get("distribution")
            ep_val = item.get("entry_point_value")
            approved_at = item.get("approved_at", "")
            if isinstance(dist, str) and isinstance(ep_val, str) and isinstance(approved_at, str):
                result[name] = TrustRecord(
                    name=name,
                    distribution=dist,
                    entry_point_value=ep_val,
                    approved_at=approved_at,
                )
        return result

    def _write_all(self, records: Mapping[str, TrustRecord]) -> None:
        payload = {
            "version": _TRUST_VERSION,
            "trusted": {
                name: {
                    "distribution": rec.distribution,
                    "entry_point_value": rec.entry_point_value,
                    "approved_at": rec.approved_at,
                }
                for name, rec in sorted(records.items())
            },
        }
        write_json_object(self.path, payload, mode=0o600)

    def is_trusted(self, name: str, *, distribution: str, entry_point_value: str) -> bool:
        """True iff *name* is approved for the exact *distribution* and *entry_point_value*."""
        record = self._read_all().get(name)
        if record is None:
            return False
        return record.distribution == distribution and record.entry_point_value == entry_point_value

    def approve(self, name: str, *, distribution: str, entry_point_value: str) -> TrustRecord:
        """Record one-time trust approval for an external harness entry point."""
        validate_harness_name(name)
        state_dir = external_state_dir_for(self.path)
        with locked(self.path, state_dir=state_dir):
            records = self._read_all()
            record = TrustRecord(
                name=name,
                distribution=distribution,
                entry_point_value=entry_point_value,
                approved_at=_now_iso(),
            )
            records[name] = record
            self._write_all(records)
            return record

    def revoke(self, name: str) -> bool:
        """Revoke trust for *name*. Returns True if an entry existed."""
        state_dir = external_state_dir_for(self.path)
        with locked(self.path, state_dir=state_dir):
            records = self._read_all()
            if name not in records:
                return False
            del records[name]
            self._write_all(records)
            return True

    def list_trusted(self) -> tuple[TrustRecord, ...]:
        """Return all persisted external harness trust records."""
        return tuple(self._read_all().values())


@dataclass(frozen=True)
class HarnessEntry:
    """Metadata view of a registered built-in or discovered external harness."""

    name: str
    source: HarnessSource
    distribution: str
    entry_point_value: str | None
    trusted: bool
    loaded: bool
    adapter: HarnessAdapter | None = None
    load_error: str | None = None


def _validate_adapter_object(adapter: Any, *, expected_name: str | None = None) -> HarnessAdapter:
    """Validate API version, protocol shape, name, and no-proxy inspect invariant."""
    if not hasattr(adapter, "api_version"):
        raise IncompatibleHarnessVersionError(
            "Harness adapter is missing required integer attribute 'api_version'"
        )
    version = getattr(adapter, "api_version")
    if type(version) is not int:
        raise IncompatibleHarnessVersionError(
            f"Harness adapter declares non-integer api_version {version!r}; "
            "adapter author must set an integer api_version"
        )
    if version > HARNESS_API_VERSION:
        raise IncompatibleHarnessVersionError(
            f"Harness adapter requires harness API v{version}, but this TokenPak supports "
            f"up to v{HARNESS_API_VERSION}; run `tokenpak update` to upgrade"
        )
    if version < 1:
        raise IncompatibleHarnessVersionError(
            f"Harness adapter declares unsupported api_version {version}; must be >= 1"
        )
    if not isinstance(adapter, HarnessAdapter):
        raise HarnessError(f"Object {adapter!r} does not satisfy the HarnessAdapter protocol")
    validate_harness_name(adapter.name)
    if expected_name is not None and adapter.name != expected_name:
        raise HarnessError(
            f"Harness adapter name mismatch: entry point {expected_name!r} loaded "
            f"adapter named {adapter.name!r}"
        )
    if not isinstance(adapter.profile, ClientProfile):
        raise HarnessError(f"Harness adapter {adapter.name!r} profile must be a ClientProfile")
    if adapter.profile.proxy_required_for_inspect:
        raise HarnessError(
            f"Harness adapter {adapter.name!r} violates inspect contract: "
            "inspect/doctor must work without a running proxy"
        )
    return adapter


class HarnessRegistry:
    """Registry of built-in and lazily discovered external :class:`HarnessAdapter` plugins."""

    def __init__(
        self,
        *,
        trust_store: HarnessTrustStore | None = None,
        entry_points_fn: Callable[..., Iterable[Any]] | None = None,
        env: Mapping[str, str] | None = None,
    ) -> None:
        self._builtins: dict[str, HarnessAdapter] = {}
        self._external_eps: dict[str, tuple[Any, str]] = {}
        self._external_loaded: dict[str, HarnessAdapter] = {}
        self._shadowed_builtins: list[tuple[str, str]] = []
        self._discovered = False
        self._trust_store = trust_store if trust_store is not None else HarnessTrustStore()
        self._entry_points_fn = entry_points_fn
        self._env = env

    @property
    def trust_store(self) -> HarnessTrustStore:
        """Trust store governing external harness approvals."""
        return self._trust_store

    @property
    def shadowed_builtins(self) -> tuple[tuple[str, str], ...]:
        """External ``(name, distribution)`` entries skipped because they match built-ins."""
        return tuple(self._shadowed_builtins)

    def register_builtin(self, adapter: HarnessAdapter) -> None:
        """Register a built-in harness adapter."""
        validated = _validate_adapter_object(adapter)
        self._builtins[validated.name] = validated

    def unregister_builtin(self, name: str) -> None:
        """Remove a built-in harness registration (primarily for tests)."""
        self._builtins.pop(name, None)

    def discover_external(self, *, force: bool = False) -> int:
        """Lazily scan ``tokenpak.harnesses`` entry points without importing them.

        Respects ``TOKENPAK_ENABLE_PLUGINS=0`` and refuses any entry point whose
        name collides with a built-in harness name.
        """
        if self._discovered and not force:
            return len(self._external_eps)

        self._external_eps.clear()
        self._external_loaded.clear()
        self._shadowed_builtins.clear()
        self._discovered = True

        if not external_harnesses_enabled(self._env):
            return 0

        ep_fn = (
            self._entry_points_fn
            if self._entry_points_fn is not None
            else importlib_metadata.entry_points
        )
        raw_eps = ep_fn(group=HARNESS_ENTRY_POINT_GROUP)
        reserved = BUILTIN_HARNESS_NAMES | set(self._builtins.keys())

        for ep in raw_eps:
            ep_name = getattr(ep, "name", "")
            dist = getattr(ep, "dist", None)
            dist_name = getattr(dist, "name", None) or "<unknown>"
            try:
                normalized = validate_harness_name(str(ep_name).strip().lower())
            except ValueError:
                continue
            if normalized in reserved:
                self._shadowed_builtins.append((normalized, str(dist_name)))
                continue
            if normalized not in self._external_eps:
                self._external_eps[normalized] = (ep, str(dist_name))

        return len(self._external_eps)

    def approve_external(self, name: str) -> TrustRecord:
        """Approve a discovered external harness in the trust store."""
        self.discover_external()
        if name not in self._external_eps:
            raise HarnessNotFoundError(f"No external harness discovered under name {name!r}")
        ep, dist_name = self._external_eps[name]
        return self._trust_store.approve(
            name,
            distribution=dist_name,
            entry_point_value=str(getattr(ep, "value", "")),
        )

    def load(self, name: str, *, allow_untrusted: bool = False) -> HarnessAdapter:
        """Return the built-in or trusted external adapter named *name*.

        External adapters are imported strictly on demand and only after trust
        verification (unless *allow_untrusted* is explicitly set by caller).
        """
        if name in self._builtins:
            return self._builtins[name]

        if not external_harnesses_enabled(self._env):
            raise ExternalHarnessesDisabledError(
                f"External harness {name!r} cannot be loaded because "
                f"{DISABLE_PLUGINS_ENV} disables plugins"
            )

        self.discover_external()
        if name not in self._external_eps:
            raise HarnessNotFoundError(f"Unknown harness adapter: {name!r}")

        ep, dist_name = self._external_eps[name]
        ep_value = str(getattr(ep, "value", ""))
        if not allow_untrusted and not self._trust_store.is_trusted(
            name,
            distribution=dist_name,
            entry_point_value=ep_value,
        ):
            raise UntrustedHarnessError(
                f"External harness {name!r} from package {dist_name!r} ({ep_value}) "
                "is not trusted yet; approve it once before loading"
            )

        cache_key = f"{name}\x00{dist_name}\x00{ep_value}"
        if cache_key in self._external_loaded:
            return self._external_loaded[cache_key]

        loaded = ep.load()
        candidate = (
            loaded() if callable(loaded) and not isinstance(loaded, HarnessAdapter) else loaded
        )
        adapter = _validate_adapter_object(candidate, expected_name=name)
        self._external_loaded[cache_key] = adapter
        return adapter

    def list_entries(self, *, discover: bool = True) -> tuple[HarnessEntry, ...]:
        """List built-in and discovered external harnesses without importing untrusted ones."""
        if discover:
            self.discover_external()

        entries: list[HarnessEntry] = []
        for name in sorted(self._builtins):
            adapter = self._builtins[name]
            entries.append(
                HarnessEntry(
                    name=name,
                    source=HarnessSource.BUILTIN,
                    distribution="tokenpak",
                    entry_point_value=None,
                    trusted=True,
                    loaded=True,
                    adapter=adapter,
                )
            )

        if external_harnesses_enabled(self._env):
            for name in sorted(self._external_eps):
                ep, dist_name = self._external_eps[name]
                ep_value = str(getattr(ep, "value", ""))
                cache_key = f"{name}\x00{dist_name}\x00{ep_value}"
                trusted = self._trust_store.is_trusted(
                    name,
                    distribution=dist_name,
                    entry_point_value=ep_value,
                )
                if not trusted:
                    self._external_loaded.pop(cache_key, None)
                    loaded_adapter = None
                else:
                    loaded_adapter = self._external_loaded.get(cache_key)
                entries.append(
                    HarnessEntry(
                        name=name,
                        source=HarnessSource.EXTERNAL,
                        distribution=dist_name,
                        entry_point_value=ep_value,
                        trusted=trusted,
                        loaded=loaded_adapter is not None,
                        adapter=loaded_adapter,
                    )
                )
        return tuple(entries)

    def inspect_all(self) -> tuple[InspectReport, ...]:
        """Run read-only :meth:`HarnessAdapter.inspect` across all trusted harnesses."""
        reports: list[InspectReport] = []
        for entry in self.list_entries(discover=True):
            if not entry.trusted:
                continue
            adapter = entry.adapter if entry.adapter is not None else self.load(entry.name)
            reports.append(adapter.inspect())
        return tuple(reports)


# The public harness adapter SPI is exported solely from ``tokenpak.harnesses``.
# Keep ``tokenpak.core.harness`` out of the frozen public API snapshot so
# internal helpers and guard-rail constants are not double-frozen.
__all__: list[str] = []
