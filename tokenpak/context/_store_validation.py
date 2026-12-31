# SPDX-License-Identifier: Apache-2.0
"""Checks for the arguments of :class:`tokenpak.context.store.ContextStore`."""

from __future__ import annotations

import math
import re
from collections.abc import Iterable, Mapping
from numbers import Integral, Real
from typing import Any

from .codec import HandoffCodecError

#: The end of the year 9999. A time in milliseconds is above it.
MAX_TIME = 253_402_300_799.0
_MAX_COUNT = 2**63 - 1
_DIGEST = re.compile(r"[0-9a-f]{64}")


def is_digest(value: object) -> bool:
    return isinstance(value, str) and _DIGEST.fullmatch(value) is not None


def text(value: object, code: str, *, blank: bool = False) -> str:
    """*value* if it is text that a database can hold."""
    if not isinstance(value, str) or not (blank or value.strip()):
        raise HandoffCodecError(code, "text that is not blank is required")
    try:
        value.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise HandoffCodecError(code, "the text is not valid Unicode") from exc
    return value


def recipients(values: object) -> list[str]:
    """The names without a repetition. ``*`` is each recipient."""
    if isinstance(values, (str, bytes, bytearray, Mapping)) or not isinstance(values, Iterable):
        raise HandoffCodecError("invalid_recipients", "a list of names is required")
    names = {text(value, "invalid_recipients").strip() for value in values}
    if not names:
        raise HandoffCodecError("missing_recipients", "at least one recipient is required")
    return sorted(names)


def finite(value: Any) -> float | None:
    """*value* as a number, or None if it is no finite number."""
    if isinstance(value, bool) or not isinstance(value, Real):
        return None
    try:
        number = float(value)
    except (OverflowError, ValueError):
        return None
    return number if math.isfinite(number) else None


def moment(value: object) -> float:
    """A time in seconds since 1970."""
    number = finite(value)
    if number is None or not 0 <= number <= MAX_TIME:
        raise HandoffCodecError("invalid_time", "seconds since 1970 are required")
    return number + 0.0  # SQLite gives -0.0 back as 0.0, and the audit has the text of it.


def expiry(ttl_s: object, start: float) -> float:
    """The time at which something ends that starts at *start*."""
    number = finite(ttl_s)
    if number is None or start + number <= start:
        raise HandoffCodecError("invalid_ttl", "ttl_s must be a positive number")
    return min(start + number, MAX_TIME)


def count(value: object, code: str) -> int:
    """A number of bytes."""
    number = -1 if isinstance(value, bool) or not isinstance(value, Integral) else int(value)
    if not 0 <= number <= _MAX_COUNT:
        raise HandoffCodecError(code, "a whole number that is not negative is required")
    return number


def audit_name(name: str) -> str:
    """*name* as the audit of a refusal may keep it: never a credential."""
    from tokenpak.security.retention_policy import _credential_rules

    held = _credential_rules(name, name.replace("\0", ""), keys_only=False)
    return "[REDACTED]" if held else name


def no_credential(*values: Any) -> None:
    """Refuse a shared object with a credential. Its digest names it, so nothing is replaced."""
    from tokenpak.security.retention_policy import _checked_for_others

    texts: list[Any] = []
    for value in values:
        if isinstance(value, bytes):
            value = value.decode("utf-8", "replace")
            if "\0" in value:  # UTF-16, or a key beside a zero byte.
                texts.append(value.replace("\0", ""))
        texts.append(value)
    try:
        _checked_for_others(labels=texts, what="text", relaxed=True)
    except ValueError as exc:  # Also a wrong scan mode.
        raise HandoffCodecError("credential_check", str(exc)) from None
