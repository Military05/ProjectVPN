"""Retain daily currency reconciliation results, case actions and on-call notifications."""
from alembic import op
from sqlalchemy import (
    BigInteger, Boolean, CheckConstraint, Column, DateTime, ForeignKey, Integer, Text, text,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID

revision = "20261212_0019"
down_revision = "20261212_0018"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "payment_report_cursor",
        Column("singleton", Boolean, primary_key=True),
        Column("next_start", DateTime(timezone=True), nullable=False),
        CheckConstraint("singleton", name="singleton"),
    )
    op.create_table(
        "payment_reports",
        Column("period_start", DateTime(timezone=True), primary_key=True),
        Column("period_end", DateTime(timezone=True), nullable=False),
        Column("generated_at", DateTime(timezone=True), nullable=False),
        Column("totals", JSONB(), nullable=False),
        Column("statement_checked", Boolean, nullable=False, server_default=text("false")),
        Column("findings", Integer, nullable=False),
        CheckConstraint("period_end > period_start AND findings >= 0", name="window"),
    )
    op.create_index("idx_payment_events_occurred", "payment_events", ["occurred_at"])
    op.create_index("idx_payment_orders_paid", "payment_orders", ["paid_at"], postgresql_where=text("paid_at IS NOT NULL"))
    op.create_index("idx_subscription_periods_created", "subscription_periods", ["created_at"])
    op.create_index("idx_provider_transactions_created", "provider_transactions", ["created_at"])

    op.create_table(
        "payment_case_actions",
        Column("request_id", UUID(as_uuid=True), primary_key=True),
        Column("payment_case_id", BigInteger, ForeignKey("payment_cases.payment_case_id", ondelete="RESTRICT"), nullable=False),
        Column("operator", Text, nullable=False),
        Column("action", Text, nullable=False),
        Column("assignee", Text),
        Column("reason", Text, nullable=False),
        Column("created_at", DateTime(timezone=True), nullable=False),
        CheckConstraint("action IN ('take','retry','transfer','close') AND btrim(reason) <> ''", name="case_action"),
    )
    op.create_index("idx_payment_case_actions_case", "payment_case_actions", ["payment_case_id", "created_at"])

    op.create_table(
        "payment_duty_alerts",
        Column("payment_case_id", BigInteger, ForeignKey("payment_cases.payment_case_id", ondelete="RESTRICT"), primary_key=True),
        Column("assignee", Text, nullable=False),
        Column("created_at", DateTime(timezone=True), nullable=False),
    )
    op.create_index("idx_payment_duty_alerts_created", "payment_duty_alerts", ["created_at"])
    op.execute("""
        INSERT INTO payment_duty_alerts(payment_case_id, assignee, created_at)
        SELECT payment_case_id, assignee, notified_at FROM payment_cases WHERE notified_at IS NOT NULL
    """)


def downgrade() -> None:
    op.execute("LOCK TABLE payment_report_cursor, payment_reports, payment_case_actions, payment_duty_alerts IN ACCESS EXCLUSIVE MODE")
    op.execute("""
        DO $$ BEGIN
            IF EXISTS (SELECT 1 FROM payment_report_cursor) OR EXISTS (SELECT 1 FROM payment_reports) OR EXISTS (SELECT 1 FROM payment_case_actions)
               OR EXISTS (SELECT 1 FROM payment_duty_alerts)
            THEN RAISE EXCEPTION 'Cannot downgrade 0019: payment review history would be lost';
            END IF;
        END $$
    """)
    op.drop_index("idx_payment_duty_alerts_created", table_name="payment_duty_alerts")
    op.drop_index("idx_payment_case_actions_case", table_name="payment_case_actions")
    op.drop_index("idx_provider_transactions_created", table_name="provider_transactions")
    op.drop_index("idx_subscription_periods_created", table_name="subscription_periods")
    op.drop_index("idx_payment_orders_paid", table_name="payment_orders")
    op.drop_index("idx_payment_events_occurred", table_name="payment_events")
    op.drop_table("payment_duty_alerts")
    op.drop_table("payment_case_actions")
    op.drop_table("payment_reports")
    op.drop_table("payment_report_cursor")
