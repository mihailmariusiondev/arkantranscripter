"""Durable update and operation store for ArkanTranscripter.

Retention: finished updates and replies (payloads and transcripts) stay 30 days for debugging,
then are deleted at startup; `secure_delete` keeps the deleted text out of the free pages.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
import json
import os
from pathlib import Path
import threading
from typing import TYPE_CHECKING, Any, Never

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping
    from contextlib import AbstractContextManager
    import sqlite3

from .support import STATE_DB_ENV, secure_state_path, sqlite_connection, state_db_path

_TERMINAL_STATES = frozenset({"terminal_no_output", "completed", "failed"})
_SCHEMA_VERSION = 2

_SCHEMA = """
CREATE TABLE inbound_updates (
    update_id INTEGER PRIMARY KEY,
    payload_json TEXT NOT NULL CHECK(json_valid(payload_json)),
    received_at TEXT NOT NULL
);
CREATE TABLE operations (
    id INTEGER PRIMARY KEY,
    update_id INTEGER NOT NULL UNIQUE REFERENCES inbound_updates(update_id) ON DELETE CASCADE,
    message_id INTEGER,
    state TEXT NOT NULL CHECK(state IN (
        'received','processing','output_ready','delivering',
        'terminal_no_output','completed','failed'
    )),
    lease_owner TEXT,
    lease_expires_at TEXT,
    lease_generation INTEGER NOT NULL DEFAULT 0,
    output_payload TEXT CHECK(output_payload IS NULL OR json_valid(output_payload)),
    next_chunk INTEGER NOT NULL DEFAULT 0 CHECK(next_chunk>=0),
    error_code TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    completed_at TEXT
);
CREATE INDEX idx_operations_state_lease ON operations(state, lease_expires_at);
PRAGMA user_version=1;
"""


def _utc_now() -> datetime:
    return datetime.now(tz=UTC)


def _timestamp(value: datetime | None = None) -> str:
    return (value or _utc_now()).isoformat()


@dataclass(frozen=True, slots=True)
class OperationClaim:
    """One fenced right to mutate an operation."""

    id: int
    update_id: int
    state: str
    lease_owner: str
    lease_generation: int
    payload_json: str
    output_payload: str | None
    next_chunk: int


class LostLeaseError(RuntimeError):
    """The operation lease expired or was superseded by another worker."""


class SchemaError(RuntimeError):
    """The database is not the supported Arkan schema."""


def _fail_lease(message: str) -> Never:
    raise LostLeaseError(message)


class Database:
    """SQLite owner for the Arkan schema and its fenced operation journal."""

    def __init__(self, db_path: str | Path | None = None) -> None:
        managed_location = db_path is None and not os.environ.get(STATE_DB_ENV)
        resolved = (Path(db_path) if db_path is not None else state_db_path()).resolve()
        if managed_location:
            secure_state_path(resolved)
        else:
            resolved.parent.mkdir(parents=True, exist_ok=True)
        self.db_path = resolved
        self._claiming_blocked = False
        self._operation_locks = tuple(threading.Lock() for _ in range(64))
        self._migrate()
        if managed_location:
            secure_state_path(resolved)

    def _connect(self, *, readonly: bool = False) -> AbstractContextManager[sqlite3.Connection]:
        return sqlite_connection(self.db_path, readonly=readonly)

    def _migrate(self) -> None:
        """Create a fresh file, or upgrade the live v1 file to v2; anything else is refused."""
        with self._connect() as conn:
            version = int(conn.execute("PRAGMA user_version").fetchone()[0])
            if version == 0:
                conn.executescript(_SCHEMA)
                version = 1
            if version == 1:
                # v2: auto_vacuum only takes effect through a VACUUM, so reclaim the free pages now.
                conn.execute("DROP TABLE IF EXISTS _migrations")
                conn.execute("DROP TABLE IF EXISTS group_settings")
                conn.execute("PRAGMA auto_vacuum=INCREMENTAL")
                conn.execute("VACUUM")
                conn.execute(f"PRAGMA user_version={_SCHEMA_VERSION}")  # nosemgrep: formatted-sql-query, sqlalchemy-execute-raw-query -- PRAGMA cannot be parameterized; the value is an integer constant
            elif version != _SCHEMA_VERSION:
                message = f"unsupported Arkan schema version: {version}"
                raise SchemaError(message)

    def load_update_payload(self, claim: OperationClaim) -> dict[str, Any]:
        payload = json.loads(claim.payload_json)
        if not isinstance(payload, dict) or payload.get("update_id") != claim.update_id:
            message = f"invalid payload for operation {claim.id}"
            raise SchemaError(message)
        return payload

    def _operation_lock(self, operation_id: int) -> threading.Lock:
        return self._operation_locks[operation_id % len(self._operation_locks)]

    def persist_updates(self, updates: Iterable[Mapping[str, Any]]) -> int | None:
        """Persist every update and operation atomically, returning Telegram's next offset."""
        rows: list[tuple[int, str]] = []
        for update in updates:
            update_id = update.get("update_id")
            if not isinstance(update_id, int):
                message = "each update must have an integer update_id"
                raise TypeError(message)
            rows.append((update_id, json.dumps(update, ensure_ascii=False, separators=(",", ":"))))
        if not rows:
            return None
        now = _timestamp()
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                for update_id, payload in rows:
                    conn.execute(
                        "INSERT OR IGNORE INTO inbound_updates(update_id,payload_json,received_at) "
                        "VALUES (?,?,?)",
                        (update_id, payload, now),
                    )
                    conn.execute(
                        "INSERT OR IGNORE INTO operations(update_id,state,created_at,updated_at) "
                        "VALUES (?,'received',?,?)",
                        (update_id, now, now),
                    )
                conn.commit()
            except BaseException:
                conn.rollback()
                raise
        return max(update_id for update_id, _payload in rows) + 1

    def next_offset(self) -> int | None:
        with self._connect(readonly=True) as conn:
            value = conn.execute("SELECT MAX(update_id) FROM inbound_updates").fetchone()[0]
        return None if value is None else int(value) + 1

    @staticmethod
    def _claim_from_row(row: sqlite3.Row) -> OperationClaim:
        return OperationClaim(
            id=int(row["id"]),
            update_id=int(row["update_id"]),
            state=str(row["state"]),
            lease_owner=str(row["lease_owner"]),
            lease_generation=int(row["lease_generation"]),
            payload_json=str(row["payload_json"]),
            output_payload=row["output_payload"],
            next_chunk=int(row["next_chunk"]),
        )

    def claim_operation(
        self,
        owner: str,
        *,
        delivery: bool = False,
        ttl_seconds: int = 300,
    ) -> OperationClaim | None:
        """Claim the oldest update to process, or with `delivery` the oldest reply to send."""
        if self._claiming_blocked:
            return None
        now_dt = _utc_now()
        now = _timestamp(now_dt)
        expiry = _timestamp(now_dt + timedelta(seconds=ttl_seconds))
        states = ("output_ready", "delivering") if delivery else ("received", "processing")
        target_state = "delivering" if delivery else "processing"
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT id,state,lease_generation FROM operations WHERE state IN (?,?) "
                "AND (lease_owner IS NULL OR lease_expires_at<=?) ORDER BY update_id LIMIT 1",
                (*states, now),
            ).fetchone()
            if row is None:
                conn.rollback()
                return None
            operation_id = int(row["id"])
            changed = conn.execute(
                "UPDATE operations SET state=?,lease_owner=?,lease_expires_at=?,"
                "lease_generation=?,updated_at=? WHERE id=? AND state=? "
                "AND (lease_owner IS NULL OR lease_expires_at <= ?)",
                (
                    target_state,
                    owner,
                    expiry,
                    int(row["lease_generation"]) + 1,
                    now,
                    operation_id,
                    row["state"],
                    now,
                ),
            ).rowcount
            if changed != 1:
                conn.rollback()
                return None
            claimed = conn.execute(
                "SELECT o.*,u.payload_json FROM operations o JOIN inbound_updates u "
                "ON u.update_id=o.update_id WHERE o.id=?",
                (operation_id,),
            ).fetchone()
            conn.commit()
        return self._claim_from_row(claimed)

    def renew_operation(self, claim: OperationClaim, *, ttl_seconds: int = 300) -> str:
        expiry = _timestamp(_utc_now() + timedelta(seconds=ttl_seconds))
        now = _timestamp()
        with self._operation_lock(claim.id), self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            changed = conn.execute(
                "UPDATE operations SET lease_expires_at=?,updated_at=? WHERE id=? "
                "AND lease_owner=? AND lease_generation=? AND state=? AND lease_expires_at>?",
                (
                    expiry,
                    now,
                    claim.id,
                    claim.lease_owner,
                    claim.lease_generation,
                    claim.state,
                    now,
                ),
            ).rowcount
            if changed != 1:
                conn.rollback()
                _fail_lease(f"lost lease for operation {claim.id}")
            conn.commit()
        return expiry

    def transition_operation(
        self,
        claim: OperationClaim,
        *,
        expected_state: str,
        new_state: str,
        output_payload: Mapping[str, Any] | None = None,
        error_code: str | None = None,
    ) -> None:
        payload = (
            None
            if output_payload is None
            else json.dumps(output_payload, ensure_ascii=False, separators=(",", ":"))
        )
        completed_at = _timestamp() if new_state in _TERMINAL_STATES else None
        now = _timestamp()
        with self._operation_lock(claim.id), self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            changed = conn.execute(
                "UPDATE operations SET state=?,output_payload=?,error_code=?,"
                "completed_at=?,lease_owner=NULL,"
                "lease_expires_at=NULL,updated_at=? WHERE id=? AND lease_owner=? "
                "AND lease_generation=? AND state=? AND lease_expires_at>?",
                (
                    new_state,
                    payload,
                    error_code,
                    completed_at,
                    now,
                    claim.id,
                    claim.lease_owner,
                    claim.lease_generation,
                    expected_state,
                    now,
                ),
            ).rowcount
            if changed != 1:
                conn.rollback()
                _fail_lease(f"lost lease for operation {claim.id}")
            conn.commit()

    def checkpoint_chunk(self, claim: OperationClaim, *, expected_chunk: int) -> None:
        now = _timestamp()
        with self._operation_lock(claim.id), self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            changed = conn.execute(
                "UPDATE operations SET next_chunk=next_chunk+1,updated_at=? WHERE id=? "
                "AND lease_owner=? AND lease_generation=? AND state='delivering' "
                "AND lease_expires_at>? AND next_chunk=?",
                (
                    now,
                    claim.id,
                    claim.lease_owner,
                    claim.lease_generation,
                    now,
                    expected_chunk,
                ),
            ).rowcount
            if changed != 1:
                conn.rollback()
                _fail_lease(f"lost chunk fence for operation {claim.id}")
            conn.commit()

    def finish_delivery(self, claim: OperationClaim, *, expected_chunks: int) -> None:
        now = _timestamp()
        with self._operation_lock(claim.id), self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            changed = conn.execute(
                "UPDATE operations SET state='completed',completed_at=?,updated_at=?,"
                "lease_owner=NULL,lease_expires_at=NULL WHERE id=? AND lease_owner=? "
                "AND lease_generation=? AND state='delivering' AND lease_expires_at>? "
                "AND next_chunk=?",
                (
                    now,
                    now,
                    claim.id,
                    claim.lease_owner,
                    claim.lease_generation,
                    now,
                    expected_chunks,
                ),
            ).rowcount
            if changed != 1:
                conn.rollback()
                _fail_lease(f"lost delivery lease for operation {claim.id}")
            conn.commit()

    def non_terminal_count(self) -> int:
        with self._connect(readonly=True) as conn:
            return int(
                conn.execute(
                    "SELECT COUNT(*) FROM operations "
                    "WHERE state NOT IN ('completed','terminal_no_output','failed')"
                ).fetchone()[0]
            )

    def block_new_claims(self) -> None:
        self._claiming_blocked = True

    def purge_completed(self, *, before: datetime) -> tuple[int, int]:
        """Drop finished rows older than `before` and free their pages."""
        cutoff = _timestamp(before)
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            operations = conn.execute(
                "DELETE FROM operations WHERE state IN ('completed','terminal_no_output','failed') "
                "AND completed_at<?",
                (cutoff,),
            ).rowcount
            updates = conn.execute(
                "DELETE FROM inbound_updates WHERE received_at<? AND NOT EXISTS "
                "(SELECT 1 FROM operations o WHERE o.update_id=inbound_updates.update_id)",
                (cutoff,),
            ).rowcount
            conn.commit()
            conn.execute("PRAGMA incremental_vacuum").fetchall()
        return operations, updates
