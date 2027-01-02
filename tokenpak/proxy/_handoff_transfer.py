# SPDX-License-Identifier: Apache-2.0
"""Offline local preview and confirmed mutually-exclusive handoff transfer.

Guarantees:
- Preview is strictly local and ephemeral: sends nothing upstream, writes no
  approvals, mutates no hold state, and preserves all spend totals.
- Confirmation enforces a single authoritative ``confirmation_digest`` binding
  all five documented dimensions: ``(hold_id, generation, seed_digest,
  destination, expires_at)``. Stale previews, destination swaps, mismatched
  bindings, and expired holds are rejected fail-closed.
- Process-crash-consistent staged-commit-reconcile persistence (SQLite uses WAL
  with ``synchronous=NORMAL``; staged files are flushed and fsynced before atomic
  ``os.replace``, with best-effort POSIX parent-directory fsync):
  1. Write the immutable, credential-checked seed to a per-attempt nonce staging
     file bound to the owning SQLite store fingerprint BEFORE the SQLite
     transaction (zero filesystem I/O inside SQLite ``BEGIN IMMEDIATE``).
  2. Atomically transition ``pending_requests.status`` from ``pending`` to
     ``transferred`` (strictly mutually exclusive with replay) while recording
     the winning nonce, digests, destination, and store fingerprint in SQLite.
  3. Atomically promote staging -> committed seed file via ``os.replace``.
     If interrupted between SQLite commit and promotion, retrieval reconciles
     and promotes the winning staged seed automatically; cleanup is bound to
     the owning store and affirmative terminal state (or verified final seed).
  4. Persist delivery status in a separate sidecar file so delivery updates
     never overwrite or risk the immutable committed seed. Post-commit status
     write failures are surfaced honestly (``status_persisted=False``), and
     ``seed_retrievable`` reflects verified on-disk availability.
- Delivery callbacks receive a deep copy of ``pak`` so callback mutations can
  never invalidate the committed seed digest.
- Cancellation discards the hold and revokes session approvals in ONE atomic
  SQLite transaction and is idempotently resumable on already-discarded holds.
"""

from __future__ import annotations

import copy
import gzip
import hashlib
import io
import json
import math
import os
import re
import secrets
import stat
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal, Optional

from tokenpak import _paths
from tokenpak.core._guard_path import resolve_configured_guard_db_path
from tokenpak.core._shell_quote import _quote_cli
from tokenpak.proxy._handoff_check import (
    HandoffOmitted,
    check_json,
    remove_stale_files,
    saved_bytes,
    write_private_text,
)
from tokenpak.proxy.reroute import (
    RerouteConfig,
    TopicDriftResult,
    build_reroute_handoff_pak,
    compute_topic_drift,
    decompose_request_tokens,
    load_reroute_config,
)
from tokenpak.proxy.token_cache import estimate_tokens
from tokenpak.proxy.tokenpak_guard._gemini import handoff_view
from tokenpak.proxy.tokenpak_guard._sqlite import query_unchanged
from tokenpak.proxy.tokenpak_guard.contracts import PendingRequest
from tokenpak.proxy.tokenpak_guard.pending import (
    HoldDataError,
    PendingStore,
    hash_request,
    peek_hold,
)

TransferStatus = Literal[
    "transferred",
    "delivery_failed",
    "declined",
    "cancelled",
    "cancelled_revocation_incomplete",
    "rejected",
]
DeliveryStatus = Literal[
    "none", "pending_delivery", "committed_local", "delivered", "delivery_failed"
]

_MAX_DESTINATION_CHARS = 256
_GZIP_MAGIC = b"\x1f\x8b"
_MAX_HOLD_BODY_BYTES = 32 * 1024 * 1024
_STAGE_NONCE_RE = re.compile(r"^[0-9a-f]{16,64}$")
_SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$")
_VALID_DELIVERY_STATUSES = frozenset(
    {"none", "pending_delivery", "committed_local", "delivered", "delivery_failed"}
)
_TERMINAL_NON_TRANSFERRED_STATUSES = frozenset({"consumed", "discarded", "retired", "expired"})


class TransferRejectedError(ValueError):
    """Fail-closed rejection for an invalid, stale, expired, or credential-bearing transfer."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(f"{code}: {message}")
        self.code = code
        self.detail = message


def _canonical_json(obj: Any) -> str:
    return json.dumps(
        obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False
    )


def compute_confirmation_digest(
    *,
    hold_id: str,
    generation: int,
    seed_digest: str,
    destination: str,
    expires_at: float,
) -> str:
    """Authoritative SHA-256 binding all five preview-to-confirmation fields."""
    payload = {
        "hold_id": hold_id,
        "generation": generation,
        "seed_digest": seed_digest,
        "destination": destination,
        "expires_at": expires_at,
    }
    return hashlib.sha256(_canonical_json(payload).encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class TransferBinding:
    """Immutable confirmation binding for one exact hold snapshot and destination."""

    hold_id: str
    generation: int
    seed_digest: str
    destination: str
    expires_at: float
    confirmation_digest: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "hold_id": self.hold_id,
            "generation": self.generation,
            "seed_digest": self.seed_digest,
            "destination": self.destination,
            "expires_at": self.expires_at,
            "confirmation_digest": self.confirmation_digest,
        }


@dataclass(frozen=True)
class TransferPreview:
    """Ephemeral offline preview of a held-request handoff seed."""

    binding: TransferBinding
    session_id: str
    model: str
    pak: dict[str, Any]
    seed_prompt: str
    tokens_shed: int
    approvals_transferred: Literal[False] = False

    @property
    def has_task(self) -> bool:
        """Whether the seed has a task or candidates for one. Without, no confirm is possible."""
        return _has_task(self.pak)

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": "preview",
            "binding": self.binding.to_dict(),
            "session_id": self.session_id,
            "model": self.model,
            "tokens_shed": self.tokens_shed,
            "approvals_transferred": False,
            "seed_prompt": self.seed_prompt,
            "pak": copy.deepcopy(self.pak),
        }


@dataclass(frozen=True)
class CommittedTransfer:
    """Durably persisted committed transfer seed, retrievable on failed delivery."""

    hold_id: str
    session_id: str
    generation: int
    destination: str
    seed_digest: str
    pak: dict[str, Any]
    seed_prompt: str
    committed_at: float
    delivery_status: DeliveryStatus
    delivery_error: str = ""
    confirmation_digest: str = ""
    approvals_transferred: Literal[False] = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "hold_id": self.hold_id,
            "session_id": self.session_id,
            "generation": self.generation,
            "destination": self.destination,
            "seed_digest": self.seed_digest,
            "confirmation_digest": self.confirmation_digest,
            "pak": copy.deepcopy(self.pak),
            "seed_prompt": self.seed_prompt,
            "committed_at": self.committed_at,
            "delivery_status": self.delivery_status,
            "delivery_error": self.delivery_error,
            "approvals_transferred": False,
        }


@dataclass(frozen=True)
class TransferResult:
    """Structured outcome of decline, cancel, or confirmed transfer."""

    status: TransferStatus
    reason: str
    hold_id: str
    destination: str = ""
    seed_digest: str = ""
    generation: int = 0
    delivery_status: DeliveryStatus = "none"
    seed_retrievable: bool = False
    transfer_path: Optional[str] = None
    status_persisted: bool = True
    approvals_transferred: Literal[False] = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "reason": self.reason,
            "hold_id": self.hold_id,
            "destination": self.destination,
            "seed_digest": self.seed_digest,
            "generation": self.generation,
            "delivery_status": self.delivery_status,
            "seed_retrievable": self.seed_retrievable,
            "transfer_path": self.transfer_path,
            "status_persisted": self.status_persisted,
            "approvals_transferred": False,
        }


def _validate_destination(destination: object) -> str:
    if not isinstance(destination, str):
        raise TransferRejectedError("invalid_destination", "destination must be a string")
    clean = destination.strip()
    if (
        not clean
        or clean != destination
        or "*" in clean
        or len(clean) > _MAX_DESTINATION_CHARS
        or not clean.isprintable()
    ):
        raise TransferRejectedError(
            "invalid_destination",
            "destination must be a non-empty, trimmed, printable non-wildcard identifier",
        )
    return clean


def _has_task(pak: Mapping[str, Any]) -> bool:
    meta = pak.get("reroute_metadata") or {}
    return meta.get("objective_status") == "selected" or any(meta.get("candidates") or ())


def _is_held_session(destination: str, session_id: str) -> bool:
    """The approvals of a session count for all of it, so a transfer needs another one."""
    name, held = destination.casefold(), session_id.casefold()
    return name in (held, f"session:{held}")


def hold_store_path(db: Optional[str] = None) -> str:
    """The database of the holds: *db*, or the one that the proxy of this home uses."""
    return os.path.expanduser(db) if db else str(resolve_configured_guard_db_path()[0])


def transfer_command(*options: tuple[str, Optional[str]]) -> str:
    """A transfer command with the *options* that have a value, for the shell of this system."""
    words = ["tokenpak reroute transfer"]
    for name, value in options:
        if value and value[0] in "-@":  # An option, or a variable of PowerShell.
            words.append(_quote_cli(f"{name}={value}"))
        elif value:
            words.append(f"{name} {_quote_cli(value)}")
    return " ".join(words)


def open_holds(db_path: str) -> list[dict[str, Any]]:
    """The holds that still wait for an answer, the oldest first. Reads no request.

    A session or a model that can hold a credential is empty.
    """
    now = time.time()

    def shown(value: str) -> str:
        try:
            check_json(json.dumps([value]))
        except HandoffOmitted:
            return ""
        return value

    rows = query_unchanged(
        db_path,
        "SELECT pending_id AS hold_id, session_id, model, expires_at FROM pending_requests "
        "WHERE status = 'pending' ORDER BY created_at, rowid",
    )
    return [
        {**dict(row), "session_id": shown(row["session_id"]), "model": shown(row["model"])}
        for row in rows
        if _is_finite_timestamp(row["expires_at"]) and row["expires_at"] > now
    ]


def compute_seed_digest(
    pak_dict: Mapping[str, Any],
    seed_prompt: str,
    *,
    request_hash: str,
    model: str,
) -> str:
    """Deterministic SHA-256 over the checked seed content and hold identity."""
    meta = dict(pak_dict.get("reroute_metadata") or {})
    source = dict(pak_dict.get("source") or {})
    material = {
        "seed_prompt": seed_prompt,
        "reroute_metadata": meta,
        "scope": pak_dict.get("scope"),
        "pak_type": pak_dict.get("pak_type"),
        "status": pak_dict.get("status"),
        "authority": pak_dict.get("authority"),
        "privacy": pak_dict.get("privacy"),
        "retention": pak_dict.get("retention"),
        "source_hash": source.get("source_hash", ""),
        "hold_request_hash": request_hash,
        "hold_model": model,
    }
    return hashlib.sha256(_canonical_json(material).encode("utf-8")).hexdigest()


def _transfer_folder(cfg: RerouteConfig) -> Path:
    return cfg.resolved_handoff_dir() / "transfers"


def _resolve_transfer_dir(transfer_dir: Optional[str | Path] = None) -> Path:
    if transfer_dir is not None:
        return Path(transfer_dir)
    return _transfer_folder(load_reroute_config())


def _hold_file_key(hold_id: str) -> str:
    return hashlib.sha256(hold_id.encode("utf-8", "surrogatepass")).hexdigest()


def _store_fingerprint(db_path: Path) -> str:
    """Stable identifier for the owning SQLite store path to prevent cross-DB stage cleanup."""
    resolved = os.path.realpath(os.fspath(db_path))
    if os.name == "nt":
        resolved = resolved.lower()
    return hashlib.sha256(resolved.encode("utf-8", "surrogatepass")).hexdigest()[:16]


def _stage_path(
    hold_id: str,
    *,
    nonce: Optional[str] = None,
    transfer_dir: Optional[str | Path] = None,
) -> Path:
    key = _hold_file_key(hold_id)
    base = _resolve_transfer_dir(transfer_dir)
    if nonce:
        return base / f"staging_{key}_{nonce}.json"
    return base / f"staging_{key}.json"


def _iter_stage_paths(hold_id: str, transfer_dir: Optional[str | Path] = None) -> list[Path]:
    key = _hold_file_key(hold_id)
    base = _resolve_transfer_dir(transfer_dir)
    if not base.is_dir():
        return []
    found = list(base.glob(f"staging_{key}_*.json"))
    legacy = base / f"staging_{key}.json"
    if legacy.exists():
        found.append(legacy)
    return found


def _stage_belongs_to_store(
    candidate: Path,
    *,
    hold_id: str,
    store_fingerprint: Optional[str],
) -> bool:
    """Verify *candidate* affirmatively belongs to *store_fingerprint*.

    Its name must be the one that its own nonce gives. A copy with another name is of the user.
    Legacy staging files without ``store_fingerprint`` cannot be affirmatively
    assigned to one DB (e.g. cloned DBs share ``request_hash``) and are preserved.
    """
    if not store_fingerprint:
        return False
    raw = saved_bytes(candidate)
    if not raw:
        return False
    try:
        data = json.loads(raw.decode("utf-8"))
        if not isinstance(data, Mapping) or data.get("hold_id") != hold_id:
            return False
        nonce = data.get("stage_nonce")
        if not isinstance(nonce, str) or not _STAGE_NONCE_RE.fullmatch(nonce):
            return False
        if candidate.name != f"staging_{_hold_file_key(hold_id)}_{nonce}.json":
            return False
        file_fp = data.get("store_fingerprint")
        return isinstance(file_fp, str) and bool(file_fp) and file_fp == store_fingerprint
    except Exception:
        return False


def _cleanup_abandoned_stages(
    hold_id: str,
    transfer_dir: Optional[str | Path] = None,
    *,
    keep_nonce: Optional[str] = None,
    store_fingerprint: Optional[str] = None,
) -> None:
    keep_name = f"staging_{_hold_file_key(hold_id)}_{keep_nonce}.json" if keep_nonce else None
    for candidate in _iter_stage_paths(hold_id, transfer_dir):
        if keep_name is not None and candidate.name == keep_name:
            continue
        if not _stage_belongs_to_store(
            candidate,
            hold_id=hold_id,
            store_fingerprint=store_fingerprint,
        ):
            continue
        try:
            candidate.unlink(missing_ok=True)
        except OSError:
            pass


def remove_ended_stages(
    audit_db_path: Optional[str] = None,
    transfer_dir: Optional[str | Path] = None,
) -> None:
    """Remove what stopped transfers of this store left, when their hold ended without one.

    Such a file has the text of a task. The file of an open or an unknown hold, of another
    store and of a committed transfer stays. So does that of a hold which is only past its
    time: another process can commit it at this moment.
    """
    folder = _resolve_transfer_dir(transfer_dir)
    if not folder.is_dir():
        return
    # In a folder of the user, a name does not prove whose file it is.
    if os.path.realpath(folder) == os.path.realpath(_resolve_transfer_dir()):
        remove_stale_files(folder)
    store = PendingStore(audit_db_path)
    fingerprint = _store_fingerprint(store.path)
    for path in folder.glob("staging_*.json"):
        try:
            hold_id = json.loads(saved_bytes(path) or b"{}").get("hold_id")
            if not isinstance(hold_id, str) or not _stage_belongs_to_store(
                path, hold_id=hold_id, store_fingerprint=fingerprint
            ):
                continue
            if store._ended_without_transfer(hold_id):
                path.unlink(missing_ok=True)
        except Exception:
            continue  # Not certain, so the file stays.


def _requires_authorization_export(pak: Mapping[str, Any]) -> bool:
    """Whether *pak* carries authorization or omission/truncation controls requiring reader gating."""
    from tokenpak.protocol._handoff_limits import requires_authorization_export

    return requires_authorization_export(pak)


def _is_finite_timestamp(value: Any) -> bool:
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(float(value))
        and float(value) >= 0.0
    )


def _transfer_path(
    hold_id: str,
    transfer_dir: Optional[str | Path] = None,
    *,
    store_fingerprint: Optional[str] = None,
) -> Path:
    key = _hold_file_key(hold_id)
    base = _resolve_transfer_dir(transfer_dir)
    if store_fingerprint:
        return base / f"transfer_{key}_{store_fingerprint}.json"
    return base / f"transfer_{key}.json"


def _status_path(
    hold_id: str,
    transfer_dir: Optional[str | Path] = None,
    *,
    store_fingerprint: Optional[str] = None,
) -> Path:
    key = _hold_file_key(hold_id)
    base = _resolve_transfer_dir(transfer_dir)
    if store_fingerprint:
        return base / f"transfer_{key}_{store_fingerprint}.status.json"
    return base / f"transfer_{key}.status.json"


def _build_checked_seed_for_hold(
    pending: PendingRequest,
) -> tuple[dict[str, Any], str, int]:
    """Build and credential-check the handoff seed for *pending* completely offline.

    Handles both decompressed bytes (returned by ``PendingStore``) and raw
    gzipped bytes defensively with a hard decompressed size bound.
    """
    try:
        blob = pending.raw_request_blob
        if blob.startswith(_GZIP_MAGIC):
            with gzip.GzipFile(fileobj=io.BytesIO(blob)) as gz:
                blob = gz.read(_MAX_HOLD_BODY_BYTES + 1)
        if len(blob) > _MAX_HOLD_BODY_BYTES:
            raise TransferRejectedError(
                "hold_body_too_large", "Held request body exceeds size limit"
            )
        if pending.request_hash != hash_request(blob, pending.model):
            raise TransferRejectedError(
                "hash_mismatch", "Held request does not match its recorded hash"
            )
        raw_text = blob.decode("utf-8")
        body = handoff_view(json.loads(raw_text))
    except TransferRejectedError:
        raise
    except Exception as exc:
        raise TransferRejectedError(
            "invalid_held_request", f"Held request payload cannot be parsed: {type(exc).__name__}"
        ) from None
    if not isinstance(body, dict):
        raise TransferRejectedError(
            "invalid_held_request", "Held request body must be a JSON object"
        )

    # The digest covers this number, so each process has to count alike. Loads no vocabulary.
    _, hist_tok, _, _ = decompose_request_tokens(body, count=estimate_tokens)
    messages = body.get("messages") if isinstance(body.get("messages"), list) else []
    if messages:
        drift = compute_topic_drift(messages)
    else:
        drift = TopicDriftResult(score=0.0, label="on_topic", reason="held_transfer_preview")

    tokens_shed = max(0, hist_tok)
    try:
        pak_dict, seed_prompt = build_reroute_handoff_pak(
            body,
            session_id=pending.session_id,
            model=pending.model,
            topic_drift=drift,
            tokens_shed=tokens_shed,
            # The forecast depends on the time and the ledger. The digest must not, so the
            # figure stands only in the answer to the held request.
            savings_usd=None,
            request_text=raw_text,
        )
    except HandoffOmitted:
        raise TransferRejectedError(
            "credential_check_omitted",
            "No handoff transfer seed: credential check refused the held request.",
        ) from None
    except Exception as exc:
        raise TransferRejectedError(
            "seed_build_failed", f"Handoff seed build failed: {type(exc).__name__}"
        ) from None
    return pak_dict, seed_prompt, tokens_shed


def _hold_rejection_reason(pending: PendingRequest, now: float) -> Optional[str]:
    if pending.status == "consumed":
        return "hold_already_consumed"
    if pending.status == "transferred":
        return "hold_already_transferred"
    if pending.status == "discarded":
        return "hold_cancelled"
    if pending.status == "retired":
        return "hold_retired"
    if not _is_finite_timestamp(pending.expires_at):
        return "corrupt_expires_at"
    if pending.status == "expired" or pending.expires_at <= now:
        return "hold_expired"
    if pending.status != "pending":
        return "hold_unavailable"
    return None


def preview_held_transfer(
    hold_id: str,
    *,
    destination: str,
    audit_db_path: Optional[str] = None,
    now: Optional[float] = None,
) -> TransferPreview:
    """Create a strictly offline, ephemeral local preview bound to one exact hold.

    Sends nothing, writes no approval, mutates no hold state, and preserves
    every recorded spend total.
    """
    dest = _validate_destination(destination)
    check_now = time.time() if now is None else float(now)
    # The default of ``PendingStore``, which the confirm uses.
    store = os.path.expanduser(audit_db_path or str(_paths.write_home() / "spend_guard.db"))
    try:
        found = peek_hold(store, hold_id) if os.path.exists(store) else None
    except HoldDataError as exc:
        raise TransferRejectedError(exc.code, exc.detail) from None
    if found is None:
        raise TransferRejectedError("hold_not_found", f"No held request found for {hold_id!r}")
    pending, generation = found
    reason = _hold_rejection_reason(pending, check_now)
    if reason is not None:
        raise TransferRejectedError(reason, f"Held request cannot be previewed ({reason})")
    if _is_held_session(dest, pending.session_id):
        raise TransferRejectedError(
            "destination_is_held_session", "The destination must be a new session"
        )

    pak_dict, seed_prompt, tokens_shed = _build_checked_seed_for_hold(pending)
    seed_digest = compute_seed_digest(
        pak_dict, seed_prompt, request_hash=pending.request_hash, model=pending.model
    )
    conf_digest = compute_confirmation_digest(
        hold_id=pending.pending_id,
        generation=generation,
        seed_digest=seed_digest,
        destination=dest,
        expires_at=pending.expires_at,
    )
    binding = TransferBinding(
        hold_id=pending.pending_id,
        generation=generation,
        seed_digest=seed_digest,
        destination=dest,
        expires_at=pending.expires_at,
        confirmation_digest=conf_digest,
    )
    return TransferPreview(
        binding=binding,
        session_id=pending.session_id,
        model=pending.model,
        pak=copy.deepcopy(pak_dict),
        seed_prompt=seed_prompt,
        tokens_shed=tokens_shed,
        approvals_transferred=False,
    )


def decline_held_transfer(
    binding_or_hold_id: TransferBinding | str,
    *,
    audit_db_path: Optional[str] = None,
    now: Optional[float] = None,
) -> TransferResult:
    """Decline a previewed transfer while leaving the hold pending and replayable."""
    hold_id = (
        binding_or_hold_id.hold_id
        if isinstance(binding_or_hold_id, TransferBinding)
        else str(binding_or_hold_id)
    )
    destination = (
        binding_or_hold_id.destination if isinstance(binding_or_hold_id, TransferBinding) else ""
    )
    seed_digest = (
        binding_or_hold_id.seed_digest if isinstance(binding_or_hold_id, TransferBinding) else ""
    )
    check_now = time.time() if now is None else float(now)
    store = PendingStore(audit_db_path)
    try:
        found = store._get_with_generation(hold_id)
    except HoldDataError as exc:
        return TransferResult(
            status="rejected",
            reason=exc.code,
            hold_id=hold_id,
            destination=destination,
            seed_digest=seed_digest,
        )
    if found is None:
        return TransferResult(
            status="rejected",
            reason="hold_not_found",
            hold_id=hold_id,
            destination=destination,
            seed_digest=seed_digest,
        )
    pending, generation = found
    reason = _hold_rejection_reason(pending, check_now)
    if reason is not None:
        return TransferResult(
            status="rejected",
            reason=reason,
            hold_id=hold_id,
            destination=destination,
            seed_digest=seed_digest,
            generation=generation,
        )
    return TransferResult(
        status="declined",
        reason="transfer_declined_hold_preserved",
        hold_id=pending.pending_id,
        destination=destination,
        seed_digest=seed_digest,
        generation=generation,
        delivery_status="none",
        seed_retrievable=False,
        approvals_transferred=False,
    )


def cancel_held_transfer(
    hold_id: str,
    *,
    audit_db_path: Optional[str] = None,
    expected_generation: Optional[int] = None,
    revoke_session_approvals: bool = True,
) -> TransferResult:
    """Atomically cancel the hold and revoke session approvals (idempotently resumable)."""
    store = PendingStore(audit_db_path)
    ok, reason, generation = store._cancel_hold(
        hold_id,
        expected_generation=expected_generation,
        revoke_session_approvals=revoke_session_approvals,
    )
    if not ok:
        if reason in (
            "corrupted_hold_headers",
            "corrupted_session_hold_headers",
            "corrupt_expires_at",
        ):
            return TransferResult(
                status="cancelled_revocation_incomplete",
                reason=reason,
                hold_id=hold_id,
                generation=generation,
                delivery_status="none",
                seed_retrievable=False,
                approvals_transferred=False,
            )
        return TransferResult(
            status="rejected",
            reason=reason,
            hold_id=hold_id,
            generation=generation,
        )
    return TransferResult(
        status="cancelled",
        reason=reason,
        hold_id=hold_id,
        generation=generation,
        delivery_status="none",
        seed_retrievable=False,
        approvals_transferred=False,
    )


def _write_immutable_seed(path: Path, record: Mapping[str, Any]) -> None:
    text = json.dumps(dict(record), indent=2, ensure_ascii=False)
    check_json(text)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    write_private_text(path, text)


def _write_delivery_status(
    path: Path,
    *,
    hold_id: str,
    seed_digest: str,
    delivery_status: DeliveryStatus,
    delivery_error: str,
    updated_at: float,
) -> None:
    payload = {
        "hold_id": hold_id,
        "seed_digest": seed_digest,
        "delivery_status": delivery_status,
        "delivery_error": delivery_error,
        "updated_at": updated_at,
    }
    text = json.dumps(payload, indent=2, ensure_ascii=False)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    write_private_text(path, text)


def _read_delivery_status_strict(
    path: Path, *, hold_id: str, seed_digest: str
) -> tuple[Literal["absent", "valid", "invalid"], Optional[tuple[DeliveryStatus, str]]]:
    """Read and strictly validate the delivery status sidecar.

    Returns ``("absent", None)`` ONLY when the sidecar file does not exist
    (``FileNotFoundError``). An existing zero-byte, symlinked, unreadable,
    corrupted, mismatched, or unknown-status sidecar returns ``("invalid", None)``.
    """
    try:
        st = path.lstat()
    except FileNotFoundError:
        return "absent", None
    except OSError:
        return "invalid", None
    if not stat.S_ISREG(st.st_mode) or st.st_size == 0:
        return "invalid", None
    try:
        raw = path.read_bytes()
        data = json.loads(raw.decode("utf-8"))
        if (
            not isinstance(data, Mapping)
            or data.get("hold_id") != hold_id
            or data.get("seed_digest") != seed_digest
            or not _is_finite_timestamp(data.get("updated_at"))
            or not isinstance(data.get("delivery_error", ""), str)
        ):
            return "invalid", None
        delivery = data.get("delivery_status")
        if not isinstance(delivery, str) or delivery not in _VALID_DELIVERY_STATUSES:
            return "invalid", None
        return "valid", (delivery, str(data.get("delivery_error") or ""))  # type: ignore[return-value]
    except Exception:
        return "invalid", None


def _promote_staged_seed(stage_path: Path, final_path: Path) -> bool:
    """Atomically promote staged seed file to final path after SQLite commit."""
    try:
        for attempt in range(10):
            try:
                os.replace(stage_path, final_path)
                return True
            except PermissionError:
                if os.name != "nt" or attempt == 9:
                    raise
                time.sleep(0.02)
    except OSError:
        return False
    return True


def _seed_bytes(path: Path) -> Optional[bytes]:
    """The content of a seed. Windows refuses to open a file during its promotion."""
    raw = saved_bytes(path)
    for _ in range(9 if os.name == "nt" else 0):
        if raw is not None:
            break
        time.sleep(0.02)
        raw = saved_bytes(path)
    return raw


def _load_verified_seed_file(
    path: Path,
    *,
    hold_id: str,
    pending: PendingRequest,
    current_generation: Optional[int] = None,
    commit_state: Literal["absent", "valid", "invalid"] = "absent",
    expected_commit: Optional[Mapping[str, Any]] = None,
) -> Optional[dict[str, Any]]:
    if commit_state == "invalid":
        return None
    raw = _seed_bytes(path)
    if not raw:
        return None
    try:
        text = raw.decode("utf-8")
        check_json(text)
        data = json.loads(text)
        if (
            not isinstance(data, Mapping)
            or data.get("hold_id") != hold_id
            or data.get("session_id") != pending.session_id
            or type(data.get("generation")) is not int
            or data["generation"] < 1
            or (current_generation is not None and data["generation"] != current_generation)
            or data.get("approvals_transferred") is not False
            or not isinstance(data.get("pak"), dict)
            or not isinstance(data.get("seed_prompt"), str)
            or not isinstance(data.get("seed_digest"), str)
            or not _SHA256_HEX_RE.fullmatch(data["seed_digest"])
            or not isinstance(data.get("destination"), str)
            or not _is_finite_timestamp(data.get("committed_at"))
            or not isinstance(data.get("delivery_error", ""), str)
        ):
            return None
        pak = data["pak"]
        meta = pak.get("reroute_metadata")
        source = pak.get("source")
        if (
            pak.get("pak_type") != "handoff"
            or pak.get("summary") != data["seed_prompt"]
            or not isinstance(meta, Mapping)
            or meta.get("source_session_id") != pending.session_id
            or meta.get("model") != pending.model
            or not isinstance(source, Mapping)
            or source.get("source_hash")
            != hashlib.sha256(data["seed_prompt"].encode("utf-8")).hexdigest()
        ):
            return None
        if (
            data.get("hold_request_hash") != pending.request_hash
            or data.get("hold_model") != pending.model
        ):
            return None
        raw_delivery = data.get("delivery_status")
        if not isinstance(raw_delivery, str) or raw_delivery not in _VALID_DELIVERY_STATUSES:
            return None
        conf_digest = data.get("confirmation_digest")
        if not isinstance(conf_digest, str) or not _SHA256_HEX_RE.fullmatch(conf_digest):
            return None
        hold_expires_at = data.get("hold_expires_at")
        if (
            not _is_finite_timestamp(hold_expires_at)
            or not _is_finite_timestamp(pending.expires_at)
            or float(hold_expires_at) != float(pending.expires_at)
            or float(data["committed_at"]) >= float(hold_expires_at)
        ):
            return None
        recomputed = compute_seed_digest(
            pak,
            data["seed_prompt"],
            request_hash=pending.request_hash,
            model=pending.model,
        )
        if recomputed != data["seed_digest"]:
            return None
        expected_conf = compute_confirmation_digest(
            hold_id=hold_id,
            generation=data["generation"],
            seed_digest=data["seed_digest"],
            destination=data["destination"],
            expires_at=float(hold_expires_at),
        )
        if conf_digest != expected_conf:
            return None
        has_stage_nonce = "stage_nonce" in data
        if has_stage_nonce and (commit_state != "valid" or expected_commit is None):
            return None
        file_fp = data.get("store_fingerprint")
        if file_fp is not None and (not isinstance(file_fp, str) or not file_fp):
            return None
        if expected_commit is not None:
            commit_exp = expected_commit.get("expires_at")
            if (
                data["seed_digest"] != expected_commit.get("seed_digest")
                or conf_digest != expected_commit.get("confirmation_digest")
                or data["destination"] != expected_commit.get("destination")
                or data["generation"] != expected_commit.get("generation")
                or not _is_finite_timestamp(commit_exp)
                or float(hold_expires_at) != float(commit_exp)
            ):
                return None
            expected_nonce = expected_commit.get("nonce")
            if expected_nonce and data.get("stage_nonce") != expected_nonce:
                return None
            expected_fp = expected_commit.get("store_fingerprint")
            if expected_fp is not None:
                if file_fp != expected_fp:
                    return None
            elif file_fp is not None:
                # Pre-fingerprint commit records (commit_fp is None) MUST NOT match
                # fingerprinted artifacts belonging to a specific SQLite store.
                return None
        elif file_fp is not None:
            # Legacy nonce-less transfers (absent commit record) cannot match fingerprinted files.
            return None
        return dict(data)
    except Exception:
        return None


def _commit_record_matches_attempt(
    rec: Mapping[str, Any],
    *,
    current_generation: int,
    stage_nonce: str,
    seed_digest: str,
    confirmation_digest: str,
    destination: str,
    expires_at: float,
    store_fingerprint: str,
) -> bool:
    """Verify every field of a recovered SQLite commit record matches this exact attempt."""
    return (
        rec.get("nonce") == stage_nonce
        and rec.get("generation") == current_generation
        and rec.get("seed_digest") == seed_digest
        and rec.get("confirmation_digest") == confirmation_digest
        and rec.get("destination") == destination
        and _is_finite_timestamp(rec.get("expires_at"))
        and float(rec["expires_at"]) == float(expires_at)
        and rec.get("store_fingerprint") == store_fingerprint
        and _is_finite_timestamp(rec.get("committed_at"))
        and float(rec["committed_at"]) < float(expires_at)
    )


def _resolve_verified_artifact(
    final_path: Path,
    stage_path: Optional[Path],
    *,
    hold_id: str,
    pending: PendingRequest,
    current_generation: Optional[int] = None,
    commit_state: Literal["absent", "valid", "invalid"],
    expected_commit: Optional[Mapping[str, Any]],
) -> tuple[Optional[dict[str, Any]], Optional[Path]]:
    """Verify final_path -> stage_path -> final_path to handle concurrent promotion cleanly."""
    verified = _load_verified_seed_file(
        final_path,
        hold_id=hold_id,
        pending=pending,
        current_generation=current_generation,
        commit_state=commit_state,
        expected_commit=expected_commit,
    )
    if verified is not None:
        return verified, final_path
    if stage_path is not None:
        staged = _load_verified_seed_file(
            stage_path,
            hold_id=hold_id,
            pending=pending,
            current_generation=current_generation,
            commit_state=commit_state,
            expected_commit=expected_commit,
        )
        if staged is not None:
            return staged, stage_path
    verified = _load_verified_seed_file(
        final_path,
        hold_id=hold_id,
        pending=pending,
        current_generation=current_generation,
        commit_state=commit_state,
        expected_commit=expected_commit,
    )
    if verified is not None:
        return verified, final_path
    return None, None


def confirm_held_transfer(
    binding: TransferBinding,
    *,
    expected_destination: Optional[str] = None,
    audit_db_path: Optional[str] = None,
    transfer_dir: Optional[str | Path] = None,
    deliver: Optional[Callable[[CommittedTransfer], Any]] = None,
    now: Optional[float] = None,
    clock: Optional[Callable[[], float]] = None,
    target_reader: Any = None,
    authorization_scope: Any = None,
    authorization_history: Optional[tuple[Any, ...]] = None,
    authorization_complete: bool = False,
) -> TransferResult:
    """Confirm and atomically commit a mutually-exclusive held-request transfer.

    Enforces the complete five-field binding via ``confirmation_digest``,
    evaluates expiry against a fresh clock reading inside the SQLite write
    transaction, stages the immutable seed under a per-attempt unique nonce,
    closes replay atomically in SQLite while persisting the winning nonce,
    enforces ``export_transfer_for_reader()`` for authorization-controlled
    deliveries, promotes the staged seed, and records delivery status
    separately with fail-honest reporting.
    """
    if type(binding) is not TransferBinding:
        return TransferResult(status="rejected", reason="invalid_binding", hold_id="")
    try:
        dest = _validate_destination(binding.destination)
    except TransferRejectedError as exc:
        return TransferResult(
            status="rejected",
            reason=exc.code,
            hold_id=binding.hold_id,
            destination=str(binding.destination),
            seed_digest=binding.seed_digest,
            generation=binding.generation,
        )
    if expected_destination is not None:
        try:
            exp_dest = _validate_destination(expected_destination)
        except TransferRejectedError as exc:
            return TransferResult(
                status="rejected",
                reason=exc.code,
                hold_id=binding.hold_id,
                destination=dest,
                seed_digest=binding.seed_digest,
                generation=binding.generation,
            )
        if exp_dest != dest:
            return TransferResult(
                status="rejected",
                reason="destination_mismatch",
                hold_id=binding.hold_id,
                destination=dest,
                seed_digest=binding.seed_digest,
                generation=binding.generation,
            )

    if clock is not None:
        clock_fn: Callable[[], float] = lambda: float(clock())  # noqa: E731
    elif now is not None:
        fixed_now = float(now)
        clock_fn = lambda: fixed_now  # noqa: E731
    else:
        clock_fn = time.time

    check_now = clock_fn()
    remove_ended_stages(audit_db_path, transfer_dir)
    if not _is_finite_timestamp(binding.expires_at) or check_now >= binding.expires_at:
        return TransferResult(
            status="rejected",
            reason="preview_expired",
            hold_id=binding.hold_id,
            destination=dest,
            seed_digest=binding.seed_digest,
            generation=binding.generation,
        )

    store = PendingStore(audit_db_path)
    store_fp = _store_fingerprint(store.path)
    try:
        found = store._get_with_generation(binding.hold_id)
    except HoldDataError as exc:
        return TransferResult(
            status="rejected",
            reason=exc.code,
            hold_id=binding.hold_id,
            destination=dest,
            seed_digest=binding.seed_digest,
            generation=binding.generation,
        )
    if found is None:
        return TransferResult(
            status="rejected",
            reason="hold_not_found",
            hold_id=binding.hold_id,
            destination=dest,
            seed_digest=binding.seed_digest,
            generation=binding.generation,
        )
    pending, current_generation = found
    reason = _hold_rejection_reason(pending, check_now)
    if reason is not None:
        return TransferResult(
            status="rejected",
            reason=reason,
            hold_id=binding.hold_id,
            destination=dest,
            seed_digest=binding.seed_digest,
            generation=current_generation,
        )
    if (
        current_generation != binding.generation
        or not _is_finite_timestamp(pending.expires_at)
        or float(pending.expires_at) != float(binding.expires_at)
    ):
        return TransferResult(
            status="rejected",
            reason="stale_generation",
            hold_id=binding.hold_id,
            destination=dest,
            seed_digest=binding.seed_digest,
            generation=current_generation,
        )

    try:
        pak_dict, seed_prompt, _ = _build_checked_seed_for_hold(pending)
    except TransferRejectedError as exc:
        return TransferResult(
            status="rejected",
            reason=exc.code,
            hold_id=binding.hold_id,
            destination=dest,
            seed_digest=binding.seed_digest,
            generation=current_generation,
        )
    actual_digest = compute_seed_digest(
        pak_dict, seed_prompt, request_hash=pending.request_hash, model=pending.model
    )
    if actual_digest != binding.seed_digest:
        return TransferResult(
            status="rejected",
            reason="seed_digest_mismatch",
            hold_id=binding.hold_id,
            destination=dest,
            seed_digest=actual_digest,
            generation=current_generation,
        )
    expected_conf_digest = compute_confirmation_digest(
        hold_id=pending.pending_id,
        generation=current_generation,
        seed_digest=actual_digest,
        destination=dest,
        expires_at=pending.expires_at,
    )
    if binding.confirmation_digest != expected_conf_digest:
        return TransferResult(
            status="rejected",
            reason="confirmation_digest_mismatch",
            hold_id=binding.hold_id,
            destination=dest,
            seed_digest=actual_digest,
            generation=current_generation,
        )

    # A commit removes the held request, so a seed has to replace it.
    refusal = (
        "destination_is_held_session"
        if _is_held_session(dest, pending.session_id)
        else "no_task"
        if not _has_task(pak_dict)
        else ""
    )
    if refusal:
        return TransferResult(
            status="rejected",
            reason=refusal,
            hold_id=binding.hold_id,
            destination=dest,
            seed_digest=actual_digest,
            generation=current_generation,
        )

    # Mandatory reader-capability export gate BEFORE committing the hold:
    # authorization-controlled paks ('instructions_changed' or 'authorization_control')
    # leaving via delivery (or any explicit reader export) MUST pass export_transfer_for_reader.
    explicit_export_requested = (
        target_reader is not None
        or authorization_scope is not None
        or authorization_history is not None
        or authorization_complete
    )
    delivery_pak: dict[str, Any] = pak_dict
    if (_requires_authorization_export(pak_dict) and deliver is not None) or (
        explicit_export_requested
        and (_requires_authorization_export(pak_dict) or deliver is not None)
    ):
        from tokenpak.protocol._handoff_limits import ExportControlError

        candidate_transfer = CommittedTransfer(
            hold_id=pending.pending_id,
            session_id=pending.session_id,
            generation=current_generation,
            destination=dest,
            seed_digest=actual_digest,
            confirmation_digest=expected_conf_digest,
            pak=copy.deepcopy(pak_dict),
            seed_prompt=seed_prompt,
            committed_at=check_now,
            delivery_status="pending_delivery",
            delivery_error="",
            approvals_transferred=False,
        )
        try:
            delivery_pak = export_transfer_for_reader(
                candidate_transfer,
                scope=authorization_scope,
                history=authorization_history if authorization_history is not None else (),
                complete=authorization_complete,
                reader=target_reader,
            )
        except ExportControlError as exc:
            return TransferResult(
                status="rejected",
                reason=exc.code,
                hold_id=binding.hold_id,
                destination=dest,
                seed_digest=actual_digest,
                generation=current_generation,
                seed_retrievable=False,
            )

    stage_nonce = secrets.token_hex(16)
    stage_path = _stage_path(pending.pending_id, nonce=stage_nonce, transfer_dir=transfer_dir)
    final_path = _transfer_path(pending.pending_id, transfer_dir, store_fingerprint=store_fp)
    status_path = _status_path(pending.pending_id, transfer_dir, store_fingerprint=store_fp)
    immutable_record: dict[str, Any] = {
        "hold_id": pending.pending_id,
        "session_id": pending.session_id,
        "generation": current_generation,
        "destination": dest,
        "seed_digest": actual_digest,
        "confirmation_digest": expected_conf_digest,
        "stage_nonce": stage_nonce,
        "store_fingerprint": store_fp,
        "hold_request_hash": pending.request_hash,
        "hold_model": pending.model,
        "hold_expires_at": pending.expires_at,
        "pak": copy.deepcopy(pak_dict),
        "seed_prompt": seed_prompt,
        "committed_at": check_now,
        "delivery_status": "pending_delivery",
        "delivery_error": "",
        "approvals_transferred": False,
    }

    # Phase 1: Stage immutable checked seed under per-attempt nonce BEFORE opening SQLite.
    try:
        _write_immutable_seed(stage_path, immutable_record)
    except Exception:
        return TransferResult(
            status="rejected",
            reason="stage_storage_error",
            hold_id=binding.hold_id,
            destination=dest,
            seed_digest=actual_digest,
            generation=current_generation,
            seed_retrievable=False,
        )

    # Phase 2: Atomic SQLite transition pending -> transferred using a fresh in-tx clock.
    try:
        committed_ok, commit_reason, tx_committed_at = store._commit_transfer(
            pending_id=pending.pending_id,
            expected_generation=binding.generation,
            expected_request_hash=pending.request_hash,
            expected_expires_at=binding.expires_at,
            expected_held_route=pending.held_route,
            stage_nonce=stage_nonce,
            seed_digest=actual_digest,
            confirmation_digest=expected_conf_digest,
            destination=dest,
            store_fingerprint=store_fp,
            now_fn=clock_fn,
        )
    except Exception:
        # Never blindly delete our stage file: SQLite COMMIT may have succeeded before
        # the exception surfaced. Re-check SQLite safely and validate the FULL binding.
        try:
            found_after = store._get_with_generation(pending.pending_id)
            win_state, win_rec = store._get_transfer_commit_record(pending.pending_id)
        except Exception:
            return TransferResult(
                status="rejected",
                reason="commit_outcome_unknown",
                hold_id=binding.hold_id,
                destination=dest,
                seed_digest=actual_digest,
                generation=current_generation,
                seed_retrievable=False,
            )
        if found_after is None:
            # Row disappeared or unreadable: ambiguous outcome -> preserve staging!
            return TransferResult(
                status="rejected",
                reason="commit_outcome_unknown",
                hold_id=binding.hold_id,
                destination=dest,
                seed_digest=actual_digest,
                generation=current_generation,
                seed_retrievable=False,
            )
        current_row, current_gen_after = found_after
        if current_row.status != "transferred":
            # ONLY delete staging when SQLite affirmatively proves BOTH that the hold
            # is NOT transferred AND that no commit record exists on the row (win_state == 'absent').
            # Any contradictory or invalid commit record preserves staging fail-closed!
            if win_state == "absent":
                try:
                    stage_path.unlink(missing_ok=True)
                except OSError:
                    pass
                return TransferResult(
                    status="rejected",
                    reason="commit_storage_error",
                    hold_id=binding.hold_id,
                    destination=dest,
                    seed_digest=actual_digest,
                    generation=current_generation,
                    seed_retrievable=False,
                )
            return TransferResult(
                status="rejected",
                reason="commit_outcome_unknown",
                hold_id=binding.hold_id,
                destination=dest,
                seed_digest=actual_digest,
                generation=current_generation,
                seed_retrievable=False,
            )
        if win_state == "valid" and win_rec is not None:
            if win_rec.get("nonce") != stage_nonce:
                # Affirmative proof of loss: a valid commit record names a different winner.
                try:
                    stage_path.unlink(missing_ok=True)
                except OSError:
                    pass
                return TransferResult(
                    status="rejected",
                    reason="hold_unavailable",
                    hold_id=binding.hold_id,
                    destination=dest,
                    seed_digest=actual_digest,
                    generation=current_generation,
                    seed_retrievable=False,
                )
            live_expires_matches = (
                _is_finite_timestamp(current_row.expires_at)
                and _is_finite_timestamp(binding.expires_at)
                and float(current_row.expires_at) == float(binding.expires_at)
            )
            if (
                current_gen_after == current_generation
                and current_row.pending_id == pending.pending_id
                and current_row.session_id == pending.session_id
                and current_row.request_hash == pending.request_hash
                and current_row.model == pending.model
                # The commit checked the route, then removed it with the request.
                and current_row.held_route in ("", pending.held_route)
                and live_expires_matches
                and _commit_record_matches_attempt(
                    win_rec,
                    current_generation=current_gen_after,
                    stage_nonce=stage_nonce,
                    seed_digest=actual_digest,
                    confirmation_digest=expected_conf_digest,
                    destination=dest,
                    expires_at=binding.expires_at,
                    store_fingerprint=store_fp,
                )
            ):
                # Full recovered binding matches THIS attempt: continue into Phase 3 & Phase 4.
                committed_ok = True
                tx_committed_at = float(win_rec["committed_at"])
            else:
                # Recovered binding disagrees on expiry/generation/fingerprint/digests:
                # preserve staging, skip delivery, and report commit_outcome_unknown!
                return TransferResult(
                    status="rejected",
                    reason="commit_outcome_unknown",
                    hold_id=binding.hold_id,
                    destination=dest,
                    seed_digest=actual_digest,
                    generation=current_generation,
                    seed_retrievable=False,
                )
        else:
            # Transferred with absent or invalid commit metadata: preserve staging!
            return TransferResult(
                status="rejected",
                reason="commit_outcome_unknown",
                hold_id=binding.hold_id,
                destination=dest,
                seed_digest=actual_digest,
                generation=current_generation,
                seed_retrievable=False,
            )

    if not committed_ok:
        # Losing attempt: delete ONLY this attempt's unique nonce file unconditionally (no DB read).
        try:
            stage_path.unlink(missing_ok=True)
        except OSError:
            pass
        return TransferResult(
            status="rejected",
            reason=commit_reason,
            hold_id=binding.hold_id,
            destination=dest,
            seed_digest=actual_digest,
            generation=current_generation,
            seed_retrievable=False,
        )

    # Build expected_commit in memory from the exact values we just atomically committed
    # (never depend on a post-commit SQLite read that could raise after commit).
    expected_commit: dict[str, Any] = {
        "v": 1,
        "nonce": stage_nonce,
        "seed_digest": actual_digest,
        "confirmation_digest": expected_conf_digest,
        "destination": dest,
        "generation": current_generation,
        "expires_at": binding.expires_at,
        "committed_at": tx_committed_at,
        "store_fingerprint": store_fp,
    }

    # Phase 3: Promote winning staged seed -> final immutable seed file, reconciling if a
    # concurrent retriever already promoted stage_path -> final_path first.
    _promote_staged_seed(stage_path, final_path)
    verified_pre, pre_artifact = _resolve_verified_artifact(
        final_path,
        stage_path,
        hold_id=pending.pending_id,
        pending=pending,
        current_generation=current_generation,
        commit_state="valid",
        expected_commit=expected_commit,
    )
    if pre_artifact == final_path and verified_pre is not None:
        _cleanup_abandoned_stages(
            pending.pending_id,
            transfer_dir,
            keep_nonce=stage_nonce,
            store_fingerprint=store_fp,
        )

    # Deep-copy pak for callback isolation (B7): callback mutations cannot touch persisted state.
    committed_for_callback = CommittedTransfer(
        hold_id=pending.pending_id,
        session_id=pending.session_id,
        generation=current_generation,
        destination=dest,
        seed_digest=actual_digest,
        confirmation_digest=expected_conf_digest,
        pak=copy.deepcopy(delivery_pak),
        seed_prompt=seed_prompt,
        committed_at=tx_committed_at,
        delivery_status="pending_delivery",
        delivery_error="",
        approvals_transferred=False,
    )

    # Phase 4: Delivery & fail-honest status persistence in separate sidecar.
    delivery_failed = False
    delivery_err = ""
    if deliver is None:
        final_delivery: DeliveryStatus = "committed_local"
    else:
        try:
            delivered = deliver(committed_for_callback)
            if delivered is False:
                raise RuntimeError("delivery_returned_false")
            final_delivery = "delivered"
        except Exception as exc:
            delivery_failed = True
            delivery_err = type(exc).__name__
            final_delivery = "delivery_failed"

    status_persisted = True
    try:
        _write_delivery_status(
            status_path,
            hold_id=pending.pending_id,
            seed_digest=actual_digest,
            delivery_status=final_delivery,
            delivery_error=delivery_err,
            updated_at=clock_fn(),
        )
    except Exception:
        status_persisted = False

    # Verify actual on-disk retrievability (BOTH seed AND delivery sidecar) honestly.
    verified_seed, artifact_path = _resolve_verified_artifact(
        final_path,
        stage_path,
        hold_id=pending.pending_id,
        pending=pending,
        current_generation=current_generation,
        commit_state="valid",
        expected_commit=expected_commit,
    )
    sidecar_check_state, _ = _read_delivery_status_strict(
        status_path, hold_id=pending.pending_id, seed_digest=actual_digest
    )
    seed_retrievable = (
        verified_seed is not None and artifact_path is not None and sidecar_check_state != "invalid"
    )

    if not seed_retrievable or artifact_path is None:
        return TransferResult(
            status="delivery_failed",
            reason="commit_artifact_unavailable",
            hold_id=pending.pending_id,
            destination=dest,
            seed_digest=actual_digest,
            generation=current_generation,
            delivery_status=final_delivery,
            seed_retrievable=False,
            transfer_path=None,
            status_persisted=status_persisted,
            approvals_transferred=False,
        )

    if delivery_failed:
        res_reason = (
            "delivery_failed_seed_preserved"
            if status_persisted
            else "delivery_failed_status_unpersisted"
        )
        return TransferResult(
            status="delivery_failed",
            reason=res_reason,
            hold_id=pending.pending_id,
            destination=dest,
            seed_digest=actual_digest,
            generation=current_generation,
            delivery_status="delivery_failed",
            seed_retrievable=True,
            transfer_path=str(artifact_path),
            status_persisted=status_persisted,
            approvals_transferred=False,
        )

    if not status_persisted:
        return TransferResult(
            status="transferred",
            reason="delivery_status_write_failed",
            hold_id=pending.pending_id,
            destination=dest,
            seed_digest=actual_digest,
            generation=current_generation,
            delivery_status=final_delivery,
            seed_retrievable=True,
            transfer_path=str(artifact_path),
            status_persisted=False,
            approvals_transferred=False,
        )

    return TransferResult(
        status="transferred",
        reason="transfer_delivered" if deliver is not None else "transfer_committed",
        hold_id=pending.pending_id,
        destination=dest,
        seed_digest=actual_digest,
        generation=current_generation,
        delivery_status=final_delivery,
        seed_retrievable=True,
        transfer_path=str(artifact_path),
        status_persisted=True,
        approvals_transferred=False,
    )


def retrieve_committed_transfer(
    hold_id: str,
    *,
    audit_db_path: Optional[str] = None,
    transfer_dir: Optional[str | Path] = None,
) -> Optional[CommittedTransfer]:
    """Retrieve a committed transfer seed with crash-recovery reconciliation.

    - Never deletes staging files when the hold is absent from this DB or still
      ``pending`` (prevents cross-DB or in-flight clobber).
    - Cleans up abandoned staging files ONLY for affirmative terminal
      non-transferred holds owned by this store, or for losing nonces AFTER
      ``final_path`` passes full verification.
    - Rejects malformed SQLite commit metadata, missing commit bindings for
      nonce-staged files, inconsistent Pak summaries, malformed timestamps, and
      existing zero-byte or unknown-status sidecar files.
    """
    store = PendingStore(audit_db_path)
    store_fp = _store_fingerprint(store.path)
    try:
        found_row = store._get_with_generation(hold_id)
    except HoldDataError:
        return None
    if found_row is None:
        return None
    pending, current_generation = found_row
    final_path = _transfer_path(hold_id, transfer_dir, store_fingerprint=store_fp)
    status_path = _status_path(hold_id, transfer_dir, store_fingerprint=store_fp)
    legacy_final_path = _transfer_path(hold_id, transfer_dir)
    legacy_status_path = _status_path(hold_id, transfer_dir)

    commit_state, commit_rec = store._get_transfer_commit_record(hold_id)
    if pending.status != "transferred":
        # Clean up abandoned stages ONLY when SQLite affirmatively confirms BOTH a
        # terminal non-transferred status AND zero commit records (commit_state == 'absent').
        # If any valid or invalid commit record contradicts pending.status, preserve staging!
        if pending.status in _TERMINAL_NON_TRANSFERRED_STATUSES and commit_state == "absent":
            _cleanup_abandoned_stages(
                hold_id,
                transfer_dir,
                store_fingerprint=store_fp,
            )
        return None

    if commit_state == "invalid":
        return None
    commit_fp = (
        commit_rec.get("store_fingerprint")
        if commit_state == "valid" and commit_rec is not None
        else None
    )
    if commit_fp is not None and commit_fp != store_fp:
        # Commit record belongs to another SQLite store path (e.g., cloned DB);
        # refuse to read, promote, or clean up another store's artifacts!
        return None

    winning_nonce = (
        commit_rec["nonce"]
        if commit_state == "valid"
        and commit_rec is not None
        and isinstance(commit_rec.get("nonce"), str)
        and _STAGE_NONCE_RE.fullmatch(commit_rec["nonce"])
        else None
    )

    allow_legacy_paths = commit_state == "absent" or (commit_state == "valid" and commit_fp is None)
    active_final_path = final_path
    active_status_path = status_path
    data = _load_verified_seed_file(
        final_path,
        hold_id=hold_id,
        pending=pending,
        current_generation=current_generation,
        commit_state=commit_state,
        expected_commit=commit_rec,
    )
    if data is None and allow_legacy_paths:
        # Pre-namespacing artifact (either legacy nonce-less or pre-fingerprint nonce-bearing).
        legacy_data = _load_verified_seed_file(
            legacy_final_path,
            hold_id=hold_id,
            pending=pending,
            current_generation=current_generation,
            commit_state=commit_state,
            expected_commit=commit_rec,
        )
        if legacy_data is not None:
            data = legacy_data
            active_final_path = legacy_final_path
            active_status_path = legacy_status_path

    final_verified = data is not None
    if data is None:
        stage_candidates: list[Path] = []
        if winning_nonce is not None:
            stage_candidates.append(
                _stage_path(hold_id, nonce=winning_nonce, transfer_dir=transfer_dir)
            )
            if allow_legacy_paths:
                active_final_path = legacy_final_path
                active_status_path = legacy_status_path
        else:
            stage_candidates.append(_stage_path(hold_id, nonce=None, transfer_dir=transfer_dir))
            active_final_path = legacy_final_path
            active_status_path = legacy_status_path
        staged: Optional[dict[str, Any]] = None
        winning_stage: Optional[Path] = None
        for cand in stage_candidates:
            loaded = _load_verified_seed_file(
                cand,
                hold_id=hold_id,
                pending=pending,
                current_generation=current_generation,
                commit_state=commit_state,
                expected_commit=commit_rec,
            )
            if loaded is not None:
                staged = loaded
                winning_stage = cand
                break
        if staged is not None and winning_stage is not None:
            if not allow_legacy_paths:
                promoted = _promote_staged_seed(winning_stage, active_final_path)
                if promoted:
                    final_verified = (
                        _load_verified_seed_file(
                            active_final_path,
                            hold_id=hold_id,
                            pending=pending,
                            current_generation=current_generation,
                            commit_state=commit_state,
                            expected_commit=commit_rec,
                        )
                        is not None
                    )
            # Legacy unbound transfers (commit_fp is None) stay strictly read-only:
            # return the verified staged seed without promoting, renaming, or cleaning up.
            data = staged
        else:
            data = _load_verified_seed_file(
                active_final_path,
                hold_id=hold_id,
                pending=pending,
                current_generation=current_generation,
                commit_state=commit_state,
                expected_commit=commit_rec,
            )
            final_verified = data is not None
            if data is None:
                return None

    if final_verified and not allow_legacy_paths:
        _cleanup_abandoned_stages(
            hold_id,
            transfer_dir,
            keep_nonce=winning_nonce,
            store_fingerprint=store_fp,
        )

    delivery: DeliveryStatus = data["delivery_status"]
    delivery_error = str(data.get("delivery_error") or "")

    sidecar_state, sidecar = _read_delivery_status_strict(
        active_status_path, hold_id=hold_id, seed_digest=data["seed_digest"]
    )
    if sidecar_state == "invalid":
        return None
    if sidecar_state == "valid" and sidecar is not None:
        delivery, delivery_error = sidecar

    committed_at_val = (
        float(commit_rec["committed_at"])
        if commit_state == "valid"
        and commit_rec is not None
        and _is_finite_timestamp(commit_rec.get("committed_at"))
        else float(data["committed_at"])
    )
    return CommittedTransfer(
        hold_id=hold_id,
        session_id=str(data["session_id"]),
        generation=int(data["generation"]),
        destination=data["destination"],
        seed_digest=data["seed_digest"],
        confirmation_digest=str(data["confirmation_digest"]),
        pak=copy.deepcopy(data["pak"]),
        seed_prompt=data["seed_prompt"],
        committed_at=committed_at_val,
        delivery_status=delivery,
        delivery_error=delivery_error,
        approvals_transferred=False,
    )


def export_transfer_for_reader(
    committed: CommittedTransfer,
    *,
    scope: Any,
    history: tuple[Any, ...],
    complete: bool,
    reader: Any,
) -> dict[str, Any]:
    """Export a committed transfer Pak through the reader-capability gate.

    Enforces strict binding between the confirmed transfer and authorization:
    ``reader.reader_id == scope.recipient == committed.destination`` and
    ``scope.source_session == committed.session_id``.
    """
    from tokenpak.protocol._handoff_limits import (
        ExportControlError,
        ReaderCapabilities,
        Scope,
        export_handoff_for_reader,
    )

    if type(committed) is not CommittedTransfer:
        raise ExportControlError("invalid_handoff", "committed must be a CommittedTransfer")
    if type(scope) is not Scope:
        raise ExportControlError("invalid_scope", "Export requires a valid Scope.")
    if scope.recipient != committed.destination:
        raise ExportControlError(
            "destination_recipient_mismatch",
            "Authorization scope recipient does not match confirmed transfer destination.",
        )
    if (
        not isinstance(committed.session_id, str)
        or not committed.session_id
        or committed.session_id != committed.session_id.strip()
    ):
        raise ExportControlError(
            "source_session_required",
            "Gated export requires an exact, non-empty source session identifier.",
        )
    pak_meta = committed.pak.get("reroute_metadata") if isinstance(committed.pak, Mapping) else None
    if not isinstance(pak_meta, Mapping):
        raise ExportControlError(
            "source_session_required",
            "Gated export requires pak.reroute_metadata with an exact source_session_id.",
        )
    pak_session = pak_meta.get("source_session_id")
    if not isinstance(pak_session, str) or not pak_session or pak_session != pak_session.strip():
        raise ExportControlError(
            "source_session_required",
            "Gated export requires a non-empty string pak.reroute_metadata.source_session_id.",
        )
    if (
        not isinstance(scope.source_session, str)
        or not scope.source_session
        or scope.source_session != scope.source_session.strip()
    ):
        raise ExportControlError(
            "source_session_required",
            "Gated export requires an exact, non-empty authorization scope source_session.",
        )
    if pak_session != committed.session_id or scope.source_session != committed.session_id:
        raise ExportControlError(
            "source_session_mismatch",
            "Authorization scope, held session, and Pak source_session_id must match exactly.",
        )
    if type(reader) is not ReaderCapabilities:
        raise ExportControlError(
            "untrusted_export_recipient",
            "Target reader capabilities must be supplied as ReaderCapabilities.",
        )
    if reader.reader_id != committed.destination:
        raise ExportControlError(
            "destination_recipient_mismatch",
            "Target reader identity does not match confirmed transfer destination.",
        )

    return export_handoff_for_reader(
        committed.pak,
        scope=scope,
        history=history,
        complete=complete,
        reader=reader,
    )


__all__ = [
    "CommittedTransfer",
    "TransferBinding",
    "TransferPreview",
    "TransferRejectedError",
    "TransferResult",
    "cancel_held_transfer",
    "compute_confirmation_digest",
    "compute_seed_digest",
    "confirm_held_transfer",
    "decline_held_transfer",
    "export_transfer_for_reader",
    "preview_held_transfer",
    "retrieve_committed_transfer",
]
