from __future__ import annotations

from contextlib import AsyncExitStack
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy.ext.asyncio import AsyncEngine

from shop_bot.application.ports import JobQueue, PanelGateway, PaymentGatewayRegistry
from shop_bot.application.queries import BotQueryService, NodeQueryService
from shop_bot.application.use_cases import (
    ActivateSubscription,
    AdminOperations,
    CreatePayment,
    DispatchNodeTask,
    DispatchPanelProvisionTask,
    DispatchPanelRevokeTask,
    IngestWebhook,
    NodeAdministration,
    ProcessPayment,
    ProvisionVpn,
    ReconcileSubscriptions,
    RegisterBotUser,
    RetireNodeJournalRecords,
    RevokeVpn,
    SyncNodeStatus,
)
from shop_bot.application.use_cases.capacity import Capacity
from shop_bot.application.use_cases.capacity_control import CapacityControl
from shop_bot.application.use_cases.plan_switch import PlanSwitch
from shop_bot.domain.services.capacity import CapacityPolicy
from shop_bot.application.use_cases.check_order import CheckOrder
from shop_bot.application.use_cases.notifications import Notifications
from shop_bot.application.use_cases.finance_review import FinanceReview
from shop_bot.application.use_cases.scan_refunds import ScanRefunds
from shop_bot.application.use_cases.refund_requests import RefundRequests
from shop_bot.application.use_cases.reconcile_payments import ReconcilePayments
from shop_bot.application.use_cases.reconcile_vpn_expiry import ReconcileVpnExpiry
from shop_bot.application.use_cases.sync_vpn_expiry import ExpiryPolicy, SyncVpnExpiry
from shop_bot.core.config import Settings, get_settings
from shop_bot.core.shutdown import close_resource
from shop_bot.core.time import utcnow
from shop_bot.domain.services import SubscriptionPolicy, VpnProvisioningService
from shop_bot.domain.vpn.builder import VlessUriBuilder
from shop_bot.infrastructure.nodes.client import NodeApiClient
from shop_bot.infrastructure.persistence.sqlalchemy.engine import create_engine, set_engine
from shop_bot.infrastructure.persistence.sqlalchemy.uow import SqlAlchemyUnitOfWork


@dataclass(slots=True)
class ApplicationServices:
    register_user: RegisterBotUser
    admin: AdminOperations
    node_admin: NodeAdministration
    capacity: Capacity
    capacity_control: CapacityControl
    plan_switch: PlanSwitch
    create_payment: CreatePayment
    ingest_webhook: IngestWebhook
    process_payment: ProcessPayment
    reconcile_payments: ReconcilePayments
    finance_review: FinanceReview
    check_order: CheckOrder
    notifications: Notifications
    scan_refunds: ScanRefunds
    refund_requests: RefundRequests
    provision_vpn: ProvisionVpn
    revoke_vpn: RevokeVpn
    dispatch_node_task: DispatchNodeTask
    dispatch_panel_provision_task: DispatchPanelProvisionTask
    dispatch_panel_revoke_task: DispatchPanelRevokeTask
    reconcile_subscriptions: ReconcileSubscriptions
    retire_node_journal_records: RetireNodeJournalRecords
    sync_node_status: SyncNodeStatus
    sync_vpn_expiry: SyncVpnExpiry
    reconcile_vpn_expiry: ReconcileVpnExpiry


@dataclass(slots=True)
class ApplicationQueries:
    bot: BotQueryService
    nodes: NodeQueryService


@dataclass(slots=True)
class ServiceContainer:
    settings: Settings
    engine: AsyncEngine
    redis: Any
    deduplicator: Any
    payment_registry: PaymentGatewayRegistry
    panel_adapter: PanelGateway
    applications: ApplicationServices
    queries: ApplicationQueries
    job_queue: JobQueue
    arq_redis: Any | None = None
    _closed: bool = field(default=False, init=False)

    def uow(self) -> SqlAlchemyUnitOfWork:
        """Compatibility factory for integration code outside application services."""
        return SqlAlchemyUnitOfWork(self.engine, messages=self.settings.customer_messages_enabled)

    async def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        async with AsyncExitStack() as cleanup:
            cleanup.push_async_callback(close_resource, "database", self.engine.dispose)
            cleanup.push_async_callback(close_resource, "redis", self.redis.aclose)
            if self.arq_redis is not None:
                cleanup.push_async_callback(close_resource, "arq", self.arq_redis.aclose)


def _build_application_services(
    *,
    settings: Settings,
    engine: AsyncEngine,
    payment_registry: PaymentGatewayRegistry,
    panel_adapter: PanelGateway,
    job_queue: JobQueue,
) -> tuple[ApplicationServices, ApplicationQueries]:
    def uow_factory() -> SqlAlchemyUnitOfWork:
        return SqlAlchemyUnitOfWork(engine, messages=settings.customer_messages_enabled)

    node_gateway = NodeApiClient(settings)
    activate_subscription = ActivateSubscription(SubscriptionPolicy())
    reconcile_subscriptions = ReconcileSubscriptions(
        uow_factory=uow_factory,
        job_queue=job_queue,
        clock=utcnow,
        batch_size=settings.reconciliation_batch_size,
        max_batches_per_run=settings.reconciliation_max_batches_per_run,
        lease_seconds=settings.reconciliation_lease_seconds,
    )
    sync_node_status = SyncNodeStatus(
        uow_factory=uow_factory,
        node_gateway=node_gateway,
        clock=utcnow,
        concurrency=settings.node_status_sync_concurrency,
        batch_size=settings.node_status_sync_batch_size,
        probe_lease_seconds=settings.node_status_probe_lease_seconds,
        interval_seconds=settings.node_status_sync_interval_seconds,
    )

    revoke_vpn = RevokeVpn(
        uow_factory=uow_factory,
        job_queue=job_queue,
        node_inbound_id=settings.node_agent_inbound_id,
        node_task_max_attempts=settings.node_task_max_attempts,
        panel_task_max_attempts=settings.panel_task_max_attempts,
        xui_inbound_id=settings.xui_inbound_id,
        clock=utcnow,
    )
    expiry_policy = ExpiryPolicy(
        settings.vpn_expiry_mode, settings.vpn_expiry_direct, frozenset(settings.vpn_expiry_node_ids),
    )
    sync_expiry = SyncVpnExpiry(
        uow_factory=uow_factory, panel_gateway=panel_adapter, node_gateway=node_gateway,
        job_queue=job_queue, clock=utcnow, policy=expiry_policy,
        lease_seconds=settings.vpn_expiry_lease_seconds,
        max_attempts=settings.vpn_expiry_max_attempts,
        retry_seconds=settings.vpn_expiry_retry_seconds,
    )
    capacity = Capacity(CapacityPolicy(
        enabled=settings.capacity_reservations_enabled, direct_quota=settings.capacity_direct_quota,
        sales_paused=settings.new_sales_paused,
        hold_minutes=settings.capacity_hold_minutes, managed_nodes=frozenset(settings.capacity_managed_node_ids),
        stale_seconds=settings.node_health_stale_after_seconds, reopen_seconds=settings.capacity_reopen_seconds,
    ), uow_factory, utcnow, job_queue)
    create_payment = CreatePayment(
        capacity=capacity,
        uow_factory=uow_factory, payment_registry=payment_registry, job_queue=job_queue,
        default_provider=settings.payment_default_provider, return_url=str(settings.payment_return_url),
        creation_lease_seconds=settings.payment_invoice_creation_lease_seconds, clock=utcnow,
    )
    capacity_control = CapacityControl(capacity, expiry_policy, settings.capacity_notifications_enabled)
    applications = ApplicationServices(
        sync_vpn_expiry=sync_expiry,
        reconcile_vpn_expiry=ReconcileVpnExpiry(
            sync=sync_expiry, revoke=revoke_vpn, scan_size=settings.vpn_expiry_scan_size,
            reads_per_minute=settings.vpn_expiry_reads_per_minute,
            repairs_per_minute=settings.vpn_expiry_repairs_per_minute,
            interval_seconds=settings.vpn_expiry_scan_interval_seconds,
            priority_seconds=settings.vpn_expiry_priority_interval_seconds,
            near_hours=settings.vpn_expiry_near_hours,
        ),
        register_user=RegisterBotUser(uow_factory),
        admin=AdminOperations(
            expiry_policy=expiry_policy,
            revoke_vpn=revoke_vpn,
            uow_factory=uow_factory,
            job_queue=job_queue,
            reconcile_subscriptions=reconcile_subscriptions,
            activate_subscription=activate_subscription,
            clock=utcnow,
        ),
        node_admin=NodeAdministration(
            uow_factory=uow_factory,
            job_queue=job_queue,
            sync_status=sync_node_status,
        ),
        capacity=capacity,
        capacity_control=capacity_control,
        notifications=Notifications(
            uow_factory, utcnow, job_queue, capacity_control, settings.customer_messages_enabled,
            settings.customer_messages_per_second,
        ),
        plan_switch=PlanSwitch(capacity, expiry_policy, settings.capacity_notifications_enabled),
        create_payment=create_payment,
        refund_requests=RefundRequests(
            uow_factory=uow_factory, payment_registry=payment_registry, job_queue=job_queue, clock=utcnow,
            enabled=settings.payment_refund_scan_enabled or settings.payment_reconciliation_enabled,
        ),
        scan_refunds=ScanRefunds(
            uow_factory=uow_factory, payment_registry=payment_registry, job_queue=job_queue, clock=utcnow,
            enabled=settings.payment_refund_scan_enabled, timeout=settings.request_timeout_seconds,
        ),
        finance_review=FinanceReview(
            uow_factory=uow_factory, job_queue=job_queue, clock=utcnow,
            checks_enabled=settings.payment_reconciliation_enabled,
            reports_enabled=settings.payment_reports_enabled or settings.payment_statement_enabled,
            statement_gateway=payment_registry if settings.payment_statement_enabled else None,
        ),
        check_order=CheckOrder(
            uow_factory=uow_factory, job_queue=job_queue, clock=utcnow,
            enabled=settings.payment_reconciliation_enabled, support_username=settings.bot_support_username,
            pilot=settings.closed_beta_enabled,
        ),
        reconcile_payments=ReconcilePayments(
            uow_factory=uow_factory, create=create_payment, job_queue=job_queue, clock=utcnow,
            enabled=settings.payment_reconciliation_enabled, replay_enabled=settings.payment_invoice_replay_enabled,
            timeout=settings.request_timeout_seconds, max_attempts=settings.payment_check_max_attempts,
        ),
        ingest_webhook=IngestWebhook(
            uow_factory=uow_factory,
            payment_registry=payment_registry,
            job_queue=job_queue,
            default_currency=settings.default_currency,
            clock=utcnow,
        ),
        process_payment=ProcessPayment(
            expiry_policy=expiry_policy,
            uow_factory=uow_factory,
            activate_subscription=activate_subscription,
            job_queue=job_queue,
            clock=utcnow,
        ),
        provision_vpn=ProvisionVpn(
            capacity=capacity, expiry_policy=expiry_policy,
            uow_factory=uow_factory,
            provisioning_service=VpnProvisioningService(VlessUriBuilder()),
            job_queue=job_queue,
            display_name_prefix=settings.default_display_name_prefix,
            node_inbound_id=settings.node_agent_inbound_id,
            node_task_max_attempts=settings.node_task_max_attempts,
            panel_task_max_attempts=settings.panel_task_max_attempts,
            xui_inbound_id=settings.xui_inbound_id,
            clock=utcnow,
            node_health_stale_after_seconds=settings.node_health_stale_after_seconds,
        ),
        revoke_vpn=revoke_vpn,
        dispatch_node_task=DispatchNodeTask(
            expiry_policy=expiry_policy,
            uow_factory=uow_factory,
            node_gateway=node_gateway,
            job_queue=job_queue,
            retry_base_seconds=settings.node_task_retry_base_seconds,
            lease_seconds=settings.node_task_lease_seconds,
            clock=utcnow,
            node_health_stale_after_seconds=settings.node_health_stale_after_seconds,
            node_unavailable_retry_seconds=settings.node_unavailable_retry_seconds,
        ),
        dispatch_panel_provision_task=DispatchPanelProvisionTask(
            expiry_policy=expiry_policy,
            uow_factory=uow_factory,
            panel_gateway=panel_adapter,
            job_queue=job_queue,
            retry_base_seconds=settings.panel_task_retry_base_seconds,
            lease_seconds=settings.panel_task_lease_seconds,
            clock=utcnow,
        ),
        dispatch_panel_revoke_task=DispatchPanelRevokeTask(
            check_expiry_lease=True,
            uow_factory=uow_factory,
            panel_gateway=panel_adapter,
            job_queue=job_queue,
            retry_base_seconds=settings.panel_task_retry_base_seconds,
            lease_seconds=settings.panel_task_lease_seconds,
            clock=utcnow,
        ),
        reconcile_subscriptions=reconcile_subscriptions,
        retire_node_journal_records=RetireNodeJournalRecords(
            expiry_node_ids=expiry_policy.node_ids if expiry_policy.mode == "repair" else frozenset(),
            uow_factory=uow_factory,
            node_gateway=node_gateway,
            clock=utcnow,
        ),
        sync_node_status=sync_node_status,
    )
    queries = ApplicationQueries(
        bot=BotQueryService(
            uow_factory=uow_factory, builder=VlessUriBuilder(), clock=utcnow,
            expiry_policy=expiry_policy, support_username=settings.bot_support_username,
        ),
        nodes=NodeQueryService(uow_factory=uow_factory),
    )
    return applications, queries


async def build_container(
    *,
    include_arq_pool: bool = False,
    service_name: str = "shopbot",
    settings: Settings | None = None,
) -> ServiceContainer:
    """Build concrete runtime adapters and inject them into application services."""

    from arq.connections import RedisSettings, create_pool

    from shop_bot.core.logging import configure_logging
    from shop_bot.core.observability import setup_sentry, setup_tracing
    from shop_bot.infrastructure.messaging import ArqJobQueue
    from shop_bot.infrastructure.panel.adapter import build_panel_adapter
    from shop_bot.infrastructure.payments.registry import PaymentAdapterRegistry
    from shop_bot.infrastructure.redis.client import create_redis
    from shop_bot.infrastructure.redis.dedup import RedisDeduplicator

    settings = settings or get_settings()
    configure_logging(settings)
    setup_sentry(settings)
    setup_tracing(settings, service_name=service_name)

    async with AsyncExitStack() as cleanup:
        engine = create_engine(settings)
        cleanup.push_async_callback(close_resource, "database", engine.dispose)
        redis = create_redis(settings)
        cleanup.push_async_callback(close_resource, "redis", redis.aclose)

        arq_redis = None
        if include_arq_pool:
            arq_redis = await create_pool(RedisSettings.from_dsn(settings.redis_url))
            cleanup.push_async_callback(close_resource, "arq", arq_redis.aclose)

        payment_registry = PaymentAdapterRegistry(settings)
        panel_adapter = build_panel_adapter(settings)
        job_queue = ArqJobQueue(arq_redis, queue_name=settings.worker_queue_name)
        applications, queries = _build_application_services(
            settings=settings,
            engine=engine,
            payment_registry=payment_registry,
            panel_adapter=panel_adapter,
            job_queue=job_queue,
        )
        container = ServiceContainer(
            settings=settings,
            engine=engine,
            redis=redis,
            deduplicator=RedisDeduplicator(redis),
            payment_registry=payment_registry,
            panel_adapter=panel_adapter,
            applications=applications,
            queries=queries,
            job_queue=job_queue,
            arq_redis=arq_redis,
        )
        set_engine(engine)
        cleanup.pop_all()
        return container
