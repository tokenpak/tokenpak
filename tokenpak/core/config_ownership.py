# SPDX-License-Identifier: Apache-2.0
"""Hardened digest-only ownership tracking for managed client config files.

:class:`OwnershipRecord` records SHA-256 digests of values TokenPak wrote into
a client configuration file so updates and uninstalls never clobber user-owned
or user-edited values:

- **Last-committed generation only (default hardened mode):** a value counts as
  TokenPak-owned only when its digest matches the *most recently committed*
  digest for that key. Earlier generations are retained strictly as digests so
  :meth:`OwnershipRecord.check` can detect an ambiguous historical match
  (:attr:`OwnershipStatus.HISTORICAL_AMBIGUOUS`) and preserve the user's value
  with a warning instead of overwriting or deleting a restored backup.
- **Zero raw secrets in the record:** only lowercase 64-hex SHA-256 digests and
  structural key names are ever persisted, written atomically with owner-only
  permissions (``0o600``). Raw original configs live strictly in owner-only
  backups managed via :mod:`tokenpak.core.atomic_config_io`.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import re
from enum import Enum
from pathlib import Path
from typing import Any

from tokenpak.core.atomic_config_io import (
    atomic_write_text,
    external_state_dir_for,
    parse_json_object_bytes,
)

_RECORD_SUFFIX = ".owned.json"
_RECORD_VERSION = 1
_DIGEST_HISTORY = 8
_DIGEST_RE = re.compile(r"[0-9a-f]{64}")
_MISSING = object()


class OwnershipStatus(str, Enum):
    """Classification of a config value against TokenPak's ownership record."""

    OWNED = "owned"
    HISTORICAL_AMBIGUOUS = "historical_ambiguous"
    USER_MODIFIED = "user_modified"
    UNOWNED = "unowned"


def value_digest(value: Any) -> str:
    """SHA-256 of *value*'s canonical JSON (ASCII-escaped, never unencodable)."""
    try:
        canonical = json.dumps(
            value,
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=True,
            allow_nan=False,
        )
    except (ValueError, TypeError, RecursionError) as exc:
        raise ValueError(f"cannot compute canonical JSON digest: {exc}") from None
    return hashlib.sha256(canonical.encode("ascii")).hexdigest()


def _is_valid_digest(candidate: Any) -> bool:
    return isinstance(candidate, str) and bool(_DIGEST_RE.fullmatch(candidate))


def _created_value(content: Any, name: str) -> Any:
    """Return the value a ``created`` name refers to in *content*, or ``_MISSING``.

    ``file`` and ``eol`` stand for the whole content; other names are ``/``-joined
    JSON object paths such as ``hooks/SessionStart``.
    """
    if name in ("file", "eol"):
        return content
    raw_name = name[1:] if name.startswith("/") else name
    current = content
    for raw_part in raw_name.split("/"):
        part = raw_part.replace("~1", "/").replace("~0", "~")
        if not isinstance(current, dict) or part not in current:
            return _MISSING
        current = current[part]
    return current


class OwnershipRecord:
    """Digest-only record of the values TokenPak wrote into one config file.

    ``owned`` maps a structural value key (such as ``mcpServers/tokenpak-companion``)
    to a list of SHA-256 digests, newest (last committed) last. ``created``
    names containers that TokenPak itself created, and ``shapes`` stores the
    digest of each container as TokenPak last wrote it (verified via
    :meth:`trust_created`).

    By default (``allow_historical_digests=False``), :meth:`owns` returns
    ``True`` **only** for the last committed digest; historical matches classify
    as :attr:`OwnershipStatus.HISTORICAL_AMBIGUOUS` so callers preserve the
    value and warn the user. An unreadable or malformed record fails closed as
    empty (nothing is treated as TokenPak-owned).
    """

    def __init__(
        self,
        target: Path,
        *,
        state_dir: Path | None = None,
        allow_historical_digests: bool = False,
        record_mode: int = 0o600,
    ) -> None:
        resolved_state_dir = state_dir if state_dir is not None else external_state_dir_for(target)
        self.path = resolved_state_dir / f"{target.name}{_RECORD_SUFFIX}"
        self.allow_historical_digests = allow_historical_digests
        self.record_mode = record_mode
        self.owned: dict[str, list[str]] = {}
        self.created: set[str] = set()
        self.shapes: dict[str, str] = {}
        self._load()

    def _load(self) -> None:
        try:
            raw = self.path.read_bytes()
            parsed = parse_json_object_bytes(
                raw, self.path, allow_empty=False, reject_unencodable=True
            )
        except (OSError, ValueError, RecursionError):
            return
        version = parsed.get("version")
        # Only the exact int 1: ``True`` and ``1.0`` compare equal to 1 in Python.
        if type(version) is not int or version != _RECORD_VERSION:
            return
        owned = parsed.get("owned")
        if isinstance(owned, dict):
            for key, digests in owned.items():
                if isinstance(key, str) and isinstance(digests, list):
                    kept = [d for d in digests if _is_valid_digest(d)]
                    if kept:
                        self.owned[key] = kept[-_DIGEST_HISTORY:]
        created = parsed.get("created")
        if isinstance(created, list):
            self.created = {c for c in created if isinstance(c, str)}
        shapes = parsed.get("shapes")
        if isinstance(shapes, dict):
            self.shapes = {
                name: digest
                for name, digest in shapes.items()
                if isinstance(name, str) and _is_valid_digest(digest)
            }

    def trust_created(self, exists: bool, content: Any) -> None:
        """Keep each ``created`` container only while its digest matches TokenPak's last write."""
        for name in list(self.created):
            current = _created_value(content, name) if exists else _MISSING
            expected = self.shapes.get(name)
            if current is _MISSING or expected is None or value_digest(current) != expected:
                self.created.discard(name)

    def wrote(self, content: Any | None) -> None:
        """Record the shape digests of ``created`` containers about to be written."""
        self.shapes = {}
        if content is None:
            return
        for name in self.created:
            current = _created_value(content, name)
            if current is not _MISSING:
                self.shapes[name] = value_digest(current)

    def current_digest(self, key: str) -> str | None:
        """Return the last committed digest for *key*, or ``None`` if untracked."""
        digests = self.owned.get(key)
        return digests[-1] if digests else None

    def historical_digests(self, key: str) -> tuple[str, ...]:
        """Return earlier-generation digests for *key* (excluding the latest)."""
        digests = self.owned.get(key)
        if not digests or len(digests) < 2:
            return ()
        return tuple(digests[:-1])

    def check(self, key: str, value: Any) -> OwnershipStatus:
        """Classify *value* at *key* against the last committed and prior digests."""
        digests = self.owned.get(key)
        if not digests:
            return OwnershipStatus.UNOWNED
        digest = value_digest(value)
        if digest == digests[-1]:
            return OwnershipStatus.OWNED
        if digest in digests[:-1]:
            return OwnershipStatus.HISTORICAL_AMBIGUOUS
        return OwnershipStatus.USER_MODIFIED

    def owns(self, key: str, value: Any) -> bool:
        """Whether TokenPak may modify/remove *value* at *key*."""
        status = self.check(key, value)
        if status is OwnershipStatus.OWNED:
            return True
        if self.allow_historical_digests and status is OwnershipStatus.HISTORICAL_AMBIGUOUS:
            return True
        return False

    def warning_for(self, key: str, value: Any) -> str | None:
        """Return an operator warning when *value* hits an ambiguous historical digest."""
        if self.allow_historical_digests:
            return None
        if self.check(key, value) is OwnershipStatus.HISTORICAL_AMBIGUOUS:
            return (
                f"{key} matches an earlier TokenPak write rather than the last committed "
                "generation; preserving it as user-owned"
            )
        return None

    def remember(self, key: str, value: Any) -> str:
        """Hash *value* and record its digest as the latest committed generation."""
        digest = value_digest(value)
        history = [d for d in self.owned.get(key, []) if d != digest and _is_valid_digest(d)]
        history.append(digest)
        self.owned[key] = history[-_DIGEST_HISTORY:]
        return digest

    def forget(self, key: str) -> None:
        """Stop tracking ownership of *key*."""
        self.owned.pop(key, None)

    def save(self) -> None:
        """Write the digest-only record with owner-only permissions, or unlink if empty."""
        if not self.owned and not self.created:
            with contextlib.suppress(FileNotFoundError):
                self.path.unlink()
            return
        sanitized_owned: dict[str, list[str]] = {}
        for key, digests in self.owned.items():
            valid = [d for d in digests if _is_valid_digest(d)][-_DIGEST_HISTORY:]
            if valid:
                sanitized_owned[key] = valid
        sanitized_shapes = {
            name: digest for name, digest in self.shapes.items() if _is_valid_digest(digest)
        }
        if not sanitized_owned and not self.created:
            with contextlib.suppress(FileNotFoundError):
                self.path.unlink()
            return
        payload: dict[str, Any] = {
            "version": _RECORD_VERSION,
            "owned": sanitized_owned,
            "created": sorted(self.created),
        }
        if sanitized_shapes:
            payload["shapes"] = sanitized_shapes
        atomic_write_text(
            self.path,
            json.dumps(payload, indent=2, sort_keys=True) + "\n",
            mode=self.record_mode,
        )


# Internal ownership plumbing; excluded from the frozen public API snapshot.
__all__: list[str] = []
