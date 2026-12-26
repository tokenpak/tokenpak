# SPDX-License-Identifier: Apache-2.0
"""Persistent context-percent approvals; other policy bands stay independent."""

from __future__ import annotations

import hashlib
import json
import sqlite3
import time
from pathlib import Path
from typing import Optional

from . import _sqlite
from ._transition import Turn, published_turns
from .contracts import RiskEstimate, TIPDirective
from .pending import HELD_QUESTION, QUESTION_VERSION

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


class UnreadableHistory(Exception):
    """The store has a record of earlier questions that this version cannot read."""


#: Ranges of ``reply_hash`` with records of questions that no release wrote.
_UNREADABLE = (
    ("asked:", "asked;"),
    ("cancelled_turn:", "cancelled_turn;"),
    ("media:", "media;"),
    ("superseded_lead:", "superseded_lead;"),
    ("reply:g", "reply;"),  # A readable one continues with a hexadecimal digest.
)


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
            # The time tells a later grant from the one that a stale cancel saw.
            conn.execute(
                "INSERT OR REPLACE INTO expired_approval_uses VALUES (?, ?, ?)",
                (session_scope_key, f"grant:{key}", now),
            )

    def create(
        self,
        key: str,
        tip: TIPDirective,
        risk: RiskEstimate,
        turn: str = "",
        *,
        session_scope_key: str = "",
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
            self._insert_grant_in_tx(conn, key, tip, risk, turn, session_scope_key, time.time())

    def revoke(self, key: str) -> None:
        with self._connect() as conn:
            conn.execute("DELETE FROM context_approvals WHERE scope_key = ?", (key,))

    def revoke_session(
        self,
        session_scope_key: str,
        key: str = "",
        *,
        session_id: str = "",
        seen_at: float | None = None,
    ) -> None:
        """Revoke persistent grants in ``session_scope_key`` (across all models) plus ``key``.

        Uses both the schema-free ``grant:<scope_key>`` index in
        ``expired_approval_uses`` and any pre-upgrade ``pending_requests`` rows
        belonging to the same principal ``scope_key`` so
        legacy grants created after a hold are also revoked across models.
        A grant made after ``seen_at``, when the cancel arrived, stays.
        """
        with self._connect() as conn:
            self._revoke_in_tx(conn, session_scope_key, key, session_id, seen_at)

    def cancel_hold(
        self,
        pending_id: str,
        session_scope_key: str,
        key: str,
        *,
        session_id: str,
        seen_at: float | None = None,
    ) -> bool:
        """Discard this hold and revoke the grants in one transaction.

        False, with nothing changed, when the hold is not open any more.
        """
        with self._connect() as conn:
            changed = conn.execute(
                "UPDATE pending_requests SET status='discarded' "
                "WHERE pending_id = ? AND status IN ('pending', 'expired')",
                (pending_id,),
            ).rowcount
            if changed != 1:
                return False
            self._revoke_in_tx(conn, session_scope_key, key, session_id, seen_at)
            return True

    @staticmethod
    def _revoke_in_tx(
        conn: sqlite3.Connection,
        session_scope_key: str,
        key: str,
        session_id: str,
        seen_at: float | None,
    ) -> None:
        revoked = {key} if key else set()
        newer: set[str] = set()
        for name, made_at in conn.execute(
            "SELECT reply_hash, used_at FROM expired_approval_uses "
            "WHERE scope_key = ? AND reply_hash LIKE 'grant:%'",
            (session_scope_key,),
        ).fetchall():
            grant = name.removeprefix("grant:")
            (newer if seen_at is not None and made_at > seen_at else revoked).add(grant)
        if session_id and session_scope_key:
            try:
                holds = conn.execute(
                    "SELECT DISTINCT model, raw_request_headers FROM pending_requests "
                    "WHERE session_id = ?",
                    (session_id,),
                ).fetchall()
            except sqlite3.OperationalError:
                holds = []
            for model, raw_headers in holds:
                try:
                    headers = json.loads(raw_headers)
                except (TypeError, ValueError):
                    headers = {}
                if not isinstance(headers, dict):
                    headers = {}
                if scope_key(session_id, "", headers) == session_scope_key:
                    revoked.add(scope_key(session_id, str(model or ""), headers))
        for grant in revoked - newer:
            conn.execute("DELETE FROM context_approvals WHERE scope_key = ?", (grant,))
            conn.execute(
                "DELETE FROM expired_approval_uses WHERE scope_key = ? AND reply_hash = ?",
                (session_scope_key, f"grant:{grant}"),
            )

    def last_question(
        self, session_key: str, key: str, turn: Turn, session_id: str, body: bytes
    ) -> tuple[int, dict[str, bool]]:
        """The last question in front of the newest part of ``turn``, and its holds.

        The result is the number of parts up to its end, and the ids of every hold
        that asked it, each with whether it had the same conversation in front of
        it. Without a question it is ``(0, {})``. Raises :class:`UnreadableHistory`.
        """
        find = "SELECT reply_hash FROM expired_approval_uses WHERE scope_key = ? AND "
        for low, high in _UNREADABLE:
            for scope in (session_key, key):
                if self._rows(
                    find + "reply_hash >= ? AND reply_hash < ? LIMIT 1", scope, low, high
                ):
                    raise UnreadableHistory(low)
        try:
            holds = self._rows(
                "SELECT pending_id, model, raw_request_headers FROM pending_requests "
                "WHERE session_id = ?",
                session_id,
            )
        except sqlite3.OperationalError:
            return 0, {}  # No request was held here yet.
        ends = {name: count for count, name in enumerate(turn.keys[:-1], 1)}
        found: dict[int, dict[str, bool]] = {}
        turns: Optional[list[str]] = None
        for pending_id, model, raw_headers in holds:
            headers = json.loads(raw_headers)
            question = headers.get(HELD_QUESTION, "")
            if scope_key(session_id, "", headers) != session_key:
                continue
            if question:
                version, _, rest = question.partition(":")
                if f"{version}:" != QUESTION_VERSION:
                    raise UnreadableHistory(version)
                name, _, before = rest.partition(":")
                if name in ends:
                    found.setdefault(ends[name], {})[pending_id] = before == turn.before
                continue
            if not ends:
                continue
            # A hold of a release has its question under the scope of its model.
            if turns is None:
                turns = published_turns(body, turn)[:-1]
            rows = self._rows(
                find + "reply_hash >= ? AND reply_hash < ?",
                scope_key(session_id, model, headers),
                f"{pending_id}:",
                f"{pending_id};",
            )
            for row in rows:
                asked = row[0].partition(":")[2]
                if asked in turns:
                    count = len(turns) - turns[::-1].index(asked)
                    found.setdefault(count, {})[pending_id] = True
        count = max(found, default=0)
        return count, found.get(count, {})

    def _rows(self, sql: str, *params: object) -> list[sqlite3.Row]:
        return _sqlite.query(self.path, sql, params, (_ensure_schema,))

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
            if tip is not None and risk is not None:
                self._insert_grant_in_tx(conn, key, tip, risk, grant_turn, session_scope_key, now)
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
            if tip is not None and risk is not None:
                self._insert_grant_in_tx(conn, key, tip, risk, "", session_scope_key, now)
            return True


_DEFAULT_REMEMBER_REPLY = ContextApprovals.remember_reply
