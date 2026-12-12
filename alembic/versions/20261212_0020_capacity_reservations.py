"""Track capacity reservations. Schema frozen at revision 20261212_0020."""
from alembic import op
from sqlalchemy import (
    BigInteger, Boolean, CheckConstraint, Column, DateTime, ForeignKey, Identity,
    Index, Integer, MetaData, Table, Text, UniqueConstraint, text,
)
from sqlalchemy.dialects.postgresql import JSONB as json_type, UUID

revision = "20261212_0020"
down_revision = "20261212_0019"
branch_labels = None
depends_on = None

metadata = MetaData(naming_convention={
    "ix": "ix_%(table_name)s_%(column_0_label)s",
    "uq": "uq_%(table_name)s_%(column_0_name)s",
    "ck": "ck_%(table_name)s_%(constraint_name)s",
    "fk": "fk_%(table_name)s_%(column_0_name)s_%(referred_table_name)s",
    "pk": "pk_%(table_name)s",
})
Table("nodes", metadata, Column("node_id", BigInteger, primary_key=True))
Table("payment_orders", metadata, Column("payment_order_id", BigInteger, primary_key=True))
Table("server_endpoints", metadata, Column("server_endpoint_id", BigInteger, primary_key=True))
Table("servers", metadata, Column("server_id", BigInteger, primary_key=True))
Table("subscriptions", metadata, Column("subscription_id", BigInteger, primary_key=True))
Table("vpn_configurations", metadata, Column("vpn_configuration_id", BigInteger, primary_key=True))


capacity_reservations = Table(
    "capacity_reservations",
    metadata,
    Column("reservation_id", BigInteger, Identity(always=True), primary_key=True),
    Column("payment_order_id", BigInteger, ForeignKey("payment_orders.payment_order_id", ondelete="RESTRICT"), nullable=False),
    Column("node_id", BigInteger, ForeignKey("nodes.node_id", ondelete="RESTRICT")),
    Column("server_endpoint_id", BigInteger, ForeignKey("server_endpoints.server_endpoint_id", ondelete="RESTRICT"), nullable=False),
    Column("units", Integer, nullable=False, server_default=text("1")),
    Column("status", Text, nullable=False, server_default=text("'held'")),
    Column("created_at", DateTime(timezone=True), nullable=False),
    Column("expires_at", DateTime(timezone=True), nullable=False),
    Column("closed_at", DateTime(timezone=True)),
    Column("vpn_configuration_id", BigInteger, ForeignKey("vpn_configurations.vpn_configuration_id", ondelete="RESTRICT")),
    CheckConstraint("units > 0 AND expires_at > created_at", name="valid_hold"),
    CheckConstraint("status IN ('held','consumed','released','expired')", name="state"),
    CheckConstraint("(status='held') = (closed_at IS NULL)", name="closed"),
    CheckConstraint("(status='consumed') = (vpn_configuration_id IS NOT NULL)", name="consumed"),
)
Index("uq_capacity_held_order", capacity_reservations.c.payment_order_id, unique=True,
      postgresql_where=text("status='held'"))
Index("idx_capacity_held_node", capacity_reservations.c.node_id, capacity_reservations.c.expires_at,
      postgresql_where=text("status='held'"))
Index("idx_capacity_expiration", capacity_reservations.c.expires_at, postgresql_where=text("status='held'"))
Index("idx_capacity_order", capacity_reservations.c.payment_order_id)


access_fulfillments = Table(
    "access_fulfillments",
    metadata,
    Column("payment_order_id", BigInteger, ForeignKey("payment_orders.payment_order_id", ondelete="RESTRICT"), primary_key=True),
    Column("purchase_kind", Text, nullable=False),
    Column("requested_server_id", BigInteger, ForeignKey("servers.server_id", ondelete="RESTRICT")),
    Column("server_endpoint_id", BigInteger, ForeignKey("server_endpoints.server_endpoint_id", ondelete="RESTRICT")),
    Column("subscription_id", BigInteger, ForeignKey("subscriptions.subscription_id", ondelete="RESTRICT")),
    Column("vpn_configuration_id", BigInteger, ForeignKey("vpn_configurations.vpn_configuration_id", ondelete="RESTRICT")),
    Column("status", Text, nullable=False, server_default=text("'invoice'")),
    Column("paid_at", DateTime(timezone=True)),
    Column("ready_at", DateTime(timezone=True)),
    Column("ready_source", Text),
    Column("last_attempt_at", DateTime(timezone=True)),
    Column("choice", Text),
    Column("alerted_at", DateTime(timezone=True)),
    Column("offered_at", DateTime(timezone=True)),
    Column("updated_at", DateTime(timezone=True), nullable=False),
    CheckConstraint("purchase_kind IN ('first','renewal','relocation','change')", name="purchase_kind"),
    CheckConstraint("status IN ('invoice','paid_waiting','issuing','ready','cancelled','scheduled','review','refund_requested')", name="state"),
    CheckConstraint("choice IS NULL OR choice IN ('wait','refund')", name="choice"),
    CheckConstraint("status IN ('invoice','cancelled') OR paid_at IS NOT NULL", name="funded"),
    CheckConstraint("status<>'ready' OR (ready_at IS NOT NULL AND subscription_id IS NOT NULL)", name="ready"),
)
Index("idx_fulfillment_fifo", access_fulfillments.c.status, access_fulfillments.c.paid_at, access_fulfillments.c.payment_order_id)
Index("idx_fulfillment_subscription", access_fulfillments.c.subscription_id, access_fulfillments.c.status)
Index("idx_fulfillment_configuration", access_fulfillments.c.vpn_configuration_id)


capacity_sales = Table(
    "capacity_sales",
    metadata,
    Column("pool_id", BigInteger, primary_key=True, autoincrement=False),
    Column("enabled", Boolean, nullable=False, server_default=text("true")),
    Column("blocked_at", DateTime(timezone=True)),
    Column("available_since", DateTime(timezone=True)),
    Column("operator", Text),
    Column("reason", Text),
    Column("updated_at", DateTime(timezone=True), nullable=False),
    CheckConstraint("pool_id >= 0", name="pool"),
)


def upgrade() -> None:
    for table in (capacity_reservations, access_fulfillments, capacity_sales,):
        table.create(op.get_bind())


def downgrade() -> None:
    op.execute("LOCK TABLE capacity_reservations, access_fulfillments, capacity_sales IN ACCESS EXCLUSIVE MODE")
    op.execute("""
        DO $$ BEGIN
            IF EXISTS (SELECT 1 FROM capacity_reservations)
               OR EXISTS (SELECT 1 FROM access_fulfillments)
               OR EXISTS (SELECT 1 FROM capacity_sales)
            THEN RAISE EXCEPTION 'Cannot downgrade 0020: capacity or fulfillment history would be lost';
            END IF;
        END $$
    """)
    for table in (capacity_sales, access_fulfillments, capacity_reservations,):
        table.drop(op.get_bind())
