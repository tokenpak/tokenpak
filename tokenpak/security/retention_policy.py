# SPDX-License-Identifier: Apache-2.0
"""Unified retention and redaction policy across primary managed stores and boundaries.

This module provides a single validated policy surface describing:
  - active secret-scanning / redaction enforcement (fail-closed on unknown modes;
    ``block`` mode blocks all active findings by default, including high-confidence
    secrets),
  - primary managed storage locations (including homes with the legacy name),
    their purpose, whether they store prompt content, their retention rules, and
    safe removal options,
  - runtime enforcement vs programmatic transfer/export helper behavior, and
  - explicit disclosure of copies outside TokenPak managed storage.

All inspection helpers are read-only and never create directories, write files,
or print stored prompt content.
"""

from __future__ import annotations

__all__: list[str] = []

import contextlib
import json
import os
import re
from bisect import bisect_right
from collections.abc import Collection, Iterator, Mapping
from dataclasses import asdict, dataclass
from functools import lru_cache
from itertools import islice
from pathlib import Path
from string import punctuation
from typing import Any, Optional

from tokenpak import _paths
from tokenpak.core._dlp_mode import _CredentialRefused
from tokenpak.core._guard_path import (
    resolve_configured_guard_db_path as resolve_configured_guard_db_path,
)
from tokenpak.security.dlp import (
    _FIXED_KEY_RULES,
    _NOT_WORDS,
    _RULES,
    _START,
    DEFAULT_DLP_MODE,
    HIGH_CONFIDENCE_SEVERITIES,
    VALID_DLP_MODES,
    DLPScanner,
    InvalidDLPModeError,
    _is_fixed_key,
    _json_names,
    _span,
    high_confidence_rule_ids,
    resolve_dlp_mode,
)

POLICY_SCHEMA_VERSION = "retention_redaction_policy.v1"

#: Allowed privacy classifications for ``check_transfer_allowed`` (fail closed on unknown).
_VALID_PRIVACY_CLASSES = frozenset({"local_only", "workspace", "team_shared", "public"})

#: Scopes where raw secrets are never permitted unredacted and local_only
#: records must not leave without explicit destination authorization.
_EXTERNAL_SCOPES = frozenset(
    {"external_export", "external_recipient", "unauthorized_workspace", "backup_export"}
)
_ARTIFACT_SCOPES = frozenset({"export", "external_export", "backup", "backup_export", "handoff"})
#: Fields of an exported row that hold a free name. ``agent_id`` is such a name, not a key.
_EXPORT_NAME_FIELDS = frozenset({"provider", "model", "agent", "agent_id", "status"})
#: The IDs of a stored trace. An export keeps them: two records with one redacted ID could
#: not be told apart.
_EXPORT_ID_FIELDS = frozenset(
    {"trace_id", "request_id", "session_id", "span_id", "node_id", "segment_id"}
)
_VALID_RECIPIENT_SCOPES = (
    frozenset({"external_provider", "local_workspace", "workspace", "team_shared"})
    | _EXTERNAL_SCOPES
    | _ARTIFACT_SCOPES
)


@dataclass(frozen=True)
class RedactionPolicy:
    """Validated secret-scanning and redaction configuration."""

    enabled: bool
    mode: str
    default_mode: str
    valid_modes: tuple[str, ...]
    unknown_mode_behavior: str
    high_confidence_default: str
    default_block_scope: str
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
    exists: Optional[bool]
    legacy_location: Optional[str]
    legacy_exists: Optional[bool]
    stores_prompt_content: str
    retention: str
    redaction: str
    removal: str
    exists_error: Optional[str] = None
    legacy_exists_error: Optional[str] = None
    #: ``tokenpak uninstall --hard`` deletes nothing outside the active home. ``None``: no place.
    in_active_home: Optional[bool] = None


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
            "Copies of client settings beside the settings (settings.json.bak.<number>)",
            "OS backups (Time Machine, Volume Shadow Copy, rsync, cloud sync)",
        ),
        managed_by_cleanup=False,
        guidance=(
            "tokenpak cleanup never deletes backup trees or OS snapshots. "
            "`tokenpak uninstall --hard` deletes a file that a migration wrote into its backups, "
            "if it deletes a file with this name and place in the home too. A journal, budget "
            "history, capsules, a Codex home and each other file in them stay, and it names them. "
            "All stay while a record is left that TokenPak needs to restore client settings. "
            "Review and prune backups separately using your backup tooling."
        ),
    ),
    OutsideStorageDisclosure(
        category="files_outside_the_home",
        examples=(
            "Settings: ~/.config/tokenpak.env, ~/.config/tokenpak/permissions.toml, and "
            "tokenpak.lock.json in the folder System of ~/vault",
            "What TokenPak puts into the settings of your clients",
            "Functions of the Python library write into the folder where the program runs: "
            f"{_paths.LEGACY_DIRNAME}/ (calibration.json, elo_ratings.json, gaps.json, ref_cache.json, "
            "utility.json, validation_log.json) and .tpk/ (blocks/, state/), also text of requests",
        ),
        managed_by_cleanup=False,
        guidance=(
            "`tokenpak cleanup` deletes none of these. `tokenpak uninstall` removes what TokenPak "
            "put into the settings of your clients. Delete the others yourself."
        ),
    ),
    OutsideStorageDisclosure(
        category="exports",
        examples=(
            "Telemetry CSV/JSON files written by `tokenpak telemetry export` or `tokenpak cost --export`",
            "User-created or exported Pak files written outside managed storage",
            "Handoffs that `tokenpak reroute transfer` writes with `--out` or `--transfer-dir`",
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
            "TokenPak enables PRAGMA secure_delete=ON for the TokenPakGuard writer, "
            "Guard historical disposal, and `tokenpak cleanup` database maintenance "
            "(tidy_database), and truncates the Guard WAL when readers are idle "
            "(reporting deferred status otherwise). Physical media erasure requires "
            "full-disk encryption and OS-level storage controls."
        ),
    ),
)


_DEFAULT_BLOCK_SCOPE = "complete_provider_keys_and_private_key_blocks"


def _resolve_pii_email(env: Mapping[str, str], mode: str) -> bool:
    """Resolve email PII scanning deterministically from *env* and *mode*."""
    raw_email = env.get("TOKENPAK_DLP_PII_EMAIL", "").strip().lower()
    if raw_email in ("1", "true", "yes", "on"):
        return True
    if raw_email in ("0", "false", "no", "off"):
        return False
    return mode == "redact"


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
    pii_email = _resolve_pii_email(source_env, validated_mode)
    return RedactionPolicy(
        enabled=enabled,
        mode=validated_mode,
        default_mode=DEFAULT_DLP_MODE,
        valid_modes=tuple(sorted(VALID_DLP_MODES)),
        unknown_mode_behavior="fail_closed_reject_before_transfer",
        high_confidence_default="block_complete_keys_and_warn_of_others",
        default_block_scope=_DEFAULT_BLOCK_SCOPE,
        high_confidence_severities=tuple(sorted(HIGH_CONFIDENCE_SEVERITIES)),
        high_confidence_rules=high_confidence_rule_ids(),
        pii_email_enabled=pii_email,
        byte_exact_redact_behavior="block_403_without_mutation",
        handoff_credential_gate="omit_on_any_credential_or_scan_error",
    )


def _probe_exists(path: Path) -> tuple[Optional[bool], Optional[str]]:
    """Return ``(exists, error_name)`` without conflating unreadable paths with absent ones."""
    try:
        path.lstat()
        return True, None
    except FileNotFoundError:
        return False, None
    except OSError as exc:
        return None, type(exc).__name__


def _legacy_pair(
    active_home: Path, env: Mapping[str, str], *parts: str
) -> tuple[Optional[Path], Optional[bool], Optional[str]]:
    """Return a distinct legacy-home candidate path when TOKENPAK_HOME is unset."""
    if env.get(_paths.ENV_VAR, "").strip():
        return None, False, None
    legacy = _paths.legacy_home()
    if legacy == active_home:
        return None, False, None
    candidate = legacy.joinpath(*parts)
    present, err = _probe_exists(candidate)
    return candidate, present, err


def _resolve_guard_db_path(
    active_home: Path,
    env: Mapping[str, str],
    *,
    config: Optional[Mapping[str, Any]] = None,
    read_config_file: bool = True,
) -> Path:
    path, _source = resolve_configured_guard_db_path(
        active_home=active_home,
        env=env,
        config=config,
        read_config_file=read_config_file,
    )
    return path


def _resolve_telemetry_db_path(active_home: Path, env: Mapping[str, str]) -> Path:
    override = (
        env.get("TOKENPAK_TELEMETRY_DB", "").strip() or env.get("TOKENPAK_DB_PATH", "").strip()
    )
    if override:
        return Path(override).expanduser()
    if env.get(_paths.ENV_VAR, "").strip():
        return active_home / "telemetry.db"
    try:
        existing = _paths.resolve_existing("telemetry.db")
    except OSError:
        # Preserve unreadable candidate so _probe_exists() records exists=None + exists_error.
        for candidate in (
            _paths.canonical_home() / "telemetry.db",
            _paths.legacy_home() / "telemetry.db",
        ):
            present, err = _probe_exists(candidate)
            if present is True or err is not None:
                return candidate
        return active_home / "telemetry.db"
    return existing if existing is not None else active_home / "telemetry.db"


def _resolve_recovery_dir_path(active_home: Path, env: Mapping[str, str]) -> Path:
    override = env.get("TOKENPAK_UPSTREAM_RECOVERY_DIR", "").strip()
    if override:
        return Path(override).expanduser()
    return active_home / "recovery" / "upstream"


def _resolve_monitor_db_path(active_home: Path, env: Mapping[str, str]) -> Path:
    """The ledger that the proxy uses: it passes over a file or folder that is no good ledger."""
    override = env.get("TOKENPAK_DB", "").strip() or env.get("TOKENPAK_MONITOR_DB", "").strip()
    chosen = [Path(override).expanduser()] if override else []
    for candidate in dict.fromkeys([*chosen, *_paths._monitor_db_candidates()]):
        state = _paths._look_at_monitor_candidate(candidate, immutable=True)
        if state in ("valid", "not looked at"):
            return candidate
    return active_home / "monitor.db"


def _resolve_handoff_dir(active_home: Path, env: Mapping[str, str], configured: Any) -> Path:
    """The folder that ``RerouteConfig.resolved_handoff_dir`` gives."""
    chosen = env.get("TOKENPAK_REROUTE_HANDOFF_DIR", configured)
    return (Path(str(chosen)) if chosen else active_home / "paks" / "handoffs") / "checked"


def _resolve_vault_index_path(env: Mapping[str, str], configured: Any) -> Path:
    override = env.get("TOKENPAK_VAULT_INDEX", "").strip() or configured
    if override:
        return Path(str(override)).expanduser()
    return Path.home() / "vault" / _paths.LEGACY_DIRNAME


#: Settings that put another file or folder at a place of its own, with what is in it. The
#: policy has an entry for each one that is set.
_CHOSEN_PLACES = {
    "TOKENPAK_CONFIG": "The settings of TokenPak (config.yaml).",
    "TOKENPAK_ENTRIES_DIR": "Usage entries that a program sends (entries/).",
    "TOKENPAK_HANDOFF_MAILBOX_DIR": "Signed handoffs between clients (companion/handoffs/v2/).",
    "TOKENPAK_INCIDENT_LOG": "Refused sign-ins (incidents.log).",
    "TOKENPAK_LICENSE_FILE": "The license of TokenPak Pro (license.json).",
    "TOKENPAK_RBAC_DB_PATH": "Accounts of the web API in the Python library (data/rbac.db).",
    "TOKENPAK_RECALL_DB": "The index of recall, with titles and summaries (companion/recall.db).",
    "TOKENPAK_SHADOW_LOG": "Requests that the shadow mode saw (shadow_observations.jsonl).",
    "TOKENPAK_TELEMETRY_DIR": "Daily numbers, kept for 30 days (telemetry/).",
    "TOKENPAK_USAGE_SPOOL_DIR": "Usage numbers that wait for the license server (usage_spool/).",
    "TOKENPAK_VAULT_CONFIG": "The list of the folders that you index (vault.yaml).",
    "TOKENPAK_VAULT_INDEX_PATH": "The index of `tokenpak index --reindex-all` (registry.db).",
}

_HARD = "`tokenpak uninstall --hard`"
_GOES = f"{_HARD} deletes it."
_STAYS = f"{_HARD} keeps it and names it."
_OUTSIDE = (
    f"It is outside the TokenPak home, so delete it yourself: {_HARD} keeps it, and names it or "
    "a folder that it is in."
)
_CHOSEN = "`tokenpak uninstall --hard --dry-run` shows if it goes, because a setting put it there."


def _in_active_home(place: Path) -> bool:
    """Whether *place* is really in the home. Another folder can be behind a link."""

    def real(path: Path) -> str:
        return os.path.normcase(os.path.realpath(path)) + os.sep

    # They differ only until something is written to a new home.
    return any(real(place).startswith(real(home)) for home in (_paths.home(), _paths.write_home()))


def _registry_db() -> Path:
    """The file that ``BlockRegistry`` reads. Without one in the home, it can be of a project."""
    from tokenpak.core.registry import _default_registry_db_path

    return Path(os.path.abspath(_default_registry_db_path(create_home=False)))


def _routing_ledger_db() -> Path:
    """The file that ``RoutingLedger`` opens. Its own function would make a home."""
    place = _paths.home() / "routing_ledger.db"
    of_project = Path(_paths.LEGACY_DIRNAME, "routing_ledger.db").absolute()
    return of_project if of_project.exists() and not place.exists() else place


def _legacy_home_inventory(active_home: Path, env: Mapping[str, str]) -> dict[str, Any]:
    """Inspect the metadata of the legacy home via bounded known-name stat checks only."""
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
            "legacy_inspection_errors": [],
        }
    canonical = _paths.canonical_home()
    legacy = _paths.legacy_home()
    legacy_entries: list[str] = []
    inspection_errors: list[dict[str, str]] = []
    legacy_exists = False
    try:
        legacy_exists = legacy.is_dir()
    except OSError as exc:
        inspection_errors.append({"name": ".", "error": type(exc).__name__})
    if legacy_exists:
        for name in sorted(_paths.product_state_names()):
            candidate = legacy / name
            try:
                candidate.lstat()
            except FileNotFoundError:
                continue
            except OSError as exc:
                inspection_errors.append({"name": name, "error": type(exc).__name__})
                continue
            legacy_entries.append(name)
    return {
        "scoped_home_override": False,
        "active_home": str(active_home),
        "canonical_home": str(canonical),
        "legacy_home": str(legacy),
        "legacy_exists": legacy_exists,
        "legacy_active": active_home == legacy,
        "split_home": _paths.is_split_home(),
        "legacy_entries": legacy_entries,
        "legacy_inspection_errors": inspection_errors,
    }


def managed_stores(
    *,
    env: Optional[Mapping[str, str]] = None,
    config: Optional[Mapping[str, Any]] = None,
    read_config_file: bool = True,
) -> tuple[StoreRetentionRule, ...]:
    """Return the primary managed storage inventory with purpose, retention, and removal."""
    source_env = os.environ if env is None else env
    active_home = _paths.write_home()
    guard_db = _resolve_guard_db_path(
        active_home, source_env, config=config, read_config_file=read_config_file
    )
    recovery_dir = _resolve_recovery_dir_path(active_home, source_env)
    monitor_db = _resolve_monitor_db_path(active_home, source_env)
    telemetry_db = _resolve_telemetry_db_path(active_home, source_env)
    companion_dir = _paths.companion_write_dir()
    capsules_dir = companion_dir / "capsules"
    settings = config
    if settings is None and read_config_file:
        with contextlib.suppress(Exception):  # The command that uses a setting reports this.
            from tokenpak.core.config_loader import read_current

            settings = read_current()

    def _setting(section: str, name: str) -> Any:
        found = settings.get(section) if isinstance(settings, Mapping) else None
        return found.get(name) if isinstance(found, Mapping) else None

    handoffs_dir = _resolve_handoff_dir(active_home, source_env, _setting("reroute", "handoff_dir"))
    execution_ledger = source_env.get("TOKENPAK_EXECUTION_LEDGER_DB")
    paks_dir = active_home / "paks"
    ctx_store = source_env.get("TOKENPAK_CTX_STORE", "").strip()
    ctx_db = Path(ctx_store) if ctx_store else active_home / "ctx_store.db"
    logs_dir = active_home / "logs"
    creds_file = active_home / "credentials.toml"
    debug_dir = active_home / "debug"
    vault_dir = _resolve_vault_index_path(source_env, _setting("vault", "index_path"))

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
        hard: str = _GOES,
    ) -> StoreRetentionRule:
        """*hard* says what ``uninstall --hard`` does with the store at its usual place."""
        inside = _in_active_home(location)
        if not inside:
            hard = _OUTSIDE
        elif location != active_home.joinpath(*legacy_parts):
            hard = _CHOSEN
        leg_path, leg_exists, leg_err = (
            _legacy_pair(active_home, source_env, *legacy_parts)
            if legacy_parts
            else (None, False, None)
        )
        present, err = _probe_exists(location)
        return StoreRetentionRule(
            store_id=store_id,
            name=name,
            purpose=purpose,
            location=str(location),
            exists=present,
            legacy_location=str(leg_path) if leg_path is not None else None,
            legacy_exists=leg_exists,
            stores_prompt_content=stores_prompt_content,
            retention=retention,
            redaction=redaction,
            removal=f"{removal} {hard}",
            exists_error=err,
            legacy_exists_error=leg_err,
            in_active_home=inside,
        )

    return (
        _entry(
            "tokenpak_guard_db",
            "TokenPakGuard store (spend_guard.db)",
            "Pending approval holds, approval decisions, and rolling budget reservations.",
            guard_db,
            ("spend_guard.db",),
            "temporary_while_pending_and_legacy_until_disposed",
            (
                "Current writes erase replay bodies atomically on approval, cancellation, "
                "retirement, or the next expiry sweep (at the start of the proxy, and with a "
                "request, at most every 300 seconds; an idle proxy makes none); decision metadata, scope, one-way "
                "hashes, and unsettled reservations stay. Legacy terminal replay bodies "
                "(including legacy expired rows later consumed or discarded) remain until "
                "explicit confirmed disposal; unsettled sessions stay protected. Settled and "
                "released reservations are deleted after 30 days by default."
            ),
            (
                "Credential headers are stripped before persistence. The Guard writer uses "
                "PRAGMA secure_delete=ON and opportunistic WAL truncation (retried on later "
                "sweeps if readers are busy). Offline disposal uses secure_delete=ON, "
                "PRAGMA temp_store=MEMORY before VACUUM, and reports scrub status explicitly."
            ),
            (
                "Stop proxy and run `tokenpak cleanup --guard-record=<pending_id> --apply` "
                "(or `<pending_id>@<store>` / `--guard-store=<path>` when multiple stores exist) "
                "for legacy terminal holds; rerun `tokenpak cleanup --scrub-guard --apply` if "
                "physical scrub was deferred while readers were active. Run "
                "`tokenpak cleanup --unfinished-spending --apply` to delete unsettled "
                "reservations older than 30 days. Ineligible rows (such as "
                "malformed or hash-mismatched records, or a stored request over 64 MiB) cannot be "
                "selectively disposed; "
                "if full removal is required after settling active holds, stop the proxy and "
                "delete spend_guard.db."
            ),
        ),
        _entry(
            "upstream_recovery",
            "Failed upstream send recovery records (recovery/upstream/)",
            "Metadata-only failure state, body SHA-256 digest, and byte length for interrupted sends.",
            recovery_dir,
            ("recovery", "upstream"),
            "no_for_new_records_legacy_files_may_contain_bodies",
            (
                "New records store metadata only (no prompt previews, URLs, headers, or error text). "
                "Pre-upgrade preview or full-body files may exist and require explicit confirmed "
                "minimization; `tokenpak cleanup --recovery-record` covers only the configured "
                "recovery directory, not a separate legacy home."
            ),
            "Raw prompt previews, query URLs, arbitrary headers, and exception text are omitted by the current writer.",
            (
                "Stop proxy and run `tokenpak cleanup --recovery-record=<name.json> --apply` "
                "to minimize legacy records in the configured directory, or delete resolved files directly."
            ),
            f"{_HARD} deletes the records, and names each other file.",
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
            (
                "Prompt and response bodies are never written to the ledger. Of the address of a "
                "request the query is not stored, except `?beta=true`. Rows of earlier versions keep "
                "their query."
            ),
            "Stop proxy and run `tokenpak cleanup --older-than=90d --apply`.",
        ),
        _entry(
            "execution_ledger",
            "Ledger of running requests (execution_ledger.db)",
            (
                "The newest request of each plan ID: IDs, a hash of it, the address, the state, the "
                "reason of a failure, times and the process."
            ),
            Path(execution_ledger).expanduser()
            if execution_ledger
            else active_home / "execution_ledger.db",
            ("execution_ledger.db",),
            "no",
            (
                "A new request with the same plan ID replaces the row. A start of the proxy deletes "
                "the rows of requests that ended more than 7 days ago."
            ),
            (
                "Has no body and no header. The query of the address is not stored, except "
                "`?beta=true`. Rows of earlier versions keep their query."
            ),
            "Stop TokenPak and delete the file.",
        ),
        _entry(
            "estimate_pairs",
            "Token estimates and provider counts (estimate_pairs.db)",
            "Numbers and fixed words about sent requests, if `estimate_pairs.enabled` is on.",
            active_home / "estimate_pairs.db",
            ("estimate_pairs.db",),
            "no",
            "At most 20,000 rows. A new row and each start of TokenPak remove rows over 90 days old.",
            "Has no text, session, path or file name. A model outside the catalog is `other`.",
            "Switch the setting off, stop TokenPak and delete `estimate_pairs.db`.",
        ),
        _entry(
            "telemetry_db",
            "Telemetry event store (telemetry.db)",
            "Local telemetry rollup metrics, token usage counters, and cost statistics when telemetry storage is enabled.",
            telemetry_db,
            ("telemetry.db",),
            "only_in_events_that_a_program_sends",
            "Retained locally until pruned or deleted by the user.",
            (
                "TokenPak itself stores aggregated metrics and metadata rather than raw prompt or "
                "response bodies. An event that a program sends to `tokenpak serve --telemetry` is "
                "stored whole, also with messages and an answer."
            ),
            "Stop TokenPak and delete the file.",
        ),
        _entry(
            "companion_state",
            "Companion session state (companion/)",
            (
                "Companion journal entries (journal.db), budget history (budget.db), the index of "
                "recall (recall.db), per-launch coordination folders (run/), signed handoffs "
                "(handoffs/), private Codex homes with what Codex keeps there (codex/), and records "
                "and copies of client settings that TokenPak changed (harnesses/, ownership/). "
                "TOKENPAK_COMPANION_JOURNAL_DIR does not move the last four: they stay in "
                "companion/ of the TokenPak home."
            ),
            companion_dir,
            ("companion",),
            "yes_journal_text_and_session_metadata",
            (
                "The text of the journal has no age limit: it stays until you delete the file. "
                "Ended launch folders are reclaimed by cleanup; unleased folders stay 14 days "
                "(90 days if created on another host)."
            ),
            (
                "Credential headers are excluded from companion records. In an entry that a client "
                "sends to the proxy, a complete key is replaced. TOKENPAK_DLP_MODE=warn and "
                "TOKENPAK_DLP_ENABLED=0 switch this off. Entries of earlier versions keep what "
                "they have."
            ),
            (
                "Stop the clients and delete `journal.db` with the files beside it "
                "(`journal.db-wal`, `journal.db-shm`, `journal.db.nonempty`) to remove the text of "
                "the journal. `tokenpak cleanup --apply` removes only ended launch folders."
            ),
            (
                f"{_HARD} deletes the rest, but keeps the journal, the budget history and the "
                "capsules, and names each other thing in it that stays."
            ),
        ),
        _entry(
            "session_titles",
            "Session titles (companion/titles/)",
            "The title of each session: up to 44 characters of its first prompt.",
            companion_dir / "titles",
            ("companion", "titles"),
            "yes_start_of_the_first_prompt",
            "No age limit. They stay until you delete them.",
            (
                "A prompt in which the scan finds a password, a token or a key gives no title. "
                "Titles of earlier versions keep what they have."
            ),
            "Delete files in this folder.",
        ),
        _entry(
            "handoff_notes",
            "Handoff notes between clients (companion/run/handoff/)",
            (
                "The last note that a client left for another one (current.json) and all notes "
                "(events.jsonl), up to 2,000 characters of each. The capsule of the session in "
                "companion/capsules/ has up to 4,000 characters of its latest note, and the "
                "journal has each note too. The lines "
                "HANDOFF_MARKER and SECRET_DECISION of a note are stored whole in each place, "
                "whatever their length."
            ),
            companion_dir / "run" / "handoff",
            ("companion", "run", "handoff"),
            "yes_text_of_the_notes",
            "No age limit: events.jsonl only grows.",
            (
                "A note with a complete provider key is refused and not stored. A client name with "
                "a key is left out. In the default mode a password alone is stored. "
                "TOKENPAK_DLP_MODE=warn and TOKENPAK_DLP_ENABLED=0 switch the check off. Notes of "
                "earlier versions keep what they have."
            ),
            "Stop the clients and delete this folder.",
        ),
        _entry(
            "session_capsules",
            "Session capsules (companion/capsules/)",
            "Persisted session capsules and compressed context snapshots created by companion capsule workflows.",
            capsules_dir,
            ("companion", "capsules"),
            "yes_session_context_snapshots",
            "Retained locally until removed by the user (not auto-pruned by `tokenpak cleanup`).",
            (
                "Stored locally; review contents before sharing or exporting. Capsules of earlier "
                "versions keep what they have, also a key."
            ),
            "Delete unneeded capsule files directly.",
            _STAYS,
        ),
        _entry(
            "handoffs",
            "Session Reroute handoffs (paks/handoffs/checked/)",
            "The newest continuation handoff of each session, generated on session reroute.",
            handoffs_dir,
            ("paks", "handoffs", "checked"),
            "yes_conversation_summaries",
            (
                "`tokenpak cleanup --apply` deletes an automatic handoff (reroute_*.pak.json) 30 "
                "days after TokenPak wrote it. Without this command it stays. A later handoff of "
                "the same session replaces the file, and the 30 days start again. If the check "
                "leaves the later one out, a record without text replaces the file, or the file goes."
            ),
            (
                "Every handoff passes the fail-closed credential check across raw, unescaped, "
                "and parsed JSON values; any finding or scan failure omits the handoff."
            ),
            "Delete files in this folder.",
        ),
        _entry(
            "transfers",
            "Confirmed transfers of held requests (paks/handoffs/checked/transfers/)",
            (
                "For each held request that you moved with `tokenpak reroute transfer`: the Pak, "
                "the first prompt of the new session, the session, the destination and times "
                "(transfer_*.json), and the state of the delivery (transfer_*.status.json)."
            ),
            handoffs_dir / "transfers",
            ("paks", "handoffs", "checked", "transfers"),
            "yes_conversation_summaries",
            (
                "No age limit. A later handoff or transfer replaces none of them. The file of a "
                "transfer that was stopped (staging_*.json) goes with a later transfer, after its "
                "request ended."
            ),
            (
                "The text passes the same credential check as each handoff. If it finds something, "
                "nothing is transferred."
            ),
            "Delete files in this folder. Then `--retrieve` cannot give the text again.",
        ),
        _entry(
            "agent_handoffs",
            "Handoffs between agents (handoffs/)",
            "What `tokenpak agent handoff` passes from one agent to another.",
            active_home / "handoffs",
            ("handoffs",),
            "yes_text_that_the_agent_gives",
            (
                "Expired handoffs are marked expired by `tokenpak cleanup --apply` (not "
                "auto-deleted). They end after 24 hours by default."
            ),
            (
                "A handoff with a complete provider key is refused and not stored. In the default "
                "mode a password alone is stored. TOKENPAK_DLP_MODE=warn and "
                "TOKENPAK_DLP_ENABLED=0 switch the check off. Handoffs of earlier versions keep "
                "what they have."
            ),
            "Delete files in this folder.",
            _STAYS,
        ),
        _entry(
            "paks",
            "Local Pak store (paks/)",
            "Imported and created Pak files carrying explicit retention.ttl and privacy.class metadata.",
            paks_dir,
            ("paks",),
            "yes_packed_context",
            (
                "No age limit: a Pak stays until you delete it. `pak create --ttl` (seconds, "
                "hours, days or weeks) sets an end, and after it `pak export` refuses the Pak. The "
                "`ttl_hint` of a Pak from version 1.41 or earlier is only a note, and "
                "`retention.ttl` (default by subtype) is a label that no program enforces."
            ),
            (
                "`pak create` and `pak export` refuse a key. `pak import` does not look for one. "
                "`privacy.class` is local_only in each Pak. It does not stop `pak export`, which "
                "writes to a folder that you choose, and it does not stop you from sharing the "
                "file. An unknown class stops `pak export`."
            ),
            "Delete unneeded `.pak.json` files.",
        ),
        _entry(
            "context_store",
            "Scoped lazy context store (ctx_store.db)",
            "Recipient-scoped context chunks and grant audit chain.",
            ctx_db,
            ("ctx_store.db",),
            "yes_recipient_scoped",
            (
                "Retained per grant scope; revoked grants remain blocked from resolution and reuse. "
                "If nobody can read an object any more, its body and its summary go: with a "
                "withdrawal at once, and with an end at the next writes to the store, a few in each. "
                "If another process reads the store at that moment, the text goes when the last "
                "reader has ended and TokenPak uses the store again. Names, times and the audit stay. "
                "If you put an older copy of the file back, what you withdrew later can be read again."
            ),
            (
                "Enforces recipient grant claims and audit-chain integrity. An object with a "
                "complete provider key is refused and not stored. In the default mode a password "
                "alone is stored. TOKENPAK_DLP_MODE=warn and TOKENPAK_DLP_ENABLED=0 switch the "
                "check off. Objects of earlier versions keep what they have."
            ),
            (
                "`tokenpak context store withdraw --store FILE --sha256 ID --writer NAME` removes an "
                "object (`--scope FILE` for one of `context view --store`). The Python library "
                "withdraws a signed handoff (`revoke_handoff`). Or stop TokenPak and delete the file."
            ),
        ),
        _entry(
            "proxy_logs",
            "Proxy access logs (logs/)",
            (
                "Per-request metadata log lines (timestamps, endpoints, status, client address). A "
                "program that uses the error log of the Python library writes errors-<date>.jsonl "
                "here, with the text of its errors. These files are packed after 7 days (archive/) "
                "and stay."
            ),
            logs_dir,
            ("logs",),
            "only_in_errors_that_a_program_logs",
            (
                "A new file each day. With its first request of a day, the proxy deletes its files "
                "that are older than `logging.retention_days` (default 30 days)."
            ),
            "DLP findings log rule IDs and counts only; secret text and scanner error text are never logged.",
            "Delete files in this folder.",
            f"{_HARD} deletes the files that TokenPak writes there, and names each other file.",
        ),
        _entry(
            "start_log",
            "Log of the proxy process (proxy-startup.log)",
            "What the proxy that `tokenpak setup --start` starts prints in its whole life.",
            active_home / "proxy-startup.log",
            ("proxy-startup.log",),
            "no",
            "Has no size limit. The next `tokenpak setup --start` begins a new file.",
            (
                "Warnings and errors by default. TOKENPAK_LOG_LEVEL=info and debug add lines of "
                "TokenPak about its own work. No level writes a query or a header of a provider."
            ),
            "Stop the proxy and delete the file.",
        ),
        *(
            _entry(
                f"{command}_logs",
                f"Logs of `tokenpak {command}` ({command}/logs/)",
                (
                    "Each prompt that a run sent and each whole answer. The numbers are in "
                    f"`{command}/results/`. Scenarios in `prove/scenarios/` and "
                    "`prove/providers.yaml` are your own files."
                ),
                active_home / command / "logs",
                (command, "logs"),
                "yes_whole_prompts_and_answers",
                "No age limit. They stay until you delete them.",
                "None: the text is stored as it was sent and received.",
                "Delete files in this folder.",
                f"{_HARD} deletes the logs of runs, and names each other file.",
            )
            for command in ("prove", "test")
        ),
        _entry(
            "dispatch_runs",
            "Runs of `tokenpak dispatch` (dispatch/runs.db)",
            "Jobs, plans, decisions and results of each run.",
            active_home / "dispatch" / "runs.db",
            ("dispatch", "runs.db"),
            "yes_text_of_the_jobs",
            "No age limit. The rows stay until you delete the file.",
            "None: the text is stored as you give it.",
            "Stop TokenPak and delete the file.",
        ),
        _entry(
            "credentials_store",
            "Local provider credentials (credentials.toml)",
            "Provider API keys explicitly added via `tokenpak creds add`.",
            creds_file,
            ("credentials.toml",),
            "no_credentials_only",
            "Retained until removed by the user.",
            (
                "Written owner-only: mode 0600, and on Windows access rights for you, the system "
                "and administrators, which a file of an earlier version gets at the next write. If "
                "Windows cannot set them, the file is written with the rights of its folder. "
                "`tokenpak creds doctor` reports a file that others can read. Not encrypted. "
                "Excluded from diagnostic reports and telemetry exports."
            ),
            (
                "Remove entries via `tokenpak creds` or delete `credentials.toml`. `tokenpak home "
                "migrate` can leave older keys beside it in `credentials.toml.legacy`."
            ),
            f"{_HARD} deletes both first.",
        ),
        _entry(
            "diagnostic_reports",
            "Local diagnostic reports (debug/)",
            (
                "Local-only sanitized troubleshooting reports (`diagnostic_report.v0`). A program "
                "that uses the Python library can store a request here too, encrypted or as a hash "
                "(TOKENPAK_DEBUG_CAPTURE). The key is in the same folder (.key), unless "
                "TOKENPAK_DEBUG_CAPTURE_KEY gives one."
            ),
            debug_dir,
            ("debug",),
            "no_allowlisted_diagnostics",
            "Local-only until removed by the user.",
            "A report hard-rejects prompt/secret keys, normalizes home paths, and applies DLP redaction.",
            "Delete files in this folder.",
            _STAYS,
        ),
        _entry(
            "vault_registry",
            "Index of `tokenpak index` (registry.db)",
            (
                "Text chunks of the files that you index. If only the project in which you start "
                f"the command has this file ({_paths.LEGACY_DIRNAME}/registry.db), TokenPak uses "
                "that one, unless "
                "TOKENPAK_HOME is set."
            ),
            _registry_db(),
            ("registry.db",),
            "indexed_workspace_files",
            "No age limit. If you index a changed file again, its new text replaces the old one.",
            "None: the text is stored as it is in the file.",
            "Stop TokenPak and delete the file.",
        ),
        _entry(
            "routing_ledger",
            "Ledger of model choices (routing_ledger.db)",
            (
                "For each event that a program sends to `tokenpak serve --telemetry`, and each "
                "request that it gives to the router of the Python library: the model, numbers and "
                "the first 200 characters of the query. If only the project in which TokenPak "
                f"starts has this file ({_paths.LEGACY_DIRNAME}/routing_ledger.db), it uses that one."
            ),
            _routing_ledger_db(),
            ("routing_ledger.db",),
            "yes_first_200_characters",
            "No age limit. The rows stay until you delete the file.",
            "None: the text is stored as it is given.",
            "Stop TokenPak and delete the file.",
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
            "Delete the vault index directory.",
        ),
        _entry(
            "task_files",
            "Files of optional functions and of the Python library",
            (
                "Written only when you or a program use the function: "
                "agents.json, artifacts/, artifacts.db, cache_store.json, case_memory.json, "
                "compression_dict.json, debug.log, demo_events.jsonl, entries/, error_patterns.json, "
                "examples/, failure_signatures.json, hooks/, index.json, instruction_table.json, "
                "learning.json, macros/, memory.db, memory_promoter.json, pinned_blocks.json, "
                "precondition_failures.jsonl, preconditions.json, recipes/, replay.db, "
                "requests.jsonl, retry_events.jsonl, retry_state/, runbooks/, scheduled.json, "
                "shadow_observations.jsonl, skills/, templates/, trigger_log.json, triggers.json, "
                "triggers.yaml, vault/, vault_index.json, workflow_stats.json, workflows/."
            ),
            active_home,
            (),
            "can_hold_text_that_you_or_the_program_give",
            "No age limit. They stay until you delete them.",
            "None: the text is stored as it is given.",
            "Delete the files that you do not need.",
            f"{_HARD} names what it keeps.",
        ),
        _entry(
            "settings_and_counters",
            "Settings, sign-ins, counters and state of TokenPak",
            (
                "Settings: config.yaml and its old copies (config.yaml.bak, .bak2 ...), config.json, "
                "budget_config.yaml, debug.json, fleet.yaml, "
                "footer.json, goals.yaml, alert_settings.json, memory-optimization.json, "
                "memory-optimization.preimage.json, pricing.json, routes.toml, routes.yaml, "
                "vault.yaml. "
                "Sign-ins: auth-profiles.json, dashboard_token, license.json. "
                "Numbers: attribution_history.json, baselines.json, calibration.json, "
                "compression_events.jsonl, cost.db, data/ (models, accounts of the web API in the "
                "Python library), goal_state.json, history.jsonl, metrics.db, "
                "metrics_buffer.jsonl, prove/results/ and test/results/ (runs, also the text of an "
                "error), retrieval_watchdog_history.json, stability_scores.json, "
                "telemetry/ (30 days), usage.db, usage_spool. "
                "State and logs: .seen_intro, alert_state.json, cache/, cooldowns.json, "
                "fingerprint_cache/, incidents.log, install_id, locks/, openclaw_sessions.json, "
                "pro/ (state of TokenPak Pro), proxy.log, proxy.pid, run/ (proxy.lock, empty), tunnels/, update_check.json, watchdog.log, windows-env.json."
            ),
            active_home,
            (),
            "no",
            "Most have no age limit. They stay until you delete them.",
            "A sign-in file holds a token. Do not share it.",
            "Stop TokenPak and delete them.",
            f"{_HARD} names what it keeps.",
        ),
        *(
            _entry(
                f"chosen_{variable.removeprefix('TOKENPAK_').lower()}",
                f"The place that {variable} gives",
                content,
                Path(source_env[variable].strip()).expanduser(),
                (),
                "see_the_entry_of_the_usual_place",
                "As at the usual place.",
                "As at the usual place.",
                "Stop TokenPak and delete it.",
            )
            for variable, content in _CHOSEN_PLACES.items()
            if source_env.get(variable, "").strip()
        ),
        StoreRetentionRule(
            store_id="task_message_store",
            name="Task message store (companion pilot)",
            purpose=(
                "Direct messages between tasks, and references to client messages. Off: only a "
                "trusted host can create it."
            ),
            location="No default place. The host chooses the path.",
            exists=None,
            legacy_location=None,
            legacy_exists=False,
            stores_prompt_content="direct_messages_only_references_hold_no_text_title_or_path",
            retention=(
                "References end after 30 days or with the source permission, whichever is first, "
                "and are cleared at the next use. Direct messages stay until the host deletes them."
            ),
            redaction="None for direct messages, which are plain text. References hold no text.",
            removal=(
                "The host clears the references with `remove(path)`, or deletes the database and "
                "its side files."
            ),
            exists_error="the host chooses the path",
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
    stores = managed_stores(env=source_env, config=config, read_config_file=read_config_file)
    return {
        "schema_version": POLICY_SCHEMA_VERSION,
        "inventory_scope": "primary_managed_stores",
        "redaction": asdict(redaction),
        "homes": _legacy_home_inventory(active_home, source_env),
        "stores": [asdict(store) for store in stores],
        "transfer_and_export_controls": {
            "unknown_scanner_mode": "reject_fail_closed_before_transfer",
            "default_block_scope": _DEFAULT_BLOCK_SCOPE,
            "runtime_enforcement": (
                "HTTP proxy, WebSocket proxy, and experimental async proxy enforce fail-closed "
                "DLP mode validation and active outbound scanning; Session Reroute handoffs "
                "enforce the fail-closed credential check; diagnostic reports enforce allowlisted "
                "fields, path normalization, and DLP redaction."
            ),
            "programmatic_policy_helper": (
                "tokenpak.security.retention_policy.check_transfer_allowed validates scanner "
                "modes, destination allowlists, privacy_class/recipient_scope boundaries, and "
                "secret scanning/redaction for programmatic transfer/export callers."
            ),
            "command_exports": (
                "`telemetry export` and the CSV export of `cost` replace a high-confidence secret "
                "in the provider, model, agent and status fields, in every scanner mode. So do "
                "the CSV and JSON exports of the dashboard and the CSV exports of the budget and of "
                "the usage entries. `goals export`, the export of a trace (except its IDs) and "
                "the alerts replace it in every text. The fingerprint sync replaces it in a message role "
                "and in the model hint. `pak "
                "create` and `pak export` refuse a provider key, a cloud key or a private key, "
                "unless `--allow-secrets` is given, and warn of the others. `pak export` also "
                "refuses a Pak after the end that `pak create --ttl` set, or with an unknown privacy "
                "class."
            ),
            "handoffs": (
                "Session Reroute omits the handoff when the credential check finds a credential or "
                "the scan fails. `tokenpak agent handoff`, `tokenpak context store put`, `context "
                "hook`, `context view --store` and the signed handoffs, HandoffWire, SharedVault "
                "and team templates of the Python library refuse a complete provider key, like a "
                "handoff note. TOKENPAK_DLP_MODE=block refuses each other secret too. With redact, "
                "a handoff or a block of the SharedVault gets a mark in its place, and the others, "
                "which must stay byte for byte, are refused. warn and TOKENPAK_DLP_ENABLED=0 "
                "switch this check off."
            ),
            "workspaces": (
                f"TOKENPAK_HOME sandboxes writes; legacy ~/{_paths.LEGACY_DIRNAME} homes are inventoried "
                "read-only via bounded known-name checks and never silently merged or purged."
            ),
        },
        "outside_managed_storage": [asdict(item) for item in OUTSIDE_MANAGED_STORAGE_DISCLOSURES],
    }


def _dlp_mode_error() -> Optional[str]:
    """Why the configured scanner mode is refused, or ``None``."""
    try:
        resolve_dlp_mode(read_config_file=True)
    except InvalidDLPModeError as exc:
        return str(exc)
    return None


def _high_confidence_scanner() -> DLPScanner:
    """A scanner of the high-confidence rules alone, also when provider scanning is off.

    ``check_transfer_allowed`` acts on all rules, so a telephone number stops it too.
    """
    scanner = DLPScanner(mode="redact", pii_email=False)
    scanner._rules = [r for r in scanner._rules if r.severity in HIGH_CONFIDENCE_SEVERITIES]
    return scanner


#: The escapes of JSON, also those of a JSON text inside another one: ``\\n``, ``\\\\u0041``.
_ESCAPES = re.compile(r"(?<!\\)\\+(?:u([0-9a-fA-F]{4})|([nrtbf\"/]))")
_ESCAPED = {"n": "\n", "r": "\r", "t": "\t", "b": "\b", "f": "\f"}


def _without_escapes(text: str) -> str:
    for _ in range(4):  # An escape can give the backslash of the next one.
        plain = _ESCAPES.sub(
            lambda m: chr(int(m[1], 16)) if m[1] else _ESCAPED.get(m[2], m[2]), text
        )
        if plain == text:
            break
        text = plain
    return text


#: A name that makes its value a secret, and ``name: [`` or ``"name": [`` in a text, also
#: with the escapes of JSON inside JSON, or with a list that is a text itself. A
#: placeholder after a name is no list. Also ``name: "``, for a value with escapes.
_SECRET_NAME = re.compile(
    r"(?ai)(?:key|secret(?:_base)?|pass(?:word|wd|phrase)?|pwd|token|authorization)(?: /)?\Z"
)
#: Of these, the names of a key that has no start of its own, so that only they tell.
_KEY_NAMES = r"(?ai)(?:aws[_-]?secret(?:[_-]?access)?[_-]?key|secret[_-]?access[_-]?key)"
_KEY_NAME = re.compile(rf"{_KEY_NAMES}(?<!REDACTED:aws-secret-key)")
#: Behind the name of an AWS secret key: the value stands in a list or an object of that name.
_NOT_RIGHT_AFTER = " /"
_NAME_OF_KEY = re.compile(_KEY_NAMES + r"\W*\Z")
#: The form of its value, and how far behind the name it counts.
_KEY_SHAPE = re.compile(r"(?<![\w/+])[0-9A-Za-z/+]{40}(?![\w/+=]|\.\w)")
_FAR_FROM_A_NAME = 1000
#: A path of whole words can have this form: ``src/services/v2/AuthenticationController``.
#: Of a million random keys, seven read like this.
_PATH_OF_WORDS = re.compile(
    r"(?:(?>[A-Z][a-z]{2,}|[a-z]{3,}|(?<![0-9A-Za-z])[a-z]{2}(?![0-9A-Za-z])|[A-Z]{2,}"
    r"|v?[0-9]{1,4})+(?:/|\Z))+\Z"
)
_LIST_START = (
    r"(?<![\w.\-])(?P<name>[\w.\-]{1,128})(?:\\{0,31}['\"])?\s{0,32}(?:=>|:=|[=:])"
    r"(?:\s|\\{1,31}[nrt]){0,32}"
    r"(?:(?:\\{0,31}['\"]\s{0,32})?\[(?!REDACTED:)|(?P<single>\\{0,31}['\"]))"
)
_NAMED_LIST = re.compile(_LIST_START)
#: The parts of such a list: another name with a list, a bracket, a quote, a plain value.
_LIST_PART = re.compile(
    r"(?:\\{0,31}['\"])?" + _LIST_START + r"|(?P<bracket>[\[\]{}])|(?P<quote>\\{0,31}['\"])"
    r"|(?P<plain>[^\s,\[\]{}'\"\\][^\s,\[\]{}\"\\]*)|\\+[nrt]?|[\s,]+"
)
#: No rule finds a shorter value.
_SHORTEST_SECRET = 8
#: The end of a name says what its value is. Each item of a list is read with its name, so a
#: long name would take quadratic time.
_NAME_END = 200
_PLAIN_NUMBER = re.compile(r"[+\-]?[0-9.]+(?:[eE][+\-]?[0-9]+)?")


def _end_of_text(text: str, start: int, quote: str) -> int:
    """Where the text that began before *start* with *quote* has its closing quote, or -1.

    ``\\"`` closes a text of JSON inside JSON; a quote in that text has more backslashes.
    """
    slashes = len(quote) - 1
    for found in re.compile(r"(?<!\\)\\*" + quote[-1]).finditer(text, start):
        more = len(found[0]) - 1 - slashes
        if more >= 0 and more % (2 * slashes + 2) == 0:
            return found.end() - len(quote)
    return -1


def _redact_named(scanner: DLPScanner, name: str, text: str) -> str:
    """*text* without what is a secret because it is the value of *name*."""
    is_far, name = name.endswith(_NOT_RIGHT_AFTER), name.removesuffix(_NOT_RIGHT_AFTER)

    def places(value: str) -> Iterator[tuple[int, int, str]]:
        for before, after in ((f"{name}: ", ""), (f'"{name}": "', '"')):
            whole = before + value + after
            found = _places(scanner, whole)
            if is_far:
                found = [place for place in found if place[2] != "aws-secret-key"]
            for first, last, rule_id in found + _hidden_keys(scanner, whole):
                if last > len(before):
                    first, last = first - len(before), last - len(before)
                    yield max(first, 0), min(last, len(value)), rule_id

    if "\\" in text and _SECRET_NAME.search(name):
        plain = _without_escapes(text)
        if plain != text:
            for _, _, rule_id in places(plain):
                return f"[REDACTED:{rule_id}]"  # Its place in *text* is not known.
    parts, done = [], 0
    for first, last, rule in sorted(places(text), key=lambda place: place[0]):
        if last > done:
            if first >= done:
                parts += [text[done:first], f"[REDACTED:{rule}]"]
            done = last
    return "".join([*parts, text[done:]])


def _key_name(name: str, outer: str = "") -> str:
    """*name* if it says that its value is such a key, else *outer*, the last one that did.

    ``{"aws_secret_access_key": {"value": "<key>"}}``: only the outer name tells it.
    """
    return name[-128:] if _NAME_OF_KEY.search(name[-128:]) else _above(outer)


def _above(name: str) -> str:
    """*name* for a value that does not stand right after it, but in a list or an object.

    The rule of the scanner takes the first 40 characters right after such a name for a key.
    At any other place only the exact form counts (``_keys_after_a_name``).
    """
    if name.endswith(_NOT_RIGHT_AFTER) or not _NAME_OF_KEY.search(name[-128:]):
        return name
    return name[-128:] + _NOT_RIGHT_AFTER


def _list_values(text: str, name: str = "") -> Iterator[tuple[int, int, str, bool]]:
    """Each value in a list after its name in *text*: ``"x-api-key": ["..."]``.

    As its start, its end, the name, and whether it is a text right after the name, in no
    list. This goes through the text once and does not need complete JSON. *name* is the
    name of the whole text.
    """
    whole, at = name if _SECRET_NAME.search(name) else "", 0
    around: list[tuple[str, str]] = []  # Each open bracket, with the name of its values.
    not_closed: set[str] = set()
    while at < len(text):
        if around or whole:
            found = _LIST_PART.match(text, at)
        else:
            found = _NAMED_LIST.search(text, at)
            if found is None:
                break
        if found is None:
            at += 1
            continue
        at = found.end()
        part = found.groupdict()
        current = around[-1][1] if around else whole
        if part["single"]:
            named = _SECRET_NAME.search(part["name"])
            current = part["name"] if named else _above(_key_name(current))
            if not (around or whole or current):
                continue
        if part["name"] and not part["single"]:
            around.append(("[", part["name"] if _SECRET_NAME.search(part["name"]) else ""))
            if not whole and not around[0][1]:
                around.clear()  # Not in a list with the name of a secret.
        elif bracket := part.get("bracket"):
            if bracket in "[{":
                around.append((bracket, current if bracket == "[" else _above(_key_name(current))))
            elif around and around[-1][0] == {"]": "[", "}": "{"}[bracket]:
                around.pop()
        elif part["single"] or part.get("quote") or part.get("plain"):
            first, last = found.span()
            if quote := part["single"] or part.get("quote"):
                first = last
                last = -1 if quote in not_closed else _end_of_text(text, first, quote)
                if last < 0:
                    not_closed.add(quote)
                    continue  # What follows counts as a plain value.
                at = last + len(quote)
            elif _PLAIN_NUMBER.fullmatch(part["plain"]):
                continue
            if last - first >= _SHORTEST_SECRET:
                single = bool(part["single"])
                yield first, last, current if single else _above(current), single


def _redact_lists(scanner: DLPScanner, text: str, name: str = "") -> str:
    """*text* without a secret in a list after its name. *name* is that of the whole text."""
    parts, done = [], 0
    for first, last, current, single in _list_values(text, name):
        value = new = text[first:last]
        if current and ("\\" in value or not single):
            new = _redact_named(scanner, current, value)
        if "[" in value or "\\" in value:
            new = _redact_lists(scanner, new, current if "[" in value else "")
        if new != value:
            parts += [text[done:first], new]
            done = last
    return "".join([*parts, text[done:]])


#: Data in a text: ``{"raw": "{\\"token\\": ...}"}``. More levels than this are not read.
_DATA_START = re.compile(r"[\ufeff\s]*[\[{\"]")
_MOST_LEVELS = 8


def _each_value(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    """An object of JSON. A name that stands there twice has a list of its values."""
    values: dict[str, list[Any]] = {}
    for key, value in pairs:
        values.setdefault(key, []).append(value)
    return {key: found[0] if len(found) == 1 else found for key, found in values.items()}


def _data_in(text: str, level: int) -> Any:
    """The object, the list or the text that *text* is in JSON, or ``None``.

    The check of a note and the replacement both read a text with this. *level* counts how
    often a text was read out of another one.
    """
    if level >= _MOST_LEVELS or not _DATA_START.match(text):
        return None
    try:
        return json.loads(
            text.lstrip("\ufeff"),
            strict=False,
            object_pairs_hook=_each_value,
            parse_int=lambda digits: int(digits) if len(digits) < 4000 else digits,
        )
    except (ValueError, RecursionError):
        return None


#: What joins a key to the words of a name. The scanner takes it as a part of a word: in a
#: request, a long random text can have the start of a key after it by chance.
_JOINTS = ("_", "-")
#: Keys of one length. Such a key ends there, also when a joint follows.
_KEY_LENGTHS = {"aws-access-key": 20, "google-api-key": 39}
#: A pattern sees no more than this of a joined key. The rest goes as well.
_LONGEST_JOINED = 1024
_WORD_END = re.compile(r"[A-Za-z0-9_\-]*")
_JOINED_REST = re.compile(r"[A-Za-z0-9_\-.+/=]*")


#: Each fixed start of a key, with its rule and the length of the key or 0.
_KEY_STARTS = [
    (needle.decode("ascii"), rule, _KEY_LENGTHS.get(rule.rule_id, 0))
    for rule in _RULES
    if rule.pattern.pattern.startswith(_START) and rule.severity in HIGH_CONFIDENCE_SEVERITIES
    for needle in rule.needles
]


_FIXED_STARTS = {rule.rule_id for _, rule, _ in _KEY_STARTS}


#: The starts that have a capital letter, for a name that was stored in lower case.
_LOWERED = {
    word.lower(): (word, re.compile(rule.pattern.pattern, re.IGNORECASE), rule, length)
    for word, rule, length in _KEY_STARTS
    if word != word.lower()
}
_LOWERED_START = re.compile(
    r"(?<![A-Za-z0-9])(?:" + "|".join(map(re.escape, _LOWERED)) + ")", re.IGNORECASE
)
#: A longer text is no name.
_LONGEST_NAME = 512


def _redact_lowered(text: str) -> str:
    """*text*, if it is a name, without a key in lower case.

    The ingest stores a provider in lower case. An AWS key ID has only capitals, so anybody
    can read it from that. The scan of a request does not look for this.
    """
    if len(text) > _LONGEST_NAME:
        return text
    parts, done = [], 0
    for start in _LOWERED_START.finditer(text):
        at = start.start()
        word, pattern, rule, length = _LOWERED[start[0].lower()]
        if at < done or start[0] == word:
            continue  # The scanner looked at this one itself.
        ends = length and text.startswith(_JOINTS, at + length)
        match = pattern.match(text[at : at + length] if ends else text[at:])
        if match is None or not (rule.accept is None or rule.accept(match)):
            continue
        if word in ("ASIA", "ABIA", "ACCA") and not re.search("[0-9]", match[0]):
            continue  # A word: "asiapacificnortheast" has the length of a key ID.
        parts += [text[done:at], f"[REDACTED:{rule.rule_id}]"]
        done = at + match.end()
    return "".join([*parts, text[done:]])


#: As ``_LOWERED_START``, also after an escape such as ``\\n``.
_LOWERED_ANYWHERE = re.compile("|".join(map(re.escape, _LOWERED)), re.IGNORECASE)
#: A text in JSON with its quotes. The end of all counts too, so no text is read twice.
_JSON_STRING = re.compile(r'"[^"\\]*(?:\\.[^"\\]*)*(?:"|\\?\Z)', re.DOTALL)


def _is_json_record(text: str) -> bool:
    if text.lstrip()[:1] not in ("{", "["):
        return False
    try:
        json.loads(text, parse_int=str)
    except (ValueError, RecursionError):
        return False
    return True


def _redact_lowered_in(found: re.Match[str]) -> str:
    """A name inside a stored record. Only a text with a key changes, nothing around it."""
    text = _redact_lowered(found[0])
    if "\\" not in text:
        return text
    try:
        value = json.loads(text, strict=False)
    except ValueError:
        return text
    clean = _redact_lowered(value)
    return text if clean == value else json.dumps(clean)


def _joined_keys(text: str, *, by_chance: bool = True) -> list[tuple[int, int, str]]:
    """The keys with a fixed start that are joined to a name: ``model_<key>``, ``<key>_x``.

    Each as its start, its end and its rule. The scan of a request does not find them. After
    a "-", a pattern can refuse a key inside a long random text. *by_chance* takes that too.
    """
    found: list[tuple[int, int, str]] = []
    for word, rule, length in _KEY_STARTS:
        if word not in text:
            continue
        at, done, refused = text.find(word), 0, 0
        while at >= 0:
            match, offset = None, 0
            ends = length and text.startswith(_JOINTS, at + length)
            if at < done or (at < refused and text[at - 1] == "-"):
                pass
            elif at and text.startswith(_JOINTS, at - 1):
                # Nothing stands before the key in its own text.
                part = text[at : at + (length if ends else _LONGEST_JOINED)]
                match, offset = rule.pattern.match(part), at
                if match is None and word == "eyJ":
                    # Each later start in the same word fails too, unless the word is so
                    # long that its end was not seen.
                    end = _WORD_END.match(text, at).end()  # type: ignore[union-attr]
                    done = end if end < at + _LONGEST_JOINED else end - _LONGEST_JOINED
            elif ends:
                match = rule.pattern.match(text, at, at + length)
            if match and not by_chance and not length and text[at - 1 : at] == "-":
                refused = offset + match.end()  # Or this one and each that it holds.
                match = rule.pattern.match(text, at) and match
            if match is not None and (rule.accept is None or rule.accept(match)):
                first, last = (offset + place for place in _span(rule, match))
                if last >= at + _LONGEST_JOINED - 2:  # A pattern can leave out a last dot.
                    last = _JOINED_REST.match(text, last).end()  # type: ignore[union-attr]
                found.append((first, last, rule.rule_id))
                done = last
            at = text.find(word, at + 1)
    return found


#: The marks of Markdown before and after a word. Those inside it, or in ``a.-b``, can belong to
#: it. One "-" joins words, and marks alone are a masked value.
_MARK = r"(?:[_*~`]|-(?=-)|(?<=-)-(?!-))"
_MARKDOWN = re.compile(
    rf"(?<![\w\-*~`])(?<![\w\-*~`]\.){_MARK}+(?!{_MARK}|\s|\Z)"
    rf"|(?<=[^\w\s\-*~`:=]){_MARK}+(?=\s|\Z)|(?<=[:=])[_*~`]{{1,2}}(?=[ \t])"
    rf"|(?<=[A-Za-z0-9]){_MARK}+(?!\.?[\w\-*~`])",
    re.ASCII,
)
#: All other signs count too for the rules of a key. For the rule of a password, quotes and
#: brackets tell what is an example.
_SIGNS = re.compile(
    r"(?<![^/+=:\s])(?<![^/+=:\s]\.)[^A-Za-z0-9/+=:\s]+"
    r"|(?<=[A-Za-z0-9])[^A-Za-z0-9/+=:\s]+(?!\.?[^/+=:\s])",
    re.ASCII,
)
#: The rules of a key, with the words that a text needs for them, in lower case.
_KEY_RULES = [
    (rule, [word.decode("ascii").lower() for word in rule.needles])
    for rule in _RULES
    # ``_keys_after_a_name`` finds the other one, with the end of the key.
    if rule.rule_id in _FIXED_KEY_RULES - {"aws-secret-key"}
]


def _without_marks(marks: re.Pattern[str], text: str) -> str:
    return marks.sub(lambda around: " " * len(around[0]), text)


def _places(scanner: DLPScanner, text: str) -> list[tuple[int, int, str]]:
    """The start, the end and the rule of each secret that *scanner* finds in *text*."""
    return [(match.start, match.end, match.rule_id) for match in scanner.scan(text)]


_QUOTE, _NEW_LINE = r"\\*[\"']", r"(?:\r?\n|(?:\\+r)?\\+n)"  # Also in JSON.
_ASSIGN = rf"(?:{_QUOTE})?\]?[ \t]{{0,32}}(?:=>|:=|[:=])[ \t]{{0,32}}"
#: The rest of an assignment that is complete on its line: ``name: ""``, ``name=${OLD}``, or
#: ``name=`` alone. After ``name:`` alone, the value can stand below it.
_COMPLETE = re.compile(
    rf"(?:{_ASSIGN}(?:(?P<quote>{_QUOTE})[^\"'\\\r\n]{{0,200}}(?P=quote)|[\w.$%~/+\-]{{1,200}}"
    r"|\$?\{{1,2}[^{}\r\n\\]{0,80}\}{1,2}|<[^<>\r\n\\]{0,80}>)|[ \t]{0,32}=)[ \t]{0,32}"
    rf"(?=[,;)}}\]#]|{_NEW_LINE}|\Z)"
)
#: The name of the value that comes next, and the names that do not tell what a value is.
_NEXT_VALUE = re.compile(
    rf"(?:[,;{{(\[]|{_NEW_LINE})[ \t]{{0,32}}(?:(?:export|set|-)[ \t]{{1,4}})?(?:{_QUOTE})?"
    rf"(?P<name>[\w.\-]{{1,64}}){_ASSIGN}[(\[]?(?:{_QUOTE})?\Z"
)
_OPEN_NAME = re.compile(
    r"(?i)aws|key|secret|token|pass|cred|auth|value|backup|old|prev|prod|staging"
)


def _is_of_another_name(text: str, at: int) -> bool:
    """Whether the value at *at* has a name of its own: ``PUBLIC_URL: "<value>"``."""
    found = _NEXT_VALUE.search(text, max(0, at - 120), at)
    return found is not None and not _OPEN_NAME.search(found["name"])


def _keys_after_a_name(text: str) -> Iterator[tuple[int, int, str]]:
    """Each text with the form of an AWS secret key not far behind the name of one.

    No matter what stands between them: brackets, YAML with comments, the code of any language
    or a sentence. Such a key has no start of its own, so nothing else tells what it is.
    """
    done = 0
    for name in _KEY_NAME.finditer(text):
        start, end = max(name.end(), done), name.end() + _FAR_FROM_A_NAME
        for key in _KEY_SHAPE.finditer(text, start, end + 42):
            if key.end() <= end and not _PATH_OF_WORDS.match(key[0]):
                yield *key.span(), "aws-secret-key"
                done = key.end()
        done = max(done, end - 41)


def _without_other_settings(
    text: str, keys: list[tuple[int, int, str]]
) -> list[tuple[int, int, str]]:
    """*keys* of ``_keys_after_a_name`` without the values of another setting.

    After ``AWS_SECRET_ACCESS_KEY=`` alone, or with its value, ``PUBLIC_URL=<value>`` is no key.
    """
    names: list[tuple[int, int]] = []  # The end of each name, and of its complete assignment.
    for name in _KEY_NAME.finditer(text) if keys else ():
        if not names or name.end() > names[-1][1]:  # Not inside the value of the last one.
            complete = _COMPLETE.match(text, name.end())
            names.append((name.end(), complete.end() if complete else 0))
    kept = []
    for key in keys:
        value = names[bisect_right(names, (key[0], len(text))) - 1][1]
        if not 0 < value <= key[0] or not _is_of_another_name(text, key[0]):
            kept.append(key)
    return kept


def _hidden_keys(
    scanner: DLPScanner, text: str, *, by_chance: bool = True, relaxed: bool = False
) -> list[tuple[int, int, str]]:
    """The secrets that *scanner* does not find for what stands around them.

    This is a name (``_joined_keys``), a level between the name and the key, or marks:
    ``aws_secret_access_key: **<key>**``. With *relaxed*, the value of another setting is none.
    """
    found, lowered = _joined_keys(text, by_chance=by_chance), text.lower()
    plain = _without_marks(_MARKDOWN, text)
    named = [key for key in _keys_after_a_name(plain) if _is_complete_key(key[2], plain, *key[:2])]
    found += _without_other_settings(plain, named) if relaxed else named
    if plain != text:
        found += [place for place in _places(scanner, plain) if place[2] != "aws-secret-key"]
    rules = [rule for rule, words in _KEY_RULES if any(word in lowered for word in words)]
    if rules:
        keys = DLPScanner(mode="redact", pii_email=False)
        keys._rules = rules
        # Only a complete key: after ``aws_secret_access_key: ""`` a checksum can follow.
        found += [
            place
            for place in _places(keys, _without_marks(_SIGNS, text))
            if _is_complete_key(place[2], text, *place[:2])
        ]
    return found


#: A text after the start of a key that does not read like the words of a file name.
_NO_WORDS = re.compile(_NOT_WORDS)


def _is_complete_key(rule_id: str, text: str, first: int, last: int) -> bool:
    """``_is_fixed_key`` for a place in *text*, also with marks or a name joined after the key.

    A pattern takes those as a part of the key, and a key can end in ``_`` or ``-`` itself.
    """
    if _is_fixed_key(rule_id, text[first:last], text[last : last + 1]):
        return True
    if rule_id.startswith("aws-"):  # Its pattern has the length. This one is an example.
        return False
    value = text[first : last + text.startswith(_JOINTS, last)]
    # A joint inside the fixed start, as in ``xapp-``, is no end of a key.
    start = next((len(word) for word, rule, _ in _KEY_STARTS if value.startswith(word)), 0)
    joints = islice(re.compile("[_-]").finditer(value, start), 16)
    return any(
        _is_fixed_key(rule_id, value[:end]) and _NO_WORDS.match(value[start:end].rpartition(".")[2])
        for end in (*(joint.start() for joint in joints), len(value))
    )


def _secrets(
    scanner: DLPScanner, text: str, *, by_chance: bool = True, relaxed: bool = False
) -> set[tuple[str, bool]]:
    """The rule of each secret in *text*, and whether it is a complete key."""
    return {
        (rule_id, _is_complete_key(rule_id, text, first, last))
        for first, last, rule_id in _places(scanner, text)
        + _hidden_keys(scanner, text, by_chance=by_chance, relaxed=relaxed)
    }


def _keys_in(value: Any, *, relaxed: bool = False) -> set[tuple[str, bool]]:
    """Each secret with a start or a form of its own in the names and texts of *value*.

    As its rule, and whether it is a complete key, at any level. For a password, only the
    JSON of all tells what is an example (``_secrets_in``).

    A text that is data itself is read like data, in JSON and as a list after a name. A text
    counts with the end of its name: ``{"aws_secret_access_key": ["<key>"]}``.
    """
    texts: list[str] = []
    # Each value with its name, and with the last name above it that says what it is.
    rest: list[tuple[str, str, Any, int]] = [("", "", value, 0)]
    while rest:
        name, outer, item, level = rest.pop()
        if isinstance(item, dict):
            rest += [("", "", key, level) for key in item]
            named = [(str(key)[-128:], entry) for key, entry in item.items()]
            rest += [(key, _key_name(key, outer), entry, level) for key, entry in named]
        elif isinstance(item, (list, tuple)):
            rest += [(_above(name), _above(outer), entry, level) for entry in item]
        elif isinstance(item, str):
            names = {name, outer or name} if len(item) >= _SHORTEST_SECRET else {""}
            texts += [f"{of}: {item}" if of else item for of in names]
            data = _data_in(item, level)
            if data is not None:
                rest.append((name, outer, data, level + 1))
            elif level < _MOST_LEVELS and ("[" in item or "\\" in item):
                values = [(of, item[at:end]) for at, end, of, _ in _list_values(item, name)]
                rest += [
                    (of, _key_name(of, outer), part, level + 1)
                    for of, part in values
                    if part != item
                ]
    # One scan for all. No rule finds a secret across this line.
    text, scanner = "\n/\n".join(texts), _high_confidence_scanner()
    secrets = _secrets(scanner, text, by_chance=False, relaxed=relaxed)
    if "\\" in text:
        secrets |= _secrets(scanner, _without_escapes(text), by_chance=False, relaxed=relaxed)
    return {(rule, is_key) for rule, is_key in secrets if is_key or rule in _FIXED_STARTS}


def _as_json(value: Any) -> str:
    """The JSON of *value*. A store in memory can hold what is no JSON, such as a path."""
    return json.dumps(value, ensure_ascii=False, default=str)


def _secrets_in(value: Any, *, relaxed: bool = False) -> set[tuple[str, bool]]:
    """The rule of each secret in *value*, and whether it is a complete key.

    A password counts as the scanner finds it in the JSON of *value*, because there the
    quotes tell what is an example. A key counts at each place.
    """
    text = value if isinstance(value, str) else _as_json(value)
    found = _secrets(_high_confidence_scanner(), text, by_chance=False, relaxed=relaxed)
    return found | _keys_in(value, relaxed=relaxed)


def _credential_rules(*values: Any, keys_only: bool, relaxed: bool = False) -> list[str]:
    """The rules of the secrets in *values*, also of a key between marks: ``__key__``.

    In an object or a list, each name and text counts as it is, not as it is written in JSON.
    """
    scanner, found = _high_confidence_scanner(), set()
    for value in values:
        written = value if isinstance(value, str) else _as_json(value)
        found |= {(match.rule_id, match._is_key) for match in scanner.scan_request_text(written)}
        found |= _secrets_in(value, relaxed=relaxed)
    return sorted({rule_id for rule_id, is_key in found if is_key or not keys_only})


def _checked_for_others(
    *values: Any,
    labels: Collection[Any] = (),
    what: str,
    refuse_keys: bool = True,
    relaxed: bool = False,
) -> tuple[list[Any], list[str]]:
    """*values* as another agent, client or person may get them, and the rules of what was
    replaced in them. This is the one check for a note, a handoff and each other shared text.

    The scan mode of the proxy decides. A complete key does not get through: a text with one is
    refused, or without *refuse_keys* the key is replaced. ``block`` treats each other secret
    like a key, and ``redact`` replaces it. ``warn`` and ``TOKENPAK_DLP_ENABLED=0`` keep each
    text as it is. In *labels*, and in what must stay byte for byte, nothing is replaced: give
    it there, and it is refused.

    *relaxed* is for a text that no earlier version checked, such as a file of settings: the
    value of another setting behind an empty ``AWS_SECRET_ACCESS_KEY`` is no key there.
    """
    if os.environ.get("TOKENPAK_DLP_ENABLED", "1") == "0":
        return list(values), []
    mode = resolve_dlp_mode(read_config_file=True)
    if mode == "warn":
        return list(values), []
    keys_only = mode == "block-keys"
    checked, replaced = list(values), []
    refused = _credential_rules(*labels, keys_only=keys_only, relaxed=relaxed) or (
        refuse_keys and _credential_rules(*values, keys_only=mode != "block", relaxed=relaxed)
    )
    if not refused and (
        replaced := _credential_rules(*values, keys_only=keys_only, relaxed=relaxed)
    ):
        checked = [_redact_export_value(value) for value in values]
        refused = _credential_rules(*checked, keys_only=keys_only, relaxed=relaxed)
    if refused:
        raise _CredentialRefused(
            f"The {what} holds a credential ({', '.join(refused)}). Nothing was stored. "
            f"Remove it and send the {what} again."
        )
    return checked, replaced


def _holds_credential(text: str) -> bool:
    """Whether *text* has a credential: a complete key, a password and so on.

    An ordinary name that only starts like a key is none, nor is a reference or a
    placeholder between marks: ``**DB_PASSWORD=${DB_PASSWORD}**``.
    """
    scanner = _high_confidence_scanner()
    plain = _without_marks(_MARKDOWN, text)
    starts = sorted(first for first, _, _ in _places(scanner, plain))
    joined = {(first, last) for first, last, _ in _joined_keys(text)}
    ordinary = joined - {(first, last) for first, last, _ in _joined_keys(text, by_chance=False)}
    found = _places(scanner, text) + _hidden_keys(scanner, text, by_chance=False)
    after = 0  # The next start in *plain*. Both lists go forward.
    for first, last, rule_id in sorted(found):
        if rule_id not in _FIXED_KEY_RULES:
            if rule_id in _FIXED_STARTS:
                return True
            while after < len(starts) and starts[after] < first:
                after += 1
            value = text[first:last].strip(punctuation)
            # With 8 characters, the scanner knows the value also without its marks.
            short = len(value) < _SHORTEST_SECRET and not value.isalpha()
            if short or (after < len(starts) and starts[after] < last):
                return True
        elif _is_complete_key(rule_id, text, first, last):
            return True
        ordinary.add((first, last))
    parts, done = [], 0
    for first, last in sorted(ordinary):
        parts += [text[done:first], "-" * (last - max(first, done))]
        done = max(done, last)
    text = "".join([*parts, text[done:]])
    return _redact_text(scanner, text) != text


def _redact_joined(scanner: DLPScanner, text: str) -> str:
    keys = _hidden_keys(scanner, text)
    if not keys:
        return text
    whole = sorted((found.start, found.end) for found in scanner.scan(text))
    parts, done, place, covered = [], 0, 0, 0
    for first, last, rule_id in sorted(keys):
        while place < len(whole) and whole[place][0] <= first:
            covered = max(covered, whole[place][1])
            place += 1
        if last <= covered:
            continue  # A part of a longer secret, which the scanner hides as a whole.
        if first >= done:
            parts += [text[done:first], f"[REDACTED:{rule_id}]"]
        done = max(done, last)
    return "".join([*parts, text[done:]])


def _redact_text(scanner: DLPScanner, text: str, name: str = "") -> str:
    """*text* without a secret. Only the places found change; JSON is not written again.

    With *name*, a value that is a secret only because of its name counts too:
    ``api_key``, ``Authorization``.
    """
    # First the joined keys: after "-" the scanner finds only a part of some of them.
    given, name = text, name[-_NAME_END:]
    text = scanner.redact(_redact_joined(scanner, text))
    if len(text) <= _LONGEST_NAME:
        text = _redact_lowered(text)
    elif _LOWERED_ANYWHERE.search(text) and _is_json_record(given):
        text = _JSON_STRING.sub(_redact_lowered_in, text)
    if name:
        text = _redact_named(scanner, name, text)
    if "[" in text or "\\" in text:
        text = _redact_lists(scanner, text, name if "[" in text else "")
    if "\\" in text:
        for rule_id, is_key in sorted(_secrets(scanner, _without_escapes(text))):
            if is_key:  # Its place in *text* is not known.
                return f"[REDACTED:{rule_id}]"
    return text


@lru_cache(maxsize=256)  # An export repeats a few names in very many rows.
def _redact_export_text(text: str) -> str:
    return _redact_text(_high_confidence_scanner(), text)


def _redact_export_row(row: Mapping[str, Any]) -> dict[str, Any]:
    """*row* without a secret in its names. IDs, times and numbers stay as they are."""
    return {
        key: _redact_export_text(value)
        if key in _EXPORT_NAME_FIELDS and isinstance(value, str)
        else value
        for key, value in row.items()
    }


def _redact_export_value(value: Any, *, keep: Collection[str] = ()) -> Any:
    """*value* without a secret in any text or name, also in lists and objects.

    This is the one rule for data that leaves TokenPak. It leaves out nothing, only the
    fields *keep* of the object itself stay as they are.
    """
    scanner = _high_confidence_scanner()

    def clean(
        item: Any, name: str = "", keep: Collection[str] = (), level: int = 0, outer: str = ""
    ) -> Any:
        if isinstance(item, str):
            text = _redact_text(scanner, item, name)
            if outer and outer != name:
                text = _redact_text(scanner, text, outer)
            data = _data_in(text, level)
            try:
                new = None if data is None else clean(data, name, level=level + 1, outer=outer)
                # Only what the text itself does not show is written again.
                return text if new == data else json.dumps(new, ensure_ascii=text.isascii())
            except RecursionError:
                return text
        if isinstance(item, (list, tuple)):
            name, outer = _above(name), _above(outer)
            return [clean(entry, name, level=level, outer=outer) for entry in item]
        if not isinstance(item, dict):
            return item
        out: dict[Any, Any] = {}
        numbers: dict[Any, int] = {}
        for key, entry in item.items():
            named = key if isinstance(key, str) else ""
            new = first = _redact_text(scanner, key) if named else key
            while new in out:  # Two secrets can have the same placeholder.
                numbers[first] = numbers.get(first, 1) + 1
                new = f"{first} ({numbers[first]})"
            above = _key_name(named, outer)
            out[new] = entry if key in keep else clean(entry, named, level=level, outer=above)
        return out

    return clean(value, keep=keep)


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
    checks privacy classification, recipient scope, destination authorization,
    and secret scanning/redaction rules (failing closed on unknown classes or scopes).
    """
    source_env = os.environ if env is None else env
    validated_mode = resolve_dlp_mode(
        mode,
        env=source_env,
        config=config,
        read_config_file=read_config_file,
    )

    if privacy_class not in _VALID_PRIVACY_CLASSES:
        return TransferDecision(
            allowed=False,
            action="deny_privacy_class",
            mode=validated_mode,
            destination=destination,
            recipient_scope=recipient_scope,
            reason=f"Unknown privacy_class {privacy_class!r} denied fail-closed.",
        )

    if recipient_scope not in _VALID_RECIPIENT_SCOPES:
        return TransferDecision(
            allowed=False,
            action="deny_destination",
            mode=validated_mode,
            destination=destination,
            recipient_scope=recipient_scope,
            reason=f"Unknown recipient_scope {recipient_scope!r} denied fail-closed.",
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
        artifact_mode = "redact" if may_redact else "block"
        scanner = DLPScanner(
            mode=artifact_mode,
            pii_email=_resolve_pii_email(source_env, artifact_mode),
        )
        findings = scanner.scan_request_text(text)
        if findings:
            rule_ids = tuple(sorted({f.rule_id for f in findings}))
            if may_redact:
                redacted = scanner._redact_request_text(text)
                remaining = scanner._scan_names(_json_names(text) or [])
                remaining = remaining or scanner.scan_request_text(redacted)
                if remaining:
                    return TransferDecision(
                        allowed=False,
                        action="block",
                        mode="redact",
                        destination=destination,
                        recipient_scope=recipient_scope,
                        reason="Active secret findings remained after redaction; export blocked.",
                        rule_ids=tuple(sorted({*(rule_ids), *(f.rule_id for f in remaining)})),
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
                    f"Blocked {len(findings)} secret finding(s) "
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

    scanner = DLPScanner(
        mode=validated_mode,
        pii_email=_resolve_pii_email(source_env, validated_mode),
    )
    if validated_mode == "redact" and may_redact:
        redacted = scanner._redact_request_text(text)
        if redacted != text:
            before_findings = scanner.scan_request_text(text)
            remaining = scanner._scan_names(_json_names(text) or [])
            remaining = remaining or scanner.scan_request_text(redacted)
            if remaining:
                return TransferDecision(
                    allowed=False,
                    action="block",
                    mode=validated_mode,
                    destination=destination,
                    recipient_scope=recipient_scope,
                    reason="Active secret findings remained after redaction; transfer blocked.",
                    rule_ids=tuple(
                        sorted(
                            {*(f.rule_id for f in before_findings), *(f.rule_id for f in remaining)}
                        )
                    ),
                )
            return TransferDecision(
                allowed=True,
                action="redact",
                mode=validated_mode,
                destination=destination,
                recipient_scope=recipient_scope,
                reason="Secrets redacted before transfer.",
                rule_ids=tuple(sorted({f.rule_id for f in before_findings})),
                redacted_text=redacted,
            )
        # Redaction did not mutate text: still scan to ensure no unredacted secret slips through.
        remaining = scanner.scan_request_text(text)
        if remaining:
            return TransferDecision(
                allowed=False,
                action="block",
                mode=validated_mode,
                destination=destination,
                recipient_scope=recipient_scope,
                reason="Secret findings could not be redacted; transfer blocked.",
                rule_ids=tuple(sorted({f.rule_id for f in remaining})),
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
    refused, _hint = scanner._refusals(text, findings)
    if not refused:
        return TransferDecision(
            allowed=True,
            action="allow",
            mode=validated_mode,
            destination=destination,
            recipient_scope=recipient_scope,
            reason=(
                "Explicit warn mode permitted transfer with findings."
                if validated_mode == "warn"
                else "Mode block-keys permitted transfer: no finding is a key that it refuses."
            ),
            rule_ids=rule_ids,
        )
    return TransferDecision(
        allowed=False,
        action="block",
        mode=validated_mode,
        destination=destination,
        recipient_scope=recipient_scope,
        reason=f"Blocked {len(refused)} secret finding(s) under mode={validated_mode!r}.",
        rule_ids=tuple(sorted({f.rule_id for f in refused})),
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
        (
            "  Block scope     : complete provider keys and private key blocks. Passwords, bearer "
            "tokens and personal data only give a warning (TOKENPAK_DLP_MODE=block refuses them)"
            if redaction["mode"] == "block-keys"
            else f"  Block scope     : all active rules (including "
            f"{len(redaction['high_confidence_rules'])} high-confidence secret rules)"
        ),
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
        if homes.get("legacy_inspection_errors"):
            errs = ", ".join(
                f"{item['name']} ({item['error']})" for item in homes["legacy_inspection_errors"]
            )
            lines.append(f"  Legacy warnings : could not inspect {errs}")
    lines.extend(["", "Primary managed stores"])
    for store in policy["stores"]:
        if store["exists"] is True:
            presence = "present"
        elif store["exists"] is False:
            presence = "not created"
        else:
            presence = f"unknown ({store.get('exists_error') or 'unreadable'})"
        lines.append(f"  {store['name']} [{presence}]")
        lines.append(f"    Location  : {store['location']}")
        if store.get("legacy_location"):
            if store.get("legacy_exists") is True:
                lines.append(f"    Legacy    : {store['legacy_location']} [present]")
            elif store.get("legacy_exists") is None:
                leg_err = store.get("legacy_exists_error") or "unreadable"
                lines.append(f"    Legacy    : {store['legacy_location']} [unknown ({leg_err})]")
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
