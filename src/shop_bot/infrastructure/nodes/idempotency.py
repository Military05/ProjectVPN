from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import StrEnum
import sqlite3
from pathlib import Path
from typing import Any
from uuid import uuid4

import orjson


class JournalClaimKind(StrEnum):
    OWNER = "owner"
    REPLAY = "replay"
    CONFLICT = "conflict"
    STALE = "stale"
    IN_PROGRESS = "in_progress"


@dataclass(frozen=True, slots=True)
class JournalClaim:
    kind: JournalClaimKind
    owner_token: str | None = None
    response: dict[str, Any] | None = None
    reclaimed: bool = False


class NodeOperationJournal:
    def __init__(self, path: str, *, lease_seconds: int, busy_timeout_ms: int = 5000) -> None:
        self.path = Path(path)
        self.lease_seconds = lease_seconds
        self.busy_timeout_ms = busy_timeout_ms

    async def initialize(self) -> None:
        await asyncio.to_thread(self._initialize_sync)

    async def close(self) -> None:
        return None

    async def retire(self, idempotency_key: str) -> str:
        return await asyncio.to_thread(self._retire_sync, idempotency_key)

    async def claim(
        self,
        *,
        idempotency_key: str,
        request_hash: str,
        operation: str,
        client_uuid: str,
        inbound_id: str,
        vpn_generation: int = 0,
        expiry_revision: int = 0,
        now: datetime | None = None,
    ) -> JournalClaim:
        at = now or datetime.now(UTC)
        return await asyncio.to_thread(
            self._claim_sync,
            idempotency_key,
            request_hash,
            operation,
            client_uuid,
            inbound_id,
            vpn_generation,
            expiry_revision,
            at,
        )

    async def complete(
        self,
        *,
        idempotency_key: str,
        owner_token: str,
        response: dict[str, Any],
        now: datetime | None = None,
    ) -> bool:
        at = now or datetime.now(UTC)
        return await asyncio.to_thread(
            self._complete_sync,
            idempotency_key,
            owner_token,
            response,
            at,
        )

    async def mark_retryable(
        self,
        *,
        idempotency_key: str,
        owner_token: str,
        error: str,
        now: datetime | None = None,
    ) -> bool:
        at = now or datetime.now(UTC)
        return await asyncio.to_thread(
            self._mark_retryable_sync,
            idempotency_key,
            owner_token,
            error,
            at,
        )

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(
            self.path,
            timeout=self.busy_timeout_ms / 1000,
            isolation_level=None,
        )
        connection.row_factory = sqlite3.Row
        connection.execute(f"PRAGMA busy_timeout={self.busy_timeout_ms}")
        return connection

    def _initialize_sync(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as connection:
            connection.execute("PRAGMA journal_mode=WAL")
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS node_operation_journal (
                    idempotency_key TEXT PRIMARY KEY,
                    request_hash TEXT NOT NULL,
                    operation TEXT NOT NULL,
                    client_uuid TEXT NOT NULL,
                    inbound_id TEXT NOT NULL,
                    status TEXT NOT NULL,
                    response_json TEXT NULL,
                    owner_token TEXT NULL,
                    lease_expires_at TEXT NULL,
                    last_error TEXT NULL,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    CHECK (status IN ('in_progress', 'completed', 'retryable'))
                )
                """
            )
            connection.execute(
                "CREATE INDEX IF NOT EXISTS idx_node_operation_journal_status_lease "
                "ON node_operation_journal(status, lease_expires_at)"
            )
            connection.execute(
                "CREATE INDEX IF NOT EXISTS idx_node_operation_client "
                "ON node_operation_journal(client_uuid, inbound_id, status, lease_expires_at)"
            )
            # One high-water mark per client survives retirement of response bodies.
            connection.execute("""
                CREATE TABLE IF NOT EXISTS node_expiry_versions (
                    client_uuid TEXT NOT NULL, inbound_id TEXT NOT NULL,
                    generation INTEGER NOT NULL, revision INTEGER NOT NULL,
                    request_hash TEXT NOT NULL, revoked INTEGER NOT NULL,
                    PRIMARY KEY (client_uuid, inbound_id)
                )
            """)
            connection.execute(
                "DROP INDEX IF EXISTS idx_node_operation_journal_status_updated"
            )

    def _claim_sync(
        self,
        idempotency_key: str,
        request_hash: str,
        operation: str,
        client_uuid: str,
        inbound_id: str,
        vpn_generation: int,
        expiry_revision: int,
        now: datetime,
    ) -> JournalClaim:
        owner_token = uuid4().hex
        lease_expires_at = now + timedelta(seconds=self.lease_seconds)
        now_text = _timestamp(now)
        lease_text = _timestamp(lease_expires_at)
        connection = self._connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                "SELECT * FROM node_operation_journal WHERE idempotency_key = ?",
                (idempotency_key,),
            ).fetchone()
            if row is not None and (
                row["request_hash"] != request_hash or row["operation"] != operation
                or row["client_uuid"] != client_uuid or row["inbound_id"] != inbound_id
            ):
                connection.execute("COMMIT")
                return JournalClaim(JournalClaimKind.CONFLICT)

            busy = connection.execute(
                """SELECT 1 FROM node_operation_journal
                   WHERE client_uuid=? AND inbound_id=? AND idempotency_key<>?
                     AND status='in_progress' AND lease_expires_at>?
                     AND (operation='update_client' OR ?='update_client') LIMIT 1""",
                (client_uuid, inbound_id, idempotency_key, now_text, operation),
            ).fetchone()
            if busy:
                connection.execute("COMMIT")
                return JournalClaim(JournalClaimKind.IN_PROGRESS)
            if operation in ("update_client", "revoke"):
                version = connection.execute(
                    "SELECT * FROM node_expiry_versions WHERE client_uuid=? AND inbound_id=?",
                    (client_uuid, inbound_id),
                ).fetchone()
                if operation == "update_client":
                    if vpn_generation <= 0 or expiry_revision <= 0:
                        raise ValueError("Missing expiry version")
                    if version is not None:
                        old = version["generation"], version["revision"]
                        new = vpn_generation, expiry_revision
                        if version["revoked"] or new < old or (
                            new == old and (row is None or request_hash != version["request_hash"])
                        ):
                            connection.execute("COMMIT")
                            return JournalClaim(JournalClaimKind.STALE)
                # This revision (or revoke) now fences earlier calls. Release
                # only expired owners for the same client, so their terminal
                # shop tasks can retire even if the agent crashed mid-call.
                connection.execute(
                    """UPDATE node_operation_journal
                       SET status='retryable', owner_token=NULL, lease_expires_at=NULL,
                           last_error='superseded', updated_at=?
                       WHERE client_uuid=? AND inbound_id=? AND idempotency_key<>?
                         AND operation='update_client' AND status='in_progress'
                         AND lease_expires_at<=?""",
                    (now_text, client_uuid, inbound_id, idempotency_key, now_text),
                )
                connection.execute(
                    "INSERT OR REPLACE INTO node_expiry_versions VALUES (?,?,?,?,?,?)",
                    (client_uuid, inbound_id, vpn_generation, expiry_revision,
                     request_hash, int(operation == "revoke")),
                )
            if row is None:
                connection.execute(
                    """
                    INSERT INTO node_operation_journal (
                        idempotency_key, request_hash, operation, client_uuid, inbound_id,
                        status, response_json, owner_token, lease_expires_at, last_error,
                        created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, 'in_progress', NULL, ?, ?, NULL, ?, ?)
                    """,
                    (
                        idempotency_key,
                        request_hash,
                        operation,
                        client_uuid,
                        inbound_id,
                        owner_token,
                        lease_text,
                        now_text,
                        now_text,
                    ),
                )
                connection.execute("COMMIT")
                return JournalClaim(JournalClaimKind.OWNER, owner_token=owner_token)


            if row["status"] == "completed":
                response = orjson.loads(row["response_json"]) if row["response_json"] else {}
                connection.execute("COMMIT")
                return JournalClaim(JournalClaimKind.REPLAY, response=response)

            live_lease = False
            if row["status"] == "in_progress" and row["lease_expires_at"]:
                live_lease = _parse_timestamp(row["lease_expires_at"]) > now
            if live_lease:
                connection.execute("COMMIT")
                return JournalClaim(JournalClaimKind.IN_PROGRESS)

            connection.execute(
                """
                UPDATE node_operation_journal
                SET status = 'in_progress', owner_token = ?, lease_expires_at = ?,
                    last_error = NULL, updated_at = ?
                WHERE idempotency_key = ?
                """,
                (owner_token, lease_text, now_text, idempotency_key),
            )
            connection.execute("COMMIT")
            return JournalClaim(
                JournalClaimKind.OWNER,
                owner_token=owner_token,
                reclaimed=True,
            )
        except BaseException:
            try:
                connection.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise
        finally:
            connection.close()

    def _complete_sync(
        self,
        idempotency_key: str,
        owner_token: str,
        response: dict[str, Any],
        now: datetime,
    ) -> bool:
        response_json = orjson.dumps(response, option=orjson.OPT_SORT_KEYS).decode("utf-8")
        with self._connect() as connection:
            result = connection.execute(
                """
                UPDATE node_operation_journal
                SET status = 'completed', response_json = ?, owner_token = NULL,
                    lease_expires_at = NULL, last_error = NULL, updated_at = ?
                WHERE idempotency_key = ? AND status = 'in_progress' AND owner_token = ?
                """,
                (response_json, _timestamp(now), idempotency_key, owner_token),
            )
            return result.rowcount == 1

    def _mark_retryable_sync(
        self,
        idempotency_key: str,
        owner_token: str,
        error: str,
        now: datetime,
    ) -> bool:
        with self._connect() as connection:
            result = connection.execute(
                """
                UPDATE node_operation_journal
                SET status = 'retryable', owner_token = NULL, lease_expires_at = NULL,
                    last_error = ?, updated_at = ?
                WHERE idempotency_key = ? AND status = 'in_progress' AND owner_token = ?
                """,
                (error, _timestamp(now), idempotency_key, owner_token),
            )
            return result.rowcount == 1

    def _retire_sync(self, idempotency_key: str) -> str:
        connection = self._connect()
        try:
            # Serialize retirement with claim/reclaim. A SELECT followed by an
            # autocommit DELETE could otherwise erase a row that became
            # in_progress between the two statements.
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                "SELECT status FROM node_operation_journal WHERE idempotency_key = ?",
                (idempotency_key,),
            ).fetchone()
            if row is None:
                connection.execute("COMMIT")
                return "already_retired"
            if row["status"] == "in_progress":
                connection.execute("COMMIT")
                return "operation_in_progress"
            result = connection.execute(
                """
                DELETE FROM node_operation_journal
                WHERE idempotency_key = ? AND status IN ('completed', 'retryable')
                """,
                (idempotency_key,),
            )
            connection.execute("COMMIT")
            if result.rowcount != 1:
                raise RuntimeError("Journal retirement lost its serialized row")
            return "retired"
        except BaseException:
            try:
                connection.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise
        finally:
            connection.close()


def _timestamp(value: datetime) -> str:
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    return value.astimezone(UTC).isoformat()


def _parse_timestamp(value: str) -> datetime:
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)
