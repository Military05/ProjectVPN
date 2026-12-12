"""Index financial effects independently of notification delivery and track discrepancies."""
from alembic import op
from sqlalchemy import (
    BigInteger, CheckConstraint, Column, DateTime, ForeignKey, Identity, Integer, Text, text,
)
from sqlalchemy.dialects.postgresql import JSONB

revision = "20261212_0015"
down_revision = "20261212_0014"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "payment_effects",
        Column("provider", Text, primary_key=True),
        Column("kind", Text, primary_key=True),
        Column("operation_id", Text, primary_key=True),
        Column("provider_transaction_id", BigInteger,
               ForeignKey("provider_transactions.provider_transaction_id", ondelete="RESTRICT"), nullable=False, unique=True),
        CheckConstraint("kind IN ('payment_paid','refund_succeeded')", name="kind"),
        CheckConstraint("btrim(operation_id) <> ''", name="operation_id"),
    )

    op.create_table(
        "payment_cases",
        Column("payment_case_id", BigInteger, Identity(always=True), primary_key=True),
        Column("case_key", Text, nullable=False),
        Column("kind", Text, nullable=False),
        Column("provider", Text, nullable=False),
        Column("provider_payment_id", Text),
        Column("provider_refund_id", Text),
        Column("payment_order_id", BigInteger, ForeignKey("payment_orders.payment_order_id", ondelete="RESTRICT")),
        Column("payment_attempt_id", BigInteger, ForeignKey("payment_attempts.payment_attempt_id", ondelete="RESTRICT")),
        Column("payment_event_id", BigInteger, ForeignKey("payment_events.payment_event_id", ondelete="RESTRICT")),
        Column("details", JSONB(), nullable=False, server_default=text("'{}'::jsonb")),
        Column("status", Text, nullable=False, server_default=text("'open'")),
        Column("assignee", Text, nullable=False, server_default=text("'duty'")),
        Column("occurrences", Integer, nullable=False, server_default=text("1")),
        Column("created_at", DateTime(timezone=True), nullable=False),
        Column("updated_at", DateTime(timezone=True), nullable=False),
        Column("due_at", DateTime(timezone=True), nullable=False),
        Column("notified_at", DateTime(timezone=True)),
        Column("resolution", Text),
        Column("closed_at", DateTime(timezone=True)),
        CheckConstraint("status IN ('open','assigned','closed')", name="status"),
        CheckConstraint(
            "(status='closed' AND closed_at IS NOT NULL AND resolution IS NOT NULL AND btrim(resolution)<>'') "
            "OR (status<>'closed' AND closed_at IS NULL AND resolution IS NULL)", name="resolution",
        ),
    )
    op.create_index("uq_payment_cases_open", "payment_cases", ["case_key"], unique=True, postgresql_where=text("status <> 'closed'"))
    op.create_index("idx_payment_cases_order", "payment_cases", ["payment_order_id"])
    op.create_index("idx_payment_cases_external", "payment_cases", ["provider", "provider_payment_id"])
    op.create_index("idx_payment_cases_refund", "payment_cases", ["provider", "provider_refund_id"])
    op.create_index("idx_payment_cases_due", "payment_cases", ["due_at", "payment_case_id"],
          postgresql_where=text("status <> 'closed' AND notified_at IS NULL"))
    op.create_index("idx_payment_events_unmatched", "payment_events", ["provider", "provider_payment_id"],
          postgresql_where=text("status = 'processing' AND payment_attempt_id IS NULL"))
    # Preserve immutable ledger rows. Index only attributable effects and retain
    # ambiguous or repeated legacy entries for review without issuing access.
    op.execute("""
        WITH candidates AS (
            SELECT t.*, a.provider_payment_id AS incoming,
                   CASE WHEN t.transaction_type='payment_paid' THEN a.provider_payment_id
                        WHEN t.transaction_type='refund_succeeded' THEN
                          coalesce(nullif(t.payload->>'provider_refund_id',''),nullif(t.payload->'object'->>'id',''),
                            CASE WHEN t.provider='yookassa'
                                 AND t.provider_transaction_key LIKE 'yookassa:refund:%'
                                 AND split_part(t.provider_transaction_key, ':', 4) = 'succeeded'
                                 THEN split_part(t.provider_transaction_key, ':', 3)
                                 WHEN t.provider <> 'yookassa' THEN t.provider_transaction_key END)
                   END AS op_id
            FROM provider_transactions t LEFT JOIN payment_attempts a
              ON a.payment_attempt_id=t.payment_attempt_id AND a.provider=t.provider
             AND a.payment_order_id=t.payment_order_id
            WHERE (t.transaction_type='payment_paid' AND t.transaction_status='paid')
               OR (t.transaction_type='refund_succeeded' AND t.transaction_status='succeeded')
        ), numbered AS (
            SELECT *, row_number() OVER (
                PARTITION BY provider, transaction_type, op_id ORDER BY provider_transaction_id
            ) AS rn FROM candidates
        ), indexed AS (
            INSERT INTO payment_effects (provider, kind, operation_id, provider_transaction_id)
            SELECT provider, transaction_type, op_id, provider_transaction_id
            FROM numbered WHERE rn=1 AND btrim(op_id) <> ''
        )
        INSERT INTO payment_cases (
            case_key, kind, provider, provider_payment_id, payment_order_id, payment_attempt_id,
            details, created_at, updated_at, due_at
        )
        SELECT 'legacy:' || provider_transaction_id, 'legacy_operation', provider, incoming,
               payment_order_id, payment_attempt_id,
               jsonb_build_object('transaction_id',provider_transaction_id,'kind',transaction_type),
               now(), now(), now() + interval '30 minutes'
        FROM numbered WHERE rn>1 OR coalesce(btrim(op_id),'')=''
    """)


def downgrade() -> None:
    op.execute("LOCK TABLE payment_cases, payment_effects, payment_events IN ACCESS EXCLUSIVE MODE")
    op.execute("""
        DO $$ BEGIN
            IF EXISTS (SELECT 1 FROM payment_cases)
               OR EXISTS (SELECT 1 FROM payment_events WHERE status='processing' AND payment_attempt_id IS NULL)
            THEN RAISE EXCEPTION 'Cannot downgrade 0015: payment review history would be lost';
            END IF;
        END $$
    """)
    op.drop_index("idx_payment_events_unmatched", table_name="payment_events")
    op.drop_index("idx_payment_cases_due", table_name="payment_cases")
    op.drop_index("idx_payment_cases_refund", table_name="payment_cases")
    op.drop_index("idx_payment_cases_external", table_name="payment_cases")
    op.drop_index("idx_payment_cases_order", table_name="payment_cases")
    op.drop_index("uq_payment_cases_open", table_name="payment_cases")
    op.drop_table("payment_cases")
    op.drop_table("payment_effects")
