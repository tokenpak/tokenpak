# SPDX-License-Identifier: Apache-2.0
"""Unified retention and redaction policy across stores, exports, backups, and transfers.

This module provides a single validated policy surface describing:
  - active secret-scanning / redaction enforcement (fail-closed on unknown modes;
    high-confidence secrets blocked by default),
  - every managed storage location (including legacy ``~/.tokenpak`` homes),
    its purpose, whether it stores prompt content, its retention rule, and its
    safe removal options,
  - transfer / export / backup / recipient / workspace authorization gates, and
  - explicit disclosure of copies outside TokenPak managed storage.

All inspection helpers are read-only and never create directories, write files,
or print stored prompt content.
"""

from __future__ import annotations

__all__: list[str] = []

import os
from collections.abc import Collection, Mapping
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Optional

from tokenpak import _paths
from tokenpak.security.dlp import (
    DEFAULT_DLP_MODE,
    HIGH_CONFIDENCE_SEVERITIES,
    VALID_DLP_MODES,
    DLPScanner,
    high_confidence_rule_ids,
    resolve_dlp_mode,
)

POLICY_SCHEMA_VERSION = "retention_redaction_policy.v1"

#: Scopes where raw secrets are never permitted unredacted and local_only
#: records must not leave without explicit destination authorization.
_EXTERNAL_SCOPES = frozenset(
    {"external_export", "external_recipient", "unauthorized_workspace", "backup_export"}
)
_ARTIFACT_SCOPES = frozenset({"export", "external_export", "backup", "backup_export", "handoff"})


@dataclass(frozen=True)
class RedactionPolicy:
    """Validated secret-scanning and redaction configuration."""

    enabled: bool
    mode: str
    default_mode: str
    valid_modes: tuple[str, ...]
    unknown_mode_behavior: str
    high_confidence_default: str
    high_confidence_severities: tuple[str, ...]
    high_confidence_rules: tuple[str, ...]
    pii_email_enabled: bool
    byte_exact_redact_behavior: str
    handoff_credential_gate: str


@dataclass(frozen=True)
class StoreRetentionRule:
    """Purpose, location, retention, redaction, and removal rule for one store."""

    store_id: str
    name: str
    purpose: str
    location: str
    exists: bool
    legacy_location: Optional[str]
    legacy_exists: bool
    stores_prompt_content: str
    retention: str
    redaction: str
    removal: str


@dataclass(frozen=True)
class OutsideStorageDisclosure:
    """Explicit disclosure of copies outside TokenPak managed storage."""

    category: str
    examples: tuple[str, ...]
    managed_by_cleanup: bool
    guidance: str


@dataclass(frozen=True)
class TransferDecision:
    """Result of evaluating a transfer, export, backup, or recipient boundary."""

    allowed: bool
    action: str  # allow | redact | block | deny_destination | deny_privacy_class
    mode: str
    destination: str
    recipient_scope: str
    reason: str
    rule_ids: tuple[str, ...] = ()
    redacted_text: Optional[str] = None


OUTSIDE_MANAGED_STORAGE_DISCLOSURES: tuple[OutsideStorageDisclosure, ...] = (
    OutsideStorageDisclosure(
        category="backups",
        examples=(
            "Migration backups under <canonical-home>/backups/home-migrate-*",
            "Client settings backups (*.tokenpak-backup*)",
            "OS backups (Time Machine, Volume Shadow Copy, rsync, cloud sync)",
        ),
        managed_by_cleanup=False,
        guidance=(
            "tokenpak cleanup never deletes backup trees or OS snapshots. "
            "Review and prune backups separately using your backup tooling."
        ),
    ),
    OutsideStorageDisclosure(
        category="exports",
        examples=(
            "Telemetry CSV/JSON files written by `tokenpak telemetry export` or `tokenpak cost --export`",
            "User-created or exported Pak files written outside managed storage",
            "Diagnostic reports copied or attached to issue trackers",
        ),
        managed_by_cleanup=False,
        guidance=(
            "Once exported to a user-chosen path or external tool, TokenPak no "
            "longer tracks or removes that copy. Delete exported files directly."
        ),
    ),
    OutsideStorageDisclosure(
        category="external_copies",
        examples=(
            "Requests already transmitted to upstream model providers (subject to provider retention)",
            "Git commits, shell history, IDE logs, and third-party proxy or gateway logs",
        ),
        managed_by_cleanup=False,
        guidance=(
            "Local deletion does not recall requests already sent to an upstream "
            "provider or copies stored in external systems."
        ),
    ),
    OutsideStorageDisclosure(
        category="storage_and_snapshot_remnants",
        examples=(
            "Active SQLite reader snapshots held open until the reader closes",
            "Filesystem unallocated blocks, SSD wear-leveling, and OS swap/crash dumps",
        ),
        managed_by_cleanup=False,
        guidance=(
            "TokenPak scrubs SQLite records with secure_delete and WAL truncation "
            "when readers are idle, but physical media erasure requires full-disk "
            "encryption and OS-level storage controls."
        ),
    ),
)


def resolve_redaction_policy(
    *,
    mode: Optional[str] = None,
    env: Optional[Mapping[str, str]] = None,
    config: Optional[Mapping[str, Any]] = None,
    read_config_file: bool = True,
) -> RedactionPolicy:
    """Validate and return the active redaction policy (fail-closed on unknown modes)."""
    source_env = os.environ if env is None else env
    enabled = source_env.get("TOKENPAK_DLP_ENABLED", "1") != "0"
    validated_mode = resolve_dlp_mode(
        mode,
        env=source_env,
        config=config,
        read_config_file=read_config_file,
    )
    raw_email = source_env.get("TOKENPAK_DLP_PII_EMAIL", "").strip().lower()
    if raw_email in ("1", "true", "yes", "on"):
        pii_email = True
    elif raw_email in ("0", "false", "no", "off"):
        pii_email = False
    else:
        pii_email = validated_mode == "redact"
    return RedactionPolicy(
        enabled=enabled,
        mode=validated_mode,
        default_mode=DEFAULT_DLP_MODE,
        valid_modes=tuple(sorted(VALID_DLP_MODES)),
        unknown_mode_behavior="fail_closed_reject_before_transfer",
        high_confidence_default="block",
        high_confidence_severities=tuple(sorted(HIGH_CONFIDENCE_SEVERITIES)),
        high_confidence_rules=high_confidence_rule_ids(),
        pii_email_enabled=pii_email,
        byte_exact_redact_behavior="block_403_without_mutation",
        handoff_credential_gate="omit_on_any_credential_or_scan_error",
    )


def _legacy_pair(active_home: Path, *parts: str) -> tuple[Optional[Path], bool]:
    """Return a distinct legacy-home candidate path when TOKENPAK_HOME is unset."""
    if os.environ.get(_paths.ENV_VAR, "").strip():
        return None, False
    legacy = _paths.legacy_home()
    if legacy == active_home:
        return None, False
    candidate = legacy.joinpath(*parts)
    return candidate, candidate.exists()


def _resolve_guard_db_path(active_home: Path, env: Mapping[str, str]) -> Path:
    override = (
        env.get("TOKENPAK_GUARD_AUDIT_DB", "").strip()
        or env.get("TOKENPAK_SPEND_GUARD_AUDIT_DB", "").strip()
    )
    if override:
        return Path(override).expanduser()
    return active_home / "spend_guard.db"


def _resolve_recovery_dir_path(active_home: Path, env: Mapping[str, str]) -> Path:
    override = env.get("TOKENPAK_UPSTREAM_RECOVERY_DIR", "").strip()
    if override:
        return Path(override).expanduser()
    return active_home / "recovery" / "upstream"


def _resolve_monitor_db_path(active_home: Path, env: Mapping[str, str]) -> Path:
    override = env.get("TOKENPAK_DB", "").strip() or env.get("TOKENPAK_MONITOR_DB", "").strip()
    if override:
        return Path(override).expanduser()
    existing = _paths.monitor_db(mode="read")
    return existing if existing is not None else active_home / "monitor.db"


def _resolve_vault_index_path(env: Mapping[str, str]) -> Path:
    override = env.get("TOKENPAK_VAULT_INDEX", "").strip()
    if override:
        return Path(override).expanduser()
    return Path.home() / "vault" / ".tokenpak"


def _legacy_home_inventory(active_home: Path, env: Mapping[str, str]) -> dict[str, Any]:
    """Inspect legacy ``~/.tokenpak`` metadata only (paths & counts, never content)."""
    scoped = bool(env.get(_paths.ENV_VAR, "").strip())
    if scoped:
        return {
            "scoped_home_override": True,
            "active_home": str(active_home),
            "canonical_home": str(active_home),
            "legacy_home": None,
            "legacy_exists": False,
            "legacy_active": False,
            "split_home": False,
            "legacy_entries": [],
        }
    canonical = _paths.canonical_home()
    legacy = _paths.legacy_home()
    legacy_exists = legacy.is_dir()
    legacy_entries: list[str] = []
    if legacy_exists:
        known = _paths.product_state_names()
        try:
            for entry in sorted(legacy.iterdir(), key=lambda p: p.name):
                if entry.name in known:
                    legacy_entries.append(entry.name)
        except OSError:
            pass
    return {
        "scoped_home_override": False,
        "active_home": str(active_home),
        "canonical_home": str(canonical),
        "legacy_home": str(legacy),
        "legacy_exists": legacy_exists,
        "legacy_active": active_home == legacy,
        "split_home": _paths.is_split_home(),
        "legacy_entries": legacy_entries,
    }


def managed_stores(*, env: Optional[Mapping[str, str]] = None) -> tuple[StoreRetentionRule, ...]:
    """Return the complete managed storage inventory with purpose, retention, and removal."""
    source_env = os.environ if env is None else env
    active_home = _paths.write_home()
    guard_db = _resolve_guard_db_path(active_home, source_env)
    recovery_dir = _resolve_recovery_dir_path(active_home, source_env)
    monitor_db = _resolve_monitor_db_path(active_home, source_env)
    companion_dir = _paths.companion_write_dir()
    handoffs_dir = active_home / "handoffs"
    paks_dir = active_home / "paks"
    ctx_db = active_home / "ctx_store.db"
    logs_dir = active_home / "logs"
    creds_file = active_home / "credentials.toml"
    debug_dir = active_home / "debug"
    vault_dir = _resolve_vault_index_path(source_env)

    def _entry(
        store_id: str,
        name: str,
        purpose: str,
        location: Path,
        legacy_parts: tuple[str, ...],
        stores_prompt_content: str,
        retention: str,
        redaction: str,
        removal: str,
    ) -> StoreRetentionRule:
        leg_path, leg_exists = (
            _legacy_pair(active_home, *legacy_parts) if legacy_parts else (None, False)
        )
        return StoreRetentionRule(
            store_id=store_id,
            name=name,
            purpose=purpose,
            location=str(location),
            exists=location.exists(),
            legacy_location=str(leg_path) if leg_path is not None else None,
            legacy_exists=leg_exists,
            stores_prompt_content=stores_prompt_content,
            retention=retention,
            redaction=redaction,
            removal=removal,
        )

    return (
        _entry(
            "tokenpak_guard_db",
            "TokenPakGuard store (spend_guard.db)",
            "Pending approval holds, approval decisions, and rolling budget reservations.",
            guard_db,
            ("spend_guard.db",),
            "temporary_while_pending",
            (
                "Replay body erased atomically on approval, cancellation, retirement, or "
                "expiry; decision metadata, scope, hashes, and unsettled reservations kept. "
                "Legacy terminal replay bodies require explicit confirmed disposal."
            ),
            (
                "Credential headers stripped before persistence; terminal rows scrubbed with "
                "PRAGMA secure_delete=ON and WAL truncation."
            ),
            (
                "Stop proxy and run `tokenpak cleanup --guard-record=<pending_id> --apply` "
                "for legacy terminal holds, or `tokenpak cleanup --apply` to compact free space."
            ),
        ),
        _entry(
            "upstream_recovery",
            "Failed upstream send recovery records (recovery/upstream/)",
            "Metadata-only failure state, body SHA-256 digest, and byte length for interrupted sends.",
            recovery_dir,
            ("recovery", "upstream"),
            "no_metadata_only",
            (
                "Current records store metadata only (no prompt previews, URLs, or error text). "
                "Pre-upgrade preview/body files require explicit confirmed minimization."
            ),
            "Raw prompt previews, query URLs, arbitrary headers, and exception text are omitted.",
            (
                "Stop proxy and run `tokenpak cleanup --recovery-record=<name.json> --apply` "
                "to minimize legacy records, or delete resolved files directly."
            ),
        ),
        _entry(
            "monitor_ledger",
            "Request ledger (monitor.db)",
            "Request timestamps, models, token counts, estimated costs, statuses, and token hashes.",
            monitor_db,
            ("monitor.db",),
            "no",
            (
                "Retained until pruned with `--older-than=<N>d`; rows inside active monthly "
                "or guard budget windows are automatically protected."
            ),
            "Prompt and response bodies are never written to the ledger.",
            "Stop proxy and run `tokenpak cleanup --older-than=90d --apply`.",
        ),
        _entry(
            "companion_state",
            "Companion session state (companion/)",
            "Companion journal entries and per-launch coordination folders.",
            companion_dir,
            ("companion",),
            "session_summaries_and_metadata",
            (
                "Ended launch folders are reclaimed by cleanup; unleased folders stay 14 days "
                "(90 days if created on another host)."
            ),
            "Credential headers are excluded from companion records.",
            "Run `tokenpak cleanup --apply` (and stop clients before compacting journal.db).",
        ),
        _entry(
            "handoffs",
            "Session Reroute handoffs (handoffs/)",
            "Portable continuation handoffs generated on session reroute.",
            handoffs_dir,
            ("handoffs",),
            "yes_conversation_summaries",
            "Expired handoffs are marked expired by `tokenpak cleanup --apply` (not auto-deleted).",
            (
                "Every handoff passes the fail-closed credential check across raw, unescaped, "
                "and parsed JSON values; any finding or scan failure omits the handoff."
            ),
            "Run `tokenpak cleanup --apply` to mark expired, or delete files in handoffs/.",
        ),
        _entry(
            "paks",
            "Local Pak store (paks/)",
            "Imported and created Pak files carrying explicit retention.ttl and privacy.class metadata.",
            paks_dir,
            ("paks",),
            "yes_packed_context",
            "Governed per Pak by `retention.ttl` (default by subtype) and `privacy.class` (default local_only).",
            "Local-only Paks are restricted from unauthorized external export or recipients.",
            "Delete unneeded `.pak.json` files from `paks/` or uninstall with `--hard`.",
        ),
        _entry(
            "context_store",
            "Scoped lazy context store (ctx_store.db)",
            "Recipient-scoped context chunks and grant audit chain.",
            ctx_db,
            ("ctx_store.db",),
            "yes_recipient_scoped",
            "Retained per grant scope; revoked grants remain blocked from resolution and reuse.",
            "Enforces recipient grant claims and audit-chain integrity.",
            "Revoke grants or delete `ctx_store.db` while TokenPak is stopped.",
        ),
        _entry(
            "proxy_logs",
            "Proxy access logs (logs/)",
            "Per-request metadata log lines (timestamps, endpoints, status, client address).",
            logs_dir,
            ("logs",),
            "no",
            "Rotated daily and deleted after `logging.retention_days` (default 30 days).",
            "DLP findings log rule IDs and counts only; secret text and scanner error text are never logged.",
            "Automatic 30-day rotation or delete files under `logs/`.",
        ),
        _entry(
            "credentials_store",
            "Local provider credentials (credentials.toml)",
            "Provider API keys explicitly added via `tokenpak creds add`.",
            creds_file,
            ("credentials.toml",),
            "no_credentials_only",
            "Retained until removed by the user.",
            "Written owner-only (0600); excluded from diagnostic reports and telemetry exports.",
            "Remove entries via `tokenpak creds` or delete `credentials.toml`.",
        ),
        _entry(
            "diagnostic_reports",
            "Local diagnostic reports (debug/)",
            "Local-only sanitized troubleshooting reports (`diagnostic_report.v0`).",
            debug_dir,
            ("debug",),
            "no_allowlisted_diagnostics",
            "Local-only until removed by the user.",
            "Hard-rejects prompt/secret keys, normalizes home paths, and applies DLP redaction.",
            "Delete files under `debug/`.",
        ),
        _entry(
            "vault_index",
            "Local workspace vault index",
            "Indexed text chunks of user-selected workspace files.",
            vault_dir,
            (),
            "indexed_workspace_files",
            "Retained until reindexed or deleted by the user (vault injection is off by default).",
            "Not transmitted externally while vault injection remains disabled.",
            "Delete the vault index directory or `registry.db`.",
        ),
    )


def build_retention_redaction_policy(
    *,
    mode: Optional[str] = None,
    env: Optional[Mapping[str, str]] = None,
    config: Optional[Mapping[str, Any]] = None,
    read_config_file: bool = True,
) -> dict[str, Any]:
    """Build the validated unified retention and redaction policy document.

    Raises :class:`InvalidDLPModeError` if an unknown DLP scanner mode is
    configured (fail-closed).
    """
    source_env = os.environ if env is None else env
    redaction = resolve_redaction_policy(
        mode=mode,
        env=source_env,
        config=config,
        read_config_file=read_config_file,
    )
    active_home = _paths.write_home()
    stores = managed_stores(env=source_env)
    return {
        "schema_version": POLICY_SCHEMA_VERSION,
        "redaction": asdict(redaction),
        "homes": _legacy_home_inventory(active_home, source_env),
        "stores": [asdict(store) for store in stores],
        "transfer_and_export_controls": {
            "unknown_scanner_mode": "reject_fail_closed_before_transfer",
            "default_high_confidence_secret_action": "block",
            "exports_and_backups": (
                "Sanitized exports redact secrets and reject prompt/secret fields; "
                "unauthorized destinations and external transfers of local_only records are denied."
            ),
            "handoffs": "Fail-closed credential check omits any handoff with secrets or scan errors.",
            "workspaces": (
                "TOKENPAK_HOME sandboxes writes; legacy ~/.tokenpak homes are inventoried "
                "read-only and never silently merged or purged."
            ),
        },
        "outside_managed_storage": [asdict(item) for item in OUTSIDE_MANAGED_STORAGE_DISCLOSURES],
    }


def check_transfer_allowed(
    text: str,
    *,
    destination: str,
    recipient_scope: str = "external_provider",
    mode: Optional[str] = None,
    allowed_destinations: Optional[Collection[str]] = None,
    privacy_class: str = "local_only",
    may_redact: bool = False,
    env: Optional[Mapping[str, str]] = None,
    config: Optional[Mapping[str, Any]] = None,
    read_config_file: bool = False,
) -> TransferDecision:
    """Enforce the unified policy before transferring or exporting *text*.

    Always validates the scanner mode fail-closed FIRST (raising
    :class:`InvalidDLPModeError` on unknown modes before any transfer), then
    checks destination/recipient authorization and secret scanning rules.
    """
    source_env = os.environ if env is None else env
    validated_mode = resolve_dlp_mode(
        mode,
        env=source_env,
        config=config,
        read_config_file=read_config_file,
    )

    if allowed_destinations is not None and destination not in allowed_destinations:
        return TransferDecision(
            allowed=False,
            action="deny_destination",
            mode=validated_mode,
            destination=destination,
            recipient_scope=recipient_scope,
            reason=f"Destination {destination!r} is not in the authorized destination set.",
        )

    if privacy_class == "local_only" and recipient_scope in _EXTERNAL_SCOPES:
        return TransferDecision(
            allowed=False,
            action="deny_privacy_class",
            mode=validated_mode,
            destination=destination,
            recipient_scope=recipient_scope,
            reason=(
                f"Records with privacy_class={privacy_class!r} cannot be transferred "
                f"to scope {recipient_scope!r}."
            ),
        )

    # Exports, backups, and handoffs always enforce secret protection even if
    # an operator disabled provider DLP or chose warn mode for provider traffic.
    if recipient_scope in _ARTIFACT_SCOPES:
        scanner = DLPScanner(mode="redact" if may_redact else "block")
        findings = scanner.scan_request_text(text)
        high_conf = [f for f in findings if f.severity in HIGH_CONFIDENCE_SEVERITIES]
        if findings:
            rule_ids = tuple(sorted({f.rule_id for f in findings}))
            if may_redact:
                redacted = scanner.redact(text)
                if scanner.high_confidence_findings(redacted):
                    return TransferDecision(
                        allowed=False,
                        action="block",
                        mode="redact",
                        destination=destination,
                        recipient_scope=recipient_scope,
                        reason="High-confidence secret remained after redaction; export blocked.",
                        rule_ids=rule_ids,
                    )
                return TransferDecision(
                    allowed=True,
                    action="redact",
                    mode="redact",
                    destination=destination,
                    recipient_scope=recipient_scope,
                    reason="Secrets redacted before export.",
                    rule_ids=rule_ids,
                    redacted_text=redacted,
                )
            return TransferDecision(
                allowed=False,
                action="block",
                mode="block",
                destination=destination,
                recipient_scope=recipient_scope,
                reason=(
                    f"Blocked {len(high_conf) or len(findings)} secret finding(s) "
                    f"for {recipient_scope} to {destination!r}."
                ),
                rule_ids=rule_ids,
            )
        return TransferDecision(
            allowed=True,
            action="allow",
            mode=validated_mode,
            destination=destination,
            recipient_scope=recipient_scope,
            reason="Clean for transfer.",
        )

    if source_env.get("TOKENPAK_DLP_ENABLED", "1") == "0":
        return TransferDecision(
            allowed=True,
            action="allow",
            mode=validated_mode,
            destination=destination,
            recipient_scope=recipient_scope,
            reason="DLP explicitly disabled by TOKENPAK_DLP_ENABLED=0.",
        )

    scanner = DLPScanner(mode=validated_mode)
    if validated_mode == "redact" and may_redact:
        redacted = scanner._redact_request_text(text)
        if redacted != text:
            findings = scanner.scan_request_text(text)
            return TransferDecision(
                allowed=True,
                action="redact",
                mode=validated_mode,
                destination=destination,
                recipient_scope=recipient_scope,
                reason="Secrets redacted before transfer.",
                rule_ids=tuple(sorted({f.rule_id for f in findings})),
                redacted_text=redacted,
            )
        return TransferDecision(
            allowed=True,
            action="allow",
            mode=validated_mode,
            destination=destination,
            recipient_scope=recipient_scope,
            reason="Clean for transfer.",
        )

    findings = scanner.scan_request_text(text)
    if not findings:
        return TransferDecision(
            allowed=True,
            action="allow",
            mode=validated_mode,
            destination=destination,
            recipient_scope=recipient_scope,
            reason="Clean for transfer.",
        )

    rule_ids = tuple(sorted({f.rule_id for f in findings}))
    if validated_mode == "warn":
        return TransferDecision(
            allowed=True,
            action="allow",
            mode=validated_mode,
            destination=destination,
            recipient_scope=recipient_scope,
            reason="Explicit warn mode permitted transfer with findings.",
            rule_ids=rule_ids,
        )
    return TransferDecision(
        allowed=False,
        action="block",
        mode=validated_mode,
        destination=destination,
        recipient_scope=recipient_scope,
        reason=f"Blocked {len(findings)} secret finding(s) under mode={validated_mode!r}.",
        rule_ids=rule_ids,
    )


def format_retention_redaction_policy(policy: Mapping[str, Any]) -> str:
    """Format the validated policy document for human-readable CLI output."""
    redaction = policy["redaction"]
    homes = policy["homes"]
    lines = [
        "TokenPak Retention and Redaction Policy",
        "",
        "Secret scanning & redaction",
        f"  Scanner enabled : {'yes' if redaction['enabled'] else 'no (TOKENPAK_DLP_ENABLED=0)'}",
        f"  Active mode     : {redaction['mode']} (default: {redaction['default_mode']})",
        f"  Valid modes     : {', '.join(redaction['valid_modes'])}",
        f"  Unknown modes   : {redaction['unknown_mode_behavior']}",
        f"  High-conf rules : {len(redaction['high_confidence_rules'])} rules blocked by default",
        f"  Email PII scan  : {'on' if redaction['pii_email_enabled'] else 'off (opt-in outside redact)'}",
        "",
        "Storage homes",
        f"  Active home     : {homes['active_home']}",
    ]
    if homes.get("legacy_home"):
        legacy_state = "present" if homes["legacy_exists"] else "absent"
        if homes.get("legacy_active"):
            legacy_state += " (active)"
        elif homes.get("split_home"):
            legacy_state += " (split home)"
        lines.append(f"  Legacy home     : {homes['legacy_home']} [{legacy_state}]")
        if homes.get("legacy_entries"):
            lines.append(
                f"  Legacy entries  : {len(homes['legacy_entries'])} managed item(s): "
                + ", ".join(homes["legacy_entries"])
            )
    lines.extend(["", "Managed stores"])
    for store in policy["stores"]:
        presence = "present" if store["exists"] else "not created"
        lines.append(f"  {store['name']} [{presence}]")
        lines.append(f"    Location  : {store['location']}")
        if store.get("legacy_location") and store.get("legacy_exists"):
            lines.append(f"    Legacy    : {store['legacy_location']} [present]")
        lines.append(f"    Purpose   : {store['purpose']}")
        lines.append(f"    Prompts   : {store['stores_prompt_content']}")
        lines.append(f"    Retention : {store['retention']}")
        lines.append(f"    Redaction : {store['redaction']}")
        lines.append(f"    Removal   : {store['removal']}")
    lines.extend(["", "Outside managed storage (not removed by `tokenpak cleanup`)"])
    for item in policy["outside_managed_storage"]:
        lines.append(f"  {item['category']}: {item['guidance']}")
        for example in item["examples"]:
            lines.append(f"    - {example}")
    return "\n".join(lines)
