# SPDX-License-Identifier: Apache-2.0
"""Make no Session Reroute handoff of a conversation that holds a credential.

A handoff repeats text of the conversation in a file, in an answer and in a seed
prompt. Hiding a credential there can miss a copy, a part or an escape of it, so one
finding in the request or in the finished handoff means that there is no handoff. The
check knows only what the DLP scanner knows. It reads each text alone, so it does not
find a credential that is split over several messages or parts of one message.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import secrets
import stat
import tempfile
import time
from bisect import bisect_right
from datetime import datetime
from itertools import accumulate, chain
from pathlib import Path
from typing import Any, Iterator, Optional

#: The entry in the reasons of a decision that has no handoff because of this check.
OMITTED_REASON = "handoff_omitted_by_credential_check"

# Personal data, but no credential.
_PERSONAL = frozenset({"email", "phone"})
_ESCAPE = re.compile(r"(?<!\\)\\{1,64}(?:u([0-9A-Fa-f]{4})|/)")

# As handoff_name makes it, and the other name that remove_unchanged gives for a moment.
_ASIDE = re.compile(r"\.tpk-cleanup-[0-9a-f]{8}(?=\.pak\.json$)")
_AUTOMATIC_NAME = re.compile(r"reroute_[0-9a-f]{64}(\.tpk-cleanup-[0-9a-f]{8})?\.pak\.json")
_TEMPORARY = ".tpk-handoff-"
_TEMPORARY_NAME = re.compile(rf"{re.escape(_TEMPORARY)}[a-z0-9_]{{8}}\.tmp")  # As mkstemp makes it.


class HandoffOmitted(ValueError):
    """No handoff is made, because its text cannot be shown to be free of credentials."""


def _unescape(text: str) -> str:
    """*text* without the escapes that can hide a letter, also those of JSON in JSON."""
    return _ESCAPE.sub(lambda match: chr(int(match[1], 16)) if match[1] else "/", text)


def _values(text: str) -> Iterator[str]:
    """Each decoded text of the JSON *text*, also those of a repeated field."""
    stack = [json.loads(text, object_pairs_hook=lambda fields: [value for _, value in fields])]
    while stack:
        node = stack.pop()
        if isinstance(node, str):
            yield node
        elif isinstance(node, list):
            stack.extend(node)


def _candidates(scanner: Any, text: str) -> Iterator[str]:
    """The values of the JSON *text* in which a rule of *scanner* can match.

    A rule matches only where one of its prefixes is, or else where its pattern matches.
    No prefix has a line break, so one search over all values finds each of these places.
    Without it, a request with very many short values needs one scan for each of them.
    """
    from tokenpak.security.dlp import _candidate_starts, _Haystack

    values = list(set(_values(text)))
    joined = "\n".join(values)
    places, ends = _Haystack(joined), list(accumulate(len(value) + 1 for value in values))
    numbers: set[int] = set()
    for rule in scanner._rules:
        if rule.needles:
            starts = _candidate_starts(rule, places)
        elif rule.rule_id not in _PERSONAL:
            starts = [match.start() for match in rule.pattern.finditer(joined)]
        else:
            continue
        numbers.update(bisect_right(ends, start) for start in starts)
    return map(values.__getitem__, sorted(numbers))


def check_json(text: str, *, found: Any = None) -> None:
    """Raise :class:`HandoffOmitted` if the JSON *text* holds a credential.

    It is read as it is, without its escapes, and each of its values alone, up to the first
    finding. *found* is the result of the outbound scan of the same text, or ``False`` if
    that scan failed.
    """
    try:
        if found is False:
            raise ValueError("the outbound scan failed")
        from tokenpak.security import DLPScanner

        scanner = DLPScanner("warn", pii_email=False)
        plain = _unescape(text)
        parts = [text] * (found is None) + [plain] * (plain != text)
        results = chain([found or ()], map(scanner.scan, chain(parts, _candidates(scanner, text))))
        omitted = any(match.rule_id not in _PERSONAL for matches in results for match in matches)
    except Exception:
        raise HandoffOmitted("the credential check failed") from None
    if omitted:
        raise HandoffOmitted("the credential check found a credential")


def handoff_name(session_id: str) -> str:
    """The name of the automatic handoff file of a session. It does not show the ID."""
    digest = hashlib.sha256(session_id.encode("utf-8", "surrogatepass")).hexdigest()
    return f"reroute_{digest}.pak.json"


def written_at(path: Path, content: Optional[bytes]) -> Optional[float]:
    """When TokenPak wrote this automatic handoff, or ``None`` if it did not or nobody knows.

    The name of the file must be the one of the session in it, or the file is exactly a
    record without text. The later one counts of the time in it and the time of the file.
    """
    try:
        pak = json.loads(content or b"")["pak"]
        if not _is_omission(content or b"", pak["source"]["created_at"]):
            name = handoff_name(pak["reroute_metadata"]["source_session_id"])
            if name != _ASIDE.sub("", path.name):
                return None
        when = datetime.fromisoformat(pak["source"]["created_at"].replace("Z", "+00:00"))
        return max(when.timestamp(), path.lstat().st_mtime) if when.tzinfo else None
    except (OSError, ValueError, LookupError, TypeError, AttributeError, ArithmeticError):
        return None  # No text, no time in it, or a time that is no date.
    except RecursionError:
        return None


def omission_record(*, live_request: bool) -> dict[str, Any]:
    """What takes the place of the older handoff of a session. It has no text of a request."""
    return {
        "title": "No handoff (credential check)",
        "omitted": "the newest handoff held a credential, or the credential check failed",
        "source": {"created_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())},
        "reroute_metadata": {"live_request": live_request},
    }


def _is_omission(content: bytes, created_at: Any) -> bool:
    """Whether a file has exactly the text that ``omission_record`` gives, with this time."""
    for live in (False, True):
        record = {**omission_record(live_request=live), "source": {"created_at": created_at}}
        text = json.dumps({"pak": record, "seed_prompt": ""}, indent=2)
        if content.replace(b"\r\n", b"\n") == text.encode():  # 1.38.0 wrote both on Windows.
            return True
    return False


def saved_bytes(path: Path) -> Optional[bytes]:
    """The content of a file, empty if there is none, or ``None`` if it cannot be read."""
    try:
        # Not a link, and not a pipe, which can wait.
        return path.read_bytes() if stat.S_ISREG(path.lstat().st_mode) else None
    except FileNotFoundError:
        return b""
    except (OSError, ValueError):
        return None


def remove_unchanged(path: Path, before: Optional[bytes]) -> bool:
    """Remove *path* if it still has the content *before*. Another process can be faster.

    It is read again under another name, so what a writer puts there meanwhile stays. If the
    process stops in between, the file is still a saved handoff, and the next cleanup sees it.
    """
    if before is None or saved_bytes(path) != before:
        return False
    name = _ASIDE.sub("", path.name).removesuffix(".pak.json")
    aside = path.with_name(f"{name}.tpk-cleanup-{secrets.token_hex(4)}.pak.json")
    try:
        os.rename(path, aside)
    except FileNotFoundError:
        return True
    except (OSError, ValueError):
        return False
    if saved_bytes(aside) == before:
        with contextlib.suppress(OSError):
            aside.unlink()
            return True
    try:  # Back, but not over a file that is newer still: both calls refuse that.
        if os.name == "nt":
            os.rename(aside, path)
        else:
            os.link(aside, path)
    except FileExistsError:
        pass
    except OSError:
        return False  # It keeps the other name.
    with contextlib.suppress(OSError):
        aside.unlink(missing_ok=True)
    return False


def _load(path: Path) -> dict[str, Any]:
    """A saved handoff. A record or a damaged file has the reason in ``omitted``."""
    try:
        raw = json.loads(saved_bytes(path) or b"")
        pak = raw["pak"]
        if (
            raw.get("authorization_required") is True
            or raw.get("local_seed_only") is True
            or pak.get("authorization_required") is True
            or pak.get("local_seed_only") is True
        ):
            pak = {**pak, "authorization_required": True, "local_seed_only": True}
        item = {name: pak.get(name) for name in ("title", "pak_id", "pak_type")}
        item |= {"path": str(path), "pak": pak, "created_at": pak["source"].get("created_at")}
        item["source_session_id"] = pak["reroute_metadata"].get("source_session_id") or ""
        item["seed_prompt"] = "" if "omitted" in pak else raw["seed_prompt"]
        if pak.get("authorization_required") is True:
            item["authorization_required"] = True
            item["local_seed_only"] = True
            if isinstance(raw.get("pak_omitted_reason"), str):
                item["pak_omitted_reason"] = raw["pak_omitted_reason"]
        needed = ("title", "pak_id", "seed_prompt")
        if "omitted" in pak:
            item["omitted"], needed = pak["omitted"], ("omitted",)
        if all(item[name] and isinstance(item[name], str) for name in needed):
            return item
    except (ValueError, LookupError, TypeError, AttributeError, RecursionError):
        pass
    return {"path": str(path), "omitted": "the file is not readable", "pak": {}}


def is_live(pak: Any) -> bool:
    """Whether *pak* is what a real request handed off, or the record of its omission."""
    metadata = pak.get("reroute_metadata") if isinstance(pak, dict) else None
    return isinstance(metadata, dict) and bool(metadata.get("live_request"))


def is_from_live_request(path: Path) -> bool:
    return is_live(_load(path)["pak"])


def _changed(path: Path) -> float:
    try:
        return path.lstat().st_mtime
    except OSError:
        return float("inf")  # It can be the newest one.


def read_saved_handoffs(folder: Path, session_id: str = "") -> Iterator[dict[str, Any]]:
    """The saved handoffs, newest first, or only the one of the session *session_id*."""
    for path in sorted(folder.glob("reroute_*.pak.json"), key=_changed, reverse=True):
        name = _ASIDE.sub("", path.name)
        if name != path.name and path.with_name(name).exists():
            continue  # A stopped cleanup left it, and a later handoff took its place.
        if not session_id or name == handoff_name(session_id):
            yield _load(path)


def older_files(folder: Path) -> str:
    """How many files of earlier versions are beside *folder*, or an empty text."""
    old = folder.parent
    count = len(list(old.glob("reroute_*.pak.json")))
    text = f"{count} older handoff file(s) in {old}: not shown, they can hold unchecked text."
    return text if count else ""


def remove_stale_files(folder: Path) -> None:
    """Remove what a stopped process left in the folder of the automatic handoffs.

    A person can have a file there too, so only a name that this program makes counts.
    """
    for stale in folder.glob(f"{_TEMPORARY}*.tmp"):
        with contextlib.suppress(OSError):
            found = stale.lstat()
            if not _TEMPORARY_NAME.fullmatch(stale.name) or not stat.S_ISREG(found.st_mode):
                continue
            if time.time() - found.st_mtime > 3600:
                stale.unlink()


def write_private_text(path: Path, text: str) -> None:
    """Replace *path* with *text* atomically in a file that only the owner can read (POSIX).

    Provides process-crash consistency by flushing and fsyncing the temporary file
    before atomic ``os.replace``, with best-effort POSIX parent-directory fsync.
    A failure leaves the old file as it was.
    """
    # ``mkstemp`` creates the file for its owner only.
    handle, name = tempfile.mkstemp(prefix=_TEMPORARY, suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(handle, "w", encoding="utf-8", newline="\n") as stream:
            stream.write(text)
            stream.flush()
            os.fsync(stream.fileno())
        for attempt in range(10):
            try:
                os.replace(name, path)
                break
            except PermissionError:
                # Windows refuses it while another program reads the old file.
                if os.name != "nt" or attempt == 9:
                    raise
                time.sleep(0.02)
        if os.name != "nt":
            with contextlib.suppress(OSError):
                dir_fd = os.open(path.parent, os.O_RDONLY)
                try:
                    os.fsync(dir_fd)
                finally:
                    os.close(dir_fd)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(name)
        raise
