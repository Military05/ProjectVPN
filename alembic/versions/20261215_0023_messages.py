"""Durable contact-bound delivery and opt-in reminder preferences. Schema frozen at revision 20261215_0023."""
from alembic import op
from sqlalchemy import (
    BigInteger, Boolean, CheckConstraint, Column, DateTime, ForeignKey, Identity,
    Index, Integer, MetaData, Table, Text, UniqueConstraint, text,
)
from sqlalchemy.dialects.postgresql import UUID

revision = "20261215_0023"
down_revision = "20261212_0022"
branch_labels = None
depends_on = None

metadata = MetaData(naming_convention={
    "ix": "ix_%(table_name)s_%(column_0_label)s",
    "uq": "uq_%(table_name)s_%(column_0_name)s",
    "ck": "ck_%(table_name)s_%(constraint_name)s",
    "fk": "fk_%(table_name)s_%(column_0_name)s_%(referred_table_name)s",
    "pk": "pk_%(table_name)s",
})
Table("users", metadata, Column("user_id", BigInteger, primary_key=True))
Table("user_contacts", metadata, Column("user_contact_id", BigInteger, primary_key=True))


notification_preferences = Table(
    "notification_preferences", metadata,
    Column("user_id", BigInteger, ForeignKey("users.user_id", ondelete="CASCADE"), primary_key=True),
    Column("language", Text, nullable=False, server_default=text("'ru'")),
    Column("timezone", Text, nullable=False, server_default=text("'UTC'")),
    Column("quiet_from", Integer, nullable=False, server_default=text("22")),
    Column("quiet_to", Integer, nullable=False, server_default=text("9")),
    Column("reminders", Boolean, nullable=False, server_default=text("false")),
    Column("news", Boolean, nullable=False, server_default=text("false")),
    Column("refresh_at", DateTime(timezone=True)),
    Column("updated_at", DateTime(timezone=True), nullable=False),
    CheckConstraint("language IN ('ru','en')", name="language"),
    CheckConstraint("quiet_from BETWEEN 0 AND 23 AND quiet_to BETWEEN 0 AND 23", name="hours"),
)
Index("ix_message_preferences_due", notification_preferences.c.refresh_at, notification_preferences.c.user_id,
      postgresql_where=text("refresh_at IS NOT NULL"))

notification_deliveries = Table(
    "notification_deliveries", metadata,
    Column("delivery_id", BigInteger, Identity(always=True), primary_key=True),
    Column("user_id", BigInteger, ForeignKey("users.user_id", ondelete="RESTRICT"), nullable=False),
    Column("contact_id", BigInteger, ForeignKey("user_contacts.user_contact_id", ondelete="SET NULL")),
    Column("kind", Text, nullable=False),
    Column("object_type", Text, nullable=False),
    Column("object_id", BigInteger, nullable=False),
    Column("event_version", Text, nullable=False),
    Column("language", Text, nullable=False),
    Column("template", Text, nullable=False),
    Column("created_at", DateTime(timezone=True), nullable=False),
    Column("target_at", DateTime(timezone=True)),
    Column("scheduled_at", DateTime(timezone=True), nullable=False),
    Column("next_attempt_at", DateTime(timezone=True), nullable=False),
    Column("enqueue_after", DateTime(timezone=True), nullable=False),
    Column("status", Text, nullable=False, server_default=text("'pending'")),
    Column("attempts", Integer, nullable=False, server_default=text("0")),
    Column("lease_token", UUID(as_uuid=True)),
    Column("lease_expires_at", DateTime(timezone=True)),
    Column("result", Text),
    Column("finished_at", DateTime(timezone=True)),
    UniqueConstraint("user_id", "kind", "object_type", "object_id", "event_version",
                     name="uq_notification_delivery_event"),
    CheckConstraint("language IN ('ru','en') AND length(template) BETWEEN 1 AND 64", name="pattern"),
    CheckConstraint("status IN ('pending','sending','sent','suppressed','unreachable','failed','uncertain')", name="status"),
    CheckConstraint("attempts >= 0 AND object_id > 0 AND length(event_version) BETWEEN 1 AND 100", name="identity"),
    CheckConstraint("(status='sending') = (lease_token IS NOT NULL) AND "
                    "(lease_token IS NULL) = (lease_expires_at IS NULL)", name="lease"),
    CheckConstraint("(status IN ('pending','sending')) = (finished_at IS NULL)", name="finished"),
    CheckConstraint("""
        (object_type='order' AND kind IN ('paid','ready','refund'))
        OR (object_type='subscription' AND kind IN ('days7','days3','days1','expired') AND target_at IS NOT NULL)
        OR (object_type='capacity' AND kind IN ('seat','delay','plan'))
        OR (object_type='node' AND kind='maintenance' AND target_at IS NOT NULL)
    """, name="subject"),
)
Index("ix_notification_pending", notification_deliveries.c.enqueue_after, notification_deliveries.c.delivery_id,
      postgresql_where=text("status='pending'"))
Index("ix_notification_sending", notification_deliveries.c.lease_expires_at,
      postgresql_where=text("status='sending'"))
Index("ix_notification_history", notification_deliveries.c.user_id, notification_deliveries.c.created_at)

notification_attempts = Table(
    "notification_attempts", metadata,
    Column("delivery_id", BigInteger, ForeignKey("notification_deliveries.delivery_id", ondelete="RESTRICT"),
           primary_key=True),
    Column("attempt", Integer, primary_key=True),
    Column("started_at", DateTime(timezone=True), nullable=False),
    Column("finished_at", DateTime(timezone=True)),
    Column("outcome", Text, nullable=False),
    Column("reason", Text),
    Column("retry_after", DateTime(timezone=True)),
    CheckConstraint("attempt > 0", name="attempt"),
    CheckConstraint("outcome IN ('sending','sent','temporary','unreachable','uncertain','failed')", name="outcome"),
    CheckConstraint("(outcome='sending') = (finished_at IS NULL)", name="finished"),
)
Index("ix_notification_attempts_time", notification_attempts.c.started_at)
Index("ix_notification_retry_after", notification_attempts.c.retry_after,
      postgresql_where=text("reason='rate_limit'"))


def upgrade() -> None:
    for table in (notification_preferences, notification_deliveries, notification_attempts):
        table.create(op.get_bind())


def downgrade() -> None:
    op.execute("LOCK TABLE notification_preferences, notification_deliveries, notification_attempts IN ACCESS EXCLUSIVE MODE")
    op.execute("""
        DO $$ BEGIN
            IF EXISTS (SELECT 1 FROM notification_preferences)
               OR EXISTS (SELECT 1 FROM notification_deliveries)
               OR EXISTS (SELECT 1 FROM notification_attempts)
            THEN RAISE EXCEPTION 'Cannot downgrade 0023: notification history or preferences would be lost';
            END IF;
        END $$
    """)
    for table in (notification_attempts, notification_deliveries, notification_preferences):
        table.drop(op.get_bind())
