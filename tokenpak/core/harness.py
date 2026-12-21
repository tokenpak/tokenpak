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
import os
import re
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from importlib import metadata as importlib_metadata
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any, Protocol, runtime_checkable

from tokenpak.core.atomic_config_io import (
    SymlinkPolicy,
    atomic_write_bytes,
    atomic_write_text,
    create_owner_backup,
    external_state_dir_for,
    locked,
    read_json_object,
    remove_or_empty,
    write_json_object,
)
from tokenpak.core.config_ownership import OwnershipRecord, OwnershipStatus
from tokenpak.core.managed_sections import (
    DEFAULT_MARKER_NAME,
    is_blank,
    managed_section_state,
    merge_managed_section,
    remove_managed_sections,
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


def detect_shared_clients(target: Path) -> tuple[str, ...]:
    """Identify cross-client shared paths that require separate explicit consent."""
    parts = [part.lower() for part in target.expanduser().parts]
    for index in range(len(parts) - 1):
        if parts[index] == ".agents" and parts[index + 1] == "skills":
            return ("codex", "claude-code", "antigravity")
        if parts[index] == ".gemini" and parts[index + 1] == "gemini.md":
            return ("gemini", "antigravity")
    return ()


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
    """Input to :meth:`HarnessAdapter.launch_plan` for one wrapped invocation."""

    proxy_url: str
    launch_id: str
    cwd: Path | None = None
    user_argv: tuple[str, ...] = ()
    user_env: Mapping[str, str] = field(default_factory=dict)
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
        return any(op.touches_permission_tier for op in self.operations)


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


@dataclass(frozen=True)
class RevertedTargetOutcome:
    """Outcome for one target handled during :func:`revert_adapter_state`."""

    target: Path
    status: str  # "restored_exact" | "deleted" | "surgical_reverted" | "preserved" | "already_absent" | "preview"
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


def _manifest_path_for(adapter_name: str, *, manifest_dir: Path | None = None) -> Path:
    root = manifest_dir if manifest_dir is not None else _harness_state_root() / "applied"
    return root / f"{adapter_name}.json"


def _backup_dir_for(target: Path, *, manifest_dir: Path | None = None) -> Path:
    base = (
        manifest_dir.parent / "backups"
        if manifest_dir is not None
        else _harness_state_root() / "backups"
    )
    parent_key = str(target.parent.resolve(strict=False))
    bucket = hashlib.sha256(parent_key.encode("utf-8", "surrogatepass")).hexdigest()[:16]
    return base / bucket


def _load_applied_manifest(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        parsed = read_json_object(path)
    except ValueError:
        return {}
    if type(parsed.get("version")) is not int or parsed.get("version") != _MANIFEST_VERSION:
        return {}
    return parsed


def _json_get_nested(data: dict[str, Any], path: tuple[str, ...]) -> tuple[bool, Any]:
    current: Any = data
    for key in path:
        if not isinstance(current, dict) or key not in current:
            return False, None
        current = current[key]
    return True, current


def _json_set_nested(
    data: dict[str, Any],
    path: tuple[str, ...],
    value: Any,
) -> list[str]:
    """Set nested JSON path, returning container paths newly created along the way."""
    if not path:
        raise EditPlanViolationError("JSON edit op requires a non-empty json_path")
    created_containers: list[str] = []
    current: dict[str, Any] = data
    for index, key in enumerate(path[:-1]):
        existing = current.get(key)
        if existing is None:
            next_obj: dict[str, Any] = {}
            current[key] = next_obj
            created_containers.append("/".join(path[: index + 1]))
            current = next_obj
        elif isinstance(existing, dict):
            current = existing
        else:
            raise EditPlanViolationError(
                f"Cannot traverse non-object JSON segment {'/'.join(path[: index + 1])!r}"
            )
    current[path[-1]] = value
    return created_containers


def _json_delete_nested(
    data: dict[str, Any],
    path: tuple[str, ...],
    *,
    created_containers: set[str],
) -> bool:
    """Delete nested leaf key and prune empty containers only if TokenPak created them."""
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
        container_name = "/".join(path[: depth + 1])
        if container_name in created_containers and parent_dict.get(key) == {}:
            del parent_dict[key]
            created_containers.discard(container_name)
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
        if op.kind in (EditOpKind.JSON_SET_PATH, EditOpKind.JSON_DELETE_PATH) and not op.json_path:
            raise EditPlanViolationError(
                f"EditOp {op.kind.value} for {op.target} requires a non-empty json_path"
            )


def _group_ops_by_target(operations: tuple[EditOp, ...]) -> list[tuple[Path, list[EditOp]]]:
    grouped: dict[Path, list[EditOp]] = {}
    order: list[Path] = []
    for op in operations:
        key = op.target.expanduser()
        if key not in grouped:
            grouped[key] = []
            order.append(key)
        grouped[key].append(op)
    return [(target, grouped[target]) for target in order]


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

    if dry_run:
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
        )

    manifest_path = _manifest_path_for(plan.adapter_name, manifest_dir=manifest_dir)
    existing_manifest = _load_applied_manifest(manifest_path)
    existing_entries_by_target: dict[str, dict[str, Any]] = {
        str(entry["target"]): entry
        for entry in existing_manifest.get("targets", [])
        if isinstance(entry, dict) and isinstance(entry.get("target"), str)
    }
    updated_entries: dict[str, dict[str, Any]] = dict(existing_entries_by_target)

    for target_path, ops in _group_ops_by_target(plan.operations):
        policy = (
            SymlinkPolicy.REFUSE
            if any(op.symlink_policy is SymlinkPolicy.REFUSE for op in ops)
            else SymlinkPolicy.PRESERVE_WRITE_TARGET
        )
        lock_state_dir = (
            ownership_state_dir
            if ownership_state_dir is not None
            else external_state_dir_for(target_path)
        )
        with locked(target_path, state_dir=lock_state_dir, symlink_policy=policy) as resolved:
            prior_entry = existing_entries_by_target.get(str(target_path))
            existed_before = (
                bool(prior_entry["existed_before"])
                if prior_entry is not None
                else resolved.exists()
            )
            pre_bytes = resolved.read_bytes() if resolved.is_file() else b""
            pre_sha256 = (
                str(prior_entry["pre_sha256"])
                if prior_entry is not None and prior_entry.get("pre_sha256") is not None
                else (_sha256_bytes(pre_bytes) if resolved.is_file() else None)
            )
            backup_path_str: str | None = (
                str(prior_entry["backup_path"])
                if prior_entry is not None and prior_entry.get("backup_path")
                else None
            )
            backup_path: Path | None = Path(backup_path_str) if backup_path_str else None
            record = OwnershipRecord(resolved, state_dir=lock_state_dir)

            def _ensure_backup() -> Path | None:
                nonlocal backup_path
                if backup_path is None and existed_before and resolved.is_file():
                    bdir = _backup_dir_for(resolved, manifest_dir=manifest_dir)
                    backup_path = create_owner_backup(
                        resolved,
                        backup_dir=bdir,
                        symlink_policy=policy,
                    )
                return backup_path

            target_changed = False
            recorded_ops: list[dict[str, Any]] = (
                list(prior_entry.get("ops", []))
                if prior_entry is not None and isinstance(prior_entry.get("ops"), list)
                else []
            )

            kinds = {op.kind for op in ops}
            is_json_batch = kinds <= {EditOpKind.JSON_SET_PATH, EditOpKind.JSON_DELETE_PATH}

            if is_json_batch:
                data = read_json_object(resolved)
                if not existed_before and not resolved.exists():
                    record.created.add("file")
                else:
                    record.trust_created(resolved.exists(), data)
                json_mutated = False
                for op in ops:
                    key = "/".join(op.json_path)
                    present, current_val = _json_get_nested(data, op.json_path)
                    if op.kind is EditOpKind.JSON_SET_PATH:
                        if present and current_val == op.value:
                            record.remember(key, op.value)
                            recorded_ops.append(
                                {"kind": op.kind.value, "json_path": list(op.json_path)}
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
                        _ensure_backup()
                        created_containers = _json_set_nested(data, op.json_path, op.value)
                        record.created.update(created_containers)
                        record.remember(key, op.value)
                        recorded_ops.append(
                            {"kind": op.kind.value, "json_path": list(op.json_path)}
                        )
                        json_mutated = True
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
                        _ensure_backup()
                        _json_delete_nested(data, op.json_path, created_containers=record.created)
                        record.forget(key)
                        json_mutated = True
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
                    file_mode = next((op.file_mode for op in ops if op.file_mode is not None), None)
                    write_json_object(resolved, data, mode=file_mode, symlink_policy=policy)
                    record.wrote(data)
                    record.save()
                    target_changed = True
                elif record.owned or record.created:
                    record.wrote(data)
                    record.save()
            else:
                for op in ops:
                    if op.kind is EditOpKind.MANAGED_SECTION:
                        existing_text = (
                            resolved.read_bytes().decode("utf-8") if resolved.is_file() else ""
                        )
                        state, detail = managed_section_state(
                            existing_text,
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
                        merged = merge_managed_section(
                            existing_text,
                            op.content,
                            marker_name=op.marker_name,
                        )
                        if merged == existing_text and resolved.is_file():
                            recorded_ops.append(
                                {"kind": op.kind.value, "marker_name": op.marker_name}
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
                        _ensure_backup()
                        atomic_write_text(
                            resolved,
                            merged,
                            mode=op.file_mode,
                            symlink_policy=policy,
                        )
                        recorded_ops.append({"kind": op.kind.value, "marker_name": op.marker_name})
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
                    elif op.kind is EditOpKind.TEXT_FILE:
                        existing_text = (
                            resolved.read_bytes().decode("utf-8") if resolved.is_file() else None
                        )
                        if existing_text is not None:
                            record.trust_created(True, existing_text)
                            if existing_text == op.content:
                                record.remember("file", op.content)
                                record.wrote(op.content)
                                record.save()
                                recorded_ops.append({"kind": op.kind.value})
                                outcomes.append(
                                    AppliedOpOutcome(
                                        target=target_path,
                                        kind=op.kind,
                                        status="unchanged",
                                        detail="file already matches planned content",
                                    )
                                )
                                continue
                            if not record.owns("file", existing_text):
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
                                continue
                        else:
                            record.created.add("file")
                        _ensure_backup()
                        atomic_write_text(
                            resolved,
                            op.content,
                            mode=op.file_mode,
                            symlink_policy=policy,
                        )
                        record.remember("file", op.content)
                        record.wrote(op.content)
                        record.save()
                        recorded_ops.append({"kind": op.kind.value})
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
                        raise EditPlanViolationError(
                            f"Cannot mix JSON and non-JSON edits on the same target: {target_path}"
                        )

            if target_changed or recorded_ops:
                # Deduplicate recorded ops while preserving order.
                dedup_ops: list[dict[str, Any]] = []
                for item in recorded_ops:
                    if item not in dedup_ops:
                        dedup_ops.append(item)
                post_sha256 = _sha256_bytes(resolved.read_bytes()) if resolved.is_file() else None
                updated_entries[str(target_path)] = {
                    "target": str(target_path),
                    "symlink_policy": policy.value,
                    "existed_before": existed_before,
                    "backup_path": str(backup_path) if backup_path is not None else None,
                    "pre_sha256": pre_sha256,
                    "post_sha256": post_sha256,
                    "ops": dedup_ops,
                }

    if updated_entries:
        payload = {
            "version": _MANIFEST_VERSION,
            "adapter_name": plan.adapter_name,
            "applied_at": _now_iso(),
            "targets": list(updated_entries.values()),
        }
        write_json_object(manifest_path, payload, mode=0o600)

    return ApplyResult(
        adapter_name=plan.adapter_name,
        dry_run=False,
        outcomes=tuple(outcomes),
        warnings=tuple(warnings),
        manifest_path=manifest_path if updated_entries else None,
    )


def revert_adapter_state(
    adapter_name: str,
    *,
    ownership_state_dir: Path | None = None,
    manifest_dir: Path | None = None,
    dry_run: bool = False,
) -> RevertResult:
    """Revert global edits previously recorded for *adapter_name* without importing the adapter.

    - If a file is unchanged since ``--default on``, restores exact pre-``on``
      bytes from the owner-only backup (or deletes newly created files).
    - If the user edited the file after ``--default on``, performs surgical
      removal of only TokenPak-owned keys/sections and preserves user edits
      (including :attr:`OwnershipStatus.HISTORICAL_AMBIGUOUS` warnings).
    """
    validate_harness_name(adapter_name)
    manifest_path = _manifest_path_for(adapter_name, manifest_dir=manifest_dir)
    manifest = _load_applied_manifest(manifest_path)
    targets = manifest.get("targets", [])
    if not isinstance(targets, list) or not targets:
        return RevertResult(
            adapter_name=adapter_name,
            dry_run=dry_run,
            outcomes=(),
            warnings=(),
        )

    outcomes: list[RevertedTargetOutcome] = []
    warnings: list[str] = []

    if dry_run:
        for entry in reversed(targets):
            if not isinstance(entry, dict) or not isinstance(entry.get("target"), str):
                continue
            outcomes.append(
                RevertedTargetOutcome(
                    target=Path(entry["target"]),
                    status="preview",
                    detail="would revert TokenPak-owned edits",
                )
            )
        return RevertResult(
            adapter_name=adapter_name,
            dry_run=True,
            outcomes=tuple(outcomes),
            warnings=tuple(warnings),
        )

    for entry in reversed(targets):
        if not isinstance(entry, dict) or not isinstance(entry.get("target"), str):
            continue
        target_path = Path(entry["target"])
        policy_raw = entry.get("symlink_policy", SymlinkPolicy.PRESERVE_WRITE_TARGET.value)
        policy = (
            SymlinkPolicy.REFUSE
            if policy_raw == SymlinkPolicy.REFUSE.value
            else SymlinkPolicy.PRESERVE_WRITE_TARGET
        )
        existed_before = bool(entry.get("existed_before", True))
        backup_raw = entry.get("backup_path")
        backup_path = Path(backup_raw) if isinstance(backup_raw, str) and backup_raw else None
        post_sha256 = entry.get("post_sha256")
        ops = entry.get("ops", [])
        lock_state_dir = (
            ownership_state_dir
            if ownership_state_dir is not None
            else external_state_dir_for(target_path)
        )

        with locked(target_path, state_dir=lock_state_dir, symlink_policy=policy) as resolved:
            record = OwnershipRecord(resolved, state_dir=lock_state_dir)
            if not resolved.exists():
                record.owned.clear()
                record.created.clear()
                record.save()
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

            # Exact-byte fast path when nothing changed after `--default on`.
            if isinstance(post_sha256, str) and current_sha256 == post_sha256:
                if not existed_before:
                    detail = remove_or_empty(resolved, target_path)
                    record.owned.clear()
                    record.created.clear()
                    record.save()
                    outcomes.append(
                        RevertedTargetOutcome(
                            target=target_path,
                            status="deleted",
                            detail=detail,
                        )
                    )
                    continue
                if backup_path is not None and backup_path.is_file():
                    atomic_write_bytes(
                        resolved,
                        backup_path.read_bytes(),
                        symlink_policy=policy,
                    )
                    record.owned.clear()
                    record.created.clear()
                    record.save()
                    outcomes.append(
                        RevertedTargetOutcome(
                            target=target_path,
                            status="restored_exact",
                            detail=f"restored exact pre-default bytes from {backup_path.name}",
                        )
                    )
                    continue

            # Surgical revert path: user modified the file after `--default on`.
            op_kinds = {str(item.get("kind", "")) for item in ops if isinstance(item, dict)}
            if op_kinds <= {EditOpKind.JSON_SET_PATH.value}:
                try:
                    data = read_json_object(resolved)
                except ValueError as exc:
                    warn = f"{target_path}: skipped surgical revert ({exc})"
                    warnings.append(warn)
                    outcomes.append(
                        RevertedTargetOutcome(
                            target=target_path,
                            status="preserved",
                            detail=warn,
                        )
                    )
                    continue
                record.trust_created(True, data)
                removed_any = False
                preserved_any = False
                for item in ops:
                    raw_path = item.get("json_path", [])
                    if not isinstance(raw_path, list) or not all(
                        isinstance(seg, str) for seg in raw_path
                    ):
                        continue
                    jpath = tuple(raw_path)
                    key = "/".join(jpath)
                    present, current_val = _json_get_nested(data, jpath)
                    if not present:
                        record.forget(key)
                        continue
                    status = record.check(key, current_val)
                    if status is OwnershipStatus.OWNED:
                        _json_delete_nested(data, jpath, created_containers=record.created)
                        record.forget(key)
                        removed_any = True
                    else:
                        warn = record.warning_for(key, current_val) or (
                            f"{target_path} {key} was modified by the user; preserving it"
                        )
                        warnings.append(warn)
                        preserved_any = True
                if (
                    removed_any
                    and not preserved_any
                    and not existed_before
                    and data == {}
                    and "file" in record.created
                ):
                    detail = remove_or_empty(resolved, target_path)
                    record.owned.clear()
                    record.created.clear()
                    record.save()
                    outcomes.append(
                        RevertedTargetOutcome(
                            target=target_path,
                            status="deleted",
                            detail=detail,
                        )
                    )
                elif removed_any:
                    write_json_object(resolved, data, symlink_policy=policy)
                    record.wrote(data)
                    record.save()
                    outcomes.append(
                        RevertedTargetOutcome(
                            target=target_path,
                            status="surgical_reverted",
                            detail="removed TokenPak-owned JSON keys while preserving user edits",
                        )
                    )
                else:
                    outcomes.append(
                        RevertedTargetOutcome(
                            target=target_path,
                            status="preserved",
                            detail="all tracked keys were user-modified or ambiguous; preserved",
                        )
                    )
            elif op_kinds <= {EditOpKind.MANAGED_SECTION.value}:
                try:
                    current_text = current_bytes.decode("utf-8")
                except UnicodeDecodeError as exc:
                    warn = f"{target_path}: not UTF-8 ({exc}); preserved"
                    warnings.append(warn)
                    outcomes.append(
                        RevertedTargetOutcome(
                            target=target_path,
                            status="preserved",
                            detail=warn,
                        )
                    )
                    continue
                updated_text = current_text
                total_removed = 0
                for item in ops:
                    marker = str(item.get("marker_name", DEFAULT_MARKER_NAME))
                    state, detail = managed_section_state(updated_text, marker_name=marker)
                    if state in ("user-edited", "ambiguous"):
                        warnings.append(f"{target_path}: {detail}")
                        continue
                    updated_text, removed = remove_managed_sections(
                        updated_text,
                        marker_name=marker,
                    )
                    total_removed += removed
                if total_removed > 0:
                    if not existed_before and is_blank(updated_text):
                        detail = remove_or_empty(resolved, target_path)
                        outcomes.append(
                            RevertedTargetOutcome(
                                target=target_path,
                                status="deleted",
                                detail=detail,
                            )
                        )
                    else:
                        atomic_write_text(resolved, updated_text, symlink_policy=policy)
                        outcomes.append(
                            RevertedTargetOutcome(
                                target=target_path,
                                status="surgical_reverted",
                                detail=f"removed {total_removed} TokenPak-owned section(s)",
                            )
                        )
                else:
                    outcomes.append(
                        RevertedTargetOutcome(
                            target=target_path,
                            status="preserved",
                            detail="no unmodified TokenPak-owned managed sections removed",
                        )
                    )
            else:  # TEXT_FILE
                try:
                    current_text = current_bytes.decode("utf-8")
                except UnicodeDecodeError:
                    current_text = None
                if current_text is not None and record.owns("file", current_text):
                    if not existed_before:
                        detail = remove_or_empty(resolved, target_path)
                        record.owned.clear()
                        record.created.clear()
                        record.save()
                        outcomes.append(
                            RevertedTargetOutcome(
                                target=target_path,
                                status="deleted",
                                detail=detail,
                            )
                        )
                    elif backup_path is not None and backup_path.is_file():
                        atomic_write_bytes(
                            resolved,
                            backup_path.read_bytes(),
                            symlink_policy=policy,
                        )
                        record.owned.clear()
                        record.created.clear()
                        record.save()
                        outcomes.append(
                            RevertedTargetOutcome(
                                target=target_path,
                                status="restored_exact",
                                detail=f"restored exact pre-default bytes from {backup_path.name}",
                            )
                        )
                    else:
                        outcomes.append(
                            RevertedTargetOutcome(
                                target=target_path,
                                status="preserved",
                                detail="backup unavailable; left file intact",
                            )
                        )
                else:
                    warn = (
                        record.warning_for("file", current_text)
                        if current_text is not None
                        else None
                    ) or f"{target_path} was modified by the user; preserving file"
                    warnings.append(warn)
                    outcomes.append(
                        RevertedTargetOutcome(
                            target=target_path,
                            status="preserved",
                            detail=warn,
                        )
                    )

    with contextlib.suppress(FileNotFoundError):
        manifest_path.unlink()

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
            raw = read_json_object(self.path)
        except ValueError:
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

        if name in self._external_loaded:
            return self._external_loaded[name]

        loaded = ep.load()
        candidate = (
            loaded() if callable(loaded) and not isinstance(loaded, HarnessAdapter) else loaded
        )
        adapter = _validate_adapter_object(candidate, expected_name=name)
        self._external_loaded[name] = adapter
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
                trusted = self._trust_store.is_trusted(
                    name,
                    distribution=dist_name,
                    entry_point_value=ep_value,
                )
                loaded_adapter = self._external_loaded.get(name)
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


__all__ = [
    "AppliedOpOutcome",
    "ApplyResult",
    "BUILTIN_HARNESS_NAMES",
    "ClientProfile",
    "ContextBridgeSupport",
    "DISABLE_PLUGINS_ENV",
    "DetectionResult",
    "DoctorCheck",
    "EditOp",
    "EditOpKind",
    "EditPlan",
    "EditPlanRefusedError",
    "EditPlanRequest",
    "EditPlanViolationError",
    "EphemeralFile",
    "ExternalHarnessesDisabledError",
    "FORBIDDEN_LAUNCH_ARGV_FLAGS",
    "FORBIDDEN_LAUNCH_ARGV_PREFIXES",
    "FORBIDDEN_LAUNCH_ENV_VARS",
    "FORBIDDEN_LAUNCH_FILENAMES",
    "HARNESS_API_VERSION",
    "HARNESS_ENTRY_POINT_GROUP",
    "HarnessAdapter",
    "HarnessEntry",
    "HarnessError",
    "HarnessFlagConflictError",
    "HarnessNotFoundError",
    "HarnessRegistry",
    "HarnessSource",
    "HarnessTrustStore",
    "HookTrustState",
    "IncompatibleHarnessVersionError",
    "InspectReport",
    "IntegrationMode",
    "LaunchPlan",
    "LaunchPlanRefusedError",
    "LaunchPlanViolationError",
    "LaunchRequest",
    "MaterializedLaunch",
    "NativeApproval",
    "RevertResult",
    "RevertedTargetOutcome",
    "RoutingSurface",
    "SharedConsentRequiredError",
    "TrustRecord",
    "UntrustedHarnessError",
    "VALID_DEFAULT_MODES",
    "VerifyResult",
    "apply_edit_plan",
    "detect_shared_clients",
    "external_harnesses_enabled",
    "materialize_launch_plan",
    "revert_adapter_state",
    "revert_edit_plan",
    "supports_harness_api",
    "validate_default_flag_combination",
    "validate_edit_plan",
    "validate_harness_name",
    "validate_launch_plan",
]
