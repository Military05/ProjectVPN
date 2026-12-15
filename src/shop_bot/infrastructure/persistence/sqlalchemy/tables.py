from __future__ import annotations

from sqlalchemy import (
    JSON,
    BigInteger,
    Boolean,
    CheckConstraint,
    Column,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    Identity,
    MetaData,
    Table,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID

naming_convention = {
    "ix": "ix_%(table_name)s_%(column_0_label)s",
    "uq": "uq_%(table_name)s_%(column_0_name)s",
    "ck": "ck_%(table_name)s_%(constraint_name)s",
    "fk": "fk_%(table_name)s_%(column_0_name)s_%(referred_table_name)s",
    "pk": "pk_%(table_name)s",
}

metadata = MetaData(naming_convention=naming_convention)
json_type = JSONB().with_variant(JSON(), "sqlite")

users = Table(
    "users",
    metadata,
    Column("user_id", BigInteger, Identity(always=True), primary_key=True),
    Column("name_or_nick", Text, nullable=False),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.current_timestamp()),
    CheckConstraint("btrim(name_or_nick) <> ''", name="users_name_or_nick_not_blank"),
)
Index("idx_users_created_at", users.c.created_at)
Index("idx_users_name_or_nick", users.c.name_or_nick)

user_contacts = Table(
    "user_contacts",
    metadata,
    Column("user_contact_id", BigInteger, Identity(always=True), primary_key=True),
    Column("user_id", BigInteger, ForeignKey("users.user_id", onupdate="RESTRICT", ondelete="RESTRICT"), nullable=False),
    Column("contact_type", Text, nullable=False),
    Column("contact_value", Text, nullable=False),
    Column("is_primary", Boolean, nullable=False, server_default=text("true")),
    UniqueConstraint("contact_type", "contact_value", name="uq_user_contacts_type_value"),
    CheckConstraint("btrim(contact_type) <> ''", name="user_contacts_type_not_blank"),
    CheckConstraint("btrim(contact_value) <> ''", name="user_contacts_value_not_blank"),
)
Index("idx_user_contacts_user_id", user_contacts.c.user_id)
Index("idx_user_contacts_contact_type", user_contacts.c.contact_type)
Index("idx_user_contacts_contact_value", user_contacts.c.contact_value)
Index("idx_user_contacts_user_primary", user_contacts.c.user_id, user_contacts.c.is_primary)

tariffs = Table(
    "tariffs",
    metadata,
    Column("tariff_id", BigInteger, Identity(always=True), primary_key=True),
    Column("tariff_name", Text, nullable=False),
    UniqueConstraint("tariff_name", name="uq_tariffs_tariff_name"),
    CheckConstraint("btrim(tariff_name) <> ''", name="tariffs_tariff_name_not_blank"),
)
Index("idx_tariffs_tariff_name", tariffs.c.tariff_name)

tariff_specs = Table(
    "tariff_specs",
    metadata,
    Column("tariff_id", BigInteger, ForeignKey("tariffs.tariff_id", onupdate="RESTRICT", ondelete="CASCADE"), primary_key=True),
    Column("price_minor", BigInteger, nullable=False),
    Column("currency", Text, nullable=False, server_default=text("'RUB'")),
    Column("period_days", Integer, nullable=False),
    Column("description", Text, nullable=True),
    Column("is_enabled", Boolean, nullable=False, server_default=text("true")),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.current_timestamp()),
    CheckConstraint("price_minor > 0", name="tariff_specs_price_positive"),
    CheckConstraint("period_days > 0", name="tariff_specs_period_days_positive"),
    CheckConstraint("btrim(currency) <> ''", name="tariff_specs_currency_not_blank"),
)
Index("idx_tariff_specs_is_enabled", tariff_specs.c.is_enabled)
Index("idx_tariff_specs_price_minor", tariff_specs.c.price_minor)

subscriptions = Table(
    "subscriptions",
    metadata,
    Column("subscription_id", BigInteger, Identity(always=True), primary_key=True),
    Column("user_id", BigInteger, ForeignKey("users.user_id", onupdate="RESTRICT", ondelete="RESTRICT"), nullable=False),
    Column("tariff_id", BigInteger, ForeignKey("tariffs.tariff_id", onupdate="RESTRICT", ondelete="RESTRICT"), nullable=False),
    Column("status", Text, nullable=False),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.current_timestamp()),
    Column("ended_at", DateTime(timezone=True), nullable=True),
    CheckConstraint("status IN ('active', 'ended', 'cancelled', 'paused')", name="subscriptions_status"),
    CheckConstraint("ended_at IS NULL OR ended_at >= created_at", name="subscriptions_ended_at_consistency"),
    CheckConstraint("NOT (status = 'active' AND ended_at IS NOT NULL)", name="subscriptions_active_ended_at"),
)
Index(
    "uq_subscriptions_one_active_per_user",
    subscriptions.c.user_id,
    unique=True,
    postgresql_where=text("status = 'active'"),
)
Index("idx_subscriptions_user_id", subscriptions.c.user_id)
Index("idx_subscriptions_tariff_id", subscriptions.c.tariff_id)
Index("idx_subscriptions_status", subscriptions.c.status)
Index("idx_subscriptions_created_at", subscriptions.c.created_at)
Index("idx_subscriptions_user_status", subscriptions.c.user_id, subscriptions.c.status)

subscription_periods = Table(
    "subscription_periods",
    metadata,
    Column(
        "subscription_period_id",
        BigInteger,
        Identity(always=True),
        primary_key=True,
    ),
    Column(
        "subscription_id",
        BigInteger,
        ForeignKey("subscriptions.subscription_id", onupdate="RESTRICT", ondelete="CASCADE"),
        nullable=False,
    ),
    Column("starts_at", DateTime(timezone=True), nullable=False),
    Column("expires_at", DateTime(timezone=True), nullable=False),
    Column("is_paid", Boolean, nullable=False, server_default=text("false")),
    Column(
        "payment_order_id",
        BigInteger,
        ForeignKey("payment_orders.payment_order_id", onupdate="RESTRICT", ondelete="RESTRICT"),
        nullable=True,
    ),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.current_timestamp()),
    UniqueConstraint("payment_order_id", name="uq_subscription_periods_payment_order_id"),
    CheckConstraint("starts_at < expires_at", name="subscription_periods_time_range"),
    CheckConstraint("created_at <= expires_at", name="subscription_periods_created_at_consistency"),
)
Index("idx_subscription_periods_subscription_id", subscription_periods.c.subscription_id)
Index(
    "idx_subscription_periods_subscription_starts_at",
    subscription_periods.c.subscription_id,
    subscription_periods.c.starts_at,
)
Index(
    "idx_subscription_periods_subscription_expires_at",
    subscription_periods.c.subscription_id,
    subscription_periods.c.expires_at,
)
Index(
    "idx_subscription_periods_paid_time_window",
    subscription_periods.c.subscription_id,
    subscription_periods.c.is_paid,
    subscription_periods.c.starts_at,
    subscription_periods.c.expires_at,
)
Index(
    "idx_subscription_periods_current_access_lookup",
    subscription_periods.c.is_paid,
    subscription_periods.c.starts_at,
    subscription_periods.c.expires_at,
)

servers = Table(
    "servers",
    metadata,
    Column("server_id", BigInteger, Identity(always=True), primary_key=True),
    Column("server_name", Text, nullable=False),
    Column("host", Text, nullable=False),
    Column("is_enabled", Boolean, nullable=False, server_default=text("true")),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.current_timestamp()),
    UniqueConstraint("server_name", name="uq_servers_server_name"),
    UniqueConstraint("host", name="uq_servers_host"),
    CheckConstraint("btrim(server_name) <> ''", name="servers_server_name_not_blank"),
    CheckConstraint("btrim(host) <> ''", name="servers_host_not_blank"),
)
Index("idx_servers_created_at", servers.c.created_at)
Index("idx_servers_is_enabled", servers.c.is_enabled)

server_endpoints = Table(
    "server_endpoints",
    metadata,
    Column("server_endpoint_id", BigInteger, Identity(always=True), primary_key=True),
    Column(
        "server_id",
        BigInteger,
        ForeignKey("servers.server_id", onupdate="RESTRICT", ondelete="CASCADE"),
        nullable=False,
    ),
    Column("protocol", Text, nullable=False),
    Column("port", Integer, nullable=False),
    Column("security", Text, nullable=True),
    Column("node_id", BigInteger, ForeignKey("nodes.node_id", onupdate="RESTRICT", ondelete="SET NULL"), nullable=True),
    Column("local_inbound_id", Text, nullable=True),
    Column("sni", Text, nullable=True),
    Column("fingerprint", Text, nullable=True),
    Column("public_key", Text, nullable=True),
    Column("short_id", Text, nullable=True),
    Column("transport_type", Text, nullable=True),
    Column("flow", Text, nullable=True),
    Column("encryption", Text, nullable=True),
    Column("is_enabled", Boolean, nullable=False, server_default=text("true")),
    CheckConstraint("btrim(protocol) <> ''", name="server_endpoints_protocol_not_blank"),
    CheckConstraint("port BETWEEN 1 AND 65535", name="server_endpoints_port_range"),
    UniqueConstraint(
        "server_id",
        "protocol",
        "port",
        "security",
        "sni",
        "public_key",
        "short_id",
        "transport_type",
        "flow",
        "encryption",
        name="uq_server_endpoints_full_tuple",
        postgresql_nulls_not_distinct=True,
    ),
)
Index("idx_server_endpoints_server_id", server_endpoints.c.server_id)
Index("idx_server_endpoints_protocol", server_endpoints.c.protocol)
Index("idx_server_endpoints_port", server_endpoints.c.port)
Index(
    "idx_server_endpoints_server_protocol_port",
    server_endpoints.c.server_id,
    server_endpoints.c.protocol,
    server_endpoints.c.port,
)
Index("idx_server_endpoints_is_enabled", server_endpoints.c.is_enabled)
Index("idx_server_endpoints_transport_type", server_endpoints.c.transport_type)
Index("idx_server_endpoints_node_id", server_endpoints.c.node_id)
Index("idx_server_endpoints_local_inbound_id", server_endpoints.c.local_inbound_id)

vpn_configurations = Table(
    "vpn_configurations",
    metadata,
    Column("vpn_configuration_id", BigInteger, Identity(always=True), primary_key=True),
    Column(
        "subscription_id",
        BigInteger,
        ForeignKey("subscriptions.subscription_id", onupdate="RESTRICT", ondelete="CASCADE"),
        nullable=False,
    ),
    Column(
        "server_endpoint_id",
        BigInteger,
        ForeignKey("server_endpoints.server_endpoint_id", onupdate="RESTRICT", ondelete="RESTRICT"),
        nullable=False,
    ),
    Column("client_uuid", UUID(as_uuid=True), nullable=False),
    Column("display_name", Text, nullable=False),
    Column("status", Text, nullable=False),
    Column("desired_state", Text, nullable=False, server_default=text("'active'")),
    Column("generation", Integer, nullable=False, server_default=text("1")),
    Column("remote_client_ref", Text, nullable=True),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.current_timestamp()),
    Column("revoked_at", DateTime(timezone=True), nullable=True),
    UniqueConstraint("client_uuid", name="uq_vpn_configurations_client_uuid"),
    CheckConstraint("btrim(display_name) <> ''", name="vpn_configurations_display_name_not_blank"),
    CheckConstraint(
        "status IN ('provisioning', 'active', 'failed', 'revoking', 'revoke_failed', 'revoked', 'expired', 'disabled')",
        name="vpn_configurations_status",
    ),
    CheckConstraint("desired_state IN ('active', 'revoked')", name="vpn_configurations_desired_state"),
    CheckConstraint("generation > 0", name="vpn_configurations_generation_positive"),
    CheckConstraint("revoked_at IS NULL OR revoked_at >= created_at", name="vpn_configurations_revoked_at_consistency"),
    CheckConstraint("NOT (status = 'active' AND revoked_at IS NOT NULL)", name="vpn_configurations_active_revoked_at"),
)
Index(
    "uq_vpn_configurations_one_active_per_subscription",
    vpn_configurations.c.subscription_id,
    unique=True,
    postgresql_where=text("status = 'active'"),
)
Index("idx_vpn_configurations_subscription_id", vpn_configurations.c.subscription_id)
Index("idx_vpn_configurations_server_endpoint_id", vpn_configurations.c.server_endpoint_id)
Index("idx_vpn_configurations_status", vpn_configurations.c.status)
Index("idx_vpn_configurations_created_at", vpn_configurations.c.created_at)
Index(
    "idx_vpn_configurations_subscription_status",
    vpn_configurations.c.subscription_id,
    vpn_configurations.c.status,
)

vpn_expiry_states = Table(
    "vpn_expiry_states",
    metadata,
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
                (status IN ('confirmed', 'recheck') AND (
                    observed_expires_at = desired_expires_at
                    OR observed_expires_at = date_trunc('milliseconds', desired_expires_at)))
                OR (status = 'mismatch' AND NOT (
                    observed_expires_at = desired_expires_at
                    OR observed_expires_at = date_trunc('milliseconds', desired_expires_at)))
            ))
        ))""",
        name="status_consistent",
    ),
)

vpn_expiry_scan = Table(
    "vpn_expiry_scan",
    metadata,
    Column("scan_id", Integer, primary_key=True, autoincrement=False),
    Column("after_id", BigInteger, nullable=False, server_default=text("0")),
    Column("window_start", DateTime(timezone=True), nullable=False),
    Column("reads", Integer, nullable=False, server_default=text("0")),
    Column("repairs", Integer, nullable=False, server_default=text("0")),
    CheckConstraint("scan_id = 1", name="singleton"),
    CheckConstraint("after_id >= 0 AND reads >= 0 AND repairs >= 0", name="nonnegative"),
)
Index(
    "idx_vpn_expiry_states_priority", vpn_expiry_states.c.status, vpn_expiry_states.c.updated_at,
    vpn_expiry_states.c.vpn_configuration_id,
)
Index(
    "idx_vpn_expiry_states_deadline", vpn_expiry_states.c.desired_expires_at,
    vpn_expiry_states.c.vpn_configuration_id,
)
Index(
    "idx_vpn_expiry_active", vpn_configurations.c.vpn_configuration_id,
    postgresql_where=text("status = 'active' AND desired_state = 'active'"),
)

vpn_expiry_tasks = Table(
    "vpn_expiry_tasks",
    metadata,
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
    Column("journal_node_id", BigInteger, ForeignKey("nodes.node_id", onupdate="RESTRICT", ondelete="RESTRICT")),
    Column("journal_retired_at", DateTime(timezone=True)),
    CheckConstraint(
        "journal_retired_at IS NULL OR (journal_node_id IS NOT NULL AND status IN ('succeeded','failed','cancelled'))",
        name="retirement",
    ),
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
Index(
    "idx_vpn_expiry_tasks_retirement",
    vpn_expiry_tasks.c.vpn_expiry_task_id,
    postgresql_where=text(
        "journal_node_id IS NOT NULL AND journal_retired_at IS NULL AND status IN ('succeeded','failed','cancelled')"
    ),
)
Index(
    "idx_vpn_expiry_tasks_due",
    vpn_expiry_tasks.c.next_retry_at,
    vpn_expiry_tasks.c.vpn_expiry_task_id,
    postgresql_where=text("status = 'pending'"),
)
Index(
    "idx_vpn_expiry_tasks_stale",
    vpn_expiry_tasks.c.lease_expires_at,
    vpn_expiry_tasks.c.vpn_expiry_task_id,
    postgresql_where=text("status = 'in_progress'"),
)

payment_orders = Table(
    "payment_orders",
    metadata,
    Column("payment_order_id", BigInteger, Identity(always=True), primary_key=True),
    Column("user_id", BigInteger, ForeignKey("users.user_id", ondelete="RESTRICT"), nullable=False),
    Column("tariff_id", BigInteger, ForeignKey("tariffs.tariff_id", ondelete="RESTRICT"), nullable=False),
    Column("provider", Text, nullable=False),
    Column("status", Text, nullable=False),
    Column("amount_minor", BigInteger, nullable=False),
    Column("currency", Text, nullable=False),
    Column("requested_period_days", Integer, nullable=False),
    Column("idempotency_key", Text, nullable=False),
    Column("metadata", json_type, nullable=False, server_default=text("'{}'::jsonb")),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.current_timestamp()),
    Column("updated_at", DateTime(timezone=True), nullable=False, server_default=func.current_timestamp()),
    Column("paid_at", DateTime(timezone=True), nullable=True),
    CheckConstraint("status IN ('pending', 'paid', 'cancelled', 'expired', 'failed')", name="payment_orders_status"),
    CheckConstraint("amount_minor > 0", name="payment_orders_amount_positive"),
    CheckConstraint("requested_period_days > 0", name="payment_orders_requested_period_days_positive"),
    CheckConstraint("btrim(provider) <> ''", name="payment_orders_provider_not_blank"),
    CheckConstraint("btrim(currency) <> ''", name="payment_orders_currency_not_blank"),
)
Index("uq_payment_orders_idempotency_key", payment_orders.c.idempotency_key, unique=True)
Index("idx_payment_orders_user_id", payment_orders.c.user_id)
Index("idx_payment_orders_tariff_id", payment_orders.c.tariff_id)
Index("idx_payment_orders_status", payment_orders.c.status)
Index("idx_payment_orders_provider", payment_orders.c.provider)
Index("idx_payment_orders_created_at", payment_orders.c.created_at)

payment_attempts = Table(
    "payment_attempts",
    metadata,
    Column("payment_attempt_id", BigInteger, Identity(always=True), primary_key=True),
    Column(
        "payment_order_id",
        BigInteger,
        ForeignKey("payment_orders.payment_order_id", ondelete="CASCADE"),
        nullable=False,
    ),
    Column("provider", Text, nullable=False),
    Column("provider_payment_id", Text, nullable=True),
    Column("status", Text, nullable=False),
    Column("payment_url", Text, nullable=True),
    Column("payload", json_type, nullable=False, server_default=text("'{}'::jsonb")),
    Column("creation_claimed_at", DateTime(timezone=True), nullable=True),
    Column("creation_lease_expires_at", DateTime(timezone=True), nullable=True),
    Column("creation_lease_token", UUID(as_uuid=True), nullable=True),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.current_timestamp()),
    Column("updated_at", DateTime(timezone=True), nullable=False, server_default=func.current_timestamp()),
    CheckConstraint(
        "status IN ('created', 'pending', 'authorized', 'paid', 'failed', 'expired', 'cancelled')",
        name="payment_attempts_status",
    ),
    CheckConstraint("btrim(provider) <> ''", name="payment_attempts_provider_not_blank"),
)
Index(
    "uq_payment_attempts_provider_payment_id",
    payment_attempts.c.provider,
    payment_attempts.c.provider_payment_id,
    unique=True,
    postgresql_where=text("provider_payment_id IS NOT NULL"),
)
Index("idx_payment_attempts_payment_order_id", payment_attempts.c.payment_order_id)
Index("idx_payment_attempts_provider", payment_attempts.c.provider)
Index("idx_payment_attempts_status", payment_attempts.c.status)
Index(
    "uq_payment_attempts_one_creation_claim_per_order",
    payment_attempts.c.payment_order_id,
    unique=True,
    postgresql_where=text("status = 'created'"),
)

payment_events = Table(
    "payment_events",
    metadata,
    Column("payment_event_id", BigInteger, Identity(always=True), primary_key=True),
    Column(
        "payment_order_id",
        BigInteger,
        ForeignKey("payment_orders.payment_order_id", ondelete="CASCADE"),
        nullable=True,
    ),
    Column(
        "payment_attempt_id",
        BigInteger,
        ForeignKey("payment_attempts.payment_attempt_id", ondelete="CASCADE"),
        nullable=True,
    ),
    Column("provider", Text, nullable=False),
    Column("event_type", Text, nullable=False),
    Column("event_key", Text, nullable=False),
    Column("provider_payment_id", Text, nullable=True),
    Column("reported_payment_order_id", BigInteger, nullable=True),
    Column("payment_status", Text, nullable=True),
    Column("amount_minor", BigInteger, nullable=True),
    Column("currency", Text, nullable=True),
    Column("status", Text, nullable=False),
    Column("payload", json_type, nullable=False, server_default=text("'{}'::jsonb")),
    Column("occurred_at", DateTime(timezone=True), nullable=False),
    Column("received_at", DateTime(timezone=True), nullable=False, server_default=func.current_timestamp()),
    Column("processed_at", DateTime(timezone=True), nullable=True),
    Column("error_message", Text, nullable=True),
    CheckConstraint("status IN ('received', 'processing', 'processed', 'ignored', 'failed')", name="payment_events_status"),
)
Index("uq_payment_events_provider_event_key", payment_events.c.provider, payment_events.c.event_key, unique=True)
Index("idx_payment_events_payment_order_id", payment_events.c.payment_order_id)
Index("idx_payment_events_payment_attempt_id", payment_events.c.payment_attempt_id)
Index("idx_payment_events_provider", payment_events.c.provider)
Index("idx_payment_events_status", payment_events.c.status)

provider_transactions = Table(
    "provider_transactions",
    metadata,
    Column("provider_transaction_id", BigInteger, Identity(always=True), primary_key=True),
    Column(
        "payment_order_id",
        BigInteger,
        ForeignKey("payment_orders.payment_order_id", ondelete="CASCADE"),
        nullable=False,
    ),
    Column(
        "payment_attempt_id",
        BigInteger,
        ForeignKey("payment_attempts.payment_attempt_id", ondelete="CASCADE"),
        nullable=True,
    ),
    Column("provider", Text, nullable=False),
    Column("transaction_type", Text, nullable=False),
    Column("provider_transaction_key", Text, nullable=False),
    Column("transaction_status", Text, nullable=False),
    Column("amount_minor", BigInteger, nullable=False),
    Column("currency", Text, nullable=False),
    Column("payload", json_type, nullable=False, server_default=text("'{}'::jsonb")),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.current_timestamp()),
    CheckConstraint("amount_minor >= 0", name="provider_transactions_amount_non_negative"),
)
Index(
    "uq_provider_transactions_key",
    provider_transactions.c.provider,
    provider_transactions.c.provider_transaction_key,
    unique=True,
)
Index("idx_provider_transactions_payment_order_id", provider_transactions.c.payment_order_id)
Index("idx_provider_transactions_provider", provider_transactions.c.provider)

webhook_inbox = Table(
    "webhook_inbox",
    metadata,
    Column("webhook_inbox_id", BigInteger, Identity(always=True), primary_key=True),
    Column("provider", Text, nullable=False),
    Column("event_key", Text, nullable=False),
    Column("headers", json_type, nullable=False, server_default=text("'{}'::jsonb")),
    Column("payload", json_type, nullable=False, server_default=text("'{}'::jsonb")),
    Column("status", Text, nullable=False),
    Column("received_at", DateTime(timezone=True), nullable=False, server_default=func.current_timestamp()),
    Column("processed_at", DateTime(timezone=True), nullable=True),
    Column("error_message", Text, nullable=True),
    CheckConstraint("status IN ('received', 'processing', 'processed', 'ignored', 'failed')", name="webhook_inbox_status"),
)
Index("uq_webhook_inbox_provider_event", webhook_inbox.c.provider, webhook_inbox.c.event_key, unique=True)
Index("idx_webhook_inbox_status", webhook_inbox.c.status)
Index("idx_webhook_inbox_received_at", webhook_inbox.c.received_at)

outbox_events = Table(
    "outbox_events",
    metadata,
    Column("outbox_event_id", BigInteger, Identity(always=True), primary_key=True),
    Column("event_name", Text, nullable=False),
    Column("aggregate_type", Text, nullable=False),
    Column("aggregate_id", BigInteger, nullable=False),
    Column("status", Text, nullable=False),
    Column("payload", json_type, nullable=False, server_default=text("'{}'::jsonb")),
    Column("available_at", DateTime(timezone=True), nullable=False, server_default=func.current_timestamp()),
    Column("published_at", DateTime(timezone=True), nullable=True),
    Column("attempts", Integer, nullable=False, server_default=text("0")),
    Column("last_error", Text, nullable=True),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.current_timestamp()),
    CheckConstraint("status IN ('pending', 'published', 'failed')", name="outbox_events_status"),
    CheckConstraint("attempts >= 0", name="outbox_events_attempts_non_negative"),
)
Index("idx_outbox_events_status_available_at", outbox_events.c.status, outbox_events.c.available_at)


nodes = Table(
    "nodes",
    metadata,
    Column("node_id", BigInteger, Identity(always=True), primary_key=True),
    Column("node_key", Text, nullable=False),
    Column("display_name", Text, nullable=False),
    Column("api_base_url", Text, nullable=False),
    Column("status", Text, nullable=False, server_default=text("'unknown'")),
    Column("is_enabled", Boolean, nullable=False, server_default=text("true")),
    Column("selection_weight", Integer, nullable=False, server_default=text("100")),
    Column("last_seen_at", DateTime(timezone=True), nullable=True),
    Column("last_checked_at", DateTime(timezone=True), nullable=True),
    Column("last_failed_at", DateTime(timezone=True), nullable=True),
    Column("last_error", Text, nullable=True),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.current_timestamp()),
    Column("updated_at", DateTime(timezone=True), nullable=False, server_default=func.current_timestamp()),
    UniqueConstraint("node_key", name="uq_nodes_node_key"),
    CheckConstraint("btrim(node_key) <> ''", name="nodes_node_key_not_blank"),
    CheckConstraint("btrim(display_name) <> ''", name="nodes_display_name_not_blank"),
    CheckConstraint("btrim(api_base_url) <> ''", name="nodes_api_base_url_not_blank"),
    CheckConstraint("status IN ('unknown', 'online', 'offline', 'degraded')", name="nodes_status"),
    CheckConstraint("selection_weight > 0", name="nodes_selection_weight_positive"),
)
Index("idx_nodes_status", nodes.c.status)
Index("idx_nodes_is_enabled", nodes.c.is_enabled)
Index("idx_nodes_last_seen_at", nodes.c.last_seen_at)

node_credentials = Table(
    "node_credentials",
    metadata,
    Column("node_credential_id", BigInteger, Identity(always=True), primary_key=True),
    Column("node_id", BigInteger, ForeignKey("nodes.node_id", onupdate="RESTRICT", ondelete="CASCADE"), nullable=False),
    Column("key_id", Text, nullable=False),
    Column("shared_secret", Text, nullable=False),
    Column("is_active", Boolean, nullable=False, server_default=text("true")),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.current_timestamp()),
    Column("expires_at", DateTime(timezone=True), nullable=True),
    UniqueConstraint("node_id", "key_id", name="uq_node_credentials_node_key_id"),
    CheckConstraint("btrim(key_id) <> ''", name="node_credentials_key_id_not_blank"),
    CheckConstraint("btrim(shared_secret) <> ''", name="node_credentials_shared_secret_not_blank"),
)
Index(
    "uq_node_credentials_one_active_per_node",
    node_credentials.c.node_id,
    unique=True,
    postgresql_where=text("is_active = true"),
)
Index("idx_node_credentials_node_id", node_credentials.c.node_id)

node_status = Table(
    "node_status",
    metadata,
    Column("node_id", BigInteger, ForeignKey("nodes.node_id", onupdate="RESTRICT", ondelete="CASCADE"), primary_key=True),
    Column("health_status", Text, nullable=False, server_default=text("'unknown'")),
    Column("agent_version", Text, nullable=True),
    Column("capabilities", json_type, nullable=False, server_default=text("'{}'::jsonb")),
    Column("metrics", json_type, nullable=False, server_default=text("'{}'::jsonb")),
    Column("status_payload", json_type, nullable=False, server_default=text("'{}'::jsonb")),
    Column("inbounds", json_type, nullable=False, server_default=text("'[]'::jsonb")),
    Column("last_seen_at", DateTime(timezone=True), nullable=True),
    Column("last_checked_at", DateTime(timezone=True), nullable=True),
    Column("last_failed_at", DateTime(timezone=True), nullable=True),
    Column("active_clients", Integer, nullable=True),
    Column("max_clients", Integer, nullable=True),
    Column("probe_lease_token", UUID(as_uuid=True), nullable=True),
    Column("probe_lease_expires_at", DateTime(timezone=True), nullable=True),
    Column("updated_at", DateTime(timezone=True), nullable=False, server_default=func.current_timestamp()),
    CheckConstraint("health_status IN ('unknown', 'online', 'offline', 'degraded')", name="node_status_health_status"),
    CheckConstraint("active_clients IS NULL OR active_clients >= 0", name="node_status_active_clients_nonnegative"),
    CheckConstraint("max_clients IS NULL OR max_clients > 0", name="node_status_max_clients_positive"),
    CheckConstraint("(probe_lease_token IS NULL) = (probe_lease_expires_at IS NULL)", name="node_status_probe_lease_pair"),
)
Index("idx_node_status_health_status", node_status.c.health_status)
Index("idx_node_status_last_seen_at", node_status.c.last_seen_at)
Index("idx_node_status_last_checked_at", node_status.c.last_checked_at)
Index("idx_node_status_probe_lease_expires_at", node_status.c.probe_lease_expires_at)

panel_provision_tasks = Table(
    "panel_provision_tasks",
    metadata,
    Column("panel_provision_task_id", BigInteger, Identity(always=True), primary_key=True),
    Column(
        "vpn_configuration_id",
        BigInteger,
        ForeignKey("vpn_configurations.vpn_configuration_id", onupdate="RESTRICT", ondelete="CASCADE"),
        nullable=False,
    ),
    Column(
        "subscription_id",
        BigInteger,
        ForeignKey("subscriptions.subscription_id", onupdate="RESTRICT", ondelete="CASCADE"),
        nullable=False,
    ),
    Column("status", Text, nullable=False, server_default=text("'pending'")),
    Column("idempotency_key", Text, nullable=False),
    Column("payload", json_type, nullable=False, server_default=text("'{}'::jsonb")),
    Column("vpn_generation", Integer, nullable=False, server_default=text("1")),
    Column("attempts", Integer, nullable=False, server_default=text("0")),
    Column("max_attempts", Integer, nullable=False, server_default=text("5")),
    Column("next_retry_at", DateTime(timezone=True), nullable=False, server_default=func.current_timestamp()),
    Column("last_error", Text, nullable=True),
    Column("claimed_at", DateTime(timezone=True), nullable=True),
    Column("lease_expires_at", DateTime(timezone=True), nullable=True),
    Column("lease_token", UUID(as_uuid=True), nullable=True),
    Column("compensation_required", Boolean, nullable=False, server_default=text("false")),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.current_timestamp()),
    Column("updated_at", DateTime(timezone=True), nullable=False, server_default=func.current_timestamp()),
    Column("completed_at", DateTime(timezone=True), nullable=True),
    UniqueConstraint("vpn_configuration_id", name="uq_panel_provision_tasks_vpn_configuration_id"),
    UniqueConstraint("idempotency_key", name="uq_panel_provision_tasks_idempotency_key"),
    CheckConstraint(
        "status IN ('pending', 'in_progress', 'succeeded', 'failed', 'cancelled')",
        name="panel_provision_tasks_status",
    ),
    CheckConstraint("attempts >= 0", name="panel_provision_tasks_attempts_non_negative"),
    CheckConstraint("max_attempts > 0", name="panel_provision_tasks_max_attempts_positive"),
    CheckConstraint("vpn_generation > 0", name="panel_provision_tasks_vpn_generation_positive"),
)
Index("idx_panel_provision_tasks_status_next_retry_at", panel_provision_tasks.c.status, panel_provision_tasks.c.next_retry_at)
Index("idx_panel_provision_tasks_status_lease_expires_at", panel_provision_tasks.c.status, panel_provision_tasks.c.lease_expires_at)

panel_revoke_tasks = Table(
    "panel_revoke_tasks",
    metadata,
    Column("panel_revoke_task_id", BigInteger, Identity(always=True), primary_key=True),
    Column("task_uuid", UUID(as_uuid=True), nullable=False),
    Column(
        "vpn_configuration_id",
        BigInteger,
        ForeignKey("vpn_configurations.vpn_configuration_id", onupdate="RESTRICT", ondelete="CASCADE"),
        nullable=False,
    ),
    Column(
        "subscription_id",
        BigInteger,
        ForeignKey("subscriptions.subscription_id", onupdate="RESTRICT", ondelete="CASCADE"),
        nullable=False,
    ),
    Column("vpn_generation", Integer, nullable=False),
    Column("status", Text, nullable=False, server_default=text("'pending'")),
    Column("idempotency_key", Text, nullable=False),
    Column("payload", json_type, nullable=False, server_default=text("'{}'::jsonb")),
    Column("attempts", Integer, nullable=False, server_default=text("0")),
    Column("max_attempts", Integer, nullable=False, server_default=text("5")),
    Column("next_retry_at", DateTime(timezone=True), nullable=False, server_default=func.current_timestamp()),
    Column("last_error", Text, nullable=True),
    Column("claimed_at", DateTime(timezone=True), nullable=True),
    Column("lease_expires_at", DateTime(timezone=True), nullable=True),
    Column("lease_token", UUID(as_uuid=True), nullable=True),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.current_timestamp()),
    Column("updated_at", DateTime(timezone=True), nullable=False, server_default=func.current_timestamp()),
    Column("completed_at", DateTime(timezone=True), nullable=True),
    UniqueConstraint("task_uuid", name="uq_panel_revoke_tasks_task_uuid"),
    UniqueConstraint("idempotency_key", name="uq_panel_revoke_tasks_idempotency_key"),
    CheckConstraint(
        "status IN ('pending', 'in_progress', 'succeeded', 'failed', 'cancelled')",
        name="panel_revoke_tasks_status",
    ),
    CheckConstraint("attempts >= 0", name="panel_revoke_tasks_attempts_non_negative"),
    CheckConstraint("max_attempts > 0", name="panel_revoke_tasks_max_attempts_positive"),
    CheckConstraint("vpn_generation > 0", name="panel_revoke_tasks_vpn_generation_positive"),
)
Index("idx_panel_revoke_tasks_status_next_retry_at", panel_revoke_tasks.c.status, panel_revoke_tasks.c.next_retry_at)
Index("idx_panel_revoke_tasks_status_lease_expires_at", panel_revoke_tasks.c.status, panel_revoke_tasks.c.lease_expires_at)
Index("idx_panel_revoke_tasks_vpn_generation", panel_revoke_tasks.c.vpn_configuration_id, panel_revoke_tasks.c.vpn_generation)
Index(
    "uq_panel_revoke_tasks_vpn_generation",
    panel_revoke_tasks.c.vpn_configuration_id,
    panel_revoke_tasks.c.vpn_generation,
    unique=True,
)


node_tasks = Table(
    "node_tasks",
    metadata,
    Column("node_task_id", BigInteger, Identity(always=True), primary_key=True),
    Column("task_uuid", UUID(as_uuid=True), nullable=False),
    Column("node_id", BigInteger, ForeignKey("nodes.node_id", onupdate="RESTRICT", ondelete="RESTRICT"), nullable=False),
    Column(
        "vpn_configuration_id",
        BigInteger,
        ForeignKey("vpn_configurations.vpn_configuration_id", onupdate="RESTRICT", ondelete="CASCADE"),
        nullable=True,
    ),
    Column(
        "subscription_id",
        BigInteger,
        ForeignKey("subscriptions.subscription_id", onupdate="RESTRICT", ondelete="CASCADE"),
        nullable=True,
    ),
    Column("vpn_generation", Integer, nullable=True),
    Column("operation", Text, nullable=False),
    Column("status", Text, nullable=False, server_default=text("'pending'")),
    Column("idempotency_key", Text, nullable=False),
    Column("payload", json_type, nullable=False, server_default=text("'{}'::jsonb")),
    Column("response_payload", json_type, nullable=True),
    Column("remote_client_ref", Text, nullable=True),
    Column("attempts", Integer, nullable=False, server_default=text("0")),
    Column("max_attempts", Integer, nullable=False, server_default=text("5")),
    Column("next_retry_at", DateTime(timezone=True), nullable=False, server_default=func.current_timestamp()),
    Column("last_error", Text, nullable=True),
    Column("claimed_at", DateTime(timezone=True), nullable=True),
    Column("lease_expires_at", DateTime(timezone=True), nullable=True),
    Column("lease_token", UUID(as_uuid=True), nullable=True),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.current_timestamp()),
    Column("updated_at", DateTime(timezone=True), nullable=False, server_default=func.current_timestamp()),
    Column("completed_at", DateTime(timezone=True), nullable=True),
    Column("journal_retired_at", DateTime(timezone=True), nullable=True),
    UniqueConstraint("task_uuid", name="uq_node_tasks_task_uuid"),
    UniqueConstraint("idempotency_key", name="uq_node_tasks_idempotency_key"),
    CheckConstraint("operation IN ('provision_client', 'revoke_client', 'sync_status')", name="node_tasks_operation"),
    CheckConstraint("status IN ('pending', 'in_progress', 'succeeded', 'failed', 'cancelled')", name="node_tasks_status"),
    CheckConstraint("attempts >= 0", name="node_tasks_attempts_non_negative"),
    CheckConstraint("max_attempts > 0", name="node_tasks_max_attempts_positive"),
    CheckConstraint("vpn_generation IS NULL OR vpn_generation > 0", name="node_tasks_vpn_generation_positive"),
)
Index("idx_node_tasks_node_id", node_tasks.c.node_id)
Index("idx_node_tasks_status_next_retry_at", node_tasks.c.status, node_tasks.c.next_retry_at)
Index("idx_node_tasks_status_lease_expires_at", node_tasks.c.status, node_tasks.c.lease_expires_at)
Index("idx_node_tasks_vpn_configuration_id", node_tasks.c.vpn_configuration_id)
Index(
    "uq_node_tasks_vpn_operation_generation",
    node_tasks.c.vpn_configuration_id,
    node_tasks.c.operation,
    node_tasks.c.vpn_generation,
    unique=True,
    postgresql_where=text("vpn_configuration_id IS NOT NULL"),
)
Index(
    "idx_node_tasks_terminal_unretired",
    node_tasks.c.node_task_id,
    postgresql_where=text("status IN ('succeeded','failed','cancelled') AND journal_retired_at IS NULL"),
)

node_task_attempts = Table(
    "node_task_attempts",
    metadata,
    Column("node_task_attempt_id", BigInteger, Identity(always=True), primary_key=True),
    Column("node_task_id", BigInteger, ForeignKey("node_tasks.node_task_id", onupdate="RESTRICT", ondelete="CASCADE"), nullable=False),
    Column("attempt_no", Integer, nullable=False),
    Column("status", Text, nullable=False),
    Column("request_payload", json_type, nullable=False, server_default=text("'{}'::jsonb")),
    Column("response_payload", json_type, nullable=True),
    Column("error_message", Text, nullable=True),
    Column("started_at", DateTime(timezone=True), nullable=False, server_default=func.current_timestamp()),
    Column("finished_at", DateTime(timezone=True), nullable=True),
    CheckConstraint("attempt_no > 0", name="node_task_attempts_attempt_no_positive"),
    CheckConstraint("status IN ('started', 'succeeded', 'failed')", name="node_task_attempts_status"),
    UniqueConstraint("node_task_id", "attempt_no", name="uq_node_task_attempts_node_task_attempt_no"),
)
Index("idx_node_task_attempts_node_task_id", node_task_attempts.c.node_task_id)

maintenance_leases = Table(
    "maintenance_leases",
    metadata,
    Column("lease_name", Text, primary_key=True),
    Column("owner_token", UUID(as_uuid=True), nullable=False),
    Column("lease_expires_at", DateTime(timezone=True), nullable=False),
    Column("updated_at", DateTime(timezone=True), nullable=False, server_default=func.current_timestamp()),
)

audit_events = Table(
    "audit_events",
    metadata,
    Column("audit_event_id", BigInteger, Identity(always=True), primary_key=True),
    Column("event_name", Text, nullable=False),
    Column("aggregate_type", Text, nullable=False),
    Column("aggregate_id", BigInteger, nullable=False),
    Column("payload", json_type, nullable=False, server_default=text("'{}'::jsonb")),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.current_timestamp()),
    Column("legacy_outbox_event_id", BigInteger, nullable=True, unique=True),
)
Index("idx_audit_events_aggregate", audit_events.c.aggregate_type, audit_events.c.aggregate_id, audit_events.c.created_at.desc())
Index("idx_audit_events_name_created", audit_events.c.event_name, audit_events.c.created_at.desc())


payment_effects = Table(
    "payment_effects",
    metadata,
    Column("provider", Text, primary_key=True),
    Column("kind", Text, primary_key=True),
    Column("operation_id", Text, primary_key=True),
    Column("provider_transaction_id", BigInteger,
           ForeignKey("provider_transactions.provider_transaction_id", ondelete="RESTRICT"), nullable=False, unique=True),
    CheckConstraint("kind IN ('payment_paid','refund_succeeded')", name="kind"),
    CheckConstraint("btrim(operation_id) <> ''", name="operation_id"),
)

payment_cases = Table(
    "payment_cases",
    metadata,
    Column("payment_case_id", BigInteger, Identity(always=True), primary_key=True),
    Column("case_key", Text, nullable=False),
    Column("kind", Text, nullable=False),
    Column("provider", Text, nullable=False),
    Column("provider_payment_id", Text),
    Column("provider_refund_id", Text),
    Column("payment_order_id", BigInteger, ForeignKey("payment_orders.payment_order_id", ondelete="RESTRICT")),
    Column("payment_attempt_id", BigInteger, ForeignKey("payment_attempts.payment_attempt_id", ondelete="RESTRICT")),
    Column("payment_event_id", BigInteger, ForeignKey("payment_events.payment_event_id", ondelete="RESTRICT")),
    Column("details", json_type, nullable=False, server_default=text("'{}'::jsonb")),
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
Index("uq_payment_cases_open", payment_cases.c.case_key, unique=True, postgresql_where=text("status <> 'closed'"))
Index("idx_payment_cases_order", payment_cases.c.payment_order_id)
Index("idx_payment_cases_external", payment_cases.c.provider, payment_cases.c.provider_payment_id)
Index("idx_payment_cases_refund", payment_cases.c.provider, payment_cases.c.provider_refund_id)
Index("idx_payment_cases_due", payment_cases.c.due_at, payment_cases.c.payment_case_id,
      postgresql_where=text("status <> 'closed' AND notified_at IS NULL"))
Index("idx_payment_events_unmatched", payment_events.c.provider, payment_events.c.provider_payment_id,
      postgresql_where=text("status = 'processing' AND payment_attempt_id IS NULL"))


payment_checks = Table(
    "payment_checks",
    metadata,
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
Index("idx_payment_checks_due", payment_checks.c.next_check_at, payment_checks.c.payment_order_id,
      postgresql_where=text("status IN ('waiting','running')"))
Index("idx_payment_checks_leases", payment_checks.c.lease_expires_at, postgresql_where=text("status = 'running'"))


payment_check_requests = Table(
    "payment_check_requests",
    metadata,
    Column("payment_order_id", BigInteger, ForeignKey("payment_checks.payment_order_id", ondelete="CASCADE"), primary_key=True),
    Column("request_id", UUID(as_uuid=True), primary_key=True),
    Column("requested_at", DateTime(timezone=True), nullable=False),
)
Index("idx_payment_check_requests_time", payment_check_requests.c.requested_at)


payment_refund_scans = Table(
    "payment_refund_scans",
    metadata,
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
payment_refund_requests = Table(
    "payment_refund_requests",
    metadata,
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
Index("uq_payment_refund_pending", payment_refund_requests.c.payment_attempt_id, unique=True,
      postgresql_where=text("status = 'waiting'"))
Index("uq_payment_refund_external", payment_refund_requests.c.provider, payment_refund_requests.c.provider_refund_id, unique=True,
      postgresql_where=text("provider_refund_id IS NOT NULL"))
Index("idx_payment_refund_requests_order", payment_refund_requests.c.payment_order_id)


payment_report_cursor = Table(
    "payment_report_cursor",
    metadata,
    Column("singleton", Boolean, primary_key=True),
    Column("next_start", DateTime(timezone=True), nullable=False),
    CheckConstraint("singleton", name="singleton"),
)


payment_reports = Table(
    "payment_reports",
    metadata,
    Column("period_start", DateTime(timezone=True), primary_key=True),
    Column("period_end", DateTime(timezone=True), nullable=False),
    Column("generated_at", DateTime(timezone=True), nullable=False),
    Column("totals", json_type, nullable=False),
    Column("statement_checked", Boolean, nullable=False, server_default=text("false")),
    Column("findings", Integer, nullable=False),
    CheckConstraint("period_end > period_start AND findings >= 0", name="window"),
)
Index("idx_payment_events_occurred", payment_events.c.occurred_at)
Index("idx_payment_orders_paid", payment_orders.c.paid_at, postgresql_where=text("paid_at IS NOT NULL"))
Index("idx_subscription_periods_created", subscription_periods.c.created_at)
Index("idx_provider_transactions_created", provider_transactions.c.created_at)


payment_case_actions = Table(
    "payment_case_actions",
    metadata,
    Column("request_id", UUID(as_uuid=True), primary_key=True),
    Column("payment_case_id", BigInteger, ForeignKey("payment_cases.payment_case_id", ondelete="RESTRICT"), nullable=False),
    Column("operator", Text, nullable=False),
    Column("action", Text, nullable=False),
    Column("assignee", Text),
    Column("reason", Text, nullable=False),
    Column("created_at", DateTime(timezone=True), nullable=False),
    CheckConstraint("action IN ('take','retry','transfer','close') AND btrim(reason) <> ''", name="case_action"),
)
Index("idx_payment_case_actions_case", payment_case_actions.c.payment_case_id, payment_case_actions.c.created_at)

payment_duty_alerts = Table(
    "payment_duty_alerts",
    metadata,
    Column("payment_case_id", BigInteger, ForeignKey("payment_cases.payment_case_id", ondelete="RESTRICT"), primary_key=True),
    Column("assignee", Text, nullable=False),
    Column("created_at", DateTime(timezone=True), nullable=False),
)
Index("idx_payment_duty_alerts_created", payment_duty_alerts.c.created_at)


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
    Column("delivery_due_at", DateTime(timezone=True)),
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
