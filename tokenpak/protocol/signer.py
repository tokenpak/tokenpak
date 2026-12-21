# SPDX-License-Identifier: Apache-2.0
"""Local Ed25519 signing key management and receiver-controlled trust registry.

Security invariants:
- Private keys are stored with ``0o600`` permissions (and owner-only ACLs on
  Windows when ``icacls`` is available) using symlink-refusing atomic I/O.
- Loading validates that the opened key file is a regular file (never a
  symlink) with private owner-only permissions on POSIX.
- First-use key creation is serialized via interprocess file locking so
  concurrent callers always converge on a single signing identity.
- Key filenames incorporate a SHA-256 suffix of the exact issuer identifier so
  distinct issuers (e.g. ``agent:a`` vs ``agent_a``) never collide on disk.
- Trust is strictly receiver-controlled: a handoff envelope NEVER supplies its
  own trusted signing key.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import stat
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping, Optional

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import (
    Ed25519PrivateKey,
    Ed25519PublicKey,
)
from cryptography.hazmat.primitives.serialization import (
    Encoding,
    NoEncryption,
    PrivateFormat,
    PublicFormat,
)

from tokenpak.core._verified_json import parse_json
from tokenpak.core.atomic_config_io import SymlinkPolicy, atomic_write_text, locked

_ISSUER_SAFE_RE = re.compile(r"^[A-Za-z0-9._:@-]{1,128}$")
_DEFAULT_MAX_LIFETIME_SECONDS = 86_400


def _validate_non_wildcard(value: object, label: str) -> str:
    if not isinstance(value, str):
        raise ValueError(f"{label} must be a non-empty string")
    text = value.strip()
    if not text or text != value or text == "*":
        raise ValueError(f"{label} must be non-empty, trimmed, and not '*'")
    return text


def _issuer_filename(issuer: str) -> str:
    """Return a collision-resistant filename stem derived from the exact *issuer* string."""
    safe = _validate_non_wildcard(issuer, "issuer")
    if not _ISSUER_SAFE_RE.fullmatch(safe):
        raise ValueError(f"Unsupported issuer identifier {issuer!r}")
    prefix = re.sub(r"[^A-Za-z0-9._-]", "_", safe)
    suffix = hashlib.sha256(safe.encode("utf-8")).hexdigest()[:12]
    return f"{prefix}-{suffix}"


def _decode_b64_key(value: str, expected_len: int, label: str) -> bytes:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{label} must be base64 text")
    try:
        raw = base64.b64decode(value.strip(), validate=True)
    except Exception as exc:
        raise ValueError(f"Invalid base64 for {label}") from exc
    if len(raw) != expected_len:
        raise ValueError(f"{label} must decode to {expected_len} bytes")
    return raw


def _harden_key_file_permissions(path: Path) -> None:
    """Enforce owner-only permissions on a persisted private key file."""
    if os.name != "nt":
        os.chmod(path, 0o600)
        return
    # Best-effort Windows owner-only ACL enforcement via built-in icacls.
    user = os.environ.get("USERNAME") or ""
    if not user:
        return
    try:
        subprocess.run(
            ["icacls", str(path), "/inheritance:r", "/grant:r", f"{user}:(R,W)"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=5,
            check=False,
        )
    except OSError:
        pass


_IS_WINDOWS: bool = os.name == "nt"


def _read_verified_file_text(path: Path, *, label: str = "signer key file") -> str:
    """Open *path* refusing symlinks, FIFOs, and insecure modes, then return UTF-8 text."""
    if path.is_symlink():
        raise ValueError(f"Refusing to load symlinked {label}: {path}")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(os.fspath(path), flags)
    except OSError as exc:
        raise ValueError(f"Refusing to open {label} {path}: {exc}") from exc
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise ValueError(f"{label} path is not a regular file: {path}")
        if not _IS_WINDOWS:
            if (st.st_mode & 0o077) != 0:
                raise ValueError(
                    f"Refusing to load {label} with overly broad permissions "
                    f"({oct(stat.S_IMODE(st.st_mode))}): {path}"
                )
            getuid = getattr(os, "getuid", None)
            if callable(getuid) and st.st_uid != getuid():
                raise ValueError(f"Refusing to load {label} owned by another user: {path}")
        with os.fdopen(fd, "r", encoding="utf-8") as handle:
            fd = -1
            return handle.read()
    finally:
        if fd >= 0:
            os.close(fd)


def _read_verified_private_key_text(path: Path) -> str:
    return _read_verified_file_text(path, label="signer key file")


@dataclass(frozen=True)
class LocalSigner:
    """Local Ed25519 signing identity for ``tokenpak.local.handoff.v2`` envelopes."""

    issuer: str
    public_key_b64: str
    _ed25519_handle: Ed25519PrivateKey
    key_path: Optional[Path] = None

    def sign(self, payload: bytes) -> str:
        """Sign exact *payload* bytes and return a base64-encoded Ed25519 signature."""
        if not isinstance(payload, (bytes, bytearray)):
            raise TypeError("payload must be bytes")
        sig = self._ed25519_handle.sign(bytes(payload))
        return base64.b64encode(sig).decode("ascii")

    def verify(self, payload: bytes, signature_b64: str) -> bool:
        """Verify *signature_b64* over *payload* against this signer's public key."""
        return verify_ed25519_signature(self.public_key_b64, payload, signature_b64)


def verify_ed25519_signature(public_key_b64: str, payload: bytes, signature_b64: str) -> bool:
    """Verify a detached base64 Ed25519 signature over exact *payload* bytes."""
    try:
        pub_bytes = _decode_b64_key(public_key_b64, 32, "public_key")
        sig_bytes = _decode_b64_key(signature_b64, 64, "signature")
        pub = Ed25519PublicKey.from_public_bytes(pub_bytes)
        pub.verify(sig_bytes, bytes(payload))
        return True
    except (ValueError, InvalidSignature):
        return False


def _generate_local_signer_unlocked(
    issuer_id: str,
    base_dir: Optional[Path],
    *,
    overwrite: bool = False,
) -> LocalSigner:
    private_key = Ed25519PrivateKey.generate()
    pub_raw = private_key.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)
    pub_b64 = base64.b64encode(pub_raw).decode("ascii")

    key_path: Optional[Path] = None
    if base_dir is not None:
        stem = _issuer_filename(issuer_id)
        key_path = base_dir / f"{stem}.ed25519.json"
        if not overwrite and (key_path.exists() or key_path.is_symlink()):
            raise FileExistsError(f"Signer key file already exists for {issuer_id!r}: {key_path}")
        priv_raw = private_key.private_bytes(Encoding.Raw, PrivateFormat.Raw, NoEncryption())
        record = {
            "schema": "tokenpak.local.signer.v1",
            "algorithm": "ed25519",
            "issuer": issuer_id,
            "public_key": pub_b64,
            "private_key": base64.b64encode(priv_raw).decode("ascii"),
        }
        atomic_write_text(
            key_path,
            json.dumps(record, sort_keys=True, indent=2) + "\n",
            symlink_policy=SymlinkPolicy.REFUSE,
            mode=0o600,
        )
        _harden_key_file_permissions(key_path)

    return LocalSigner(
        issuer=issuer_id,
        public_key_b64=pub_b64,
        _ed25519_handle=private_key,
        key_path=key_path,
    )


def generate_local_signer(
    issuer: str,
    key_dir: Optional[Path] = None,
    *,
    overwrite: bool = False,
) -> LocalSigner:
    """Generate a fresh Ed25519 keypair for *issuer*, optionally persisting with ``0o600``.

    Refuses to overwrite an existing key file unless *overwrite=True*.
    Serialized under the same interprocess lock as :func:`load_or_create_local_signer`.
    """
    issuer_id = _validate_non_wildcard(issuer, "issuer")
    if key_dir is None:
        return _generate_local_signer_unlocked(issuer_id, None, overwrite=overwrite)
    base_dir = Path(key_dir)
    base_dir.mkdir(parents=True, exist_ok=True)
    key_path = base_dir / f"{_issuer_filename(issuer_id)}.ed25519.json"
    with locked(key_path, state_dir=base_dir):
        return _generate_local_signer_unlocked(issuer_id, base_dir, overwrite=overwrite)


def load_local_signer(key_path: Path) -> LocalSigner:
    """Load an existing persisted Ed25519 :class:`LocalSigner` (refusing symlinks & broad perms)."""
    path = Path(key_path)
    raw_text = _read_verified_private_key_text(path)
    data = parse_json(raw_text)
    if data.get("schema") != "tokenpak.local.signer.v1" or data.get("algorithm") != "ed25519":
        raise ValueError("Unsupported signer key file schema")
    issuer_id = _validate_non_wildcard(data.get("issuer"), "issuer")
    priv_bytes = _decode_b64_key(str(data.get("private_key", "")), 32, "private_key")
    private_key = Ed25519PrivateKey.from_private_bytes(priv_bytes)
    pub_raw = private_key.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)
    pub_b64 = base64.b64encode(pub_raw).decode("ascii")
    if data.get("public_key") != pub_b64:
        raise ValueError("Signer public key does not match private key")
    return LocalSigner(
        issuer=issuer_id,
        public_key_b64=pub_b64,
        _ed25519_handle=private_key,
        key_path=path,
    )


def load_or_create_local_signer(issuer: str, key_dir: Path) -> LocalSigner:
    """Load *issuer*'s Ed25519 signer under *key_dir*, generating one atomically on first use."""
    issuer_id = _validate_non_wildcard(issuer, "issuer")
    base_dir = Path(key_dir)
    base_dir.mkdir(parents=True, exist_ok=True)
    key_path = base_dir / f"{_issuer_filename(issuer_id)}.ed25519.json"
    with locked(key_path, state_dir=base_dir):
        if key_path.exists() or key_path.is_symlink():
            loaded = load_local_signer(key_path)
            if loaded.issuer != issuer_id:
                raise ValueError(
                    f"Signer file {key_path} belongs to {loaded.issuer!r}, not {issuer_id!r}"
                )
            return loaded
        return _generate_local_signer_unlocked(issuer_id, base_dir, overwrite=False)


class ReceiverTrustStore:
    """Receiver-controlled Ed25519 issuer trust policy and revocation list.

    Persistable as JSON with symlink-refusing ``0o600`` atomic writes.
    """

    def __init__(
        self,
        *,
        issuers: Optional[Mapping[str, Any]] = None,
        revoked: Optional[list[str]] = None,
        path: Optional[Path] = None,
    ) -> None:
        self._issuers: dict[str, dict[str, Any]] = {}
        self._revoked: list[str] = []
        self.path = Path(path) if path is not None else None
        if issuers:
            for issuer_id, entry in issuers.items():
                self._issuers[str(issuer_id)] = dict(entry) if isinstance(entry, dict) else entry
        if revoked:
            self._revoked = list(
                dict.fromkeys(str(item).strip() for item in revoked if str(item).strip())
            )

    @classmethod
    def load(cls, path: Path) -> "ReceiverTrustStore":
        """Load a trust file from *path*, or return an empty store bound to *path* if absent."""
        target = Path(path)
        if target.is_symlink():
            raise ValueError(f"Refusing to read symlinked trust file: {target}")
        if not target.exists():
            return cls(path=target)
        raw_text = _read_verified_file_text(target, label="receiver trust file")
        data = parse_json(raw_text)
        issuers = data.get("issuers")
        revoked = data.get("revoked")
        if not isinstance(issuers, dict) or not isinstance(revoked, list):
            raise ValueError("Invalid receiver trust file format")
        return cls(issuers=issuers, revoked=revoked, path=target)

    def trust_issuer(
        self,
        issuer: str,
        public_key_b64: str,
        *,
        workspace: str,
        recipient: str,
        max_lifetime_seconds: int = _DEFAULT_MAX_LIFETIME_SECONDS,
    ) -> None:
        """Grant *issuer* permission to sign handoffs for exact *(workspace, recipient)*."""
        issuer_id = _validate_non_wildcard(issuer, "issuer")
        ws = _validate_non_wildcard(workspace, "workspace")
        rec = _validate_non_wildcard(recipient, "recipient")
        _decode_b64_key(public_key_b64, 32, "public_key")
        if type(max_lifetime_seconds) is not int or max_lifetime_seconds <= 0:
            raise ValueError("max_lifetime_seconds must be a positive integer")

        grant = {"workspace": ws, "recipient": rec}
        existing = self._issuers.get(issuer_id)
        if existing is None:
            self._issuers[issuer_id] = {
                "key": public_key_b64.strip(),
                "grants": [grant],
                "max_lifetime_seconds": max_lifetime_seconds,
            }
        else:
            if not isinstance(existing, dict) or existing.get("key") != public_key_b64.strip():
                raise ValueError(
                    f"Issuer {issuer_id!r} is already trusted with a different public key"
                )
            grants = list(existing.get("grants") or [])
            if grant not in grants:
                grants.append(grant)
            existing["grants"] = grants
            existing["max_lifetime_seconds"] = min(
                int(existing["max_lifetime_seconds"]), max_lifetime_seconds
            )

    def revoke_manifest(self, manifest_id_or_sha256: str) -> None:
        """Record a revoked manifest ID or manifest SHA-256 digest."""
        token = _validate_non_wildcard(manifest_id_or_sha256, "revocation id")
        if token not in self._revoked:
            self._revoked.append(token)

    def is_revoked(self, manifest_id_or_sha256: str) -> bool:
        return manifest_id_or_sha256 in self._revoked

    def to_dict(self) -> dict[str, Any]:
        serialized_issuers: dict[str, Any] = {}
        for k, v in sorted(self._issuers.items()):
            if isinstance(v, dict):
                entry: dict[str, Any] = {}
                if "key" in v:
                    entry["key"] = v["key"]
                if "grants" in v and isinstance(v["grants"], list):
                    entry["grants"] = [
                        dict(g) if isinstance(g, Mapping) else g for g in v["grants"]
                    ]
                elif "grants" in v:
                    entry["grants"] = v["grants"]
                if "max_lifetime_seconds" in v:
                    entry["max_lifetime_seconds"] = v["max_lifetime_seconds"]
                serialized_issuers[k] = entry
            else:
                serialized_issuers[k] = v
        return {
            "schema": "tokenpak.local.trust.v1",
            "issuers": serialized_issuers,
            "revoked": list(self._revoked),
        }

    def save(self, path: Optional[Path] = None) -> Path:
        """Persist trust state under an interprocess lock, preserving the union of revocations."""
        target = Path(path) if path is not None else self.path
        if target is None:
            raise ValueError("No trust file path configured")
        target.parent.mkdir(parents=True, exist_ok=True)
        with locked(target, state_dir=target.parent):
            if target.exists() or target.is_symlink():
                on_disk = ReceiverTrustStore.load(target)
                # Preserve the union of all recorded revocations across concurrent writers.
                self._revoked = list(dict.fromkeys([*on_disk._revoked, *self._revoked]))
                # Preserve issuers from disk not overwritten locally, and merge grants for same key.
                merged_issuers: dict[str, Any] = {
                    k: dict(v) if isinstance(v, dict) else v for k, v in on_disk._issuers.items()
                }
                for issuer_id, local_entry in self._issuers.items():
                    disk_entry = merged_issuers.get(issuer_id)
                    if (
                        isinstance(disk_entry, dict)
                        and isinstance(local_entry, dict)
                        and disk_entry.get("key") == local_entry.get("key")
                    ):
                        combined_grants = list(disk_entry.get("grants") or [])
                        for g in local_entry.get("grants") or []:
                            if g not in combined_grants:
                                combined_grants.append(g)
                        disk_life = disk_entry.get("max_lifetime_seconds")
                        local_life = local_entry.get("max_lifetime_seconds")
                        merged_life = (
                            min(int(disk_life), int(local_life))
                            if isinstance(disk_life, int) and isinstance(local_life, int)
                            else (local_life if local_life is not None else disk_life)
                        )
                        merged_issuers[issuer_id] = {
                            "key": local_entry["key"],
                            "grants": combined_grants,
                            "max_lifetime_seconds": merged_life,
                        }
                    else:
                        merged_issuers[issuer_id] = (
                            dict(local_entry) if isinstance(local_entry, dict) else local_entry
                        )
                self._issuers = merged_issuers
            atomic_write_text(
                target,
                json.dumps(self.to_dict(), sort_keys=True, indent=2) + "\n",
                symlink_policy=SymlinkPolicy.REFUSE,
                mode=0o600,
            )
            _harden_key_file_permissions(target)
        self.path = target
        return target


__all__ = [
    "LocalSigner",
    "ReceiverTrustStore",
    "generate_local_signer",
    "load_local_signer",
    "load_or_create_local_signer",
    "verify_ed25519_signature",
]
