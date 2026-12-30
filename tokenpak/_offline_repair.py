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
from dataclasses import dataclass, field
from pathlib import Path

from ._interactive import _interactive_menu_allowed
from ._repair_inventory import (
    _assert_local_path,
    _checked,
    _checked_ancestors,
)
from ._repair_inventory import _read as _safe_read
from ._repair_inventory import cursor_settings_path as _default_cursor_settings_path
from ._repair_inventory import inventory as _inventory
from ._repair_routes import (
    _ANTHROPIC,
    _DEFAULT_ADDRESS,
    FORMS,
    MAX_MANAGED_ITEMS,
    LocalRoute,
    _aider,
    has_managed_route,
    installed,
    local_port,
    local_routes,
    managed_addresses,
    names_local_address,
    restore,
    without_route,
)

_CLIENTS = {"aider": ".aider.conf.yml", "continue": ".continue/config.json"}
_ALL_CLIENTS = ("aider", "continue", "cursor")
_LOCAL = re.compile(r"https?://(?:localhost|127\.0\.0\.1|\[::1\]):([0-9]{1,5})/?", re.I)
_LIMIT = 8 * 1024 * 1024


def _hash(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _json(data: dict) -> bytes:
    return json.dumps(data, sort_keys=True, separators=(",", ":")).encode()


def _plain(path: Path) -> bool:
    return _checked(path) is not None


def _bounded(data: bytes) -> bytes:
    """Never publish data that the verifier would refuse to read back."""
    if len(data) > _LIMIT:
        raise ValueError("oversized file")
    return data


def _read(path: Path) -> bytes:
    before = _checked(path)
    if before is None:
        raise FileNotFoundError
    return _bounded(_safe_read(path, before, _LIMIT))


def _cursor_settings_path() -> Path | None:
    """Delegate to the single canonical local Cursor settings resolver."""
    return _default_cursor_settings_path()


def _paths(client: str, target: Path | None = None) -> tuple[Path, Path]:
    if target is None:
        if client == "cursor":
            resolved = _cursor_settings_path()
            if resolved is None:
                raise FileNotFoundError("Cursor settings not found")
            target = resolved
        else:
            target = Path.home() / _CLIENTS[client]
    # Validate full ancestor chain (including Path.home() and APPDATA) before any access.
    _checked_ancestors(target)
    if target.parent.exists():
        _checked(target.parent, directory=True)
    return target, target.with_name(target.name + ".tpk-repair.json")


@contextmanager
def _lock(client: str, target: Path | None = None):
    """Use a separate advisory lock. An interrupted process releases the lock."""
    resolved_target, receipt = _paths(client, target)
    lock = receipt.with_name(receipt.name + ".lock")
    _checked_ancestors(lock)
    _plain(lock)
    fd = os.open(lock, os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ValueError("indirect lock file")
        on_disk = _checked(lock)
        if on_disk is None or not os.path.samestat(info, on_disk):
            raise ValueError("lock file identity changed")
        if os.name == "nt":
            import msvcrt

            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if _paths(client, target) != (resolved_target, receipt):
            raise ValueError("directory changed")
        yield
    finally:
        os.close(fd)


def _sync_parent_dir(parent: Path) -> None:
    """Best-effort directory fsync on POSIX for crash durability."""
    if os.name == "nt":
        return
    try:
        dir_fd = os.open(parent, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    except OSError:
        return
    try:
        os.fsync(dir_fd)
    except OSError:
        pass
    finally:
        os.close(dir_fd)


def _replace(
    path: Path, data: bytes, previous: bytes | None, validate: Callable[[], None] | None = None
) -> None:
    """Flush a protected same-directory replacement and compare again at commit."""
    _bounded(data)
    _checked(path.parent, directory=True)
    fd, name = tempfile.mkstemp(dir=path.parent, prefix=".tpk-repair-")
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
        _sync_parent_dir(path.parent)
        if _read(path) != data:
            raise OSError("replacement not verified")
    finally:
        Path(name).unlink(missing_ok=True)


def _forms(client: str) -> tuple[int, ...]:
    return FORMS.get(client, (1,))


def _form(client: str, record: dict) -> int:
    form = record.get("version")
    if type(form) is not int or form not in _forms(client):
        raise ValueError("unrecognized recovery record")
    return form


def _entry(
    client: str,
    backup: Path | None,
    proxy_url: str,
    result: bytes,
    target: Path | None = None,
    form: int | None = None,
) -> dict:
    _paths(client, target)
    match = _LOCAL.fullmatch(proxy_url)
    if not match or not 0 < int(match[1]) <= 65535:
        raise ValueError("unqualified address")
    prior = b"" if backup is None else _read(backup)
    form = form or _forms(client)[-1]
    if installed(client, prior, proxy_url, form) != result:
        raise ValueError("unrecognized installation")
    return {
        "client": client,
        "version": form,
        "proxy": proxy_url,
        "backup": backup.name if backup else None,
        "before": _hash(prior),
        "after": _hash(result),
        "state": "installed",
    }


def _custom_record(client: str, raw: bytes | None) -> dict | None:
    """The record of a custom address: digests only, never the address."""
    record = json.loads(raw) if raw is not None else None
    if not isinstance(record, dict) or record.get("state") != "custom" or _json(record) != raw:
        return None
    digests = (record.get("before"), record.get("after"))
    if (
        set(record) != {"client", "version", "state", "backup", "before", "after"}
        or record["client"] != client
        or type(record["version"]) is not int
        or record["version"] not in _forms(client)
        or not all(isinstance(d, str) and re.fullmatch(r"[a-f0-9]{64}", d) for d in digests)
    ):
        raise ValueError("unrecognized recovery record")
    return record


def _custom_applied(client: str, record: dict, prior: bytes, current: bytes) -> bytes | None:
    """What the recorded installation wrote, or None if the settings do not name its address."""
    for address in managed_addresses(client, current, _form(client, record)):
        try:
            applied = installed(client, prior, address, _form(client, record))
        except ValueError:
            continue
        if _hash(applied) == record["after"]:
            return applied
    return None


def _is_restored(client: str, raw: bytes) -> bool:
    """Whether the receipt says that a recovery is complete. It then owns nothing."""
    record = json.loads(raw)
    if not isinstance(record, dict) or not isinstance(record.get("current"), str):
        return False
    done = {"state": "restored", "client": client, "current": record["current"]}
    return raw == _json(done) and bool(re.fullmatch(r"[a-f0-9]{64}", record["current"]))


def _prior_install(
    client: str,
    before: bytes | None,
    raw: bytes | None,
    target: Path | None = None,
) -> tuple[dict, bytes] | None:
    """Require a complete, recognizable receipt before updating an owned route."""
    if raw is None or raw == _json({"state": "superseded", "client": client}):
        return None
    if _is_restored(client, raw):
        return None
    custom = _custom_record(client, raw)
    if custom is not None:
        if before is None or not has_managed_route(client, before):
            return None  # The user removed the route.
        _, first = _original_backup(_paths(client, target)[0], custom)
        applied = _custom_applied(client, custom, first, before)
        if applied is None or restore(client, first, applied, before)[2]:
            return None  # An address of the user. The gateway check decides.
        return custom, first
    old = json.loads(raw)
    if not isinstance(old, dict) or old.get("state") != "installed" or _json(old) != raw:
        raise ValueError("unrecognized or unfinished recovery record")
    _, first, applied = _verified(client, old, target=target)
    if before != applied:
        raise ValueError("settings changed since installation; review offline repair first")
    return old, first


def _route_input(client: str, target: Path | None = None) -> tuple[bytes | None, bytes | None]:
    """Check before creating a backup or reporting an unchanged route as ready."""
    resolved, receipt = _paths(client, target)
    before = _read(resolved) if _plain(resolved) else None
    raw = _read(receipt) if _plain(receipt) else None
    _prior_install(client, before, raw, target=resolved)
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
    return f"tokenpak integrate {client} --revert"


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
    explicit_target = target if client == "cursor" else None
    expected, receipt = _paths(client, explicit_target)
    if target != expected:
        raise ValueError("unexpected client file")
    with _lock(client, explicit_target):
        before = _read(backup) if backup else None
        if original != before or (_read(target) if _plain(target) else None) != before:
            raise ValueError("settings changed during installation")
        prior_record = _read(receipt) if _plain(receipt) else None
        if prior_record != original_record:
            raise ValueError("recovery record changed during installation")
        previous = _prior_install(client, before, prior_record, target=explicit_target)
        local = bool(_LOCAL.fullmatch(proxy_url))
        if local:
            record = _entry(client, backup, proxy_url, result, target=explicit_target)
        else:
            # Never store a custom address, also not while updating an old
            # install. The digests prove the address that the settings name.
            if installed(client, before or b"", proxy_url) != result:
                raise ValueError("unrecognized installation")
            record = {
                "client": client,
                "version": _forms(client)[-1],
                "state": "custom",
                "backup": backup.name if backup else None,
                "before": _hash(before or b""),
                "after": _hash(result),
            }
        if previous is not None:
            old, first = previous
            if installed(client, first, proxy_url) != result:
                raise ValueError(
                    "settings changed since installation; "
                    f"run tokenpak integrate {client} --revert first"
                )
            record["backup"], record["before"] = old["backup"], old["before"]
        # A crash on either side of the settings replacement is not evidence
        # of a completed install. Leave it for explicit manual reconciliation.
        serialized = _json(dict(record, state="preparing"))
        _replace(receipt, serialized, prior_record)
        try:
            _replace(
                target, result, before, lambda: _check_proof(target, receipt, serialized, record)
            )
            _replace(
                receipt,
                _json(record),
                serialized,
                lambda: _check_proof(target, receipt, serialized, record, result),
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
    if not isinstance(record, dict) or "backup" not in record:
        raise ValueError("unrecognized backup")
    name = record["backup"]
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


def _verified(client: str, record: dict, target: Path | None = None) -> tuple[Path, bytes, bytes]:
    resolved, _ = _paths(client, target)
    backup, prior = _original_backup(resolved, record)
    proxy = record.get("proxy")
    if not isinstance(proxy, str) or not _LOCAL.fullmatch(proxy):
        raise ValueError("invalid record")
    form = _form(client, record)
    applied = installed(client, prior, proxy, form)
    expected = _entry(client, backup, proxy, applied, target=resolved, form=form)
    fields = set(expected)
    max_items = MAX_MANAGED_ITEMS[client]
    state = record.get("state")
    if state == "repairing":
        fields.update(("result", "input", "changes", "unresolved"))
        changes = record.get("changes")
        unresolved = record.get("unresolved")
        input_digest = record.get("input")
        result_digest = record.get("result")
        if (
            type(changes) is not int
            or type(unresolved) is not int
            or changes < 1
            or unresolved < 0
            or changes + unresolved > max_items
            or not isinstance(input_digest, str)
            or not isinstance(result_digest, str)
            or not re.fullmatch(r"[a-f0-9]{64}", input_digest)
            or not re.fullmatch(r"[a-f0-9]{64}", result_digest)
            or input_digest == result_digest
        ):
            raise ValueError("invalid repairing recovery counts")
    elif state == "partial":
        fields.update(("current", "unresolved"))
        unresolved = record.get("unresolved")
        current_digest = record.get("current")
        if (
            type(unresolved) is not int
            or not 1 <= unresolved <= max_items
            or not isinstance(current_digest, str)
            or not re.fullmatch(r"[a-f0-9]{64}", current_digest)
        ):
            raise ValueError("invalid partial recovery record")
    if (
        set(record) != fields
        or any(record.get(k) != value for k, value in expected.items() if k != "state")
        or type(record.get("version")) is not int
    ):
        raise ValueError("changed backup or record")
    return resolved, prior, applied


def _plan(client: str, target: Path | None = None):
    resolved, receipt = _paths(client, target)
    record_bytes = _read(receipt)
    record = json.loads(record_bytes)
    if (
        not isinstance(record, dict)
        or _json(record) != record_bytes
        or record.get("state") not in ("installed", "repairing", "partial")
    ):
        raise ValueError("no active installation")
    resolved, prior, applied = _verified(client, record, target=resolved)
    max_items = MAX_MANAGED_ITEMS[client]
    current = _read(resolved)
    if record["state"] == "repairing" and record.get("result") == _hash(current):
        result = current
        count, unresolved = record.get("changes"), record.get("unresolved")
        if (
            any(type(n) is not int or n < 0 or n > max_items for n in (count, unresolved))
            or count < 1
            or count + unresolved > max_items
        ):
            raise ValueError("invalid recovery counts")
        # Recompute actual remaining repairable/unresolved items from the live
        # file before certifying completion of an interrupted repair.
        _, actual_remaining, actual_unresolved = restore(client, prior, applied, current)
        if actual_remaining != 0 or actual_unresolved != unresolved:
            raise ValueError("inconsistent interrupted repair state")
    else:
        result, count, unresolved = restore(client, prior, applied, current)
        if client in ("continue", "cursor") and not result:
            result = b"{}\n"
        _bounded(result)
        if (
            type(count) is not int
            or type(unresolved) is not int
            or count < 0
            or unresolved < 0
            or count + unresolved > max_items
        ):
            raise ValueError("invalid recovery counts")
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
                "target": str(resolved),
                "receipt": _hash(record_bytes),
                "input": _hash(current),
                "result": _hash(result),
            }
        )
    )
    return token, record_bytes, current, result, count, unresolved


def _inspect(client: str, confirmation: str | None = None, target: Path | None = None) -> dict:
    try:
        resolved, receipt = _paths(client, target)
    except FileNotFoundError:
        return {"client": client, "status": "absent"}
    if not _plain(resolved) and not _plain(receipt):
        return {"client": client, "status": "absent"}
    if not _plain(receipt):
        return {"client": client, "status": "unverified", "reason": "no ownership evidence"}
    previous = _read(receipt)
    if _is_restored(client, previous):
        current = _read(resolved)
        if json.loads(previous)["current"] == _hash(current) or not has_managed_route(
            client, current
        ):
            return {"client": client, "status": "restored"}
    if _custom_record(client, previous) is not None:
        return {"client": client, "status": "unverified", "reason": "custom address"}
    parsed = json.loads(previous)
    if isinstance(parsed, dict) and parsed.get("state") == "partial" and _json(parsed) == previous:
        _, prior, applied = _verified(client, parsed, target=resolved)
        current = _read(resolved)
        _, count, unresolved = restore(client, prior, applied, current)
        if count == 0 and unresolved == 0:
            if confirmation is not None:
                raise ValueError("stale confirmation")
            return {"client": client, "status": "restored", "changes": 0, "unresolved": 0}
        if count == 0 and unresolved > 0:
            if confirmation is not None:
                raise ValueError("manual review required; no remaining automatic changes")
            return {
                "client": client,
                "status": "partial",
                "changes": 0,
                "unresolved": unresolved,
                "manual_review_only": True,
                "reason": (
                    "Owned routes already removed; remaining edited items require manual review."
                ),
            }
    token, raw, current, result, count, unresolved = _plan(client, target=resolved)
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
    with _lock(client, target=resolved):
        if _plan(client, target=resolved)[0] != confirmation:
            raise ValueError("client changed")
        base_record = json.loads(raw)
        resolved_target, _, applied_bytes = _verified(client, base_record, target=resolved)
        backup_path, _ = _original_backup(resolved_target, base_record)
        expected_entry = _entry(
            client,
            backup_path,
            base_record["proxy"],
            applied_bytes,
            target=resolved_target,
            form=_form(client, base_record),
        )
        core = {k: expected_entry[k] for k in expected_entry if k != "state"}
        max_items = MAX_MANAGED_ITEMS[client]
        if (
            type(count) is not int
            or type(unresolved) is not int
            or count < 0
            or unresolved < 0
            or count + unresolved > max_items
        ):
            raise ValueError("invalid recovery counts")
        if (
            base_record.get("state") == "repairing"
            and result == current
            and base_record.get("result") == _hash(current)
        ):
            # Target replacement already succeeded before the previous crash;
            # preserve the verified pending receipt so consecutive interruptions
            # during finalization never overwrite input with result.
            repairing = base_record
            pending = raw
        else:
            repairing = {
                **core,
                "state": "repairing",
                "input": _hash(current),
                "result": _hash(result),
                "changes": count,
                "unresolved": unresolved,
            }
            pending = _json(repairing)
            _replace(receipt, pending, raw)
            if result != current:
                _replace(
                    resolved,
                    result,
                    current,
                    lambda: _check_proof(resolved, receipt, pending, repairing),
                )
        if _read(resolved) != result:
            raise OSError("verification failed")
        if unresolved:
            done = _json(
                {
                    **core,
                    "state": "partial",
                    "current": _hash(result),
                    "unresolved": unresolved,
                }
            )
        else:
            done = _json(
                {
                    "client": client,
                    "state": "restored",
                    "current": _hash(result),
                }
            )
        _replace(
            receipt,
            done,
            pending,
            lambda: _check_proof(resolved, receipt, pending, repairing, result),
        )
    return {
        "client": client,
        "status": "partial" if unresolved else "restored",
        "changes": count,
        "unresolved": unresolved,
    }


def _revert_custom(client: str, target: Path, receipt: Path) -> bool:
    """Undo an installation with a custom address and keep unrelated later changes.

    The settings file names the address. It counts only if the installation with
    this address gives the recorded digest.
    """
    with _lock(client, target if client == "cursor" else None):
        raw = _read(receipt)
        record = _custom_record(client, raw)
        if record is None:
            raise ValueError("recovery record changed")
        _, prior = _original_backup(target, record)
        current = result = _read(target)
        if current != prior and has_managed_route(client, current):
            applied = _custom_applied(client, record, prior, current)
            if applied is None:
                return False
            result, _, unresolved = restore(client, prior, applied, current)
            if unresolved:
                return False
            if client in ("continue", "cursor") and not result:
                result = b"{}\n"
            _bounded(result)
            if result != current:
                _replace(
                    target, result, current, lambda: _check_proof(target, receipt, raw, record)
                )
        done = _json({"client": client, "state": "restored", "current": _hash(result)})
        _replace(receipt, done, raw, lambda: _check_proof(target, receipt, raw, record, result))
    return True


def _revert_owned(client: str, target: Path | None = None) -> bool | None:
    """Use verified evidence for an explicit, single-client integrate --revert."""
    try:
        resolved, receipt = _paths(client, target)
    except FileNotFoundError:
        return None
    if not _plain(receipt):
        if _plain(resolved) and has_managed_route(client, _read(resolved)):
            return False
        return None
    if _plain(resolved) and _custom_record(client, _read(receipt)) is not None:
        return _revert_custom(client, resolved, receipt)
    report = _inspect(client, target=resolved)
    if report["status"] == "preview":
        report = _inspect(client, report["confirmation"], target=resolved)
    return report["status"] == "restored"


_BROKEN = f"Aider does not start, because it has no setting with the name {_ANTHROPIC}"
_NAMES = {"aider": "Aider", "continue": "Continue"}
CONTINUE_IGNORED = (
    "Continue reads ~/.continue/config.yaml and ignores the config.json beside it, so TokenPak "
    "models in config.json have no effect"
)


def continue_ignores_json() -> bool:
    """Whether Continue has a config.yaml, which it reads instead of config.json.

    A link counts too. It is not followed, because it can lead to a network.
    """
    return os.path.lexists(Path.home() / ".continue" / "config.yaml")


def ignored_models() -> str:
    """The note for a report, if config.json has TokenPak models that Continue ignores."""
    try:
        target, _ = _paths("continue")
        raw = _read(target)
        found = has_managed_route("continue", raw) or bool(local_routes("continue", raw))
        return CONTINUE_IGNORED if found and continue_ignores_json() else ""
    except (OSError, ValueError, RecursionError):
        return ""


@dataclass
class Unproven:
    """Local routes of one client that no active record explains."""

    client: str
    raw: bytes = b""
    proof: bytes | None = None
    routes: list[LocalRoute] = field(default_factory=list)
    recorded: bool = False  #: A record exists. The preview and confirmation handle it.
    problem: str = ""  #: Why the file cannot be changed here.
    access: tuple[int, int] = (0, 0)  #: The owner and the mode of the file that was shown.
    removed: list[LocalRoute] = field(default_factory=list)
    failed: str = ""
    cancelled: bool = False

    def manual(self) -> list[str]:
        """What a person has to edit, for each entry that is still there."""
        file = "~/" + _CLIENTS[self.client]
        steps = [f"{file}: {self.problem}"] if self.problem else []
        for route in self.routes:
            if route in self.removed:
                continue
            place = route.place - sum(gone.place < route.place for gone in self.removed)
            if self.client == "aider":
                entry = f"line {place + 1}, {route.key}"
                remove = f"remove the line {route.text}"
            else:
                entry = f"models[{place}]" + (
                    f', "{route.key}"' if route.key.startswith("tokenpak-") else ""
                )
                remove = f'remove the entry "{route.key}" from "models"'
            if route.written:
                steps.append(f"{file}: {remove}")
            else:
                steps.append(
                    f"{file}: check {entry}. It names a local address, but not in a form that "
                    "versions before 1.39.0 wrote. Change it only if you used it for TokenPak"
                )
        return steps


def _access(info: os.stat_result) -> tuple[int, int]:
    return info.st_uid, stat.S_IMODE(info.st_mode)


def _exists(client: str) -> bool:
    """Whether the file of a client exists in a home that TokenPak does not change."""
    try:
        target = Path.home() / _CLIENTS[client]
        _assert_local_path(target)
    except (OSError, ValueError):
        return True  # On a network. TokenPak does not look there.
    return os.path.lexists(target)


def find_unproven(client: str) -> Unproven | None:
    """Read only. None means that no local route was found."""
    found = Unproven(client)
    try:
        target, receipt = _paths(client)
        info = _checked(target)
        if info is None:
            return None
        found.raw = _read(target)
    except FileNotFoundError:
        return None
    except (OSError, ValueError):
        if not _exists(client):
            return None
        found.problem = (
            "TokenPak did not check this file, because it is a link, too large or not readable. "
            "Look for a local address such as http://localhost:8766 in it"
        )
        return found
    try:
        found.proof = _read(receipt) if _plain(receipt) else None
        found.recorded = not (
            found.proof is None
            or found.proof == _json({"state": "superseded", "client": client})
            or _is_restored(client, found.proof)
        )
    except (OSError, ValueError, RecursionError):
        found.recorded = True
    try:
        found.routes = local_routes(client, found.raw)
    except (ValueError, RecursionError):
        if not names_local_address(found.raw):
            return None
        found.problem = (
            "it names a local address, but TokenPak cannot edit this file without loss. "
            "Look for an address such as http://localhost:8766 in it"
        )
        return found
    if not found.routes:
        return None
    found.access = _access(info)
    if os.name != "nt" and info.st_uid != os.geteuid():
        found.problem = "the file belongs to another user, so TokenPak does not change it"
    elif not info.st_mode & stat.S_IWUSR:
        found.problem = "the file is read-only, so TokenPak does not change it"
    return found


def _remove_unproven(found: Unproven, route: LocalRoute) -> tuple[bytes, Path]:
    """Back up the file, then remove one entry, if the file is still the one shown."""
    from .cli.commands.integrate import _create_timestamped_backup

    client = found.client
    target, receipt = _paths(client)

    def still_the_same() -> None:
        if (_read(receipt) if _plain(receipt) else None) != found.proof:
            raise ValueError("the record changed")
        info = _checked(target)  # Refuses a link.
        if info is None or _access(info) != found.access:
            raise ValueError("the owner or the permissions of the file changed")

    with _lock(client):
        result = without_route(client, found.raw, route)
        still_the_same()
        if _read(target) != found.raw:
            raise ValueError("the file changed")
        backup = _create_timestamped_backup(target)
        if backup is None or _read(backup) != found.raw:
            raise ValueError("the file changed")
        _replace(target, result, found.raw, still_the_same)
        if os.name != "nt":
            try:
                os.chmod(target, found.access[1])
            except OSError:
                pass  # The content is right. The new file stays private to its owner.
        info = _checked(target)
        if info is not None:
            found.access = _access(info)  # For the next entry of this file.
    return result, backup


def _effect(found: Unproven, route: LocalRoute, *, uninstalling: bool) -> list[str]:
    """What the answer changes for this client and this entry."""
    name = _NAMES[found.client]
    if found.client == "aider":
        openai = route.key == "openai-api-base"
        provider = "OpenAI" if openai else "Anthropic"
        # The environment of Aider can differ from the one of this command.
        direct = (
            f"{name} sends {provider} requests directly to the provider, without limits by "
            f"TokenPak, unless the variable {provider.upper()}_API_BASE names another address."
        )
        yes = [
            f"If you remove it, {direct}"
            if openai
            else f"{_BROKEN}. If you remove it, {name} can start again. {direct}",
            f"{name} then needs your own provider key. Your model setting stays.",
        ]
        if not openai:
            no = f"If you keep it, {name} still does not start."
            if not uninstalling:
                no += (
                    " To use Aider with TokenPak, answer No and run "
                    "`tokenpak integrate aider --apply`, which replaces this line."
                )
            return [*yes, no]
    elif continue_ignores_json():
        return [f"{CONTINUE_IGNORED}.", "Your answer changes nothing for Continue now."]
    else:
        data = json.loads(found.raw)
        left = len(data["models"]) - 1
        port = local_port(route)
        same = [r for r in local_routes(found.client, found.raw) if local_port(r) == port]
        local = len(same) - 1
        yes = [
            f'If you remove it, {name} loses the model "{route.key}". Requests to another model '
            "with its normal address go directly to the provider, without limits by TokenPak.",
            f"{left} other model{'s stay' if left != 1 else ' stays'} in this file, "
            f"{local or 'none'} with the same local port."
            if left
            else f"No model stays in this file. {name} cannot send requests with it until you "
            "add a model with your own provider key.",
        ]
        if found.raw.count(json.dumps(route.key).encode()) > 1:
            yes.append("Another setting in this file still names this model. Check it afterwards.")
    if uninstalling:
        no = f"If you keep it, {name} cannot connect through this address when TokenPak is stopped."
    else:
        no = "TokenPak stays installed, but it protects only requests that still go through it."
    return [*yes, no]


def _shown(text: str) -> list[str]:
    """The entry without the indentation that all its later lines share."""
    first, *rest = text.splitlines()
    pad = len(rest[-1]) - len(rest[-1].lstrip()) if rest else 0
    return [first, *(line[pad:] if not line[:pad].strip() else line for line in rest)]


def ask_unproven(found: Unproven, *, uninstalling: bool) -> None:
    """Ask a person about each entry that a release could have written. The default is No."""
    offered = [route for route in found.routes if route.written]
    if found.recorded or found.problem or not offered:
        return
    for number, route in enumerate(offered, 1):
        kind = "setting" if found.client == "aider" else 'model in "models"'
        print(f"\n{_NAMES[found.client]}: local route {number} of {len(offered)}")
        print(f"  File:    {_paths(found.client)[0]}")
        print(f"  Key:     {route.key} ({kind})")
        print("  Before:")
        for line in _shown(route.text):
            print(f"    {line}")
        print("  After:")
        print("    (this entry is removed, all other content stays)")
        print("  TokenPak cannot prove that it wrote this.")
        for line in _effect(found, route, uninstalling=uninstalling):
            print(f"  {line}")
        print("  A backup of the file is made first. Close the client before you answer yes.")
        try:
            answer = input("  Remove this entry? [y/N] ").strip().lower()
        except EOFError:
            print()
            answer = ""
        except KeyboardInterrupt:
            print("\n  Stopped. This entry was not changed.")
            found.cancelled = True
            return
        if answer not in ("y", "yes"):
            print("  Kept.")
            continue
        try:
            found.raw, backup = _remove_unproven(found, route)
        except (OSError, ValueError, RecursionError) as exc:
            try:
                kept = _read(_paths(found.client)[0]) == found.raw
            except (OSError, ValueError):
                kept = False
            reason = exc.strerror if isinstance(exc, OSError) and exc.strerror else str(exc)
            found.failed = f"{route.key} was not removed: {reason}. " + (
                "The file is unchanged."
                if kept
                else "Another program changed the file, or it cannot be read. Check it, and "
                "compare it with the newest .bak file beside it."
            )
            print(f"  {found.failed}")
            return
        found.removed.append(route)
        print(f"  Removed. Backup: {backup}")


def _has_broken_line(raw: bytes) -> bool:
    try:
        return _ANTHROPIC in _aider(raw, env=False)[1]
    except ValueError:
        return False


def plan_replacement(
    proxy_url: str, check: Callable[[bytes], None]
) -> tuple[bytes, Unproven | None] | None:
    """Aider settings without the routes of an older form. None if there is no such line.

    Read only. The old line goes only if a record or its exact form proves it, with
    the usual address or *proxy_url*. `tokenpak-repair` asks about another address.
    *check* refuses what would be left, before anything is written.
    """
    target, receipt = _paths("aider")
    raw = _read(target) if _plain(target) else b""
    if not _has_broken_line(raw):
        return None
    refuse = (
        f"{_BROKEN}. TokenPak cannot replace this line safely, because it cannot prove that it "
        "wrote it, or the routes were edited. Nothing was changed. Remove the line yourself, "
        "or see `tokenpak-repair --client aider`, and run this command again."
    )
    proof = _read(receipt) if _plain(receipt) else None
    found = None
    try:
        if proof is not None and _custom_record("aider", proof) is not None:
            record = json.loads(proof)
            _, prior = _original_backup(target, record)
            applied = _custom_applied("aider", record, prior, raw)
            if applied is None:
                raise ValueError
            result, _, unresolved = restore("aider", prior, applied, raw)
        elif (
            proof is None
            or proof == _json({"state": "superseded", "client": "aider"})
            or _is_restored("aider", proof)
        ):
            found = find_unproven("aider")
            usual = {f"{_ANTHROPIC}: {url}" for url in (_DEFAULT_ADDRESS, proxy_url)}
            if found is None or found.problem or not usual & {r.text for r in found.routes}:
                raise ValueError
            result, unresolved = raw, 0
            for route in found.routes:
                if route.written:
                    result = without_route("aider", result, route)
        else:
            _, _, _, result, _, unresolved = _plan("aider")
        if unresolved or _has_broken_line(result):
            raise ValueError
    except (OSError, ValueError, RecursionError):
        raise ValueError(refuse) from None
    check(result)
    return result, found


def replace_older_aider(proxy_url: str, check: Callable[[bytes], None]) -> bytes | None:
    """Undo a recorded installation of an older form. The caller then writes the new one.

    Older routes without a record stay in the file: it is returned, and the new
    installation replaces them, so that its undo gives them back.
    """
    plan = plan_replacement(proxy_url, check)
    if plan is None:
        return None
    result, found = plan
    if found is not None:
        return found.raw
    if not _revert_owned("aider") or _read(_paths("aider")[0]) != result:
        raise ValueError("settings changed during the replacement; run tokenpak-repair")
    return b""


def _report_unproven(client: str, report: dict, ask: bool) -> dict:
    report = _report_routes(client, report, ask)
    if client == "continue" and (note := ignored_models()):
        report["note"] = note
    try:
        target = _paths(client)[0]
        if client == "aider" and _plain(target) and _has_broken_line(_read(target)):
            report["note"] = (
                f"{_BROKEN}. `tokenpak integrate aider --apply` replaces it, if TokenPak wrote it"
            )
    except (OSError, ValueError):
        pass
    return report


def _report_routes(client: str, report: dict, ask: bool) -> dict:
    """Add the local routes without a record to a report, after the questions."""
    found = find_unproven(client)
    if found is None or found.recorded:
        return report
    if ask:
        ask_unproven(found, uninstalling=False)
    left = found.manual()
    if found.problem:
        return {**report, "edit": left}
    row = {"client": client, "status": "unverified", "reason": "no ownership evidence"}
    if found.removed:
        row["changes"] = len(found.removed)
        if not left:
            row.update(status="removed", reason="confirmed by a person")
    if left:
        row["edit"] = left
    if found.failed:
        row["error"] = found.failed
    if found.cancelled:
        row["cancelled"] = True
    return row


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        description="Inspect local client routes. No proxy or package is stopped or removed."
    )
    parser.add_argument("--client", choices=_ALL_CLIENTS)
    parser.add_argument("--confirm", metavar="PREVIEW_ID")
    args = parser.parse_args(argv)
    if args.confirm is not None and (
        not args.client or not re.fullmatch("[a-f0-9]{64}", args.confirm)
    ):
        parser.error("Confirmation requires one client and its current preview ID")
    ask = args.confirm is None and _interactive_menu_allowed()
    reports = []
    if args.client:
        try:
            reports.append(_inspect(args.client, args.confirm))
        except (OSError, ValueError, RecursionError):
            reports.append(
                {
                    "client": args.client,
                    "status": "partial",
                    "reason": "unverified, edited or interrupted. Preview again.",
                }
            )
    else:
        for client in _CLIENTS:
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
        # Always inspect Cursor explicitly using the canonical resolver.
        # Omit only when genuinely absent on clean local paths; report any
        # existing, unreceipted, corrupt, or inaccessible/network config.
        try:
            cursor_report = _inspect("cursor", args.confirm)
        except (OSError, ValueError, RecursionError):
            reports.append(
                {
                    "client": "cursor",
                    "status": "partial",
                    "reason": "inaccessible, indirect or unverified Cursor configuration.",
                }
            )
        else:
            if cursor_report["status"] != "absent":
                reports.append(cursor_report)
    if args.confirm is None:
        for index, row in enumerate(reports):
            if row["client"] in _CLIENTS:
                reports[index] = row = _report_unproven(row["client"], row, ask)
                ask = ask and not row.get("cancelled")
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
