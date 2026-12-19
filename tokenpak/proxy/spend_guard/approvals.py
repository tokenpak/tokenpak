# SPDX-License-Identifier: Apache-2.0
"""Persistent context-percent approvals; other policy bands stay independent."""

from __future__ import annotations

import hashlib
import json
import sqlite3
import time
from pathlib import Path

from . import _sqlite
from .contracts import RiskEstimate, TIPDirective

__all__: list[str] = []


def scope_key(session: str, model: str, headers: dict[str, str]) -> str:
    normalized = {str(k).lower(): str(v).strip() for k, v in headers.items()}
    return hashlib.sha256(
        json.dumps(
            [
                session,
                model,
                normalized.get("x-tokenpak-fleet", ""),
                normalized.get("x-tokenpak-agent", ""),
            ]
        ).encode()
    ).hexdigest()


def _ensure_schema(conn: sqlite3.Connection) -> None:
    """Create the approval tables. Runs once per shared writer connection."""
    # The statement text is stored in sqlite_master and pinned by the
    # telemetry-schema snapshot, so its whitespace is kept as released.
    conn.execute(
        "CREATE TABLE IF NOT EXISTS context_approvals (\n"
        "                scope_key TEXT PRIMARY KEY, expires_at REAL,\n"
        "                max_tokens INTEGER, remaining_cost REAL)"
    )
    conn.execute(
        "CREATE TABLE IF NOT EXISTS expired_approval_uses (\n"
        "                scope_key TEXT NOT NULL, reply_hash TEXT NOT NULL,\n"
        "                used_at REAL NOT NULL, PRIMARY KEY(scope_key, reply_hash))"
    )


class ReplyClaimLost(Exception):
    """Another request already used this reply; the transaction rolled back."""


class ContextApprovals:
    """State in the existing guard DB, keyed by session/model/deployment/principal.

    Construction creates the tables once per shared writer connection;
    later constructions, one per request, run no DDL.
    """

    def __init__(self, path: Path):
        self.path = path
        _sqlite.ensure_schema(path, (_ensure_schema,))

    def _connect(self):
        """One ``BEGIN IMMEDIATE`` transaction on the shared writer."""
        return _sqlite.writer(self.path, (_ensure_schema,))

    def active(self, key: str) -> bool:
        """Whether a grant exists that has not expired."""
        return (
            _sqlite.query_one(
                self.path,
                "SELECT 1 FROM context_approvals WHERE scope_key = ? "
                "AND (expires_at IS NULL OR expires_at > ?)",
                (key, time.time()),
                (_ensure_schema,),
            )
            is not None
        )

    def create(self, key: str, tip: TIPDirective, risk: RiskEstimate, turn: str = "") -> None:
        """Save the grant of a directive, once for the ``turn`` that has it.

        Clients send the directive again with each request of its turn. That must not
        start the 15 minutes or the dollar allowance again, or undo a ``cancel``.
        """
        if tip.allow_scope not in ("15m", "session"):
            return
        expires = time.time() + 900 if tip.allow_scope == "15m" else None
        remaining = (
            None
            if tip.max_cost_usd is None
            else max(0.0, tip.max_cost_usd - risk.projected_cost_usd)
        )
        with self._connect() as conn:
            if (
                turn
                and conn.execute(
                    "INSERT OR IGNORE INTO expired_approval_uses VALUES (?, ?, ?)",
                    (key, turn, time.time()),
                ).rowcount
                != 1
            ):
                return
            conn.execute(
                "INSERT OR REPLACE INTO context_approvals VALUES (?, ?, ?, ?)",
                (key, expires, tip.max_tokens, remaining),
            )

    def revoke(self, key: str) -> None:
        with self._connect() as conn:
            conn.execute("DELETE FROM context_approvals WHERE scope_key = ?", (key,))

    def redeem(self, key: str, risk: RiskEstimate, keep: bool = False) -> bool:
        """Use the grant for a request. One above its ``max`` ends it, except with ``keep``."""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT expires_at, max_tokens, remaining_cost FROM context_approvals WHERE scope_key = ?",
                (key,),
            ).fetchone()
            if row is None:
                return False
            expires, tokens, cost = row
            if (
                (expires is not None and time.time() >= expires)
                or (
                    tokens is not None
                    and risk.projected_input_tokens + risk.projected_output_tokens > tokens
                )
                or (cost is not None and risk.projected_cost_usd > cost)
            ):
                if not keep:
                    conn.execute("DELETE FROM context_approvals WHERE scope_key = ?", (key,))
                return False
            if cost is not None:
                conn.execute(
                    "UPDATE context_approvals SET remaining_cost = ? WHERE scope_key = ?",
                    (max(0.0, cost - risk.projected_cost_usd), key),
                )
            return True

    def reply_used(self, key: str, reply_hash: str) -> bool:
        return (
            _sqlite.query_one(
                self.path,
                "SELECT 1 FROM expired_approval_uses WHERE scope_key = ? AND reply_hash = ?",
                (key, reply_hash),
                (_ensure_schema,),
            )
            is not None
        )

    def text_added(self, key: str, turn: str, whole: str) -> bool:
        """Whether the directive of ``turn`` came before with less or other text behind it.

        ``whole`` is the complete user turn. The first one seen with the directive is kept.
        """
        seen = f"{turn}:{whole}"
        if self.reply_used(key, seen):
            return False
        with self._connect() as conn:
            insert = "INSERT OR IGNORE INTO expired_approval_uses VALUES (?, ?, ?)"
            if conn.execute(insert, (key, f"{turn}:seen", time.time())).rowcount == 1:
                conn.execute(insert, (key, seen, time.time()))
                return False
            return (
                conn.execute(
                    "SELECT 1 FROM expired_approval_uses WHERE scope_key = ? AND reply_hash = ?",
                    (key, seen),
                ).fetchone()
                is None
            )

    def remember_reply(self, key: str, reply_hash: str) -> None:
        """A rejected late reply cannot approve the replacement hold."""
        with self._connect() as conn:
            conn.execute(
                "INSERT OR IGNORE INTO expired_approval_uses VALUES (?, ?, ?)",
                (key, reply_hash, time.time()),
            )

    def claim_reply(self, key: str, reply_hash: str) -> bool:
        """Record ``reply_hash`` as used. False when another request already did."""
        with self._connect() as conn:
            return (
                conn.execute(
                    "INSERT OR IGNORE INTO expired_approval_uses VALUES (?, ?, ?)",
                    (key, reply_hash, time.time()),
                ).rowcount
                == 1
            )

    def consume_held(self, key: str, reply_hash: str, pending_id: str) -> bool:
        """Consume a live hold and record ``reply_hash`` as used, together.

        Both writes share one transaction, so a failure (such as a transient
        lock) leaves neither: a retry can still use the approval. False when
        the hold is no longer pending. Raises :class:`ReplyClaimLost` (after
        rolling back) when another request already used ``reply_hash``.
        """
        with self._connect() as conn:
            changed = conn.execute(
                "UPDATE pending_requests SET status='consumed' "
                "WHERE pending_id = ? AND status = 'pending'",
                (pending_id,),
            ).rowcount
            if changed != 1:
                return False
            if (
                conn.execute(
                    "INSERT OR IGNORE INTO expired_approval_uses VALUES (?, ?, ?)",
                    (key, reply_hash, time.time()),
                ).rowcount
                != 1
            ):
                raise ReplyClaimLost(reply_hash)
            return True

    def consume_expired(self, key: str, pending_id: str, reply_hash: str) -> bool:
        """Consume an expired hold and its approval together, once across processes."""
        with self._connect() as conn:
            if conn.execute(
                "SELECT 1 FROM expired_approval_uses WHERE scope_key = ? AND reply_hash = ?",
                (key, reply_hash),
            ).fetchone():
                return False
            changed = conn.execute(
                "UPDATE pending_requests SET status='consumed' WHERE pending_id = ? AND status IN ('pending', 'expired') AND expires_at <= ?",
                (pending_id, time.time()),
            ).rowcount
            if changed != 1:
                return False
            conn.execute(
                "INSERT INTO expired_approval_uses VALUES (?, ?, ?)", (key, reply_hash, time.time())
            )
            return True
