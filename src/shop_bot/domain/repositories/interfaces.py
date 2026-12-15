from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime
from types import TracebackType
from typing import Any, Protocol, Self
from uuid import UUID

from shop_bot.domain.payments.models import LedgerResult
from shop_bot.domain.audit import AuditAggregateType, AuditEventName
from shop_bot.domain.entities import (
    Node,
    NodeTask,
    PanelProvisionTask,
    PanelRevokeTask,
    PaymentAttempt,
    PaymentEvent,
    PaymentOrder,
    Subscription,
    SubscriptionPeriod,
    Tariff,
    User,
    VpnConfiguration,
)
from shop_bot.domain.entities.vpn_expiry import VpnExpiryState, VpnExpiryTask
from shop_bot.domain.node_health import NodeProbeClaim
from shop_bot.domain.reconciliation import ReconciliationAnomaly

Row = Mapping[str, Any]


class UserRepository(Protocol):
    async def get_user_by_contact(self, contact_type: str, contact_value: str) -> Row | None: ...

    async def get_entity_by_contact(self, contact_type: str, contact_value: str) -> User | None: ...

    async def register_telegram_entity(
        self,
        telegram_id: int,
        username: str | None,
        name_or_nick: str,
    ) -> User: ...


class AdminRepository(Protocol):
    async def pilot_summary(self, contacts: list[str], now: datetime) -> Row: ...

    async def get_tariff_entity(self, tariff_id: int, *, lock: bool = False) -> Tariff | None: ...

    async def list_tariffs(self, *, include_disabled: bool = True) -> list[Row]: ...

    async def create_tariff(
        self,
        tariff_name: str,
        price_minor: int,
        currency: str,
        period_days: int,
        description: str | None,
        is_enabled: bool = True,
    ) -> Row: ...


class SubscriptionRepository(Protocol):
    async def account_state(self, user_id: int) -> Row: ...

    async def period_history(self, user_id: int, before: int | None, limit: int) -> list[Row]: ...

    async def access_until(self, subscription_id: int, now: datetime) -> datetime | None: ...

    async def get_current_access_for_user(
        self, user_id: int, now: datetime, *, include_scheduled: bool = False
    ) -> Row | None: ...

    async def get_entity(
        self,
        subscription_id: int,
        *,
        for_update: bool = False,
    ) -> Subscription | None: ...

    async def get_active_entity_for_user(
        self,
        user_id: int,
        *,
        for_update: bool = False,
    ) -> Subscription | None: ...

    async def get_last_period_entity(
        self,
        subscription_id: int,
        *,
        for_update: bool = False,
    ) -> SubscriptionPeriod | None: ...

    async def get_current_period_entity(
        self,
        subscription_id: int,
        now: datetime,
    ) -> SubscriptionPeriod | None: ...

    async def add_entity(self, subscription: Subscription) -> Subscription: ...

    async def save_entity(self, subscription: Subscription) -> None: ...

    async def add_period_entity(self, period: SubscriptionPeriod) -> SubscriptionPeriod: ...

    async def get_period_by_payment_order_id(
        self, payment_order_id: int, *, for_update: bool = False
    ) -> SubscriptionPeriod | None: ...

    async def save_period_entity(self, period: SubscriptionPeriod) -> None: ...

    async def has_funded_period_after(self, subscription_id: int, now: datetime) -> bool: ...

    async def list_subscriptions(
        self, limit: int = 100, offset: int = 0, *, now: datetime | None = None
    ) -> list[Row]: ...


class FinanceRepository(Protocol):
    async def get(self, case_id: int, *, lock: bool = False) -> Row | None: ...
    async def search(self, *, query: str, state: str, limit: int, offset: int) -> list[Row]: ...
    async def history(self, case: Row) -> dict[str, Any]: ...
    async def register_action(self, request_id: UUID, values: Row, now: datetime) -> bool: ...
    async def amend(self, case_id: int, **values: Any) -> Row: ...
    async def alert(self, now: datetime) -> list[Row]: ...
    async def summary(self, now: datetime) -> dict[str, Any]: ...

    async def report(
        self, *, key: str, kind: str, provider: str, now: datetime, details: dict[str, Any],
        order_id: int | None = None, attempt_id: int | None = None,
        payment_id: str | None = None, refund_id: str | None = None, event_id: int | None = None,
    ) -> int: ...

    async def resolve(self, key: str, *, now: datetime, reason: str) -> None: ...


class PaymentCheckRepository(Protocol):
    async def request(self, order_id: int, request_id: UUID, *, now: datetime, operator: bool = False) -> bool: ...
    async def for_owner(
        self, user_id: int, *, before: int | None = None, order_id: int | None = None, lock: bool = False,
    ) -> list[Mapping[str, Any]]: ...
    async def schedule(self, order_id: int, attempt_id: int, *, now: datetime, due: datetime) -> None: ...
    async def get(self, order_id: int, *, for_update: bool = False) -> Mapping[str, Any] | None: ...
    async def claim(
        self, *, now: datetime, limit: int, lease_seconds: int, order_id: int | None = None,
    ) -> list[Mapping[str, Any]]: ...
    async def finish(
        self, order_id: int, token: UUID, *, now: datetime, status: str, reason: str, due: datetime | None,
    ) -> bool: ...


class RefundRepository(Protocol):
    async def has_effect(
        self, provider: str, refund_id: str, *, attempt_id: int, amount_minor: int, currency: str,
    ) -> bool: ...
    async def claim_scan(self, provider: str, *, now: datetime, lease_seconds: int) -> Row | None: ...
    async def get_scan(self, provider: str) -> Row | None: ...
    async def finish_scan(
        self, row: Row, *, now: datetime, cursor: str | None = None, issue: str | None = None,
    ) -> None: ...
    async def get_request(self, request_id: UUID, *, lock: bool = False) -> Row | None: ...
    async def add_request(self, values: Row) -> Row: ...
    async def change_request(self, request_id: UUID, **values: Any) -> Row: ...
    async def match(
        self, provider: str, refund_id: str, *, attempt_id: int, amount_minor: int, currency: str,
        event_id: int, now: datetime,
    ) -> str | None: ...


class PaymentReportRepository(Protocol):
    async def next_start(self, initial: datetime) -> datetime: ...
    async def compare(self, start: datetime, stop: datetime) -> tuple[list[dict[str, Any]], list[Row]]: ...
    async def save(
        self, start: datetime, stop: datetime, *, now: datetime, totals: list[dict[str, Any]], findings: int, statement_checked: bool,
    ) -> None: ...


class PaymentRepository(Protocol):
    async def get_order_entity(
        self,
        order_id: int,
        *,
        for_update: bool = False,
    ) -> PaymentOrder | None: ...

    async def confirmed_operations(self, order_id: int) -> list[Row]: ...

    async def get_order_entity_by_idempotency(self, idempotency_key: str) -> PaymentOrder | None: ...

    async def get_order(self, order_id: int, *, for_update: bool = False) -> Row | None: ...

    async def list_orders(self, limit: int = 100, offset: int = 0) -> list[Row]: ...

    async def add_order_entity(self, order: PaymentOrder) -> PaymentOrder: ...

    async def save_order_entity(self, order: PaymentOrder) -> None: ...

    async def get_attempt_entity(
        self, payment_attempt_id: int, *, for_update: bool = False
    ) -> PaymentAttempt | None: ...

    async def get_latest_attempt_entity(self, payment_order_id: int) -> PaymentAttempt | None: ...

    async def get_latest_attempt(self, payment_order_id: int) -> Row | None: ...

    async def get_attempt_entity_by_provider_payment_id(
        self,
        provider: str,
        provider_payment_id: str,
    ) -> PaymentAttempt | None: ...

    async def add_attempt_entity(self, attempt: PaymentAttempt) -> PaymentAttempt: ...

    async def save_attempt_entity(self, attempt: PaymentAttempt) -> None: ...

    async def get_event_entity(
        self,
        payment_event_id: int,
        *,
        for_update: bool = False,
    ) -> PaymentEvent | None: ...

    async def create_payment_event(
        self,
        *,
        payment_order_id: int | None,
        payment_attempt_id: int | None,
        provider: str,
        event_type: str,
        event_key: str,
        status: str,
        payload: dict[str, Any],
        occurred_at: datetime,
        provider_payment_id: str | None = None,
        reported_payment_order_id: int | None = None,
        payment_status: str | None = None,
        amount_minor: int | None = None,
        currency: str | None = None,
    ) -> Row: ...

    async def save_event_entity(self, event: PaymentEvent) -> None: ...

    async def awaiting_link(self, provider: str, payment_id: str) -> list[int]: ...
    async def list_received_payment_event_ids(self, limit: int = 100) -> list[int]: ...

    async def save_webhook_inbox(
        self,
        *,
        provider: str,
        event_key: str,
        headers: dict[str, Any],
        payload: dict[str, Any],
        status: str,
    ) -> tuple[bool, Row]: ...

    async def mark_webhook_inbox_status(
        self,
        webhook_inbox_id: int,
        status: str,
        *,
        processed_at: datetime | None = None,
        error_message: str | None = None,
    ) -> None: ...

    async def create_provider_transaction(
        self,
        *,
        payment_order_id: int,
        payment_attempt_id: int | None,
        provider: str,
        transaction_type: str,
        provider_transaction_key: str,
        transaction_status: str,
        amount_minor: int,
        currency: str,
        payload: dict[str, Any],
        operation_id: str | None = None,
    ) -> LedgerResult: ...

    async def settled_attempt_id(self, payment_order_id: int) -> int | None: ...

    async def sum_provider_transactions(
        self, *, payment_order_id: int, provider: str, transaction_type: str, transaction_status: str,
        payment_attempt_id: int | None = None,
    ) -> int: ...

class ServerRepository(Protocol):
    async def list_servers(self) -> list[Row]: ...

    async def create_server(
        self,
        server_name: str,
        host: str,
        is_enabled: bool = True,
    ) -> Row: ...

    async def list_server_endpoints(self) -> list[Row]: ...

    async def create_server_endpoint(self, **payload: Any) -> Row: ...

    async def get_first_enabled_endpoint(self) -> Row | None: ...

    async def list_node_selection_candidates(
        self,
        *,
        now: datetime | None = None,
        stale_after_seconds: int = 180,
    ) -> list[Row]: ...

    async def lock_nodes_in_order(self, node_ids: tuple[int, ...]) -> tuple[int, ...]: ...

    async def lock_and_revalidate_candidate(
        self,
        node_id: int,
        endpoint_id: int | None = None,
        *,
        now: datetime | None = None,
        stale_after_seconds: int = 180,
    ) -> Row | None: ...


class ExpiryScanRepository(Protocol):
    async def cursor(self) -> int: ...

    async def advance(self, after_id: int) -> None: ...

    async def reserve(self, *, now: datetime, repair: bool, limit: int) -> bool: ...

    async def candidates(
        self, *, direct: bool, node_ids: frozenset[int], after_id: int,
        priority: bool, near: datetime, checked_before: datetime, limit: int,
    ) -> list[int]: ...

    async def summaries(self, ids: list[int]) -> list[Row]: ...

    async def metrics(self, *, now: datetime) -> dict[str, int]: ...


class VpnExpiryRepository(Protocol):
    async def busy(self, configuration_id: int, *, now: datetime) -> bool: ...

    async def current_task(self, state: VpnExpiryState) -> VpnExpiryTask | None: ...

    async def require_read(
        self, snapshot: VpnExpiryState, *, reason: str, now: datetime,
        supersede_attempt: int | None = None,
    ) -> bool: ...

    async def fail(
        self, task_id: int, *, lease_token: UUID, error: str, now: datetime,
    ) -> bool: ...

    async def bind_journal(self, task: VpnExpiryTask, node_id: int) -> bool: ...

    async def list_terminal_unretired_tasks(
        self, *, node_ids: frozenset[int], limit: int = 100,
    ) -> list[VpnExpiryTask]: ...

    async def mark_task_journal_retired(
        self, *, task_id: int, idempotency_key: str, retired_at: datetime,
    ) -> bool: ...

    async def get_state(self, vpn_configuration_id: int) -> VpnExpiryState | None: ...

    async def refresh(self, vpn_configuration_id: int, *, now: datetime) -> VpnExpiryState: ...

    async def get_task(self, task_id: int) -> VpnExpiryTask | None: ...

    async def plan(
        self, vpn_configuration_id: int, *, event_key: str, now: datetime
    ) -> VpnExpiryTask | None: ...

    async def list_due_task_ids(
        self, now: datetime, limit: int = 100, *, direct: bool = True,
        node_ids: frozenset[int] | None = None,
    ) -> list[int]: ...

    async def list_stale_task_ids(
        self, now: datetime, limit: int = 100, *, direct: bool = True,
        node_ids: frozenset[int] | None = None,
    ) -> list[int]: ...

    async def claim(
        self, task_id: int, *, now: datetime, lease_seconds: int = 60
    ) -> VpnExpiryTask | None: ...

    async def complete(
        self, task_id: int, *, lease_token: UUID, observed_expires_at: datetime,
        observed_at: datetime, now: datetime,
    ) -> bool: ...

    async def retry(
        self, task_id: int, *, lease_token: UUID, error: str, next_retry_at: datetime, now: datetime,
    ) -> bool: ...

    async def observe(
        self, vpn_configuration_id: int, *, vpn_generation: int, server_endpoint_id: int,
        expiry_revision: int, observed_expires_at: datetime, observed_at: datetime,
    ) -> bool: ...


class VpnRepository(Protocol):
    async def get_active_configuration_for_user(self, user_id: int, now: datetime) -> Row | None: ...

    async def get_entity(
        self, vpn_configuration_id: int, *, for_update: bool = False
    ) -> VpnConfiguration | None: ...

    async def get_active_entity_for_subscription(
        self,
        subscription_id: int,
    ) -> VpnConfiguration | None: ...

    async def get_latest_entity_for_subscription(
        self,
        subscription_id: int,
    ) -> VpnConfiguration | None: ...

    async def get_configuration_with_endpoint(
        self, vpn_configuration_id: int, *, lock_endpoint: bool = False,
    ) -> Row | None: ...

    async def add_entity(self, configuration: VpnConfiguration) -> VpnConfiguration: ...

    async def save_entity(self, configuration: VpnConfiguration) -> None: ...

    async def get_panel_task_entity(
        self, panel_task_id: int, *, for_update: bool = False
    ) -> PanelProvisionTask | None: ...

    async def get_panel_task_for_configuration(
        self, vpn_configuration_id: int
    ) -> PanelProvisionTask | None: ...

    async def add_panel_task_entity(self, task: PanelProvisionTask) -> PanelProvisionTask: ...

    async def save_panel_task_entity(self, task: PanelProvisionTask) -> None: ...

    async def list_due_panel_task_ids(self, now: datetime, limit: int = 100) -> list[int]: ...

    async def list_stale_panel_task_entities(
        self, now: datetime, limit: int = 100
    ) -> list[PanelProvisionTask]: ...

    async def get_panel_revoke_task_entity(
        self, panel_revoke_task_id: int, *, for_update: bool = False
    ) -> PanelRevokeTask | None: ...

    async def get_panel_revoke_task_for_generation(
        self, vpn_configuration_id: int, vpn_generation: int
    ) -> PanelRevokeTask | None: ...

    async def add_panel_revoke_task_entity(self, task: PanelRevokeTask) -> PanelRevokeTask: ...

    async def save_panel_revoke_task_entity(self, task: PanelRevokeTask) -> None: ...

    async def list_due_panel_revoke_task_ids(self, now: datetime, limit: int = 100) -> list[int]: ...

    async def list_stale_panel_revoke_task_entities(
        self, now: datetime, limit: int = 100
    ) -> list[PanelRevokeTask]: ...

    async def list_configurations(self, limit: int = 100, offset: int = 0) -> list[Row]: ...


class NodeRepository(Protocol):
    async def get_node_entity(self, node_id: int, *, for_update: bool = False) -> Node | None: ...

    async def get_node(self, node_id: int, *, for_update: bool = False) -> Row | None: ...

    async def get_node_operation_state(self, node_id: int) -> Row | None: ...

    async def get_node_by_key(self, node_key: str) -> Row | None: ...

    async def create_node(
        self,
        *,
        node_key: str,
        display_name: str,
        api_base_url: str,
        is_enabled: bool = True,
        selection_weight: int = 100,
        status: str = "unknown",
    ) -> Row: ...

    async def list_nodes(self, limit: int = 100, offset: int = 0) -> list[Row]: ...

    async def list_enabled_nodes(self) -> list[Row]: ...

    async def save_node_entity(self, node: Node) -> None: ...

    async def create_credential(
        self,
        *,
        node_id: int,
        key_id: str,
        shared_secret: str,
        is_active: bool = True,
        expires_at: datetime | None = None,
    ) -> Row: ...

    async def get_active_credential(self, node_id: int) -> Row | None: ...

    async def get_task_entity(
        self,
        node_task_id: int,
        *,
        for_update: bool = False,
    ) -> NodeTask | None: ...

    async def add_task_entity(self, task: NodeTask) -> NodeTask: ...

    async def save_task_entity(self, task: NodeTask) -> None: ...

    async def get_vpn_task_for_generation(
        self, vpn_configuration_id: int, operation: str, vpn_generation: int
    ) -> NodeTask | None: ...

    async def list_tasks(self, limit: int = 100, offset: int = 0) -> list[Row]: ...

    async def list_due_tasks(self, now: datetime, limit: int = 100) -> list[int]: ...

    async def list_stale_task_entities(self, now: datetime, limit: int = 100) -> list[NodeTask]: ...

    async def list_terminal_unretired_tasks(self, limit: int = 100) -> list[NodeTask]: ...

    async def mark_task_journal_retired(
        self,
        *,
        node_task_id: int,
        idempotency_key: str,
        retired_at: datetime,
    ) -> bool: ...

    async def create_task_attempt(
        self,
        *,
        node_task_id: int,
        attempt_no: int,
        request_payload: dict[str, Any],
        started_at: datetime,
    ) -> Row: ...

    async def finish_task_attempt(
        self,
        node_task_attempt_id: int,
        *,
        status: str,
        finished_at: datetime,
        response_payload: dict[str, Any] | None = None,
        error_message: str | None = None,
    ) -> None: ...

    async def fail_started_task_attempt(
        self,
        *,
        node_task_id: int,
        attempt_no: int,
        finished_at: datetime,
        error_message: str,
    ) -> bool: ...

    async def claim_due_probe_targets(
        self,
        now: datetime,
        due_before: datetime,
        limit: int = 100,
        lease_seconds: int = 30,
        *,
        node_id: int | None = None,
    ) -> list[NodeProbeClaim]: ...

    async def finalize_probe(
        self,
        *,
        node_id: int,
        lease_token: UUID,
        health_status: str,
        completed_at: datetime,
        last_seen_at: datetime | None,
        last_error: str | None,
        capabilities: dict[str, Any],
        metrics: dict[str, Any],
        status_payload: dict[str, Any],
        inbounds: list[dict[str, Any]],
        agent_version: str | None,
    ) -> bool: ...


class MaintenanceRepository(Protocol):
    async def acquire_lease(
        self,
        *,
        lease_name: str,
        owner_token: UUID,
        now: datetime,
        lease_seconds: int,
    ) -> bool: ...

    async def renew_lease(
        self,
        *,
        lease_name: str,
        owner_token: UUID,
        now: datetime,
        lease_seconds: int,
    ) -> bool: ...

    async def release_lease(self, *, lease_name: str, owner_token: UUID) -> bool: ...

    async def list_reconciliation_anomalies(
        self,
        *,
        now: datetime,
        after_kind_order: int,
        after_entity_id: int,
        limit: int,
    ) -> list[ReconciliationAnomaly]: ...


class AuditRepository(Protocol):
    async def support(self, order_id: int) -> dict[str, Any]: ...
    async def support_queue(self) -> list[dict[str, Any]]: ...
    async def pilot(self, *, update: bool = False) -> dict[str, Any]: ...

    async def append(
        self,
        *,
        event_name: AuditEventName,
        aggregate_type: AuditAggregateType,
        aggregate_id: int,
        payload: Mapping[str, Any] | None = None,
        created_at: datetime | None = None,
    ) -> int: ...


class CapacityRepository(Protocol):
    async def inventory(self, now: datetime, *, server_id: int=0, exclude_order: int=0) -> list[Row]: ...
    async def lock_pools(self, pool_ids: tuple[int, ...]) -> None: ...
    async def location(self, endpoint_id: int) -> int | None: ...
    async def reserve(self, order_id: int, endpoint: Row, *, now: datetime, until: datetime) -> None: ...
    async def held(self, order_id: int, now: datetime) -> Row | None: ...
    async def release(self, order_id: int, *, now: datetime, configuration_id: int | None=None) -> None: ...
    async def expire(self, now: datetime, limit: int=200) -> int: ...
    async def create(self, order_id: int, **values: Any) -> None: ...
    async def amend(self, order_id: int, *, now: datetime, **values: Any) -> None: ...
    async def get(self, order_id: int, *, lock: bool=False) -> Row | None: ...
    async def pending(self, subscription_id: int, *, lock: bool=False) -> list[Row]: ...
    async def waiting_subscriptions(self, limit: int) -> list[int]: ...
    async def earlier_waiter(self, *, order_id: int, server_id: int, now: datetime) -> bool: ...
    async def gate(self, pool_id: int, *, now: datetime, **values: Any) -> None: ...
    async def managed_profile(self, configuration_id: int) -> bool: ...
    async def has_claims(self, now: datetime) -> bool: ...
    async def location_counts(self, now: datetime) -> list[Row]: ...
    async def deliveries(self, *, due: datetime | None=None, limit: int=100) -> list[Row]: ...
    async def notice(self, *, key: str, now: datetime, **values: Any) -> None: ...
    async def next_notice(self, now: datetime) -> Row | None: ...
    async def amend_notice(self, notice_id: int, **values: Any) -> None: ...
    async def incident(self, incident_id: UUID) -> Row | None: ...
    async def loss_evidence(self, subscription_id: int, period_id: int, start: datetime, end: datetime) -> Row: ...
    async def compensate(self, *, incident_id: UUID, period_id: int, extended_until: datetime, **values: Any) -> None: ...
    async def create_plan(self, **values: Any) -> Row: ...
    async def plan(self, transition_id: UUID, *, lock: bool=False) -> Row | None: ...
    async def plan_for_order(self, order_id: int, *, lock: bool=False) -> Row | None: ...
    async def other_plan(self, user_id: int, *, exclude: int=0) -> bool: ...
    async def amend_plan(self, transition_id: UUID, *, now: datetime, **values: Any) -> Row: ...
    async def plans_due(self, now: datetime, limit: int=100) -> list[Row]: ...
    async def switching(self, subscription_id: int, now: datetime) -> bool: ...
    async def old_profile_live(self, subscription_id: int) -> bool: ...
    async def move_profile(self, configuration_id: int, *, source: int, target: int, generation: int) -> None: ...
    async def operating_health(self, now: datetime) -> Row: ...


class NotificationRepository(Protocol):
    enabled: bool
    async def preferences(self, user_id: int) -> Row | None: ...
    async def configure(self, user_id: int, changes: Row, now: datetime) -> Row: ...
    async def dirty(self, subscription_id: int) -> None: ...
    async def reminders_due(self, now: datetime, limit: int) -> list[Row]: ...
    async def rescheduled(
        self, user_id: int, subscription_id: int | None, target: datetime | None,
        *, now: datetime, refresh_at: datetime | None,
    ) -> None: ...
    async def contact(self, user_id: int) -> Row | None: ...
    async def plan(
        self, user_id: int, kind: str, object_type: str, object_id: int, version: str, now: datetime,
        *, due: datetime | None = None, target: datetime | None = None,
    ) -> int | None: ...
    async def bridge(self, now: datetime, limit: int) -> None: ...
    async def capacity_notice(self, notice_id: int) -> Row | None: ...
    async def dispatch_due(self, now: datetime, limit: int) -> list[int]: ...
    async def lock(self, delivery_id: int) -> Row | None: ...
    async def postpone(self, delivery_id: int, due: datetime) -> None: ...
    async def suppress(self, row: Row, now: datetime, reason: str) -> None: ...
    async def begin(self, row: Row, now: datetime, language: str, rate: int) -> UUID | None: ...
    async def finish(
        self, delivery_id: int, token: UUID, now: datetime, outcome: str, reason: str,
        retry_at: datetime | None = None,
    ) -> str: ...
    async def recover(self, now: datetime, limit: int) -> int: ...
    async def on_node(
        self, node_id: int, now: datetime, *, after: int = 0, user_id: int | None = None, limit: int = 100,
    ) -> list[int]: ...
    async def counts(self) -> dict[str, int]: ...


class UnitOfWork(Protocol):
    notifications: NotificationRepository
    capacity: CapacityRepository
    users: UserRepository
    admin: AdminRepository
    subscriptions: SubscriptionRepository
    finance: FinanceRepository
    checks: PaymentCheckRepository
    refunds: RefundRepository
    reports: PaymentReportRepository
    payments: PaymentRepository
    servers: ServerRepository
    vpn: VpnRepository
    expiry: VpnExpiryRepository
    expiry_scan: ExpiryScanRepository
    nodes: NodeRepository
    maintenance: MaintenanceRepository
    audit: AuditRepository

    async def __aenter__(self) -> Self: ...

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None: ...

    async def commit(self) -> None: ...

    async def rollback(self) -> None: ...
