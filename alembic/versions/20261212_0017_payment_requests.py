"""Deduplicate owner-initiated checks by request ID."""
from alembic import op
from sqlalchemy import (
    BigInteger, Column, DateTime, ForeignKey,
)
from sqlalchemy.dialects.postgresql import UUID

revision = "20261212_0017"
down_revision = "20261212_0016"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "payment_check_requests",
        Column("payment_order_id", BigInteger, ForeignKey("payment_checks.payment_order_id", ondelete="CASCADE"), primary_key=True),
        Column("request_id", UUID(as_uuid=True), primary_key=True),
        Column("requested_at", DateTime(timezone=True), nullable=False),
    )
    op.create_index("idx_payment_check_requests_time", "payment_check_requests", ["requested_at"])


def downgrade() -> None:
    op.execute("LOCK TABLE payment_check_requests IN ACCESS EXCLUSIVE MODE")
    op.execute("""
        DO $$ BEGIN
            IF EXISTS (SELECT 1 FROM payment_check_requests)
            THEN RAISE EXCEPTION 'Cannot downgrade 0017: check request history would be lost';
            END IF;
        END $$
    """)
    op.drop_index("idx_payment_check_requests_time", table_name="payment_check_requests")
    op.drop_table("payment_check_requests")
