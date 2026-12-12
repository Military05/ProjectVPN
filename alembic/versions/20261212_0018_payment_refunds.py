"""Track refund reconciliation windows and staff requests separately from provider evidence."""
from alembic import op
from sqlalchemy import (
    BigInteger, CheckConstraint, Column, DateTime, ForeignKey, Integer, Text, text,
)
from sqlalchemy.dialects.postgresql import UUID

revision = "20261212_0018"
down_revision = "20261212_0017"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "payment_refund_scans",
        Column("provider", Text, primary_key=True),
        Column("completed_until", DateTime(timezone=True)),
        Column("window_start", DateTime(timezone=True)),
        Column("window_end", DateTime(timezone=True)),
        Column("page_cursor", Text),
        Column("page_number", Integer, nullable=False, server_default=text("0")),
        Column("next_scan_at", DateTime(timezone=True), nullable=False),
        Column("lease_token", UUID(as_uuid=True)),
        Column("lease_expires_at", DateTime(timezone=True)),
        Column("failures", Integer, nullable=False, server_default=text("0")),
        Column("last_issue", Text),
        CheckConstraint("(window_start IS NULL) = (window_end IS NULL) AND window_start < window_end", name="window"),
        CheckConstraint("page_cursor IS NULL OR window_start IS NOT NULL", name="cursor"),
        CheckConstraint("(lease_token IS NULL) = (lease_expires_at IS NULL)", name="owner"),
    )
    op.create_table(
        "payment_refund_requests",
        Column("request_id", UUID(as_uuid=True), primary_key=True),
        Column("payment_order_id", BigInteger, ForeignKey("payment_orders.payment_order_id", ondelete="RESTRICT"), nullable=False),
        Column("payment_attempt_id", BigInteger, ForeignKey("payment_attempts.payment_attempt_id", ondelete="RESTRICT"), nullable=False),
        Column("provider", Text, nullable=False),
        Column("provider_payment_id", Text, nullable=False),
        Column("provider_refund_id", Text),
        Column("amount_minor", BigInteger, nullable=False),
        Column("currency", Text, nullable=False),
        Column("operator", Text, nullable=False),
        Column("reason", Text, nullable=False),
        Column("created_at", DateTime(timezone=True), nullable=False),
        Column("last_checked_at", DateTime(timezone=True)),
        Column("status", Text, nullable=False, server_default=text("'waiting'")),
        Column("last_issue", Text),
        Column("payment_event_id", BigInteger, ForeignKey("payment_events.payment_event_id", ondelete="RESTRICT")),
        CheckConstraint("status IN ('waiting','confirmed','cancelled')", name="status"),
        CheckConstraint("amount_minor > 0 AND btrim(operator) <> '' AND btrim(reason) <> ''", name="request"),
        CheckConstraint("(status = 'confirmed') = (payment_event_id IS NOT NULL)", name="verified"),
    )
    op.create_index("uq_payment_refund_pending", "payment_refund_requests", ["payment_attempt_id"], unique=True,
          postgresql_where=text("status = 'waiting'"))
    op.create_index("uq_payment_refund_external", "payment_refund_requests", ["provider", "provider_refund_id"], unique=True,
          postgresql_where=text("provider_refund_id IS NOT NULL"))
    op.create_index("idx_payment_refund_requests_order", "payment_refund_requests", ["payment_order_id"])


def downgrade() -> None:
    op.execute("LOCK TABLE payment_refund_requests, payment_refund_scans IN ACCESS EXCLUSIVE MODE")
    op.execute("""
        DO $$ BEGIN
            IF EXISTS (SELECT 1 FROM payment_refund_requests)
               OR EXISTS (SELECT 1 FROM payment_refund_scans WHERE lease_token IS NOT NULL OR window_end IS NOT NULL)
            THEN RAISE EXCEPTION 'Cannot downgrade 0018: open refund work or request history would be lost';
            END IF;
        END $$
    """)
    op.drop_index("idx_payment_refund_requests_order", table_name="payment_refund_requests")
    op.drop_index("uq_payment_refund_external", table_name="payment_refund_requests")
    op.drop_index("uq_payment_refund_pending", table_name="payment_refund_requests")
    op.drop_table("payment_refund_requests")
    op.drop_table("payment_refund_scans")
