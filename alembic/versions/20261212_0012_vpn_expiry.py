"""Separate entitlement and observed VPN expiry, without dispatching updates."""
from __future__ import annotations

from datetime import UTC, datetime

from alembic import context, op
from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    Column,
    Connection,
    DateTime,
    ForeignKey,
    Identity,
    Integer,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import UUID

revision = "20261212_0012"
down_revision = "20261212_0011"
branch_labels = None
depends_on = None


# PostgreSQL range_agg merges adjacent, nested and overlapping paid intervals.
# Only the component containing the snapshot counts. A gap always ends access.
_BACKFILL = text("""
    WITH snapshot AS (
        SELECT COALESCE(CAST(:as_of AS timestamptz), CURRENT_TIMESTAMP) AS at_time
    ), batch AS (
        SELECT v.vpn_configuration_id, v.generation, v.server_endpoint_id,
               CASE WHEN v.status IN ('active', 'provisioning')
                         AND v.desired_state = 'active' AND s.status = 'active'
                    THEN v.subscription_id END AS eligible_id
        FROM vpn_configurations AS v
        JOIN subscriptions AS s USING (subscription_id)
        WHERE v.vpn_configuration_id > :after_id
        ORDER BY v.vpn_configuration_id
        LIMIT :batch_size
    ), coverage AS (
        SELECT p.subscription_id, range_agg(tstzrange(p.starts_at, p.expires_at, '[)')) AS spans
        FROM subscription_periods AS p
        WHERE p.subscription_id IN (SELECT eligible_id FROM batch)
          AND p.is_paid AND p.expires_at > (SELECT at_time FROM snapshot)
        GROUP BY p.subscription_id
    ), entitlement AS (
        SELECT c.subscription_id, upper(span) AS access_until
        FROM coverage AS c CROSS JOIN LATERAL unnest(c.spans) AS intervals(span)
        WHERE span @> (SELECT at_time FROM snapshot)
    ), inserted AS (
        INSERT INTO vpn_expiry_states (
            vpn_configuration_id, server_endpoint_id, vpn_generation,
            desired_expires_at, status, updated_at
        )
        SELECT b.vpn_configuration_id, b.server_endpoint_id, b.generation, e.access_until,
               CASE WHEN e.access_until IS NULL THEN 'no_access' ELSE 'unknown' END,
               (SELECT at_time FROM snapshot)
        FROM batch AS b
        LEFT JOIN entitlement AS e ON e.subscription_id = b.eligible_id
        ON CONFLICT (vpn_configuration_id) DO NOTHING
        RETURNING 1
    )
    SELECT max(vpn_configuration_id), (SELECT count(*) FROM inserted) FROM batch
""")


def backfill_expiry_states(
    connection: Connection, *, as_of: datetime, batch_size: int = 1000, after_id: int = 0
) -> int:
    """Insert only missing snapshots, returning their count. Caller owns the transaction.

    Stop writers during migration. The cursor advances over existing rows too.
    On interruption Alembic rolls back the transaction. Replaying from zero with
    the same instant also works for a partially populated table.
    """
    if as_of.utcoffset() is None or batch_size <= 0 or after_id < 0:
        raise ValueError("Expected an aware snapshot time, positive batch size and valid cursor")
    snapshot = as_of.astimezone(UTC)
    inserted = 0
    while True:
        last_id, count = connection.execute(
            _BACKFILL, dict(after_id=after_id, batch_size=batch_size, as_of=snapshot)
        ).one()
        if last_id is None:
            return inserted
        inserted += count
        after_id = last_id


def upgrade() -> None:
    op.create_table(
        "vpn_expiry_states",
        Column(
            "vpn_configuration_id",
            BigInteger,
            ForeignKey(
                "vpn_configurations.vpn_configuration_id",
                onupdate="RESTRICT", ondelete="CASCADE",
            ),
            primary_key=True,
        ),
        Column(
            "server_endpoint_id",
            BigInteger,
            ForeignKey(
                "server_endpoints.server_endpoint_id",
                onupdate="RESTRICT", ondelete="RESTRICT",
            ),
            nullable=False,
        ),
        Column("vpn_generation", Integer, nullable=False),
        Column("expiry_revision", BigInteger, nullable=False, server_default=text("0")),
        Column("desired_expires_at", DateTime(timezone=True)),
        Column("observed_expires_at", DateTime(timezone=True)),
        Column("observed_at", DateTime(timezone=True)),
        Column("status", Text, nullable=False),
        Column("last_error", Text),
        Column(
            "updated_at", DateTime(timezone=True), nullable=False,
            server_default=func.current_timestamp(),
        ),
        CheckConstraint("vpn_generation > 0", name="generation_positive"),
        CheckConstraint("expiry_revision >= 0", name="revision_non_negative"),
        CheckConstraint(
            "(observed_expires_at IS NULL) = (observed_at IS NULL)",
            name="observation_pair",
        ),
        CheckConstraint(
            """(status = 'no_access' AND desired_expires_at IS NULL)
            OR (desired_expires_at IS NOT NULL AND (
                (status = 'unknown' AND observed_at IS NULL)
                OR (status = 'pending' AND expiry_revision > 0)
                OR (observed_expires_at IS NOT NULL AND (
                    (status IN ('confirmed', 'recheck') AND observed_expires_at = desired_expires_at)
                    OR (status = 'mismatch' AND observed_expires_at <> desired_expires_at)
                ))
            ))""",
            name="status_consistent",
        ),
    )

    op.create_table(
        "vpn_expiry_tasks",
        Column("vpn_expiry_task_id", BigInteger, Identity(always=True), primary_key=True),
        Column(
            "vpn_configuration_id",
            BigInteger,
            ForeignKey(
                "vpn_configurations.vpn_configuration_id",
                onupdate="RESTRICT", ondelete="CASCADE",
            ),
            nullable=False,
        ),
        Column(
            "server_endpoint_id",
            BigInteger,
            ForeignKey(
                "server_endpoints.server_endpoint_id",
                onupdate="RESTRICT", ondelete="RESTRICT",
            ),
            nullable=False,
        ),
        Column("vpn_generation", Integer, nullable=False),
        Column("expiry_revision", BigInteger, nullable=False),
        Column("desired_expires_at", DateTime(timezone=True), nullable=False),
        Column("event_key", Text, nullable=False),
        Column("idempotency_key", Text, nullable=False),
        Column("status", Text, nullable=False, server_default=text("'pending'")),
        Column("attempts", Integer, nullable=False, server_default=text("0")),
        Column(
            "next_retry_at", DateTime(timezone=True), nullable=False,
            server_default=func.current_timestamp(),
        ),
        Column("last_error", Text),
        Column("lease_token", UUID(as_uuid=True)),
        Column("lease_expires_at", DateTime(timezone=True)),
        Column(
            "created_at", DateTime(timezone=True), nullable=False,
            server_default=func.current_timestamp(),
        ),
        Column(
            "updated_at", DateTime(timezone=True), nullable=False,
            server_default=func.current_timestamp(),
        ),
        Column("completed_at", DateTime(timezone=True)),
        UniqueConstraint(
            "vpn_configuration_id", "vpn_generation", "expiry_revision",
            name="uq_vpn_expiry_tasks_revision",
        ),
        UniqueConstraint(
            "vpn_configuration_id", "vpn_generation", "event_key",
            name="uq_vpn_expiry_tasks_event",
        ),
        UniqueConstraint("idempotency_key", name="uq_vpn_expiry_tasks_idempotency_key"),
        CheckConstraint("vpn_generation > 0", name="generation_positive"),
        CheckConstraint("expiry_revision > 0", name="revision_positive"),
        CheckConstraint("attempts >= 0", name="attempts_non_negative"),
        CheckConstraint(
            "btrim(event_key) <> '' AND btrim(idempotency_key) <> ''",
            name="keys_not_blank",
        ),
        CheckConstraint(
            "status IN ('pending', 'in_progress', 'succeeded', 'failed', 'cancelled')",
            name="status",
        ),
        CheckConstraint(
            "(status IN ('succeeded', 'failed', 'cancelled')) = (completed_at IS NOT NULL)",
            name="completion",
        ),
        CheckConstraint(
            """(status = 'in_progress' AND attempts > 0
                AND lease_token IS NOT NULL AND lease_expires_at IS NOT NULL)
            OR (status <> 'in_progress' AND lease_token IS NULL AND lease_expires_at IS NULL)""",
            name="lease",
        ),
    )
    op.create_index(
        "idx_vpn_expiry_tasks_due",
        "vpn_expiry_tasks",
        ["next_retry_at", "vpn_expiry_task_id"],
        postgresql_where=text("status = 'pending'"),
    )
    op.create_index(
        "idx_vpn_expiry_tasks_stale",
        "vpn_expiry_tasks",
        ["lease_expires_at", "vpn_expiry_task_id"],
        postgresql_where=text("status = 'in_progress'"),
    )
    if context.is_offline_mode():
        # A generated SQL script has no Python cursor. LIMIT NULL selects all rows.
        op.execute(_BACKFILL.bindparams(after_id=0, batch_size=None, as_of=None))
    else:
        connection = op.get_bind()
        snapshot = connection.scalar(text("SELECT CURRENT_TIMESTAMP"))
        backfill_expiry_states(connection, as_of=snapshot)
    # Large validation joins run before autovacuum has seen this new table.
    op.execute("ANALYZE vpn_expiry_states")


def downgrade() -> None:
    # Block writes between the safety check and DROP. Only derived snapshots
    # can be reconstructed by the next upgrade without losing history.
    op.execute("LOCK TABLE vpn_expiry_states, vpn_expiry_tasks IN ACCESS EXCLUSIVE MODE")
    op.execute("""
        DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM vpn_expiry_tasks) OR EXISTS (
                SELECT 1 FROM vpn_expiry_states
                WHERE expiry_revision > 0 OR observed_at IS NOT NULL OR last_error IS NOT NULL
            ) THEN
                RAISE EXCEPTION 'Cannot downgrade 0012: VPN expiry history would be lost';
            END IF;
        END;
        $$
    """)
    op.drop_table("vpn_expiry_tasks")
    op.drop_table("vpn_expiry_states")
