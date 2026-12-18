# SPDX-License-Identifier: Apache-2.0
"""Read and safely edit the active budget_config.yaml across CLI and SDK callers."""

from __future__ import annotations

import importlib
import math
import os
import tempfile
import time
from collections.abc import Callable, Iterable, Iterator, Mapping
from contextlib import contextmanager
from decimal import MAX_EMAX, MAX_PREC, MIN_EMIN, Decimal, localcontext
from fractions import Fraction
from pathlib import Path
from typing import Any

import yaml

from tokenpak import _paths


class BudgetSettingsError(ValueError):
    """An invalid budget setting or a file that cannot be edited safely."""


def settings_path() -> Path:
    # A scoped profile must never inherit or overwrite a real user's limits.
    if os.environ.get("TOKENPAK_HOME", "").strip():
        return _paths.write_home() / "budget_config.yaml"
    return (
        _paths.resolve_existing("budget_config.yaml") or _paths.write_home() / "budget_config.yaml"
    )


def validate_settings(data: Mapping[str, Any]) -> dict[str, Any]:
    """Normalize known fields and preserve additional settings from other clients."""
    result = dict(data)
    for key in ("daily_limit_usd", "monthly_limit_usd", "alert_at_percent", "warn_at_percent"):
        if key not in data:
            continue
        raw = data[key]
        percent = key.endswith("_percent")
        if raw is None and not percent:
            continue
        message = f"{key} must be " + ("between 0 and 100" if percent else "a positive USD amount")
        if isinstance(raw, bool) or not isinstance(raw, (str, float, int)):
            raise BudgetSettingsError(message)
        try:
            value = float(raw)
        except (ValueError, OverflowError) as exc:
            raise BudgetSettingsError(message) from exc
        if not math.isfinite(value) or (not 0 <= value <= 100 if percent else value <= 0):
            raise BudgetSettingsError(message)
        result[key] = value
    if "hard_stop" in data and not isinstance(data["hard_stop"], bool):
        raise BudgetSettingsError("hard_stop must be a boolean")
    return result


def _decimal(value: object) -> Fraction | None:
    """Return the decimal amount behind a finite number, or ``None``.

    Accepts an int or float, and a ``Decimal`` or ``Fraction`` such as the
    total from ``decimal_total``.
    """
    if isinstance(value, Fraction):
        return value
    if isinstance(value, Decimal):
        return Fraction(value) if value.is_finite() else None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if isinstance(value, int):
        return Fraction(value)
    if not math.isfinite(value):
        return None
    # repr() is the shortest text that reads back as this float: the amount
    # a user typed in settings and the amount the reports print.
    return Fraction(Decimal(repr(value)))


def decimal_total(amounts: Iterable[object]) -> Decimal | None:
    """Add each amount as the decimal it prints as, without rounding.

    SQLite and Python add binary floats, so $0.70 + $0.10 is
    ``0.7999999999999999`` and an inclusive 80 percent alert on $1.00 missed
    it. Returns ``None`` when an amount is not a finite int or float.
    """
    total = Decimal(0)
    with localcontext() as context:
        # With the maximum precision and exponent range, addition is exact.
        context.prec, context.Emax, context.Emin = MAX_PREC, MAX_EMAX, MIN_EMIN
        for amount in amounts:
            if isinstance(amount, bool) or not isinstance(amount, (int, float)):
                return None
            if isinstance(amount, float) and not math.isfinite(amount):
                return None
            total += Decimal(repr(amount) if isinstance(amount, float) else amount)
    return total


def compare_share(amount: object, limit: object, percent: object) -> int | None:
    """Compare *amount* with *percent* of *limit*: -1 below, 0 at, 1 above.

    The comparison uses the decimal amounts, not binary floats. In float
    arithmetic ``4.52 / 5.65 * 100`` is ``79.99999999999999``, so an 80 percent
    alert missed spend that is exactly 80 percent of the limit. Returns
    ``None`` for a value that is not a finite int, float, ``Decimal`` or
    ``Fraction`` or is negative, and for a limit that is not positive.
    """
    spent, cap, share = _decimal(amount), _decimal(limit), _decimal(percent)
    if spent is None or cap is None or share is None or spent < 0 or cap <= 0 or share < 0:
        return None
    left, right = spent * 100, cap * share
    return (left > right) - (left < right)


def share_reached(amount: object, limit: object, percent: object) -> bool:
    """True when *amount* is at least *percent* of *limit* (see ``compare_share``)."""
    order = compare_share(amount, limit, percent)
    return order is not None and order >= 0


def _document(path: Path) -> dict[str, Any]:
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        if path.is_symlink():
            raise BudgetSettingsError("budget_config.yaml points to a missing file") from None
        return {}
    except (yaml.YAMLError, ValueError, RecursionError, OverflowError) as exc:
        # Parser errors can include private source lines.
        raise BudgetSettingsError(
            "Cannot parse budget_config.yaml. Check its YAML and UTF-8 encoding."
        ) from exc
    if not isinstance(data, dict) or not all(isinstance(key, str) for key in data):
        raise BudgetSettingsError("budget_config.yaml must contain a mapping with text keys")
    return data


def read_settings(path: Path) -> dict[str, Any]:
    return validate_settings(_document(path))


@contextmanager
def _settings_lock() -> Iterator[None]:
    """Keep a stable lock across resolution, read, merge and replacement."""
    root = _paths.ensure_home()
    with (root / ".budget_config.lock").open("a+b") as lock:
        deadline = time.monotonic() + 2
        while True:
            try:
                if os.name == "nt":
                    windows = importlib.import_module("msvcrt")
                    lock.seek(0)
                    windows.locking(lock.fileno(), windows.LK_NBLCK, 1)
                else:
                    posix = importlib.import_module("fcntl")
                    posix.flock(lock, posix.LOCK_EX | posix.LOCK_NB)
                break
            except (BlockingIOError, PermissionError) as exc:
                if time.monotonic() >= deadline:
                    raise BudgetSettingsError(
                        "The budget configuration is busy. Try again."
                    ) from exc
                time.sleep(0.025)
        yield


def update_settings(
    resolve: Callable[[], Path],
    changes: Mapping[str, Any],
    *,
    remove: tuple[str, ...] = (),
) -> dict[str, Any]:
    """Refuse malformed files and replace only a validated, flushed document."""
    updates = validate_settings(changes)
    with _settings_lock():
        path = resolve()
        # Updating the bad field explicitly can repair an old invalid numeric value.
        data = _document(path)
        for key in remove:
            data.pop(key, None)
        data.update(updates)
        data = validate_settings(data)
        target = path.resolve()
        target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        payload = yaml.safe_dump(data, allow_unicode=True, sort_keys=False)
        temp: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(
                "w", encoding="utf-8", dir=target.parent, prefix=".budget-", delete=False
            ) as stream:
                temp = Path(stream.name)
                stream.write(payload)
                stream.flush()
                os.fsync(stream.fileno())
            _paths.secure_file(temp)
            os.replace(temp, target)
            temp = None
        finally:
            if temp is not None:
                temp.unlink(missing_ok=True)
        return data
