# SPDX-License-Identifier: Apache-2.0
"""Offline local preview and confirmed mutually-exclusive handoff transfer (SGR-07).

Guarantees:
- Preview is strictly local and ephemeral: sends nothing upstream, writes no
  approvals, mutates no hold state, and preserves all spend totals.
- Confirmation binds strictly to exact ``(hold_id, generation, seed_digest,
  destination, expires_at)``. Stale previews, mismatched bindings, and expired
  holds are rejected fail-closed.
- Replay and transfer are mutually exclusive via one atomic SQLite transition
  (``pending`` -> ``transferred``). Committing a transfer closes the hold
  against replay while keeping the checked seed durably retrievable even when
  delivery fails.
- Declining leaves the hold ``pending`` and available for replay or a future
  transfer. Cancelling ends the hold (``discarded``) and revokes session grants.
- Spending totals in ``monitor.db`` are never altered and zero approvals ever
  transfer to the destination.
"""

from __future__ import annotations

import hashlib
import json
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
from tokenpak.proxy.tokenpak_guard.approvals import ContextApprovals, scope_key
from tokenpak.proxy.tokenpak_guard.contracts import PendingRequest
from tokenpak.proxy.tokenpak_guard.pending import PendingStore

TransferStatus = Literal["transferred", "delivery_failed", "declined", "cancelled", "rejected"]
DeliveryStatus = Literal[
    "none", "pending_delivery", "committed_local", "delivered", "delivery_failed"
]

_MAX_DESTINATION_CHARS = 256


class TransferRejectedError(ValueError):
    """Fail-closed rejection for an invalid, stale, expired, or credential-bearing transfer."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(f"{code}: {message}")
        self.code = code
        self.detail = message


@dataclass(frozen=True)
class TransferBinding:
    """Immutable confirmation binding for one exact hold snapshot and destination."""

    hold_id: str
    generation: int
    seed_digest: str
    destination: str
    expires_at: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "hold_id": self.hold_id,
            "generation": self.generation,
            "seed_digest": self.seed_digest,
            "destination": self.destination,
            "expires_at": self.expires_at,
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
            "pak": self.pak,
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
    approvals_transferred: Literal[False] = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "hold_id": self.hold_id,
            "session_id": self.session_id,
            "generation": self.generation,
            "destination": self.destination,
            "seed_digest": self.seed_digest,
            "pak": self.pak,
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


def _canonical_json(obj: Any) -> str:
    return json.dumps(
        obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False
    )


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


def _transfer_path(hold_id: str, transfer_dir: Optional[str | Path] = None) -> Path:
    digest = hashlib.sha256(hold_id.encode("utf-8", "surrogatepass")).hexdigest()
    return _resolve_transfer_dir(transfer_dir) / f"transfer_{digest}.json"


def _build_checked_seed_for_hold(
    pending: PendingRequest,
) -> tuple[dict[str, Any], str, int]:
    """Build and credential-check the handoff seed for *pending* completely offline."""
    try:
        raw_text = pending.raw_request_blob.decode("utf-8")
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
    binding = TransferBinding(
        hold_id=pending.pending_id,
        generation=generation,
        seed_digest=seed_digest,
        destination=dest,
        expires_at=pending.expires_at,
    )
    return TransferPreview(
        binding=binding,
        session_id=pending.session_id,
        model=pending.model,
        pak=pak_dict,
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
    """Cancel the held request so neither replay nor transfer can proceed."""
    store = PendingStore(audit_db_path)
    found = store._get_with_generation(hold_id)
    if found is None:
        return TransferResult(status="rejected", reason="hold_not_found", hold_id=hold_id)
    pending, generation = found
    ok, reason = store._cancel_hold(hold_id, expected_generation=expected_generation)
    if not ok:
        return TransferResult(
            status="rejected",
            reason=reason,
            hold_id=hold_id,
            generation=generation,
        )
    if revoke_session_approvals and pending.session_id:
        approvals = ContextApprovals(store.path)
        hdrs = pending.raw_request_headers or {}
        sess_key = scope_key(pending.session_id, "", hdrs)
        model_key = scope_key(pending.session_id, pending.model, hdrs)
        approvals.revoke_session(sess_key, model_key, session_id=pending.session_id)
    return TransferResult(
        status="cancelled",
        reason="hold_cancelled",
        hold_id=pending.pending_id,
        generation=generation,
        delivery_status="none",
        seed_retrievable=False,
        approvals_transferred=False,
    )


def _write_transfer_record(path: Path, record: Mapping[str, Any]) -> None:
    text = json.dumps(dict(record), indent=2, ensure_ascii=False)
    check_json(text)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    write_private_text(path, text)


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

    Binds strictly to ``(hold_id, generation, seed_digest, destination)``.
    Closes the hold against replay atomically BEFORE invoking ``deliver`` so a
    failed delivery never re-opens replay while keeping the checked seed
    durably retrievable via :func:`retrieve_committed_transfer`.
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

    out_path = _transfer_path(pending.pending_id, transfer_dir)
    committed_at = check_now
    base_record: dict[str, Any] = {
        "hold_id": pending.pending_id,
        "session_id": pending.session_id,
        "generation": current_generation,
        "destination": dest,
        "seed_digest": actual_digest,
        "hold_request_hash": pending.request_hash,
        "hold_model": pending.model,
        "pak": pak_dict,
        "seed_prompt": seed_prompt,
        "committed_at": committed_at,
        "delivery_status": "pending_delivery",
        "delivery_error": "",
        "approvals_transferred": False,
    }

    def _stage_record() -> None:
        _write_transfer_record(out_path, base_record)

    def _rollback_record() -> None:
        out_path.unlink(missing_ok=True)

    try:
        committed_ok, commit_reason = store._commit_transfer(
            pending_id=pending.pending_id,
            expected_generation=binding.generation,
            expected_request_hash=pending.request_hash,
            expected_expires_at=binding.expires_at,
            expected_held_route=pending.held_route,
            now=check_now,
            on_locked_write=_stage_record,
            on_rollback=_rollback_record,
        )
    except Exception:
        return TransferResult(
            status="rejected",
            reason="commit_storage_error",
            hold_id=binding.hold_id,
            destination=dest,
            seed_digest=actual_digest,
            generation=current_generation,
        )

    if not committed_ok:
        return TransferResult(
            status="rejected",
            reason=commit_reason,
            hold_id=binding.hold_id,
            destination=dest,
            seed_digest=actual_digest,
            generation=current_generation,
        )

    committed = CommittedTransfer(
        hold_id=pending.pending_id,
        session_id=pending.session_id,
        generation=current_generation,
        destination=dest,
        seed_digest=actual_digest,
        pak=pak_dict,
        seed_prompt=seed_prompt,
        committed_at=committed_at,
        delivery_status="pending_delivery",
        delivery_error="",
        approvals_transferred=False,
    )

    if deliver is None:
        final_status: DeliveryStatus = "committed_local"
        base_record["delivery_status"] = final_status
        try:
            _write_transfer_record(out_path, base_record)
        except Exception:
            pass
        return TransferResult(
            status="transferred",
            reason="transfer_committed",
            hold_id=pending.pending_id,
            destination=dest,
            seed_digest=actual_digest,
            generation=current_generation,
            delivery_status=final_status,
            seed_retrievable=True,
            transfer_path=str(out_path),
            approvals_transferred=False,
        )

    try:
        delivered = deliver(committed)
        if delivered is False:
            raise RuntimeError("delivery_returned_false")
    except Exception as exc:
        err_name = type(exc).__name__
        base_record["delivery_status"] = "delivery_failed"
        base_record["delivery_error"] = err_name
        try:
            _write_transfer_record(out_path, base_record)
        except Exception:
            pass
        return TransferResult(
            status="delivery_failed",
            reason="delivery_failed_seed_preserved",
            hold_id=pending.pending_id,
            destination=dest,
            seed_digest=actual_digest,
            generation=current_generation,
            delivery_status="delivery_failed",
            seed_retrievable=True,
            transfer_path=str(out_path),
            approvals_transferred=False,
        )

    base_record["delivery_status"] = "delivered"
    try:
        _write_transfer_record(out_path, base_record)
    except Exception:
        pass
    return TransferResult(
        status="transferred",
        reason="transfer_delivered",
        hold_id=pending.pending_id,
        destination=dest,
        seed_digest=actual_digest,
        generation=current_generation,
        delivery_status="delivered",
        seed_retrievable=True,
        transfer_path=str(out_path),
        approvals_transferred=False,
    )


def retrieve_committed_transfer(
    hold_id: str,
    *,
    audit_db_path: Optional[str] = None,
    transfer_dir: Optional[str | Path] = None,
) -> Optional[CommittedTransfer]:
    """Retrieve a previously committed transfer seed with integrity verification.

    Ensures the hold is in ``transferred`` state in ``spend_guard.db``, verifies
    the stored seed passes the credential check, and confirms ``seed_digest``
    matches the persisted payload.
    """
    store = PendingStore(audit_db_path)
    pending = store.get_by_id(hold_id)
    if pending is None or pending.status != "transferred":
        return None
    path = _transfer_path(hold_id, transfer_dir)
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
        delivery = str(data.get("delivery_status") or "committed_local")
        if delivery not in (
            "none",
            "pending_delivery",
            "committed_local",
            "delivered",
            "delivery_failed",
        ):
            return None
        return CommittedTransfer(
            hold_id=hold_id,
            session_id=str(data.get("session_id") or pending.session_id),
            generation=int(data["generation"]),
            destination=data["destination"],
            seed_digest=data["seed_digest"],
            pak=data["pak"],
            seed_prompt=data["seed_prompt"],
            committed_at=float(data["committed_at"]),
            delivery_status=delivery,  # type: ignore[arg-type]
            delivery_error=str(data.get("delivery_error") or ""),
            approvals_transferred=False,
        )
    except Exception:
        return None


__all__ = [
    "CommittedTransfer",
    "TransferBinding",
    "TransferPreview",
    "TransferRejectedError",
    "TransferResult",
    "cancel_held_transfer",
    "compute_seed_digest",
    "confirm_held_transfer",
    "decline_held_transfer",
    "preview_held_transfer",
    "retrieve_committed_transfer",
]
