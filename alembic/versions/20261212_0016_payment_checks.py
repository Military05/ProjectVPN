"""Track durable payment lookup work and a bounded lease per pending order."""
from alembic import op
from sqlalchemy import (
    BigInteger, CheckConstraint, Column, DateTime, ForeignKey, Integer, Text, text,
)
from sqlalchemy.dialects.postgresql import UUID

revision = "20261212_0016"
down_revision = "20261212_0015"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "payment_checks",
        Column("payment_order_id", BigInteger, ForeignKey("payment_orders.payment_order_id", ondelete="CASCADE"), primary_key=True),
        Column("payment_attempt_id", BigInteger, ForeignKey("payment_attempts.payment_attempt_id", ondelete="CASCADE"), nullable=False),
        Column("started_at", DateTime(timezone=True), nullable=False),
        Column("last_checked_at", DateTime(timezone=True)),
        Column("next_check_at", DateTime(timezone=True)),
        Column("attempts", Integer, nullable=False, server_default=text("0")),
        Column("last_reason", Text, nullable=False, server_default=text("'scheduled'")),
        Column("status", Text, nullable=False, server_default=text("'waiting'")),
        Column("lease_token", UUID(as_uuid=True)),
        Column("lease_expires_at", DateTime(timezone=True)),
        Column("requested_at", DateTime(timezone=True)),
        Column("requested_by", Text),
        CheckConstraint("status IN ('waiting','running','done','review')", name="check_status"),
        CheckConstraint("attempts >= 0", name="attempts_nonnegative"),
        CheckConstraint("(status IN ('waiting','running')) = (next_check_at IS NOT NULL)", name="check_due"),
        CheckConstraint("(status = 'running') = (lease_token IS NOT NULL) AND (lease_token IS NULL) = (lease_expires_at IS NULL)", name="check_owner"),
    )
    op.create_index("idx_payment_checks_due", "payment_checks", ["next_check_at", "payment_order_id"],
          postgresql_where=text("status IN ('waiting','running')"))
    op.create_index("idx_payment_checks_leases", "payment_checks", ["lease_expires_at"], postgresql_where=text("status = 'running'"))
    op.execute("""
        INSERT INTO payment_checks(payment_order_id, payment_attempt_id, started_at, next_check_at)
        SELECT o.payment_order_id, a.payment_attempt_id, o.created_at, now()
          FROM payment_orders o
          JOIN LATERAL (
              SELECT payment_attempt_id FROM payment_attempts
               WHERE payment_order_id=o.payment_order_id AND provider=o.provider
               ORDER BY payment_attempt_id DESC LIMIT 1
          ) a ON true
         WHERE o.provider='yookassa' AND o.status='pending'
    """)


def downgrade() -> None:
    op.execute("LOCK TABLE payment_checks IN ACCESS EXCLUSIVE MODE")
    op.execute("""
        DO $$ BEGIN
            IF EXISTS (SELECT 1 FROM payment_checks WHERE status='running' OR attempts>0 OR requested_at IS NOT NULL)
            THEN RAISE EXCEPTION 'Cannot downgrade 0016: payment check history would be lost';
            END IF;
        END $$
    """)
    op.drop_index("idx_payment_checks_leases", table_name="payment_checks")
    op.drop_index("idx_payment_checks_due", table_name="payment_checks")
    op.drop_table("payment_checks")
