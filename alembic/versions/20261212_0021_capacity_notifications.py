"""Track capacity notifications. Schema frozen at revision 20261212_0021."""
from alembic import op
from sqlalchemy import (
    BigInteger, Boolean, CheckConstraint, Column, DateTime, ForeignKey, Identity,
    Index, Integer, MetaData, Table, Text, UniqueConstraint, text,
)
from sqlalchemy.dialects.postgresql import JSONB as json_type, UUID

revision = "20261212_0021"
down_revision = "20261212_0020"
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
Table("subscription_periods", metadata, Column("subscription_period_id", BigInteger, primary_key=True))
Table("tariffs", metadata, Column("tariff_id", BigInteger, primary_key=True))
Table("users", metadata, Column("user_id", BigInteger, primary_key=True))


capacity_notices = Table(
    "capacity_notices", metadata,
    Column("notice_id", BigInteger, Identity(always=True), primary_key=True),
    Column("request_key", Text, nullable=False),
    Column("kind", Text, nullable=False),
    Column("user_id", BigInteger, ForeignKey("users.user_id", ondelete="RESTRICT"), nullable=False),
    Column("tariff_id", BigInteger, ForeignKey("tariffs.tariff_id", ondelete="RESTRICT"), nullable=False),
    Column("server_id", BigInteger, ForeignKey("servers.server_id", ondelete="RESTRICT")),
    Column("payment_order_id", BigInteger, ForeignKey("payment_orders.payment_order_id", ondelete="RESTRICT")),
    Column("status", Text, nullable=False, server_default=text("'waiting'")),
    Column("created_at", DateTime(timezone=True), nullable=False),
    Column("check_after", DateTime(timezone=True), nullable=False),
    Column("claimed_at", DateTime(timezone=True)),
    Column("sent_at", DateTime(timezone=True)),
    CheckConstraint("kind IN ('seat','delay','plan')", name="kind"),
    CheckConstraint("(kind='seat') = (payment_order_id IS NULL)", name="order_kind"),
    CheckConstraint("status IN ('waiting','sending','sent','uncertain','suppressed')", name="status"),
)
Index("uq_capacity_notice_request", capacity_notices.c.request_key, unique=True,
      postgresql_where=text("kind<>'seat' OR status IN ('waiting','sending')"))
Index("ix_capacity_notice_dispatch", capacity_notices.c.check_after, capacity_notices.c.notice_id,
      postgresql_where=text("status='waiting'"))

capacity_compensations = Table(
    "capacity_compensations", metadata,
    Column("incident_id", UUID(as_uuid=True), primary_key=True),
    Column("payment_order_id", BigInteger, ForeignKey("payment_orders.payment_order_id", ondelete="RESTRICT"), nullable=False),
    Column("subscription_period_id", BigInteger, ForeignKey("subscription_periods.subscription_period_id", ondelete="RESTRICT"), nullable=False),
    Column("lost_from", DateTime(timezone=True), nullable=False),
    Column("lost_until", DateTime(timezone=True), nullable=False),
    Column("previous_end", DateTime(timezone=True), nullable=False),
    Column("extended_until", DateTime(timezone=True), nullable=False),
    Column("operator", Text, nullable=False),
    Column("reason", Text, nullable=False),
    Column("created_at", DateTime(timezone=True), nullable=False),
    CheckConstraint("lost_from < lost_until AND lost_until <= previous_end AND lost_until <= created_at", name="window"),
    CheckConstraint("extended_until-previous_end=lost_until-lost_from", name="duration"),
)
Index("ix_capacity_compensations_period", capacity_compensations.c.subscription_period_id)


def upgrade() -> None:
    for table in (capacity_notices, capacity_compensations,):
        table.create(op.get_bind())


def downgrade() -> None:
    op.execute("LOCK TABLE capacity_notices, capacity_compensations IN ACCESS EXCLUSIVE MODE")
    op.execute("""
        DO $$ BEGIN
            IF EXISTS (SELECT 1 FROM capacity_notices)
               OR EXISTS (SELECT 1 FROM capacity_compensations)
            THEN RAISE EXCEPTION 'Cannot downgrade 0021: capacity or fulfillment history would be lost';
            END IF;
        END $$
    """)
    for table in (capacity_compensations, capacity_notices,):
        table.drop(op.get_bind())
