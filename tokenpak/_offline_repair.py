# SPDX-License-Identifier: Apache-2.0
"""Offline, per-client recovery. No proxy startup, network, model or journal access."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import stat
import tempfile
from collections.abc import Callable
from contextlib import contextmanager
from pathlib import Path

from ._repair_inventory import inventory as _inventory
from ._repair_routes import has_managed_route, installed, restore

_CLIENTS = {"aider": ".aider.conf.yml", "continue": ".continue/config.json"}
_LOCAL = re.compile(r"https?://(?:localhost|127\.0\.0\.1|\[::1\]):([0-9]{1,5})/?", re.I)
_LIMIT = 8 * 1024 * 1024


def _hash(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _json(data: dict) -> bytes:
    return json.dumps(data, sort_keys=True, separators=(",", ":")).encode()


def _plain(path: Path) -> bool:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    if (
        not stat.S_ISREG(info.st_mode)
        or info.st_nlink != 1
        or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    ):
        raise ValueError("indirect file")
    return True


def _bounded(data: bytes) -> bytes:
    """Never publish data that the verifier would refuse to read back."""
    if len(data) > _LIMIT:
        raise ValueError("oversized file")
    return data


def _read(path: Path) -> bytes:
    if not _plain(path):
        raise FileNotFoundError
    with path.open("rb") as stream:
        return _bounded(stream.read(_LIMIT + 1))


def _paths(client: str) -> tuple[Path, Path]:
    target = Path.home() / _CLIENTS[client]
    if target.parent != Path.home() and target.parent.exists():
        info = target.parent.lstat()
        if (
            not stat.S_ISDIR(info.st_mode)
            or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
        ):
            raise ValueError("indirect directory")
    return target, target.with_name(target.name + ".tokenpak-repair.json")


@contextmanager
def _lock(client: str):
    """Use a separate advisory lock. An interrupted process releases the lock."""
    target, receipt = _paths(client)
    lock = receipt.with_name(receipt.name + ".lock")
    _plain(lock)
    fd = os.open(lock, os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600)
    try:
        if os.name == "nt":
            import msvcrt

            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if _paths(client) != (target, receipt):
            raise ValueError("directory changed")
        yield
    finally:
        os.close(fd)


def _replace(
    path: Path, data: bytes, previous: bytes | None, validate: Callable[[], None] | None = None
) -> None:
    """Flush a protected same-directory replacement and compare again at commit."""
    _bounded(data)
    fd, name = tempfile.mkstemp(dir=path.parent, prefix=".tokenpak-repair-")
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        if validate is not None:
            validate()
        if (_read(path) if _plain(path) else None) != previous:
            raise ValueError("input changed")
        os.replace(name, path)
        if _read(path) != data:
            raise OSError("replacement not verified")
    finally:
        Path(name).unlink(missing_ok=True)


def _entry(client: str, backup: Path | None, proxy_url: str, result: bytes) -> dict:
    target, _ = _paths(client)
    match = _LOCAL.fullmatch(proxy_url)
    if not match or not 0 < int(match[1]) <= 65535:
        raise ValueError("unqualified address")
    prior = b"" if backup is None else _read(backup)
    if installed(client, prior, proxy_url) != result:
        raise ValueError("unrecognized installation")
    return {
        "client": client,
        "version": 1,
        "proxy": proxy_url,
        "backup": backup.name if backup else None,
        "before": _hash(prior),
        "after": _hash(result),
        "state": "installed",
    }


def _prior_install(
    client: str, before: bytes | None, raw: bytes | None
) -> tuple[dict, bytes] | None:
    """Require a complete, recognizable receipt before updating an owned route."""
    if raw is None or raw == _json({"state": "superseded", "client": client}):
        return None
    if before is not None and raw == _json(
        {"state": "restored", "client": client, "current": _hash(before)}
    ):
        return None
    old = json.loads(raw)
    if not isinstance(old, dict) or old.get("state") != "installed" or _json(old) != raw:
        raise ValueError("unrecognized or unfinished recovery record")
    _, first, applied = _verified(client, old)
    if before != applied:
        raise ValueError("settings changed since installation; review offline repair first")
    return old, first


def _route_input(client: str) -> tuple[bytes | None, bytes | None]:
    """Check before creating a backup or reporting an unchanged route as ready."""
    target, receipt = _paths(client)
    before = _read(target) if _plain(target) else None
    raw = _read(receipt) if _plain(receipt) else None
    _prior_install(client, before, raw)
    return before, raw


def _check_proof(
    target: Path,
    receipt: Path,
    staged: bytes | None,
    record: dict | None,
    expected: bytes | None = None,
) -> None:
    """Revalidate related files after flushing the staged replacement."""
    if record is not None:
        _original_backup(target, record)
    if (_read(receipt) if _plain(receipt) else None) != staged:
        raise ValueError("recovery record changed")
    if expected is not None and _read(target) != expected:
        raise ValueError("settings changed during verification")


def _rollback_hint(client: str, proxy_url: str) -> str:
    if _LOCAL.fullmatch(proxy_url):
        return f"tokenpak-repair --client {client}"
    return "Review custom routing manually. Preserve any later changes."


def _write_route(
    client: str,
    target: Path,
    backup: Path | None,
    proxy_url: str,
    result: bytes,
    original: bytes | None,
    original_record: bytes | None,
) -> None:
    """Check both the input snapshot and the existing proof before replacing either."""
    _bounded(result)
    expected, receipt = _paths(client)
    if target != expected:
        raise ValueError("unexpected client file")
    with _lock(client):
        before = _read(backup) if backup else None
        if original != before or (_read(target) if _plain(target) else None) != before:
            raise ValueError("settings changed during installation")
        prior_record = _read(receipt) if _plain(receipt) else None
        if prior_record != original_record:
            raise ValueError("recovery record changed during installation")
        previous = _prior_install(client, before, prior_record)
        local = bool(_LOCAL.fullmatch(proxy_url))
        if local:
            record = _entry(client, backup, proxy_url, result)
        else:
            # Custom addresses are not eligible for automatic repair. Never store
            # the address in the receipt, even while updating an old install.
            if installed(client, before or b"", proxy_url) != result:
                raise ValueError("unrecognized installation")
            if prior_record is None:
                _replace(target, result, before, lambda: _check_proof(target, receipt, None, None))
                return
            record = {"state": "superseded", "client": client}
        if previous is not None:
            old, first = previous
            if installed(client, first, proxy_url) != result:
                raise ValueError("settings changed since installation; review offline repair first")
            if local:
                record["backup"], record["before"] = old["backup"], old["before"]
        # A crash on either side of the settings replacement is not evidence
        # of a completed install. Leave it for explicit manual reconciliation.
        serialized = _json(dict(record, state="preparing"))
        _replace(receipt, serialized, prior_record)
        proof = record if local else (previous[0] if previous else None)
        try:
            _replace(
                target, result, before, lambda: _check_proof(target, receipt, serialized, proof)
            )
            _replace(
                receipt,
                _json(record),
                serialized,
                lambda: _check_proof(target, receipt, serialized, proof, result),
            )
        except BaseException:
            if (
                _read(receipt) == serialized
                and (_read(target) if _plain(target) else None) == before
            ):
                if prior_record is not None:
                    _replace(receipt, prior_record, serialized)
                else:
                    receipt.unlink()
            raise


def _original_backup(target: Path, record: dict) -> tuple[Path | None, bytes]:
    """Check the first installation's evidence again after staging a change."""
    name = record.get("backup")
    backup = None
    if name is not None:
        if not isinstance(name, str) or not re.fullmatch(
            re.escape(target.name) + r"\.bak\.[0-9]{1,20}", name
        ):
            raise ValueError("unrecognized backup")
        backup = target.with_name(name)
    prior = _read(backup) if backup else b""
    if _hash(prior) != record.get("before"):
        raise ValueError("changed original backup")
    return backup, prior


def _verified(client: str, record: dict) -> tuple[Path, bytes, bytes]:
    target, _ = _paths(client)
    backup, prior = _original_backup(target, record)
    proxy = record.get("proxy")
    if not isinstance(proxy, str) or not _LOCAL.fullmatch(proxy):
        raise ValueError("invalid record")
    applied = installed(client, prior, proxy)
    expected = _entry(client, backup, proxy, applied)
    fields = set(expected)
    if record.get("state") == "repairing":
        fields.update(("result", "input", "changes", "unresolved"))
    if (
        set(record) != fields
        or any(record.get(k) != value for k, value in expected.items() if k != "state")
        or type(record.get("version")) is not int
    ):
        raise ValueError("changed backup or record")
    return target, prior, applied


def _plan(client: str):
    target, receipt = _paths(client)
    record_bytes = _read(receipt)
    record = json.loads(record_bytes)
    if (
        not isinstance(record, dict)
        or _json(record) != record_bytes
        or record.get("state") not in ("installed", "repairing")
    ):
        raise ValueError("no active installation")
    target, prior, applied = _verified(client, record)
    current = _read(target)
    if record["state"] == "repairing" and record.get("result") == _hash(current):
        result = current
        count, unresolved = record.get("changes"), record.get("unresolved")
        if any(type(n) is not int or n < 0 or n > 3 for n in (count, unresolved)):
            raise ValueError("invalid recovery counts")
    else:
        result, count, unresolved = restore(client, prior, applied, current)
        if client == "continue" and not result:
            result = b"{}\n"
        _bounded(result)
        if not count or result == current:
            raise ValueError("nothing safely repairable")
        if record["state"] == "repairing" and (
            record.get("input") != _hash(current) or record.get("result") != _hash(result)
        ):
            raise ValueError("interrupted repair changed")
    token = _hash(
        _json(
            {
                "client": client,
                "target": str(target),
                "receipt": _hash(record_bytes),
                "input": _hash(current),
                "result": _hash(result),
            }
        )
    )
    return token, record_bytes, current, result, count, unresolved


def _inspect(client: str, confirmation: str | None = None) -> dict:
    target, receipt = _paths(client)
    if not _plain(target) and not _plain(receipt):
        return {"client": client, "status": "absent"}
    if not _plain(receipt):
        return {"client": client, "status": "unverified", "reason": "no ownership evidence"}
    previous = _read(receipt)
    if previous == _json({"client": client, "state": "restored", "current": _hash(_read(target))}):
        return {"client": client, "status": "restored"}
    token, raw, current, result, count, unresolved = _plan(client)
    if confirmation is None:
        return {
            "client": client,
            "status": "preview",
            "changes": count,
            "unresolved": unresolved,
            "confirmation": token,
        }
    if token != confirmation:
        raise ValueError("stale confirmation")
    with _lock(client):
        if _plan(client)[0] != confirmation:
            raise ValueError("client changed")
        repairing = dict(
            json.loads(raw),
            state="repairing",
            input=_hash(current),
            result=_hash(result),
            changes=count,
            unresolved=unresolved,
        )
        pending = _json(repairing)
        _replace(receipt, pending, raw)
        if result != current:
            _replace(
                target, result, current, lambda: _check_proof(target, receipt, pending, repairing)
            )
        if _read(target) != result:
            raise OSError("verification failed")
        done = _json(
            {
                "client": client,
                "state": "restored" if not unresolved else "partial",
                "current": _hash(result),
            }
        )
        _replace(
            receipt,
            done,
            pending,
            lambda: _check_proof(target, receipt, pending, repairing, result),
        )
    return {
        "client": client,
        "status": "partial" if unresolved else "restored",
        "changes": count,
        "unresolved": unresolved,
    }


def _revert_owned(client: str) -> bool | None:
    """Use verified evidence for an explicit, single-client integrate --revert."""
    target, receipt = _paths(client)
    if not _plain(receipt):
        if _plain(target) and has_managed_route(client, _read(target)):
            return False
        return None
    report = _inspect(client)
    if report["status"] == "preview":
        report = _inspect(client, report["confirmation"])
    return report["status"] == "restored"


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        description="Inspect local client routes. No proxy or package is stopped or removed."
    )
    parser.add_argument("--client", choices=tuple(_CLIENTS))
    parser.add_argument("--confirm", metavar="PREVIEW_ID")
    args = parser.parse_args(argv)
    if args.confirm is not None and (
        not args.client or not re.fullmatch("[a-f0-9]{64}", args.confirm)
    ):
        parser.error("Confirmation requires one client and its current preview ID")
    reports = []
    for client in [args.client] if args.client else _CLIENTS:
        try:
            reports.append(_inspect(client, args.confirm))
        except (OSError, ValueError, RecursionError):
            reports.append(
                {
                    "client": client,
                    "status": "partial",
                    "reason": "unverified, edited or interrupted. Preview again.",
                }
            )
    inventory = _inventory()
    partial = any(
        item["status"] in ("partial", "unverified") or item.get("unresolved") for item in reports
    )
    if args.confirm and reports[0]["status"] != "restored":
        partial = True
    if not args.client and (
        inventory["manual_checks"]
        or any(row["status"] == "partial" for row in inventory["storage"])
    ):
        partial = True
    print(
        json.dumps(
            {
                "routes": reports,
                "proxy": "untouched",
                "retention": "untouched",
                "verification": "partial" if partial else "selected files only",
                **inventory,
            },
            sort_keys=True,
        )
    )
    return 1 if partial else 0


if __name__ == "__main__":
    raise SystemExit(main())
