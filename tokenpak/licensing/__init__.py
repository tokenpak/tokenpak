# SPDX-License-Identifier: Apache-2.0
"""License management — Free-tier defaults today, Pro ready.

This module implements I7 (License Activation), I8 (License Validation), and
I9 (License Store) from the Free-tier feature list. No real entitlement
server exists yet, so Free is the only live tier — but the API surface is
shaped so a Pro backend can plug in later without CLI changes.

Design invariants:
    - Missing key / missing license.json → Free tier (never error on clean install)
    - Stored license.json with no "tier" field → Free tier
    - A signed license counts only if its signature is right (``_signed_license``)
    - Unsigned notes in the file (``local_state``) only take access away
    - is_feature_enabled(name) is the single choke point for Pro gating
      *within this repository*. A sibling table,
      ``tokenpak.agent.license.validator.TIER_FEATURES`` /
      ``required_tier_for``, is a separate, externally-consumed choke
      point read directly by the private `tokenpak-paid` package's
      runtime command gate — see that module's docstring before assuming
      the two can be merged or that a feature missing from one has no
      equivalent in the other. The two vocabularies agree on tier for the
      one feature confirmed to overlap (``X1_ab_testing`` here /
      ``ab_testing`` there); that agreement is regression-tested in
      ``tests/license/test_gating_tables_no_silent_divergence.py``.
    - License store is JSON (human-inspectable): ``license.json`` in the
      TokenPak home, found in whichever default home holds it (see
      ``tokenpak._paths.license_file``)
"""

from __future__ import annotations

import contextlib
import importlib.util
import json
import os
import time
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Mapping, Optional

from tokenpak.licensing import _signed_license

# ---------------------------------------------------------------------------
# Tiers
# ---------------------------------------------------------------------------

TIER_FREE = "free"
TIER_PRO = "pro"

# Feature → minimum tier required. The product ships two tiers only — OSS
# (free) and Pro. Free features are implicit (not here). Add entries only for
# gated features; anything absent is treated as Free.
#
# Coded IDs here (C3_, T9_, A1_, ...) are this repo's own vocabulary for the
# OSS `tokenpak features` CLI surface. They are NOT the same table as
# `tokenpak.agent.license.validator.TIER_FEATURES`, which the private
# `tokenpak-paid` package reads directly by its own coarser names
# (`compression_advanced`, `team_analytics`, ...). See that module's
# docstring for why both exist and which single name is confirmed to mean
# the same thing on both sides today (`X1_ab_testing` / `ab_testing`).
_GATES: dict[str, str] = {
    # Compression. Code, logs, JSON and YAML are free.
    "C12_query_rewriting": TIER_PRO,
    # Proxy. Automatic failover is not active in this version.
    "R4_smart_routing": TIER_PRO,
    "R8_intent_policy_routing": TIER_PRO,
    "R13_oauth_auth_handling": TIER_PRO,
    "R14_capsule_integration": TIER_PRO,
    "R7_connection_pooling": TIER_PRO,
    # Cost / telemetry
    "T3_budget_enforcement": TIER_PRO,
    "T4_session_telemetry": TIER_PRO,
    "T5_cost_report_generation": TIER_PRO,
    "T9_replay_system": TIER_PRO,
    # Dashboard
    "D2_finops_page": TIER_PRO,
    "D3_engineering_page": TIER_PRO,
    "D4_audit_page": TIER_PRO,
    "D5_csv_export": TIER_PRO,
    "D6_json_export": TIER_PRO,
    "D7_session_filtering": TIER_PRO,
    "D8_realtime_stats_api": TIER_PRO,
    # Agentic
    "A1_workflow_engine": TIER_PRO,
    "A2_capabilities_registry": TIER_PRO,
    "A4_failure_memory": TIER_PRO,
    "A6_prefetcher": TIER_PRO,
    "A7_handoff_system": TIER_PRO,
    "A8_memory_promoter": TIER_PRO,
    "A9_precondition_gates": TIER_PRO,
    "A10_state_collector": TIER_PRO,
    "A11_workflow_budget": TIER_PRO,
    "A12_workflow_performance": TIER_PRO,
    "A13_validation_framework": TIER_PRO,
    "A14_runbook_generator": TIER_PRO,
    # CLI (Pro commands)
    "L8_trace": TIER_PRO,
    "L9_replay": TIER_PRO,
    "L10_route_manage": TIER_PRO,
    "L11_route_test": TIER_PRO,
    "L16_budget_manage": TIER_PRO,
    "L19_metrics_export": TIER_PRO,
    "L20_policy": TIER_PRO,
    "L24_trigger": TIER_PRO,
    "L25_workflow": TIER_PRO,
    # Advanced
    "X1_ab_testing": TIER_PRO,
    "X2_shadow_mode": TIER_PRO,
    "X3_regression_detection": TIER_PRO,
    "X4_baseline_registry": TIER_PRO,
    "X5_artifact_reuse": TIER_PRO,
    "X6_team_shared_vault": TIER_PRO,
    "X7_agent_registry": TIER_PRO,
    "X8_teacher_framework": TIER_PRO,
    # Infra
    "I4_security_pii_dlp": TIER_PRO,
    "I10_oauth_manager": TIER_PRO,
}

_TIER_ORDER = {
    TIER_FREE: 0,
    TIER_PRO: 1,
}

#: Tiers that were retired as products but may still appear in a license
#: already issued, mapped to the entitlement they were sold as.
#:
#: Retiring Team and Enterprise as *products* is correct — nobody can buy
#: them. Retiring them as *entitlements* was not intended and is not safe:
#: a license carrying one still loads, still reports its tier, and was
#: silently dropped to Free by ``_TIER_ORDER.get(tier, 0)``, so a paid
#: credential unlocked nothing and said nothing about why. The issuing
#: service still accepts ``tier`` over oss/pro/team/enterprise, so the
#: client must honour what the issuer can produce.
#:
#: These are deliberately string literals rather than restored constants:
#: the names are gone from the product, and only survive as data that may
#: arrive from outside.
_RETIRED_TIER_ENTITLEMENT = {
    "team": TIER_PRO,
    "enterprise": TIER_PRO,
}


#: The ``plan`` in a signed license comes before its ``tier``, as in TokenPak Pro.
_PLAN_TIER = {
    "free": TIER_FREE,
    "pro": TIER_PRO,
    "internal": TIER_PRO,
    **_RETIRED_TIER_ENTITLEMENT,
}


def effective_tier(tier: str) -> str:
    """The entitlement a tier grants, resolving retired names.

    ``known_tiers()`` deliberately does not include the retired names, so
    nothing renders them as choices.
    """
    return _RETIRED_TIER_ENTITLEMENT.get(tier, tier)


def known_tiers() -> tuple[str, ...]:
    """Tier names in ascending capability order.

    Derived from ``_TIER_ORDER`` so callers rendering a tier list never
    hardcode one (per ``feedback_always_dynamic``).
    """
    return tuple(sorted(_TIER_ORDER, key=lambda t: _TIER_ORDER[t]))


# ---------------------------------------------------------------------------
# Storage
# ---------------------------------------------------------------------------


def _license_path() -> Path:
    """Resolve the license file path through the canonical path resolver.

    One answer for every reader of the license, through
    ``tokenpak._paths.license_file``:
      1. ``TOKENPAK_LICENSE_FILE`` env var (explicit override).
      2. ``<TOKENPAK_HOME>/license.json`` when ``TOKENPAK_HOME`` is set; the
         default homes are not consulted.
      3. Otherwise whichever of ``~/.tpk/license.json`` (canonical, preferred)
         and ``~/.tokenpak/license.json`` (legacy) exists, even when the other
         home holds the rest of the install's state.
      4. No license anywhere: the selected home's ``license.json``.

    Beta-1 regression fix (found during validation): previously this hardcoded
    ``Path.home() / ".tokenpak" / "license.json"``, which silently
    bypassed ``TOKENPAK_HOME``. On a host with the env set elsewhere
    that meant ``activate`` would clobber the *real* home's
    ``~/.tokenpak/license.json`` instead of writing under the test
    sandbox — a sandbox-escape + home-directory boundary violation in one.
    """
    from tokenpak import _paths

    return _paths.license_file()


def _license_write_path() -> Path:
    """Where a license is written: the file in effect, else the install's write home.

    A license that is already installed is replaced where it is, in whichever
    default home holds it, so a read and the write that follows name the same
    file and the same ``.lock``. Only when no license exists anywhere does the
    write fall to the home a *new* install uses. That keeps the original
    guarantee: reads resolve compatibility-first and may name a directory this
    install merely inherited, and a write must not start a license there,
    because the file itself becomes the evidence that resolution then follows.
    """
    from tokenpak import _paths

    return _paths.license_file(for_write=True)


@dataclass
class License:
    """Current active license — Free by default, unless a key is stored."""

    tier: str = TIER_FREE
    key: str = ""
    activated_at: Optional[str] = None
    expires_at: Optional[str] = None  # ISO date; None = no expiry
    seats: int = 1
    email: str = ""
    #: active | pending_validation | unverified (the signature is not right), or the
    #: reason why a license is not valid any more: expired, revoked, ...
    status: str = "active"
    features_override: list[str] = field(default_factory=list)
    #: Days past ``expires_at`` the issuer allows, stamped into a signed license.
    grace_days: int = 0
    #: "" for a license without a signature, "verified", or what is wrong with it.
    #: A part of the installed file, so ``to_dict`` does not have it.
    signature: str = ""

    def to_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {
            "tier": self.tier,
            "key": self.key,
            "activated_at": self.activated_at,
            "expires_at": self.expires_at,
            "seats": self.seats,
            "email": self.email,
            "status": self.status,
            "features_override": list(self.features_override),
        }
        if self.grace_days:
            data["grace_days"] = self.grace_days
        return data

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "License":
        tier = str(data.get("tier") or TIER_FREE).lower()
        override = data.get("features_override")
        return cls(
            tier=TIER_FREE if tier == "oss" else tier,
            key=str(data.get("key") or ""),
            activated_at=data.get("activated_at"),
            expires_at=data.get("expires_at"),
            seats=_seats(data.get("seats")),
            email=str(data.get("email") or ""),
            status=str(data.get("status") or "active").lower(),
            features_override=(
                [name for name in override if isinstance(name, str)]
                if isinstance(override, list)
                else []
            ),
            grace_days=_grace_days(data.get("grace_days")),
        )


def _seats(raw: Any) -> int:
    try:
        return int(raw or 1)
    except (TypeError, ValueError, OverflowError):
        return 1


def _grace_days(raw: Any) -> int:
    """Read an issuer-stamped grace cushion; anything but a non-negative int is 0.

    A corrupt field must never extend a license beyond its declared end.
    """
    if isinstance(raw, bool) or not isinstance(raw, int):
        return 0
    return raw if raw >= 0 else 0


def _license_is_expired(lic: License, *, now: Optional[Any] = None) -> bool:
    """Whether *lic*'s declared end date has passed.

    ``expires_at`` is read the way the Pro gate reads it (ISO-8601, a trailing
    ``Z`` accepted) and extended by the issuer's ``grace_days``, so both sides
    agree on when a license ends. A value with no offset, including a bare
    date, is taken as UTC. No ``expires_at`` means no expiry. A value that
    cannot be read counts as expired, and a ``grace_days`` too large to add
    is ignored: nothing here ever widens what a license unlocks, so a corrupt
    field must not extend one, and must not raise out of a gate either.

    A signed Pro license carries ``expires_at`` but no ``status``, so without
    this a lapsed license read as ``active`` here while the Pro gate had
    already refused it.
    """
    raw = lic.expires_at
    if raw is None or raw == "":
        return False
    import datetime

    try:
        end = datetime.datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
    except ValueError:
        return True
    if end.tzinfo is None:
        end = end.replace(tzinfo=datetime.timezone.utc)
    try:
        end += datetime.timedelta(days=lic.grace_days)
    except OverflowError:
        # A cushion past what a timedelta holds, or one that carries the end
        # beyond the last representable date, is corrupt. The declared end stands.
        pass
    return (now or datetime.datetime.now(datetime.timezone.utc)) > end


def _license_status(lic: License) -> str:
    """The license's status as it applies now.

    The stored ``status`` is what the writer last recorded. An ``active``
    license past its ``expires_at`` is ``expired`` whatever the file says.
    """
    if lic.status == "active" and _license_is_expired(lic):
        return "expired"
    return lic.status


def _read_license_file() -> Optional[dict[str, Any]]:
    """The installed license file, or None without one that can be read."""
    try:
        data = json.loads(_license_path().read_text(encoding="utf-8"))
    except Exception:
        return None
    return data if isinstance(data, dict) else None


def load_license() -> License:
    """Read the stored license, or return Free defaults if absent/malformed."""
    data = _read_license_file()
    return License() if data is None else _license_from_file(data)


def _license_from_file(data: Mapping[str, Any]) -> License:
    """What a license file gives its owner now.

    A signed license counts only with a right signature. A license without one is what
    ``activate`` wrote, after the Pro service has checked it or with the development shim.
    """
    lic = License.from_dict(dict(data))
    signed = "signature" in data
    if signed:
        terms, lic.signature = _signed_license.check(data)
        if terms is None:
            return License(key=lic.key, status="unverified", signature=lic.signature)
    if data.get("plan") is not None:
        tier = _PLAN_TIER.get(str(data["plan"]).lower())
        if tier is not None and (signed or tier == TIER_FREE):
            lic.tier = tier
    lic.status = _signed_license.withdrawn(data) or lic.status
    return lic


class LicenseInstalledError(Exception):
    """An unverified write was refused: a current signed paid license is installed."""


_LICENSE_LOCK_TIMEOUT = 30.0
_LICENSE_LOCK_POLL = 0.05


class LicenseLockError(OSError):
    """The license write lock could not be taken; nothing was written."""


def _lock_acquire(fh):
    """Take the exclusive lock on byte 0 of ``fh``: POSIX ``flock``, Windows ``msvcrt``.

    Returns the matching release callable. Raises ``LicenseLockError`` when no
    supported backend exists or the lock is not obtained within the timeout —
    never degrades to an unlocked write.
    """
    try:
        import fcntl
    except ImportError:
        fcntl = None
    if fcntl is not None:
        fcntl.flock(fh, fcntl.LOCK_EX)
        return lambda: fcntl.flock(fh, fcntl.LOCK_UN)
    try:
        import msvcrt
    except ImportError:
        raise LicenseLockError("no supported file-lock backend (fcntl/msvcrt)") from None
    deadline = time.monotonic() + _LICENSE_LOCK_TIMEOUT
    while True:
        fh.seek(0)
        try:
            msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
            break
        except OSError as exc:
            if time.monotonic() >= deadline:
                raise LicenseLockError("timed out waiting for the license lock") from exc
            time.sleep(_LICENSE_LOCK_POLL)

    def _release():
        fh.seek(0)
        msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)

    return _release


@contextlib.contextmanager
def _license_write_lock(p: Path):
    """Cross-process lock shared with the Pro installer/refresher (flock / msvcrt byte 0)."""
    p.parent.mkdir(parents=True, exist_ok=True)
    with open(p.with_name(p.name + ".lock"), "a") as fh:
        release = _lock_acquire(fh)
        try:
            yield p
        finally:
            release()


def save_license(lic: License) -> None:
    """Persist license to disk (atomic write, owner-only).

    The write is serialized with the Pro installer under a shared lock and
    re-checks the installed file under it: this schema cannot hold a signature,
    so it never replaces a signed current paid license, whatever its key
    (``LicenseInstalledError``); a matching key does not mean unchanged
    signature or terms. Same-key re-activation is a no-write result in
    ``activate``. The lock is POSIX ``flock`` or Windows ``msvcrt`` byte 0; with neither, or on timeout, the write fails (``LicenseLockError``) before touching the license.

    This wrote the license at the process umask — 0664 on a default Linux
    setup — into a home created by a bare ``mkdir``, so activating on a fresh
    install produced a world-readable ``license.json`` inside a 0775
    directory. The license carries the entitlement grant and its signature;
    it belongs to the user who activated it and nobody else.

    The temp file is secured *before* the rename, so there is no window in
    which the contents exist on disk readable by others.
    """
    with _license_write_lock(_prepare_license_home()) as p:
        if _holds_signed_paid_license_file():
            raise LicenseInstalledError("license_already_installed")
        _write_license_file(lic.to_dict(), p)


def _prepare_license_home() -> Path:
    from tokenpak import _paths

    p = _license_write_path()
    try:
        _paths.ensure_home()
    except Exception:
        # Never let hardening prevent persistence; the file mode below is
        # applied regardless of whether the home could be re-secured.
        pass
    return p


def _write_license_file(data: Mapping[str, Any], p: Path) -> None:
    from tokenpak import _paths

    tmp = p.with_suffix(p.suffix + ".tmp")
    tmp.write_text(json.dumps(data, indent=2), encoding="utf-8")
    try:
        _paths.secure_file(tmp)
    except Exception:
        pass
    os.replace(tmp, p)
    try:
        _paths.secure_file(p)
    except Exception:
        pass


def delete_license() -> bool:
    """Remove stored license (revert to Free). Returns True if a file was removed."""
    p = _license_path()
    if p.exists():
        try:
            p.unlink()
            return True
        except OSError:
            return False
    return False


# ---------------------------------------------------------------------------
# Activation (placeholder — no live entitlement server yet)
# ---------------------------------------------------------------------------


@dataclass
class ActivationResult:
    ok: bool
    summary: str
    license: Optional[License] = None
    error: Optional[str] = None


# Explicit, unmistakable prefix for the dev-shim activation path. Chosen so a
# real purchased key can never accidentally trip the shim, and so the bypass
# is greppable in any stored license.json (mirrors the manual temp-gate's
# ``LOCAL-DEV-TEMP-NOT-A-REAL-KEY`` marker).
_DEVSHIM_PREFIX = "TPK-DEVSHIM-"


def _devshim_tier(key: str) -> str:
    """Parse the requested tier out of a dev-shim key.

    Shape: ``TPK-DEVSHIM-<TIER>-<anything>``. Recognizes any *paid* tier
    name from the canonical tier constants (no separate hardcoded list,
    per ``feedback_always_dynamic``); defaults to Pro when no tier segment
    is present.
    """
    paid = {TIER_PRO}
    for segment in key.lower().split("-"):
        if segment in paid:
            return segment
    return TIER_PRO


def _holds_current_paid_entitlement(lic: License) -> bool:
    """Whether *lic* entitles a paid tier right now (active, paid, unexpired)."""
    return (
        lic.status == "active"
        and _TIER_ORDER.get(effective_tier(lic.tier), 0) > _TIER_ORDER[TIER_FREE]
        and not _license_is_expired(lic)
    )


def _holds_signed_paid_license_file() -> bool:
    """Whether the installed file is a signed paid license that is still current.

    This only ever *withholds* an overwrite and never grants anything. So it does not
    check the signature: a newer TokenPak Pro may know a key that this version does not.
    A note that the license server has withdrawn the license does not count either. The
    server can take it back, and an unverified key is no reason to lose a signed license.
    """
    data = _read_license_file()
    if data is None or not isinstance(data.get("signature"), dict):
        return False
    names = [str(data.get(name)).lower() for name in ("plan", "tier")]
    if not any(_PLAN_TIER.get(name) == TIER_PRO for name in names):
        return False
    lic = License.from_dict(data)
    return lic.status == "active" and not _license_is_expired(lic)


def _already_installed_result() -> ActivationResult:
    status = _license_status(load_license())
    return ActivationResult(
        ok=False,
        summary=(
            f"A Pro license (status: {status}) is installed, so this key was not stored. "
            "Storing it would replace the installed license before the new key is "
            "verified. To replace it, activate a signed license file, or remove it "
            "first: tokenpak deactivate"
        ),
        error="license_already_installed",
    )


#: More than any license. A larger file is something else.
_LICENSE_FILE_LIMIT = 1_000_000

_KEY_IS_NOT_ENOUGH = (
    " A key alone does not unlock Pro. With a signed license file, run: tokenpak activate <file>"
)


def _names_a_file(key: str, path: str) -> bool:
    """Whether the user wrote a usual file name or a path in a folder that exists."""
    folder = os.path.dirname(path)
    return (
        key.lower().endswith((".json", ".txt", ".bak"))
        or key.startswith(("./", "../", "~"))
        or os.path.isdir(path)
        or (bool(folder.strip("/\\")) and os.path.isdir(folder))
    )


def _not_active_result(status: str) -> ActivationResult:
    return ActivationResult(
        ok=False,
        summary=f"This license is installed already, and it is {status}.",
        error=f"license_{status}",
    )


def _activate_file(path: str) -> ActivationResult:
    """Install a signed license file, only if it is right and valid now."""

    def refuse(error: str, summary: str) -> ActivationResult:
        return ActivationResult(ok=False, summary=summary, error=error)

    try:
        with open(path, "rb") as fh:
            raw = fh.read(_LICENSE_FILE_LIMIT + 1)
    except OSError as exc:
        return refuse("license_file_unreadable", f"Could not read the license file: {exc}")
    if len(raw) > _LICENSE_FILE_LIMIT:
        return refuse("license_file_too_large", "This file is too large for a TokenPak license.")
    try:
        data = json.loads(raw.decode("utf-8-sig"))
    except (ValueError, RecursionError):
        data = None
    if not isinstance(data, dict) or "signature" not in data:
        return refuse("not_a_signed_license", "This file is not a signed TokenPak license.")
    terms, reason = _signed_license.check(data)
    if terms is None:
        return refuse(
            f"signature_{reason}",
            "The signature of this license file is not right, so the license was not installed. "
            "Use the file as you received it. A license that is newer than this version of "
            "TokenPak can need an update first.",
        )
    lic = _license_from_file(data)
    status = _license_status(lic)
    if status != "active":
        return refuse(f"license_{status}", f"This license is {status}, so it was not installed.")

    try:
        with _license_write_lock(_prepare_license_home()) as p:
            installed = _read_license_file() or {}
            if _signed_license.same(installed, terms):
                # The notes about this license stay, also if its file was changed.
                notes = _signed_license.notes(installed, terms)
                lic = _license_from_file({**terms, _signed_license.LOCAL_STATE: notes})
                status = _license_status(lic)
                if status != "active":
                    return _not_active_result(status)
                if _signed_license.check(installed)[0] is not None:
                    return ActivationResult(True, "This license is already active.", lic)
                terms = {**terms, _signed_license.LOCAL_STATE: notes} if notes else terms
            if _holds_signed_paid_license_file() and not _holds_current_paid_entitlement(lic):
                return refuse(
                    "license_already_installed",
                    "A signed Pro license is installed, and this file is no Pro license. "
                    "To replace it, run first: tokenpak deactivate",
                )
            _write_license_file(terms, p)
    except OSError as exc:
        return refuse(str(exc), "Could not write license file.")
    until = f", valid until {lic.expires_at}" if lic.expires_at else ""
    if _license_is_expired(replace(lic, grace_days=0)):
        until = (
            f". It ended on {lic.expires_at} and works for {lic.grace_days} more days after that"
        )
    summary = f"License installed: {public_edition(lic.tier)}{until}."
    if lic.tier != TIER_FREE and importlib.util.find_spec("tokenpak_paid") is None:
        summary += " The Pro commands also need the TokenPak Pro package, which is not installed."
    return ActivationResult(True, summary, lic)


def activate(key: str, *, email: str = "") -> ActivationResult:
    """Install a signed license file, or store a license key for future validation.

    *key* can be the path of a signed license file. This is the way to unlock Pro. The
    rest of this text is about a key.

    No entitlement server exists yet, so we cannot know what tier a key
    buys. Tier defaults to Free; status is ``pending_validation`` until
    a real validator lands. This intentionally fails *safe* — anybody
    who tries to bypass payment by inventing a string sees Free-tier
    behavior, never Pro.

    The shape check below rejects obviously invalid inputs (empty,
    whitespace, too short, non-printable, internal placeholder strings)
    so the CLI never claims success on garbage. Genuine keys passing
    the shape check are stored verbatim for the validator to verify
    once wired (Pro daemon coordination).

    Important: this function does NOT grant Pro entitlements on its
    own. It is a *store-and-stage* step. ``is_feature_enabled`` is the
    single choke point that decides what a key buys.

    Two paths *can* produce an active paid tier:

    1. **Daemon-verified (production):** ``_consult_daemon_for_tier``
       below asks the local Pro daemon's ``/v1/features`` endpoint and
       upgrades the stored license only on a verified, non-placeholder
       signature. This is the real path; it is fail-closed.
    2. **Dev shim (local development only):** when the environment sets
       ``TOKENPAK_LICENSE_DEV_SHIM=1`` *and* the key starts with
       ``TPK-DEVSHIM-``, activation writes ``status="active"`` at the
       requested tier locally, bypassing the daemon. This is OFF by
       default and exists purely so the activation path is reproducible
       in tests/dev without K3 signing-key material. OSS users never see
       it unless they explicitly opt in.
    """
    import re

    key = (key or "").strip()
    if not key:
        return ActivationResult(
            ok=False,
            summary="No license key provided.",
            error="empty_key",
        )
    path = os.path.expanduser(key)
    if os.path.isfile(path):
        return _activate_file(path)
    if _names_a_file(key, path):
        return ActivationResult(
            ok=False, summary=f"There is no license file {key!r}.", error="no_license_file"
        )
    if len(key) < 16:
        return ActivationResult(
            ok=False,
            summary=(
                "License key is implausibly short (need ≥ 16 characters). "
                "Paste the full key from your purchase confirmation."
            ),
            error="key_too_short",
        )
    if not key.isprintable():
        return ActivationResult(
            ok=False,
            summary="License key contains non-printable characters.",
            error="non_printable_key",
        )
    # Allow alphanumeric, dash, dot, underscore, slash, plus, equals
    # (covers base64url + dotted token formats).
    if not re.match(r"^[A-Za-z0-9._/+=\-]+$", key):
        return ActivationResult(
            ok=False,
            summary=("License key has unexpected characters. Keys are alphanumeric plus '-._/+='."),
            error="bad_key_charset",
        )
    if key.lower() in {"test", "demo", "placeholder", "tbd", "free"}:
        return ActivationResult(
            ok=False,
            summary=f"{key!r} is not a real license key.",
            error="placeholder_key",
        )
    import datetime

    # ── Dev-shim activation (offline Pro local-daemon acceptance path) ───
    # When TOKENPAK_LICENSE_DEV_SHIM=1 AND the key carries the explicit
    # TPK-DEVSHIM- prefix, activate the requested tier locally WITHOUT a
    # daemon round-trip. This makes the Pro activation path reproducible
    # for testing without provisioning signing-key material or standing up
    # a Pro daemon, and lets us retire the hand-edited ~/.tokenpak/license.json
    # temp gate.
    #
    # PUBLIC SAFETY: OFF by default. With the env var unset (the only state
    # OSS users ever see) this block is skipped entirely and activation falls
    # through to the fail-closed daemon-consultation path below. A hand-edited
    # license.json still never unlocks Pro — is_feature_enabled remains the
    # choke point; only this explicitly-opted-in dev path or a daemon-verified
    # signature can set status="active" at a paid tier.
    if os.environ.get("TOKENPAK_LICENSE_DEV_SHIM") == "1" and key.upper().startswith(
        _DEVSHIM_PREFIX
    ):
        shim_tier = _devshim_tier(key)
        lic = License(
            tier=shim_tier,
            key=key,
            activated_at=datetime.datetime.utcnow().isoformat(timespec="seconds") + "Z",
            email=email,
            status="active",
        )
        try:
            save_license(lic)
        except Exception as exc:
            return ActivationResult(
                ok=False,
                summary="Could not write license file.",
                error=str(exc),
            )
        return ActivationResult(
            ok=True,
            license=lic,
            summary=(
                f"License activated via DEV SHIM (TOKENPAK_LICENSE_DEV_SHIM=1) "
                f"at tier={lic.tier}. This is a local development bypass, NOT a "
                f"real entitlement — unset the env var and run 'tokenpak "
                f"deactivate' to revert to Free."
            ),
        )

    # Staging a new key overwrites license.json before anything verifies it.
    # Over a license that is installed and still current, that trades a working
    # entitlement — including its signature, which this schema cannot hold and
    # cannot be re-derived from the key — for a pending stub, so one mistyped
    # key silently takes Pro away. Leave the installed license alone; replacing
    # it is a deliberate ``deactivate`` first.
    installed = load_license()
    if _holds_current_paid_entitlement(installed) or _holds_signed_paid_license_file():
        if installed.key and installed.key == key:
            status = _license_status(installed)
            if status != "active":
                return _not_active_result(status)
            return ActivationResult(
                ok=True,
                license=installed,
                summary=f"This key is already active. Active tier: {installed.tier}.",
            )
        return _already_installed_result()

    lic = License(
        tier=TIER_FREE,  # validator upgrades this once wired
        key=key,
        activated_at=datetime.datetime.utcnow().isoformat(timespec="seconds") + "Z",
        email=email,
        status="pending_validation",
    )
    try:
        save_license(lic)
    except LicenseInstalledError:
        return _already_installed_result()
    except Exception as exc:
        return ActivationResult(
            ok=False,
            summary="Could not write license file.",
            error=str(exc),
        )
    # Best-effort: ask the Pro daemon for the verified tier. Fails closed
    # — daemon unreachable, unverified signature, placeholder verifier
    # key, or timeout keeps the stored license at tier=FREE /
    # status=pending_validation. Local file edits MUST NEVER unlock Pro.
    daemon_state, advisory = _consult_daemon_for_tier(lic)
    if advisory == "license_replaced_during_consult":
        # Another writer installed a signed license while we consulted the
        # daemon; ``lic`` was never persisted, so it must not be returned.
        return ActivationResult(
            ok=False,
            summary=(
                "Another license was installed while this key was being verified, "
                "so this activation was not applied and the installed license was "
                "left unchanged. Run `tokenpak status` to see it, or retry."
            ),
            error="license_replaced_during_consult",
        )
    if daemon_state == "verified":
        summary = f"License key stored and verified by the Pro daemon. Active tier: {lic.tier}."
    elif daemon_state == "unverified":
        summary = (
            "License key stored. Pro daemon rejected verification "
            f"({advisory}). Pro features remain locked.{_KEY_IS_NOT_ENOUGH}"
        )
    elif daemon_state == "placeholder":
        summary = (
            "License key stored. Pro daemon is shipping a placeholder "
            "license public key (production rotation pending). "
            f"Verification is advisory only — Pro features remain locked.{_KEY_IS_NOT_ENOUGH}"
        )
    elif daemon_state == "unreachable":
        summary = (
            "License key stored. Pro daemon not running — Pro features "
            f"remain locked.{_KEY_IS_NOT_ENOUGH}"
        )
    else:
        summary = (
            "License key stored (pending validation). Free-tier features "
            f"remain active.{_KEY_IS_NOT_ENOUGH}"
        )
    return ActivationResult(ok=True, summary=summary, license=lic)


def _consult_daemon_for_tier(lic: "License") -> tuple[str, str]:
    """Ask the Pro daemon's ``/v1/features`` endpoint about ``lic``.

    Returns ``(state, advisory)`` where ``state`` is one of:

      ``"verified"``    — daemon returned ``signature.verified=true``
                          AND ``signature.key_is_placeholder=false``
                          AND ``is_valid=true``. ``lic`` was updated
                          in place and saved with the daemon-reported
                          tier + status="active".
      ``"unverified"``  — daemon returned ``signature.verified=false``;
                          advisory carries the failure reason.
      ``"placeholder"`` — daemon reports placeholder verifier key.
      ``"unreachable"`` — daemon probe failed, sock-info missing, HTTP
                          error, malformed payload, or any exception.
      ``"pending"``     — kept for forward-compatibility.

    Fail-closed: any exception or unexpected payload shape collapses
    to ``"unreachable"``. OSS NEVER claims Pro on partial info. Local
    ``license.json`` edits never bypass this — the function only
    writes back when the daemon explicitly returns a verified envelope.
    """
    import json
    import urllib.error
    import urllib.request

    try:
        from tokenpak.licensing.daemon_probe import (
            detect_daemon_state,
            sock_info_path,
        )
    except ImportError:
        return ("unreachable", "daemon_probe_unavailable")

    if detect_daemon_state() != "active":
        return ("unreachable", "daemon_not_listening")

    try:
        info_path = sock_info_path()
        info = json.loads(info_path.read_text(encoding="utf-8"))
        port = info.get("port")
        if not isinstance(port, int):
            return ("unreachable", "sock_info_missing_port")
    except (OSError, json.JSONDecodeError, ValueError):
        return ("unreachable", "sock_info_unreadable")

    url = f"http://127.0.0.1:{port}/v1/features"
    try:
        with urllib.request.urlopen(url, timeout=2.0) as resp:
            payload = json.loads(resp.read())
    except (urllib.error.URLError, OSError, ValueError, json.JSONDecodeError) as exc:
        return ("unreachable", f"http_error:{type(exc).__name__}")

    if not isinstance(payload, dict):
        return ("unreachable", "malformed_payload")

    sig = payload.get("signature") or {}
    if not isinstance(sig, dict):
        return ("unreachable", "malformed_signature_envelope")

    if sig.get("key_is_placeholder", False):
        return ("placeholder", "verifier_key_is_placeholder")

    if not sig.get("verified", False):
        reason = sig.get("reason", "unknown")
        return ("unverified", f"signature_{reason}")

    if not payload.get("is_valid", False):
        return ("unverified", str(payload.get("degraded_reason", "not_valid")))

    daemon_tier = str(payload.get("tier", TIER_FREE)).lower()
    if daemon_tier == TIER_PRO:
        lic.tier = daemon_tier
        lic.status = "active"
        try:
            save_license(lic)
        except LicenseInstalledError:
            return ("unverified", "license_replaced_during_consult")
        except Exception:
            return ("unreachable", "save_failed")
        return ("verified", f"daemon_tier:{daemon_tier}")

    return ("unverified", f"daemon_tier_not_paid:{daemon_tier}")


def deactivate() -> bool:
    """Remove stored license — reverts to Free."""
    return delete_license()


# ---------------------------------------------------------------------------
# Feature gating
# ---------------------------------------------------------------------------


def is_feature_enabled(feature: str, *, lic: Optional[License] = None) -> bool:
    """Return True if `feature` is available under the current/given license.

    Features absent from _GATES are Free — always enabled. This is the
    single choke point any callsite should route through when guarding
    Pro functionality.
    """
    if feature not in _GATES:
        return True
    required = _GATES[feature]
    if lic is None:
        lic = load_license()
    if lic.status != "active" or _license_is_expired(lic):
        # pending_validation / unverified / expired / revoked, or past its end date
        return required == TIER_FREE
    # A valid license can give single features.
    if feature in lic.features_override:
        return True
    return _TIER_ORDER.get(effective_tier(lic.tier), 0) >= _TIER_ORDER[required]


#: The two editions TokenPak presents publicly. ``free``/``pro``/``team``/
#: ``enterprise`` remain the *internal* entitlement taxonomy — they decide what
#: a license unlocks — but only these two names are shown to users. Advertising
#: Team and Enterprise as purchasable plans described products nobody can buy.
EDITION_BASE = "TokenPak"
EDITION_PRO = "TokenPak Pro"

#: Internal tiers that map onto the Pro edition publicly.
_PRO_EDITION_TIERS = frozenset({TIER_PRO, *_RETIRED_TIER_ENTITLEMENT})


def public_edition(tier: str) -> str:
    """Map an internal entitlement tier onto a public edition name."""
    return EDITION_PRO if tier in _PRO_EDITION_TIERS else EDITION_BASE


def is_public_plan(tier: str) -> bool:
    """Whether *tier* may be presented as a plan a user can obtain.

    Team and Enterprise are entitlement metadata carried by a verified
    license, not offerings — so they never appear in a plan catalog.
    """
    return tier in (TIER_FREE, TIER_PRO)


def describe_tier(tier: str) -> str:
    """Human-readable tier label, in public edition terms.

    Use :func:`internal_tier_label` when the audience is a diagnostic surface
    that genuinely needs the underlying tier name.
    """
    return public_edition(tier)


def internal_tier_label(tier: str) -> str:
    """Underlying entitlement tier name, for diagnostics and license metadata."""
    return {
        TIER_FREE: "Free",
        TIER_PRO: "Pro",
    }.get(tier, tier.title())


def discover_plans() -> list[dict[str, Any]]:
    """Derive the plan catalog dynamically from ``_GATES`` (Beta 1).

    Tier presence is data-driven: a tier appears in the catalog only if
    at least one feature is gated to it, which means adding a new
    feature with a new tier automatically shows up here — no hardcoded
    list to maintain (``feedback_always_dynamic.md``).

    Pricing data is read from a discovery file at
    ``<TOKENPAK_HOME>/pricing.json`` when present; otherwise the
    ``price`` field is the string ``"unannounced"`` (honest, not the
    misleading ``"TBD"`` that the Beta-1 readiness audit flagged).

    Returns a list of dicts:
        {tier, label, feature_count, features, price, blurb}
    in canonical order Free → Pro.
    """
    # Reverse the gate table: tier → [features]
    tier_features: dict[str, list[str]] = {TIER_FREE: []}
    for feature, required in _GATES.items():
        tier_features.setdefault(required, []).append(feature)

    pricing = _load_pricing_manifest()
    blurbs = _default_blurbs()
    order = (TIER_FREE, TIER_PRO)

    catalog: list[dict[str, Any]] = []
    for tier in order:
        if tier != TIER_FREE and tier not in tier_features:
            continue
        # Team/Enterprise features still exist in the gate table and still
        # unlock for a license that carries them; they are simply not offerings.
        if not is_public_plan(tier):
            continue
        feats = sorted(tier_features.get(tier, []))
        catalog.append(
            {
                "tier": tier,
                "label": describe_tier(tier),
                "feature_count": len(feats),
                "features": feats,
                "price": pricing.get(tier, "unannounced"),
                "blurb": blurbs.get(tier, ""),
            }
        )
    return catalog


def _load_pricing_manifest() -> dict[str, str]:
    """Read ``<TOKENPAK_HOME>/pricing.json`` if present.

    Shape: ``{"free": "$0", "pro": "$X/mo", ...}``. Missing / unparseable
    file → empty dict (callers fall back to ``"unannounced"``).
    """
    try:
        from tokenpak import _paths

        p = _paths.under("pricing.json")
        if not p.exists():
            return {}
        import json as _json

        data = _json.loads(p.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return {}
        return {str(k): str(v) for k, v in data.items()}
    except Exception:
        return {}


def _default_blurbs() -> dict[str, str]:
    return {
        TIER_FREE: (
            "Proxy, vault, compression, dashboard and savings tracking. Everything shipped today."
        ),
        TIER_PRO: (
            "Adds smart routing, session "
            "telemetry, trace + replay, CSV/JSON export, budget "
            "enforcement, OAuth, real-time stats API, shared vault, "
            "handoff system, workflow budgets, A/B testing, shadow "
            "mode, regression detection, FinOps + audit pages, "
            "DLP/PII scanning, connection pooling."
        ),
    }


def summary_for_cli(lic: Optional[License] = None) -> dict[str, Any]:
    """Everything the CLI commands need to render in one dict."""
    if lic is None:
        lic = load_license()
    features = {}
    for feat, tier in _GATES.items():
        features[feat] = {
            "min_tier": tier,
            "enabled": is_feature_enabled(feat, lic=lic),
        }
    return {
        "tier": lic.tier,
        "tier_label": describe_tier(lic.tier),
        "status": _license_status(lic),
        "email": lic.email,
        "activated_at": lic.activated_at,
        "expires_at": lic.expires_at,
        "seats": lic.seats,
        "has_key": bool(lic.key),
        "signature": lic.signature or None,
        "license_path": str(_license_path()),
        "gated_feature_count": len(_GATES),
        "enabled_gated_count": sum(1 for f in features.values() if f["enabled"]),
    }


__all__ = [
    "TIER_FREE",
    "TIER_PRO",
    "TIER_PRO",
    "TIER_PRO",
    "License",
    "ActivationResult",
    "load_license",
    "save_license",
    "delete_license",
    "activate",
    "deactivate",
    "is_feature_enabled",
    "describe_tier",
    "summary_for_cli",
]
