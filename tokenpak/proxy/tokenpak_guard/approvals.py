# SPDX-License-Identifier: Apache-2.0
"""Persistent context-percent approvals; other policy bands stay independent."""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import time
from collections.abc import Mapping
from pathlib import Path
from typing import Optional

from . import _sqlite
from ._transition import Turn, limits_of, published_turns, with_limits
from .contracts import PendingRequest, RiskEstimate, TIPDirective, _micros, _usd
from .pending import HELD_ROUTE, _asked, _close_hold, _forget

__all__: list[str] = []

#: What of a directive restricts a later approval.
_LIMITS = ("max_cost_usd", "max_tokens", "unread_max", "estimate_only")
_LIMIT_ROWS = "SELECT reply_hash FROM expired_approval_uses WHERE scope_key = ?"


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


def _named_scope(held_route: str) -> str | None:
    """The mark of the named route in *held_route*, ``""`` without one, None if damaged."""
    from tokenpak.proxy._named_routes import scope

    if not held_route:
        return ""
    try:
        stored = json.loads(held_route)
    except (ValueError, RecursionError):
        return None
    if not isinstance(stored, list) or not all(isinstance(url, str) for url in stored[:2]):
        return None
    if len(stored) > 2 and isinstance(
        stored[2], dict
    ):  # The two addresses and the credentials of a whole route.
        return scope(stored[0], stored[1])
    # Only the mark stays with an expired hold.
    return stored[0] if len(stored) == 1 and stored[0] and scope(stored[0]) == stored[0] else None


def _on_held_route(held_route: str) -> bool:
    """Whether this request goes through the named route of a hold, or both through none."""
    held_for = _named_scope(held_route)
    return held_for is not None and held_for == _named_scope(HELD_ROUTE.get())


def _grant_key(key: str) -> str:
    """*key* for a saved approval: one of a named endpoint counts only there.

    Holds, used replies and used directives keep *key*, so another URL never
    hides a decision that is open or an approval that is spent.
    """
    name = _named_scope(HELD_ROUTE.get())
    return key if name == "" else hashlib.sha256(json.dumps([key, name]).encode()).hexdigest()


#: Codex sends the session of the lead in ``session-id``, also for a sub-agent, and the
#: thread of the agent that asks in ``thread-id``. A hold keeps it with its other headers.
#: ``Turn.conversation`` is something else: the ``conversation`` field in the body.
THREAD_HEADER = "thread-id"
#: The keys of a reply and of that reply with its question: for its thread, and without one.
_Answer = tuple[tuple[str, str], tuple[str, str]]
_THREAD_RE = re.compile(r"[!-+\--~]{1,256}")  # Printable, without space or comma.


def thread_of(headers: Mapping[str, object]) -> Optional[str]:
    """The thread that these headers name, "" without one, None for a malformed one."""
    found = {value for name, value in headers.items() if name.lower() == THREAD_HEADER}
    if not found:
        return ""
    value = found.pop()
    if found or not isinstance(value, str) or not _THREAD_RE.fullmatch(value):
        return None
    return value


def same_thread(held: Mapping[str, object], request: Mapping[str, object]) -> bool:
    """Whether a request can answer, or replace, a hold that was stored with ``held``.

    Both name the same thread, or both name none. A malformed id owns nothing.
    """
    owner, asking = thread_of(held), thread_of(request)
    return owner is not None and owner == asking


def _in_thread(held: Mapping[str, object], reply: str) -> str:
    """The identity of a bare answer to a hold. The same words of two threads differ."""
    thread = thread_of(held)
    return hashlib.sha256(f"{thread}:{reply}".encode()).hexdigest() if thread else reply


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


_PRINCIPAL_HEADERS = frozenset({"x-tokenpak-fleet", "x-tokenpak-agent"})


def _parse_strict_headers(raw_hdrs: object) -> dict[str, object] | None:
    """Strictly parse persisted ``raw_request_headers`` JSON.

    Returns ``None`` on empty/whitespace strings, malformed JSON, non-dict JSON,
    non-string keys, or non-string headers that name the principal
    (``x-tokenpak-fleet`` / ``x-tokenpak-agent``) or the thread. Valid holds
    with no headers are stored as ``'{}'``.
    """
    if not isinstance(raw_hdrs, str) or not raw_hdrs.strip():
        return None
    try:
        parsed = json.loads(raw_hdrs)
    except (ValueError, TypeError, RecursionError):
        return None
    if not isinstance(parsed, dict):
        return None
    for k, v in parsed.items():
        if not isinstance(k, str):
            return None
        if k.lower() in (*_PRINCIPAL_HEADERS, THREAD_HEADER) and not isinstance(v, str):
            return None
    return parsed


def _revoke_session_in_tx(
    conn: sqlite3.Connection,
    session_scope_key: str,
    key: str = "",
    *,
    session_id: str = "",
    cancelled_pending_id: str = "",
    seen_at: float | None = None,
) -> int:
    """Revoke persistent grants in ``session_scope_key`` (across all models) plus ``key``
    inside an existing SQLite write transaction.

    Returns the count of other ``pending_requests`` rows for ``session_id`` whose
    ``raw_request_headers`` were corrupted/empty (and therefore could not have their
    principal safely derived). When ``cancelled_pending_id`` is given and no rows had
    corrupted headers, atomically records the ``revoked:v1`` completion marker.
    A grant made after ``seen_at``, when the cancel arrived, stays.
    """
    keys_to_delete: set[str] = set()
    newer: set[str] = set()
    corrupted_rows = 0
    if key:
        keys_to_delete.add(key)
    if session_scope_key:
        for name, made_at in conn.execute(
            "SELECT reply_hash, used_at FROM expired_approval_uses "
            "WHERE scope_key = ? AND reply_hash LIKE 'grant:%'",
            (session_scope_key,),
        ).fetchall():
            made_later = seen_at is not None and made_at > seen_at
            (newer if made_later else keys_to_delete).add(name.removeprefix("grant:"))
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
            raw_hdrs = prow[1] if not isinstance(prow, sqlite3.Row) else prow["raw_request_headers"]
            parsed_hdrs = _parse_strict_headers(raw_hdrs)
            if parsed_hdrs is None:
                corrupted_rows += 1
                continue
            if scope_key(session_id, "", parsed_hdrs) == session_scope_key:  # type: ignore[arg-type]
                keys_to_delete.add(scope_key(session_id, str(pmodel or ""), parsed_hdrs))  # type: ignore[arg-type]
    for grant_key in keys_to_delete - newer:
        conn.execute("DELETE FROM context_approvals WHERE scope_key = ?", (grant_key,))
        conn.execute(
            "DELETE FROM expired_approval_uses WHERE scope_key = ? AND reply_hash = ?",
            (session_scope_key, f"grant:{grant_key}"),
        )
    if cancelled_pending_id and corrupted_rows == 0:
        conn.execute(
            "INSERT OR IGNORE INTO expired_approval_uses VALUES (?, ?, ?)",
            (f"cancel:{cancelled_pending_id}", "revoked:v1", time.time()),
        )
    return corrupted_rows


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
                (_grant_key(key), time.time()),
                (_ensure_schema,),
            )
            is not None
        )

    def _active_from(self, turn: str, key: str, session_key: str) -> bool:
        """Whether ``turn`` opened the active grant of ``key``. Both rows have the same time."""
        return self.active(key) and bool(
            self._rows(
                "SELECT 1 FROM expired_approval_uses AS used JOIN expired_approval_uses AS opened "
                "ON opened.used_at = used.used_at WHERE used.scope_key = ? AND used.reply_hash = ? "
                "AND opened.scope_key = ? AND opened.reply_hash = ?",
                key,
                turn,
                session_key,
                f"grant:{_grant_key(key)}",
            )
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
            else _usd(max(0, _micros(tip.max_cost_usd) - _micros(risk.projected_cost_usd)))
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
        grant = _grant_key(key)
        conn.execute(
            "INSERT OR REPLACE INTO context_approvals VALUES (?, ?, ?, ?)",
            (grant, expires, tip.max_tokens, remaining),
        )
        if session_scope_key:
            # The time tells a later grant from the one that a stale cancel saw.
            conn.execute(
                "INSERT OR REPLACE INTO expired_approval_uses VALUES (?, ?, ?)",
                (session_scope_key, f"grant:{grant}", now),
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
        key = _grant_key(key)
        with self._connect() as conn:
            conn.execute("DELETE FROM context_approvals WHERE scope_key = ?", (key,))

    def revoke_session(
        self,
        session_scope_key: str,
        key: str = "",
        *,
        session_id: str = "",
        cancelled_pending_id: str = "",
        conn: sqlite3.Connection | None = None,
        seen_at: float | None = None,
    ) -> int:
        """Revoke persistent grants in ``session_scope_key`` (across all models) plus ``key``.

        Uses both the schema-free ``grant:<scope_key>`` index in
        ``expired_approval_uses`` and any pre-upgrade ``pending_requests`` rows
        belonging to the same principal ``scope_key`` so
        legacy grants created after a hold are also revoked across models.
        A grant made after ``seen_at``, when the cancel arrived, stays.
        """
        if conn is not None:
            return _revoke_session_in_tx(
                conn,
                session_scope_key,
                key,
                session_id=session_id,
                cancelled_pending_id=cancelled_pending_id,
                seen_at=seen_at,
            )
        with self._connect() as tx_conn:
            return _revoke_session_in_tx(
                tx_conn,
                session_scope_key,
                key,
                session_id=session_id,
                cancelled_pending_id=cancelled_pending_id,
                seen_at=seen_at,
            )

    def last_question(
        self,
        session_key: str,
        key: str,
        turn: Turn,
        session_id: str,
        body: bytes,
        request: Optional[dict[str, str]] = None,
    ) -> tuple[int, dict[str, bool]]:
        """The last question in front of the newest part of ``turn``, and its holds.

        The result is the number of parts up to its end, and the ids of every hold
        that asked it, each with whether it had the same conversation in front of
        it. Without a question it is ``(0, {})``. Raises :class:`UnreadableHistory`.
        With the headers of the ``request`` only holds of its thread count.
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
                "SELECT pending_id, model, raw_request_headers, expired_question, status "
                "FROM pending_requests WHERE session_id = ?",
                session_id,
            )
        except sqlite3.OperationalError:
            return 0, {}  # No request was held here yet.
        ends = {name: count for count, name in enumerate(turn.keys[:-1], 1)}
        found: dict[int, dict[str, bool]] = {}
        turns: Optional[list[str]] = None
        for pending_id, model, raw_headers, record, status in holds:
            headers = _parse_strict_headers(raw_headers)
            if headers is None:
                if ends:  # Its question can be one of these, and its owner is unknown.
                    raise UnreadableHistory(pending_id)
                continue
            if scope_key(session_id, "", headers) != session_key:  # type: ignore[arg-type]
                continue
            if request is not None and not same_thread(headers, request):
                continue
            try:
                question = _asked(record, status)
            except ValueError:
                raise UnreadableHistory(pending_id) from None
            if question:
                _, name, before = question.split(":")[:3]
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
                scope_key(session_id, model, headers),  # type: ignore[arg-type]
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

    def limit_hold(self, pending_id: str, limits: TIPDirective) -> str:
        """Keep the limits and the estimate that the user typed since the question of a hold.

        They restrict its approval. Without this row a later "yes" could send too much, so an
        error here refuses the request. Returns the row, see ``limit_rows``.
        """
        row = json.dumps({name: getattr(limits, name) for name in _LIMITS})
        self.remember_reply(f"limit:{pending_id}", row)
        return row

    def limit_rows(self, hold: PendingRequest) -> frozenset[str]:
        """The limits and estimates of the requests that left ``hold`` open, as stored.

        ``consume_held`` and ``consume_expired`` get the rows that the decision used, because
        another request can add one between the decision and the send.
        """
        return frozenset(row[0] for row in self._rows(_LIMIT_ROWS, f"limit:{hold.pending_id}"))

    def limits_of_hold(
        self, hold: PendingRequest, rows: Optional[frozenset[str]] = None
    ) -> Optional[TIPDirective]:
        """The lowest limits, and an estimate, of the requests that left ``hold`` open."""
        found: Optional[TIPDirective] = None
        for row in self.limit_rows(hold) if rows is None else rows:
            one = TIPDirective(**json.loads(row))
            found = with_limits(found, limits_of(one, estimate=True))
        return found

    @staticmethod
    def _limited(conn: sqlite3.Connection, pending_id: str, known: frozenset[str]) -> bool:
        """Whether a limit or an estimate came that the decision about the hold did not use."""
        rows = conn.execute(_LIMIT_ROWS, (f"limit:{pending_id}",))
        return any(row[0] not in known for row in rows)

    def redeem(self, key: str, risk: RiskEstimate, keep: bool = False) -> bool:
        """Use the grant for a request. One above its ``max`` ends it, except with ``keep``."""
        key = _grant_key(key)
        with self._connect() as conn:
            row = conn.execute(
                "SELECT expires_at, max_tokens, remaining_cost FROM context_approvals WHERE scope_key = ?",
                (key,),
            ).fetchone()
            if row is None:
                return False
            expires, tokens, remaining = row
            cost = _micros(risk.projected_cost_usd)
            left = None if remaining is None else _micros(remaining)
            if (
                (expires is not None and time.time() >= expires)
                or (
                    tokens is not None
                    and risk.projected_input_tokens + risk.projected_output_tokens > tokens
                )
                or (left is not None and cost > left)
            ):
                if not keep:
                    conn.execute("DELETE FROM context_approvals WHERE scope_key = ?", (key,))
                return False
            if left is not None:
                conn.execute(
                    "UPDATE context_approvals SET remaining_cost = ? WHERE scope_key = ?",
                    (_usd(max(0, left - cost)), key),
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

    def replies_used(self, key: str, names: set[str]) -> set[str]:
        """The ones of these replies that were used before. See ``_record_answer`` for the time."""
        marks = ", ".join("?" * len(names))
        sql = (
            "SELECT reply_hash FROM expired_approval_uses "  # nosec B608 - only placeholders
            f"WHERE scope_key = ? AND reply_hash IN ({marks}) AND used_at > 0"
        )
        return {row[0] for row in self._rows(sql, key, *names)}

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

    def remember_reply(self, key: str, reply_hash: str, answer: _Answer | None = None) -> None:
        """A rejected late reply cannot approve the replacement hold."""
        with self._connect() as conn:
            conn.execute(
                "INSERT OR IGNORE INTO expired_approval_uses VALUES (?, ?, ?)",
                (key, reply_hash, time.time()),
            )
            if answer:
                self._record_answer(conn, key, answer, late=True)

    @staticmethod
    def _answered_another(conn: sqlite3.Connection, key: str, answer: tuple[str, str]) -> bool:
        found = conn.execute(
            "SELECT reply_hash FROM expired_approval_uses "
            "WHERE scope_key = ? AND reply_hash IN (?, ?) AND used_at > 0",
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

    def _record_answer(
        self, conn: sqlite3.Connection, key: str, answer: _Answer, late: bool = False
    ) -> None:
        """Record the answer of a thread, and at the time 0 as an earlier version reads it.

        That version knows no thread and reads no time, so after a rollback the reply
        stays used. This version skips the time 0, so the threads stay apart.

        With ``late``, for an expired hold, the caller also stores the fingerprint of the
        request. That one stops the same reply behind the same question too, and the mark
        tells the next answer not to offer it.
        """
        own, plain = answer
        if self._answered_another(conn, key, own):
            raise ReplyClaimLost(own[0])
        marks = (f"{own[0]}:late",) if late else ()
        conn.executemany(
            "INSERT INTO expired_approval_uses VALUES (?, ?, ?) "
            "ON CONFLICT(scope_key, reply_hash) "
            "DO UPDATE SET used_at = max(used_at, excluded.used_at)",
            [(key, name, 0) for name in plain]
            + [(key, name, time.time()) for name in (*own, *marks)],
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
        answer: _Answer | None = None,
        limits: frozenset[str] = frozenset(),
    ) -> bool:
        """Consume a live (unexpired) hold, claim ``reply_hash``, and optionally save a grant atomically.

        All writes share one ``BEGIN IMMEDIATE`` transaction, so a failure (such as
        a transient lock) rolls everything back: a retry still sees the pending
        hold and can complete cleanly without losing the hold. Returns ``False``
        when the hold is no longer pending or has expired (``expires_at <= now``), or when it
        has a limit that is not in ``limits``, the ``limit_rows`` that the decision used.
        Raises :class:`ReplyClaimLost` (after rolling back) when another request
        already used ``reply_hash``.
        """
        from .pending import HoldDataError, _is_finite_ts, _row_to_pending, _transfer_recorded

        with _sqlite._purge_after(self.path), self._connect() as conn:
            if _transfer_recorded(conn, pending_id) or self._limited(conn, pending_id, limits):
                return False
            row = conn.execute(
                "SELECT * FROM pending_requests WHERE pending_id = ?",
                (pending_id,),
            ).fetchone()
            if row is None or row["status"] != "pending" or not row["held_route"]:
                return False
            if not _is_finite_ts(row["expires_at"]) or float(row["expires_at"]) <= time.time():
                return False
            try:
                _row_to_pending(row)
            except HoldDataError:
                return False
            now = time.time()
            if float(row["expires_at"]) <= now:
                return False
            changed = conn.execute(
                "UPDATE pending_requests SET status='consumed' "
                "WHERE pending_id = ? AND status = 'pending' "
                "AND typeof(expires_at) IN ('integer', 'real') AND expires_at > ? "
                "AND held_route != ''",
                (pending_id, now),
            ).rowcount
            if changed != 1:
                return False
            _forget(conn, pending_id)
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
        answer: _Answer | None = None,
        limits: frozenset[str] = frozenset(),
    ) -> bool:
        """Consume an expired hold, its approval(s), and optional persistent grant atomically.

        ``limits`` has the same meaning as in ``consume_held``.
        """
        from .pending import HoldDataError, _is_finite_ts, _row_to_pending, _transfer_recorded

        with _sqlite._purge_after(self.path), self._connect() as conn:
            if _transfer_recorded(conn, pending_id) or self._limited(conn, pending_id, limits):
                return False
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
            row = conn.execute(
                "SELECT * FROM pending_requests WHERE pending_id = ?",
                (pending_id,),
            ).fetchone()
            if row is None or row["status"] not in ("pending", "expired"):
                return False
            if not _is_finite_ts(row["expires_at"]) or float(row["expires_at"]) > time.time():
                return False
            try:
                decoded = _row_to_pending(row)
            except HoldDataError:
                return False
            if decoded.status not in ("pending", "expired"):
                return False  # A damaged question digest cannot authorize a reply.
            # The client sends an expired request again itself, so no route check
            # of a replay runs. Its approval still counts for one named route only.
            if not _on_held_route(decoded.held_route):
                return False
            now = time.time()
            if not _close_hold(conn, pending_id, "consumed", expired_by=now):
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
                self._record_answer(conn, key, answer, late=True)
            if tip is not None and risk is not None:
                self._insert_grant_in_tx(conn, key, tip, risk, "", session_scope_key, now)
            return True


_DEFAULT_REMEMBER_REPLY = ContextApprovals.remember_reply
