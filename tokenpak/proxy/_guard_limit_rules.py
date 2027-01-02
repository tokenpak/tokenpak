# SPDX-License-Identifier: Apache-2.0
"""Which token limits of TokenPakGuard apply to a model, for the summary and the doctor."""

from __future__ import annotations

import sqlite3
from contextlib import closing
from pathlib import Path
from typing import Any, Optional

from tokenpak.core._ledger_time import requests_since
from tokenpak.security.retention_policy import _redact_export_text
from tokenpak.telemetry._sqlite_uri import connect_readonly, is_absent

from .tokenpak_guard._context_window import get_model_max_context
from .tokenpak_guard.policy import SpendGuardConfig, _user_fixed_limits

__all__: list[str] = []

WINDOW, USER, BUILT_IN = "window_percent", "user_fixed_limit", "default_fixed_limit"
_COUNTS = {WINDOW: "input", USER: "input + output", BUILT_IN: "input + output"}
_NAMES = {USER: "your fixed limit", BUILT_IN: "default fixed limit"}


def model_limits(cfg: SpendGuardConfig, model: str) -> dict[str, Any]:
    """The rules that hold or refuse a request of this model by its tokens.

    ``hold`` and ``hard_stop`` have one entry for each rule. The first one that a
    request reaches counts. Each ``tokens`` is the value in force. The text also names
    the hard stop that the user wrote, if the hold raised it.
    """
    window = get_model_max_context(model)
    hold: list[tuple[str, int]] = []
    hard: list[tuple[str, int]] = []
    raised = ""
    if window:
        hold.append((WINDOW, int(window * cfg.default_context_window_percent / 100.0)))
        hard.append((WINDOW, int(window * cfg.hard_stop_context_window_percent / 100.0)))
        user_hold, user_hard = _user_fixed_limits(cfg, model, window)
        for limits, tokens, own in (
            (hold, user_hold, cfg.user_block_tokens),
            (hard, user_hard, cfg.user_hard_block_tokens),
        ):
            if tokens is not None:
                limits.append((BUILT_IN if own is None else USER, tokens))
    else:
        user = cfg.user_block_tokens is not None
        hold.append((USER if user else BUILT_IN, min(cfg.block_tokens, cfg.hard_block_tokens)))
        if cfg.hard_block_tokens > 0:
            user = cfg.user_hard_block_tokens is not None
            hard.append((USER if user else BUILT_IN, cfg.hard_block_tokens))
        written = cfg.user_hard_block_tokens
        if written is not None and written < cfg.hard_block_tokens:
            raised = f" of {written:,}, raised to block_tokens"
    rules = [rule for rule in (WINDOW, USER, BUILT_IN) if rule in {name for name, _ in hold + hard}]
    percents = {
        "hold": cfg.default_context_window_percent,
        "hard stop": cfg.hard_stop_context_window_percent,
    }
    return {
        "model": model,
        "context_window": window,
        "rules": rules,
        "hold": [_entry(*limit) for limit in hold],
        "hard_stop": [_entry(*limit) for limit in hard],
        "text": "; ".join(
            f"{label} at {tokens:,} {_COUNTS[rule]} tokens ("
            + (f"{percents[label]}% of the window" if rule == WINDOW else _NAMES[rule])
            + (raised if label == "hard stop" else "")
            + ")"
            for label, limits in (("hold", hold), ("hard stop", hard))
            for rule, tokens in limits
        ),
    }


def _entry(rule: str, tokens: int) -> dict[str, Any]:
    return {"rule": rule, "tokens": tokens, "counts": _COUNTS[rule]}


def recent_model_limits(
    cfg: SpendGuardConfig, db_path: str | Path, hours: Optional[int], *, most: int = 10
) -> list[dict[str, Any]] | None:
    """:func:`model_limits` of the models in the request ledger, the last used one first.

    ``hours`` None is all time. A ledger that cannot be read gives None. One that does not
    exist yet has no models.

    A client can write a secret into the name of a model. The rule is that of the
    stored name, and the entry shows the name without the secret. Names that are equal
    then have one entry for each different rule, so none hides a stricter one.
    """
    found: list[dict[str, Any]] = []
    where, params = requests_since(hours * 3600.0) if hours else ("1", [])
    try:
        if is_absent(db_path):
            return []
        with closing(connect_readonly(str(db_path), timeout=2.0)) as conn:
            rows = conn.execute(
                "SELECT model FROM requests "  # nosec B608 - fixed text
                f"WHERE {where} AND model NOT IN ('', 'unknown')"
                " GROUP BY model ORDER BY MAX(rowid) DESC",
                params,
            )
            for (model,) in rows:
                limits = model_limits(cfg, str(model))
                limits["model"] = _redact_export_text(str(model))
                if limits not in found:
                    found.append(limits)
                if len(found) >= most:
                    break
    except (sqlite3.Error, OSError, OverflowError):
        return None
    return found
