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

    def _insert_grant_in_tx(
        self,
        conn: sqlite3.Connection,
        key: str,
        tip: TIPDirective,
        risk: RiskEstimate,
        turn: str,
        session_scope_key: str,
        now: float,
    ) -> None:
        if tip.allow_scope not in ("15m", "session"):
            return
        expires = now + 900 if tip.allow_scope == "15m" else None
        remaining = (
            None
            if tip.max_cost_usd is None
            else max(0.0, tip.max_cost_usd - risk.projected_cost_usd)
        )
        if (
            turn
            and conn.execute(
                "INSERT OR IGNORE INTO expired_approval_uses VALUES (?, ?, ?)",
                (key, turn, now),
            ).rowcount
            != 1
        ):
            return
        conn.execute(
            "INSERT OR REPLACE INTO context_approvals VALUES (?, ?, ?, ?)",
            (key, expires, tip.max_tokens, remaining),
        )
        if session_scope_key:
            conn.execute(
                "INSERT OR IGNORE INTO expired_approval_uses VALUES (?, ?, ?)",
                (session_scope_key, f"grant:{key}", now),
            )

    def _revoke_session_in_tx(
        self,
        conn: sqlite3.Connection,
        session_scope_key: str,
        key: str = "",
        *,
        session_id: str = "",
    ) -> None:
        keys_to_delete: set[str] = set()
        if key:
            keys_to_delete.add(key)
        if session_scope_key:
            rows = conn.execute(
                "SELECT reply_hash FROM expired_approval_uses "
                "WHERE scope_key = ? AND reply_hash LIKE 'grant:%'",
                (session_scope_key,),
            ).fetchall()
            for row in rows:
                rhash = row[0] if not isinstance(row, sqlite3.Row) else row["reply_hash"]
                if isinstance(rhash, str) and rhash.startswith("grant:"):
                    keys_to_delete.add(rhash[len("grant:") :])
            conn.execute(
                "DELETE FROM expired_approval_uses "
                "WHERE scope_key = ? AND reply_hash LIKE 'grant:%'",
                (session_scope_key,),
            )
        if session_id and session_scope_key:
            try:
                pending_rows = conn.execute(
                    "SELECT DISTINCT model, raw_request_headers FROM pending_requests "
                    "WHERE session_id = ?",
                    (session_id,),
                ).fetchall()
            except sqlite3.OperationalError:
                pending_rows = []
            for prow in pending_rows:
                pmodel = prow[0] if not isinstance(prow, sqlite3.Row) else prow["model"]
                raw_hdrs = (
                    prow[1] if not isinstance(prow, sqlite3.Row) else prow["raw_request_headers"]
                )
                try:
                    parsed_hdrs = json.loads(raw_hdrs) if isinstance(raw_hdrs, str) else {}
                except Exception:
                    parsed_hdrs = {}
                if not isinstance(parsed_hdrs, dict):
                    parsed_hdrs = {}
                if scope_key(session_id, "", parsed_hdrs) == session_scope_key:
                    keys_to_delete.add(scope_key(session_id, str(pmodel or ""), parsed_hdrs))
        for grant_key in keys_to_delete:
            conn.execute("DELETE FROM context_approvals WHERE scope_key = ?", (grant_key,))

    @staticmethod
    def _insert_superseded_lead_in_tx(
        conn: sqlite3.Connection,
        session_scope_key: str,
        superseded_lead: tuple[str, int] | None,
        now: float,
    ) -> None:
        if not session_scope_key or not superseded_lead:
            return
        lead_turn, human_offset = superseded_lead
        if lead_turn and human_offset > 0:
            conn.execute(
                "INSERT OR IGNORE INTO expired_approval_uses VALUES (?, ?, ?)",
                (session_scope_key, f"superseded_lead:{lead_turn}:{human_offset}", now),
            )

    def create(
        self,
        key: str,
        tip: TIPDirective,
        risk: RiskEstimate,
        turn: str = "",
        *,
        session_scope_key: str = "",
        superseded_lead: tuple[str, int] | None = None,
    ) -> None:
        """Save the grant of a directive, once for the ``turn`` that has it.

        Clients send the directive again with each request of its turn. That must not
        start the 15 minutes or the dollar allowance again, or undo a ``cancel``.
        When ``session_scope_key`` is supplied, records a schema-free grant index
        entry under the session/principal scope so ``[TPK: cancel]`` or ``no``
        revokes grants even when a transform switched models.
        """
        if tip.allow_scope not in ("15m", "session"):
            return
        with self._connect() as conn:
            now = time.time()
            self._insert_grant_in_tx(conn, key, tip, risk, turn, session_scope_key, now)
            self._insert_superseded_lead_in_tx(conn, session_scope_key, superseded_lead, now)

    def revoke(self, key: str) -> None:
        with self._connect() as conn:
            conn.execute("DELETE FROM context_approvals WHERE scope_key = ?", (key,))

    def revoke_session(
        self,
        session_scope_key: str,
        key: str = "",
        *,
        session_id: str = "",
    ) -> None:
        """Revoke persistent grants in ``session_scope_key`` (across all models) plus ``key``.

        Uses both the schema-free ``grant:<scope_key>`` index in
        ``expired_approval_uses`` and any pre-upgrade ``pending_requests`` rows
        belonging to the same principal ``scope_key`` so
        legacy grants created after a hold are also revoked across models.
        """
        with self._connect() as conn:
            self._revoke_session_in_tx(conn, session_scope_key, key, session_id=session_id)

    def cancel_hold(
        self,
        session_scope_key: str,
        key: str = "",
        *,
        session_id: str = "",
        pending_id: str = "",
        discard_expired: bool = False,
        revoke: bool = True,
        superseded_lead: tuple[str, int] | None = None,
        remember_turn: str = "",
        answer: tuple[str, str] | None = None,
    ) -> None:
        """Atomically discard ``pending_id``, revoke session grants, and record supersession."""
        with self._connect() as conn:
            now = time.time()
            if pending_id:
                conn.execute(
                    "UPDATE pending_requests SET status='discarded' "
                    "WHERE pending_id = ? AND status IN ('pending', 'expired')",
                    (pending_id,),
                )
            if discard_expired and session_id:
                conn.execute(
                    "UPDATE pending_requests SET status='discarded' WHERE session_id = ? "
                    "AND status IN ('pending', 'expired') AND expires_at <= ? AND pending_id != ?",
                    (session_id, now, pending_id),
                )
            if revoke:
                self._revoke_session_in_tx(conn, session_scope_key, key, session_id=session_id)
            cancel_scope = session_scope_key or key
            if cancel_scope and remember_turn:
                conn.execute(
                    "INSERT OR IGNORE INTO expired_approval_uses VALUES (?, ?, ?)",
                    (cancel_scope, f"cancelled_turn:{remember_turn}", now),
                )
            if session_scope_key and answer:
                conn.executemany(
                    "INSERT OR IGNORE INTO expired_approval_uses VALUES (?, ?, ?)",
                    [(session_scope_key, name, now) for name in answer],
                )
            self._insert_superseded_lead_in_tx(conn, session_scope_key, superseded_lead, now)

    def discard_and_record(
        self,
        pending_id: str = "",
        *,
        session_id: str = "",
        discard_expired: bool = False,
        keep_id: str = "",
        remember_keys: tuple[tuple[str, str], ...] = (),
        session_scope_key: str = "",
        superseded_lead: tuple[str, int] | None = None,
    ) -> None:
        """Atomically discard ``pending_id``/expired holds, remember replies, and record supersession."""
        if not pending_id and not discard_expired and not remember_keys and not superseded_lead:
            return
        with self._connect() as conn:
            now = time.time()
            if pending_id:
                conn.execute(
                    "UPDATE pending_requests SET status='discarded' "
                    "WHERE pending_id = ? AND status IN ('pending', 'expired')",
                    (pending_id,),
                )
            if discard_expired and session_id:
                conn.execute(
                    "UPDATE pending_requests SET status='discarded' WHERE session_id = ? "
                    "AND status IN ('pending', 'expired') AND expires_at <= ? AND pending_id != ?",
                    (session_id, now, keep_id),
                )
            for rkey, rhash in remember_keys:
                if rkey and rhash:
                    conn.execute(
                        "INSERT OR IGNORE INTO expired_approval_uses VALUES (?, ?, ?)",
                        (rkey, rhash, now),
                    )
            self._insert_superseded_lead_in_tx(conn, session_scope_key, superseded_lead, now)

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

    def has_legacy_reply(self, key: str, session_scope_key: str) -> bool:
        """True when ``expired_approval_uses`` has any pre-m2 ``reply:*`` row in scope."""
        scopes = tuple(s for s in dict.fromkeys((key, session_scope_key)) if s)
        if not scopes:
            return False
        placeholders = ",".join("?" for _ in scopes)
        return (
            _sqlite.query_one(
                self.path,
                f"SELECT 1 FROM expired_approval_uses WHERE scope_key IN ({placeholders}) "
                "AND reply_hash LIKE 'reply:%' AND reply_hash NOT LIKE 'reply:m2:%' LIMIT 1",
                scopes,
                (_ensure_schema,),
            )
            is not None
        )

    def turn_cancelled(self, session_scope_key: str, key: str, turn: str) -> bool:
        """Whether ``turn`` cancelled a hold (approval authority void; spending ceilings remain)."""
        if not turn:
            return False
        cancel_scope = session_scope_key or key
        if not cancel_scope:
            return False
        return self.reply_used(cancel_scope, f"cancelled_turn:{turn}")

    def text_added_readonly(self, key: str, turn: str, whole: str) -> bool:
        """Read-only check: True iff ``turn`` was already recorded with different full text.

        Used in Phase 1 (inbound control resolution) so requests continuing to
        Phase 2 (Reroute / transforms / DLP) perform zero guard row mutations
        before Phase 3 ``admit_final``.
        """
        if self.reply_used(key, f"{turn}:{whole}"):
            return False
        return self.reply_used(key, f"{turn}:seen")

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

    def mark_superseded_lead(self, session_scope_key: str, lead_turn: str, reply_at: int) -> None:
        """Record that block 0's directive in ``lead_turn`` was superseded at ``reply_at``."""
        if not session_scope_key or not lead_turn or reply_at <= 0:
            return
        with self._connect() as conn:
            conn.execute(
                "INSERT OR IGNORE INTO expired_approval_uses VALUES (?, ?, ?)",
                (session_scope_key, f"superseded_lead:{lead_turn}:{reply_at}", time.time()),
            )

    def superseded_lead_entries(self, session_scope_key: str) -> frozenset[str]:
        """Return all recorded ``superseded_lead:*`` keys for ``session_scope_key`` (read-only)."""
        if not session_scope_key:
            return frozenset()
        rows = _sqlite.query(
            self.path,
            "SELECT reply_hash FROM expired_approval_uses "
            "WHERE scope_key = ? AND reply_hash LIKE 'superseded_lead:%'",
            (session_scope_key,),
            (_ensure_schema,),
        )
        return frozenset(
            val
            for row in rows
            if isinstance(
                (val := row[0] if not isinstance(row, sqlite3.Row) else row["reply_hash"]), str
            )
        )

    def superseded_reply_offsets(self, session_scope_key: str, lead_turn: str) -> tuple[int, ...]:
        """Return all recorded positive ``reply_at`` offsets for ``lead_turn``, largest first."""
        if not session_scope_key or not lead_turn:
            return ()
        prefix = f"superseded_lead:{lead_turn}:"
        rows = _sqlite.query(
            self.path,
            "SELECT reply_hash FROM expired_approval_uses "
            "WHERE scope_key = ? AND reply_hash LIKE ?",
            (session_scope_key, f"{prefix}%"),
            (_ensure_schema,),
        )
        offsets: set[int] = set()
        for row in rows:
            raw = row[0] if not isinstance(row, sqlite3.Row) else row["reply_hash"]
            if isinstance(raw, str) and raw.startswith(prefix):
                try:
                    value = int(raw[len(prefix) :])
                    if value > 0:
                        offsets.add(value)
                except ValueError:
                    continue
        return tuple(sorted(offsets, reverse=True))

    def superseded_reply_at(self, session_scope_key: str, lead_turn: str) -> int:
        """Return the largest recorded ``reply_at`` (> 0) if block 0 in ``lead_turn`` was superseded."""
        offsets = self.superseded_reply_offsets(session_scope_key, lead_turn)
        return offsets[0] if offsets else 0

    @staticmethod
    def _answered_another(conn: sqlite3.Connection, key: str, answer: tuple[str, str]) -> bool:
        found = conn.execute(
            "SELECT reply_hash FROM expired_approval_uses "
            "WHERE scope_key = ? AND reply_hash IN (?, ?)",
            (key, *answer),
        ).fetchall()
        return [row[0] for row in found] == [answer[0]]

    def answered_another(self, key: str, answer: tuple[str, str]) -> bool:
        """True when this reply released a hold before, and that hold had another question.

        ``answer`` has the key of the reply and the key of the reply with the
        question. A client that forgets a failed exchange sends the same question
        and the same reply again, and then the reply counts.
        """
        with self._connect() as conn:
            return self._answered_another(conn, key, answer)

    def _record_answer(self, conn: sqlite3.Connection, key: str, answer: tuple[str, str]) -> None:
        if self._answered_another(conn, key, answer):
            raise ReplyClaimLost(answer[0])
        conn.executemany(
            "INSERT OR IGNORE INTO expired_approval_uses VALUES (?, ?, ?)",
            [(key, name, time.time()) for name in answer],
        )

    def claim_reply(
        self,
        key: str,
        reply_hash: str,
        *,
        session_scope_key: str = "",
        superseded_lead: tuple[str, int] | None = None,
    ) -> bool:
        """Record ``reply_hash`` as used. False when another request already did."""
        with self._connect() as conn:
            now = time.time()
            claimed = (
                conn.execute(
                    "INSERT OR IGNORE INTO expired_approval_uses VALUES (?, ?, ?)",
                    (key, reply_hash, now),
                ).rowcount
                == 1
            )
            if claimed:
                self._insert_superseded_lead_in_tx(conn, session_scope_key, superseded_lead, now)
            return claimed

    def consume_held(
        self,
        key: str,
        reply_hash: str,
        pending_id: str,
        *,
        tip: TIPDirective | None = None,
        risk: RiskEstimate | None = None,
        grant_turn: str = "",
        session_scope_key: str = "",
        answer: tuple[str, str] | None = None,
        superseded_lead: tuple[str, int] | None = None,
    ) -> bool:
        """Consume a live (unexpired) hold, claim ``reply_hash``, and optionally save a grant atomically.

        All writes share one ``BEGIN IMMEDIATE`` transaction, so a failure (such as
        a transient lock) rolls everything back: a retry still sees the pending
        hold and can complete cleanly without losing the hold. Returns ``False``
        when the hold is no longer pending or has expired (``expires_at <= now``).
        Raises :class:`ReplyClaimLost` (after rolling back) when another request
        already used ``reply_hash``.
        """
        with self._connect() as conn:
            now = time.time()
            changed = conn.execute(
                "UPDATE pending_requests SET status='consumed' "
                "WHERE pending_id = ? AND status = 'pending' AND expires_at > ? "
                "AND held_route != ''",
                (pending_id, now),
            ).rowcount
            if changed != 1:
                return False
            if (
                reply_hash
                and conn.execute(
                    "INSERT OR IGNORE INTO expired_approval_uses VALUES (?, ?, ?)",
                    (key, reply_hash, now),
                ).rowcount
                != 1
            ):
                raise ReplyClaimLost(reply_hash)
            if answer:
                self._record_answer(conn, key, answer)
                if session_scope_key and session_scope_key != key:
                    self._record_answer(conn, session_scope_key, answer)
            if tip is not None and risk is not None:
                self._insert_grant_in_tx(conn, key, tip, risk, grant_turn, session_scope_key, now)
            self._insert_superseded_lead_in_tx(conn, session_scope_key, superseded_lead, now)
        return True

    def consume_expired(
        self,
        key: str,
        pending_id: str,
        reply_hash: str,
        *,
        extra_reply_hash: str = "",
        tip: TIPDirective | None = None,
        risk: RiskEstimate | None = None,
        session_scope_key: str = "",
        answer: tuple[str, str] | None = None,
        superseded_lead: tuple[str, int] | None = None,
    ) -> bool:
        """Consume an expired hold, its approval(s), and optional persistent grant atomically."""
        with self._connect() as conn:
            now = time.time()
            if conn.execute(
                "SELECT 1 FROM expired_approval_uses WHERE scope_key = ? AND reply_hash = ?",
                (key, reply_hash),
            ).fetchone():
                return False
            if (
                extra_reply_hash
                and extra_reply_hash != reply_hash
                and conn.execute(
                    "SELECT 1 FROM expired_approval_uses WHERE scope_key = ? AND reply_hash = ?",
                    (key, extra_reply_hash),
                ).fetchone()
            ):
                raise ReplyClaimLost(extra_reply_hash)
            changed = conn.execute(
                "UPDATE pending_requests SET status='consumed' WHERE pending_id = ? AND status IN ('pending', 'expired') AND expires_at <= ?",
                (pending_id, now),
            ).rowcount
            if changed != 1:
                return False
            conn.execute(
                "INSERT INTO expired_approval_uses VALUES (?, ?, ?)", (key, reply_hash, now)
            )
            if extra_reply_hash and extra_reply_hash != reply_hash:
                conn.execute(
                    "INSERT INTO expired_approval_uses VALUES (?, ?, ?)",
                    (key, extra_reply_hash, now),
                )
            if answer:
                self._record_answer(conn, key, answer)
                if session_scope_key and session_scope_key != key:
                    self._record_answer(conn, session_scope_key, answer)
            if tip is not None and risk is not None:
                self._insert_grant_in_tx(conn, key, tip, risk, "", session_scope_key, now)
            self._insert_superseded_lead_in_tx(conn, session_scope_key, superseded_lead, now)
            return True


_DEFAULT_REMEMBER_REPLY = ContextApprovals.remember_reply
