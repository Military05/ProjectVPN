"""Track scheduled tariff transitions. Schema frozen at revision 20261212_0022."""
from alembic import op
from sqlalchemy import (
    BigInteger, CheckConstraint, Column, DateTime, ForeignKey,
    Index, Integer, MetaData, Table, Text, text,
)
from sqlalchemy.dialects.postgresql import JSONB as json_type, UUID

revision = "20261212_0022"
down_revision = "20261212_0021"
branch_labels = None
depends_on = None

metadata = MetaData(naming_convention={
    "ix": "ix_%(table_name)s_%(column_0_label)s",
    "uq": "uq_%(table_name)s_%(column_0_name)s",
    "ck": "ck_%(table_name)s_%(constraint_name)s",
    "fk": "fk_%(table_name)s_%(column_0_name)s_%(referred_table_name)s",
    "pk": "pk_%(table_name)s",
})
Table("payment_orders", metadata, Column("payment_order_id", BigInteger, primary_key=True))
Table("servers", metadata, Column("server_id", BigInteger, primary_key=True))
Table("subscriptions", metadata, Column("subscription_id", BigInteger, primary_key=True))
Table("tariffs", metadata, Column("tariff_id", BigInteger, primary_key=True))
Table("users", metadata, Column("user_id", BigInteger, primary_key=True))


tariff_transitions = Table(
    "tariff_transitions", metadata,
    Column("transition_id", UUID(as_uuid=True), primary_key=True),
    Column("user_id", BigInteger, ForeignKey("users.user_id", ondelete="RESTRICT"), nullable=False),
    Column("payment_order_id", BigInteger, ForeignKey("payment_orders.payment_order_id", ondelete="RESTRICT"), unique=True),
    Column("source_subscription_id", BigInteger, ForeignKey("subscriptions.subscription_id", ondelete="RESTRICT"), nullable=False),
    Column("target_subscription_id", BigInteger, ForeignKey("subscriptions.subscription_id", ondelete="RESTRICT")),
    Column("source_tariff_id", BigInteger, ForeignKey("tariffs.tariff_id", ondelete="RESTRICT"), nullable=False),
    Column("target_tariff_id", BigInteger, ForeignKey("tariffs.tariff_id", ondelete="RESTRICT"), nullable=False),
    Column("server_id", BigInteger, ForeignKey("servers.server_id", ondelete="RESTRICT"), nullable=False),
    Column("snapshot", json_type, nullable=False),
    Column("agreement", json_type, nullable=False),
    Column("proposal", json_type),
    Column("switch_at", DateTime(timezone=True), nullable=False),
    Column("expires_at", DateTime(timezone=True), nullable=False),
    Column("revision", Integer, nullable=False, server_default=text("1")),
    Column("status", Text, nullable=False, server_default=text("'quoted'")),
    Column("created_at", DateTime(timezone=True), nullable=False),
    Column("updated_at", DateTime(timezone=True), nullable=False),
    Column("checked_at", DateTime(timezone=True)),
    CheckConstraint("status IN ('quoted','awaiting','scheduled','review','refund_requested','applied','cancelled')", name="state"),
    CheckConstraint("revision >= 1 AND expires_at > created_at", name="version"),
    CheckConstraint("(status='quoted') = (payment_order_id IS NULL)", name="order_required"),
    CheckConstraint("status<>'applied' OR target_subscription_id IS NOT NULL", name="target_required"),
)
Index("uq_tariff_transition_purchase", tariff_transitions.c.user_id, unique=True,
      postgresql_where=text("status IN ('awaiting','scheduled')"))
Index("ix_tariff_transition_due", tariff_transitions.c.switch_at, tariff_transitions.c.checked_at,
      postgresql_where=text("status IN ('scheduled','review')"))


def upgrade() -> None:
    op.add_column("access_fulfillments", Column("delivery_due_at", DateTime(timezone=True)))
    tariff_transitions.create(op.get_bind())


def downgrade() -> None:
    op.execute("LOCK TABLE tariff_transitions IN ACCESS EXCLUSIVE MODE")
    op.execute("""
        DO $$ BEGIN
            IF EXISTS (SELECT 1 FROM tariff_transitions)
            THEN RAISE EXCEPTION 'Cannot downgrade 0022: transition history would be lost';
            END IF;
        END $$
    """)
    tariff_transitions.drop(op.get_bind())
    op.drop_column("access_fulfillments", "delivery_due_at")
