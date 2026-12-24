# SPDX-License-Identifier: Apache-2.0
"""Offline local preview and confirmed mutually-exclusive handoff transfer (SGR-07).

Guarantees:
- Preview is strictly local and ephemeral: sends nothing upstream, writes no
  approvals, mutates no hold state, and preserves all spend totals.
- Confirmation enforces a single authoritative ``confirmation_digest`` binding
  all five documented dimensions: ``(hold_id, generation, seed_digest,
  destination, expires_at)``. Stale previews, destination swaps, mismatched
  bindings, and expired holds are rejected fail-closed.
- Crash-consistent staged-commit-reconcile persistence:
  1. Write the immutable, credential-checked seed to a staging file BEFORE the
     SQLite transaction (zero filesystem I/O inside SQLite ``BEGIN IMMEDIATE``).
  2. Atomically transition ``pending_requests.status`` from ``pending`` to
     ``transferred`` (strictly mutually exclusive with replay).
  3. Atomically promote staging -> committed seed file via ``os.replace``.
     If interrupted between SQLite commit and promotion, retrieval reconciles
     and promotes the staged seed automatically; if SQLite did not commit,
     retrieval rejects and cleans up any orphaned staging file.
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
import json
import os
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal, Optional

from tokenpak.proxy._handoff_check import (
    HandoffOmitted,
    check_json,
    saved_bytes,
    write_private_text,
)
from tokenpak.proxy.reroute import (
    TopicDriftResult,
    build_reroute_handoff_pak,
    compute_topic_drift,
    decompose_request_tokens,
    load_reroute_config,
)
from tokenpak.proxy.tokenpak_guard.contracts import PendingRequest
from tokenpak.proxy.tokenpak_guard.pending import PendingStore

TransferStatus = Literal["transferred", "delivery_failed", "declined", "cancelled", "rejected"]
DeliveryStatus = Literal[
    "none", "pending_delivery", "committed_local", "delivered", "delivery_failed"
]

_MAX_DESTINATION_CHARS = 256
_GZIP_MAGIC = b"\x1f\x8b"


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


def _resolve_transfer_dir(transfer_dir: Optional[str | Path] = None) -> Path:
    if transfer_dir is not None:
        return Path(transfer_dir)
    return load_reroute_config().resolved_handoff_dir() / "transfers"


def _hold_file_key(hold_id: str) -> str:
    return hashlib.sha256(hold_id.encode("utf-8", "surrogatepass")).hexdigest()


def _stage_path(hold_id: str, transfer_dir: Optional[str | Path] = None) -> Path:
    return _resolve_transfer_dir(transfer_dir) / f"staging_{_hold_file_key(hold_id)}.json"


def _transfer_path(hold_id: str, transfer_dir: Optional[str | Path] = None) -> Path:
    return _resolve_transfer_dir(transfer_dir) / f"transfer_{_hold_file_key(hold_id)}.json"


def _status_path(hold_id: str, transfer_dir: Optional[str | Path] = None) -> Path:
    return _resolve_transfer_dir(transfer_dir) / f"transfer_{_hold_file_key(hold_id)}.status.json"


def _build_checked_seed_for_hold(
    pending: PendingRequest,
) -> tuple[dict[str, Any], str, int]:
    """Build and credential-check the handoff seed for *pending* completely offline.

    Handles both decompressed bytes (returned by ``PendingStore``) and raw
    gzipped bytes defensively.
    """
    try:
        blob = pending.raw_request_blob
        if blob.startswith(_GZIP_MAGIC):
            blob = gzip.decompress(blob)
        raw_text = blob.decode("utf-8")
        body = json.loads(raw_text)
    except Exception as exc:
        raise TransferRejectedError(
            "invalid_held_request", f"Held request payload cannot be parsed: {type(exc).__name__}"
        ) from None
    if not isinstance(body, dict):
        raise TransferRejectedError(
            "invalid_held_request", "Held request body must be a JSON object"
        )

    _, hist_tok, _, _ = decompose_request_tokens(body)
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
            savings_usd=0.0,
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
    store = PendingStore(audit_db_path)
    found = store._get_with_generation(hold_id)
    if found is None:
        raise TransferRejectedError("hold_not_found", f"No held request found for {hold_id!r}")
    pending, generation = found
    reason = _hold_rejection_reason(pending, check_now)
    if reason is not None:
        raise TransferRejectedError(reason, f"Held request cannot be previewed ({reason})")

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
    found = store._get_with_generation(hold_id)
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
        return TransferResult(
            status="rejected",
            reason=reason,
            hold_id=hold_id,
            generation=generation,
        )
    return TransferResult(
        status="cancelled",
        reason="hold_cancelled",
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


def _read_delivery_status(
    path: Path, *, hold_id: str, seed_digest: str
) -> Optional[tuple[DeliveryStatus, str]]:
    raw = saved_bytes(path)
    if not raw:
        return None
    try:
        data = json.loads(raw.decode("utf-8"))
        if (
            not isinstance(data, Mapping)
            or data.get("hold_id") != hold_id
            or data.get("seed_digest") != seed_digest
        ):
            return None
        delivery = str(data.get("delivery_status") or "")
        if delivery not in (
            "none",
            "pending_delivery",
            "committed_local",
            "delivered",
            "delivery_failed",
        ):
            return None
        return delivery, str(data.get("delivery_error") or "")  # type: ignore[return-value]
    except Exception:
        return None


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


def _load_verified_seed_file(
    path: Path, *, hold_id: str, pending: PendingRequest
) -> Optional[dict[str, Any]]:
    raw = saved_bytes(path)
    if not raw:
        return None
    try:
        text = raw.decode("utf-8")
        check_json(text)
        data = json.loads(text)
        if (
            not isinstance(data, Mapping)
            or data.get("hold_id") != hold_id
            or data.get("approvals_transferred") is not False
            or not isinstance(data.get("pak"), dict)
            or not isinstance(data.get("seed_prompt"), str)
            or not isinstance(data.get("seed_digest"), str)
            or not isinstance(data.get("destination"), str)
        ):
            return None
        recomputed = compute_seed_digest(
            data["pak"],
            data["seed_prompt"],
            request_hash=str(data.get("hold_request_hash") or pending.request_hash),
            model=str(data.get("hold_model") or pending.model),
        )
        if recomputed != data["seed_digest"]:
            return None
        conf_digest = str(data.get("confirmation_digest") or "")
        expected_conf = compute_confirmation_digest(
            hold_id=hold_id,
            generation=int(data["generation"]),
            seed_digest=data["seed_digest"],
            destination=data["destination"],
            expires_at=float(data.get("hold_expires_at", pending.expires_at)),
        )
        if conf_digest and conf_digest != expected_conf:
            return None
        return dict(data)
    except Exception:
        return None


def confirm_held_transfer(
    binding: TransferBinding,
    *,
    expected_destination: Optional[str] = None,
    audit_db_path: Optional[str] = None,
    transfer_dir: Optional[str | Path] = None,
    deliver: Optional[Callable[[CommittedTransfer], Any]] = None,
    now: Optional[float] = None,
) -> TransferResult:
    """Confirm and atomically commit a mutually-exclusive held-request transfer.

    Enforces the complete five-field binding via ``confirmation_digest``,
    stages the immutable seed before the SQLite commit, closes replay atomically
    in SQLite, promotes the staged seed, and records delivery status separately
    with fail-honest reporting.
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

    check_now = time.time() if now is None else float(now)
    if check_now >= binding.expires_at:
        return TransferResult(
            status="rejected",
            reason="preview_expired",
            hold_id=binding.hold_id,
            destination=dest,
            seed_digest=binding.seed_digest,
            generation=binding.generation,
        )

    store = PendingStore(audit_db_path)
    found = store._get_with_generation(binding.hold_id)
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
    if current_generation != binding.generation or pending.expires_at != binding.expires_at:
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

    stage_path = _stage_path(pending.pending_id, transfer_dir)
    final_path = _transfer_path(pending.pending_id, transfer_dir)
    status_path = _status_path(pending.pending_id, transfer_dir)
    committed_at = check_now
    immutable_record: dict[str, Any] = {
        "hold_id": pending.pending_id,
        "session_id": pending.session_id,
        "generation": current_generation,
        "destination": dest,
        "seed_digest": actual_digest,
        "confirmation_digest": expected_conf_digest,
        "hold_request_hash": pending.request_hash,
        "hold_model": pending.model,
        "hold_expires_at": pending.expires_at,
        "pak": copy.deepcopy(pak_dict),
        "seed_prompt": seed_prompt,
        "committed_at": committed_at,
        "delivery_status": "pending_delivery",
        "delivery_error": "",
        "approvals_transferred": False,
    }

    # Phase 1: Stage immutable checked seed on disk BEFORE opening SQLite transaction.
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

    # Phase 2: Atomic SQLite transition pending -> transferred (zero FS I/O inside lock).
    try:
        committed_ok, commit_reason = store._commit_transfer(
            pending_id=pending.pending_id,
            expected_generation=binding.generation,
            expected_request_hash=pending.request_hash,
            expected_expires_at=binding.expires_at,
            expected_held_route=pending.held_route,
            now=check_now,
        )
    except Exception:
        stage_path.unlink(missing_ok=True)
        return TransferResult(
            status="rejected",
            reason="commit_storage_error",
            hold_id=binding.hold_id,
            destination=dest,
            seed_digest=actual_digest,
            generation=current_generation,
            seed_retrievable=False,
        )

    if not committed_ok:
        stage_path.unlink(missing_ok=True)
        return TransferResult(
            status="rejected",
            reason=commit_reason,
            hold_id=binding.hold_id,
            destination=dest,
            seed_digest=actual_digest,
            generation=current_generation,
            seed_retrievable=False,
        )

    # Phase 3: Promote staged seed -> final immutable seed file.
    promoted = _promote_staged_seed(stage_path, final_path)
    artifact_path = final_path if promoted else stage_path

    # Deep-copy pak for callback isolation (B7): callback mutations cannot touch persisted state.
    committed_for_callback = CommittedTransfer(
        hold_id=pending.pending_id,
        session_id=pending.session_id,
        generation=current_generation,
        destination=dest,
        seed_digest=actual_digest,
        confirmation_digest=expected_conf_digest,
        pak=copy.deepcopy(pak_dict),
        seed_prompt=seed_prompt,
        committed_at=committed_at,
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
            updated_at=time.time(),
        )
    except Exception:
        status_persisted = False

    # Verify actual on-disk retrievability honestly instead of assuming success.
    verified_seed = _load_verified_seed_file(
        final_path, hold_id=pending.pending_id, pending=pending
    ) or _load_verified_seed_file(stage_path, hold_id=pending.pending_id, pending=pending)
    seed_retrievable = verified_seed is not None

    if not seed_retrievable:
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

    - If SQLite does not show ``status == 'transferred'``, rejects retrieval and
      cleans up any orphaned staging file.
    - If SQLite committed ``transferred`` before promotion finished, validates
      and promotes the staged seed file automatically.
    - Overlays durable delivery status from the separate status sidecar when present.
    """
    store = PendingStore(audit_db_path)
    pending = store.get_by_id(hold_id)
    stage_path = _stage_path(hold_id, transfer_dir)
    final_path = _transfer_path(hold_id, transfer_dir)
    status_path = _status_path(hold_id, transfer_dir)

    if pending is None or pending.status != "transferred":
        # Clean up any uncommitted orphan stage file so it can never be mistaken for committed.
        try:
            stage_path.unlink(missing_ok=True)
        except OSError:
            pass
        return None

    data = _load_verified_seed_file(final_path, hold_id=hold_id, pending=pending)
    if data is None:
        # Interrupted commit recovery: SQLite committed 'transferred' before os.replace finished.
        staged = _load_verified_seed_file(stage_path, hold_id=hold_id, pending=pending)
        if staged is None:
            return None
        _promote_staged_seed(stage_path, final_path)
        data = staged

    delivery: DeliveryStatus = "committed_local"
    delivery_error = ""
    raw_delivery = str(data.get("delivery_status") or "committed_local")
    if raw_delivery in (
        "none",
        "pending_delivery",
        "committed_local",
        "delivered",
        "delivery_failed",
    ):
        delivery = raw_delivery  # type: ignore[assignment]
        delivery_error = str(data.get("delivery_error") or "")

    sidecar = _read_delivery_status(status_path, hold_id=hold_id, seed_digest=data["seed_digest"])
    if sidecar is not None:
        delivery, delivery_error = sidecar

    return CommittedTransfer(
        hold_id=hold_id,
        session_id=str(data.get("session_id") or pending.session_id),
        generation=int(data["generation"]),
        destination=data["destination"],
        seed_digest=data["seed_digest"],
        confirmation_digest=str(data.get("confirmation_digest") or ""),
        pak=copy.deepcopy(data["pak"]),
        seed_prompt=data["seed_prompt"],
        committed_at=float(data["committed_at"]),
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
    """Export a committed transfer Pak through the TRU-08 reader-capability gate."""
    from tokenpak.protocol._handoff_limits import export_handoff_for_reader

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
