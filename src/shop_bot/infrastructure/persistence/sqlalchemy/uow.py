from __future__ import annotations

from types import TracebackType

from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine, AsyncTransaction

from shop_bot.infrastructure.persistence.repositories import (
    AdminRepository,
    CapacityRepository,
    NotificationRepository,
    PaymentReportRepository,
    RefundRepository,
    PaymentCheckRepository,
    FinanceRepository,
    AuditRepository,
    ExpiryScanRepository,
    MaintenanceRepository,
    NodeRepository,
    PaymentRepository,
    ServerRepository,
    SubscriptionRepository,
    UserRepository,
    VpnExpiryRepository,
    VpnRepository,
)


class SqlAlchemyUnitOfWork:
    """Transaction boundary and repository factory for one application use case."""

    def __init__(self, engine: AsyncEngine, *, messages: bool = False) -> None:
        self._messages = messages
        self.notifications: NotificationRepository
        self._engine = engine
        self.connection: AsyncConnection | None = None
        self._transaction: AsyncTransaction | None = None
        self.capacity: CapacityRepository
        self.users: UserRepository
        self.subscriptions: SubscriptionRepository
        self.payments: PaymentRepository
        self.servers: ServerRepository
        self.vpn: VpnRepository
        self.expiry: VpnExpiryRepository
        self.expiry_scan: ExpiryScanRepository
        self.finance: FinanceRepository
        self.checks: PaymentCheckRepository
        self.refunds: RefundRepository
        self.reports: PaymentReportRepository
        self.admin: AdminRepository
        self.nodes: NodeRepository
        self.audit: AuditRepository
        self.maintenance: MaintenanceRepository

    async def __aenter__(self) -> "SqlAlchemyUnitOfWork":
        self.connection = await self._engine.connect()
        try:
            self._transaction = await self.connection.begin()
        except BaseException:
            await self.connection.close()
            raise
        self.notifications = NotificationRepository(self.connection, enabled=self._messages)
        self.capacity = CapacityRepository(self.connection, notifications=self.notifications)
        self.users = UserRepository(self.connection)
        self.subscriptions = SubscriptionRepository(
            self.connection, on_change=self.notifications.dirty if self._messages else None,
        )
        self.payments = PaymentRepository(self.connection)
        self.servers = ServerRepository(self.connection)
        self.vpn = VpnRepository(self.connection)
        self.expiry = VpnExpiryRepository(self.connection)
        self.expiry_scan = ExpiryScanRepository(self.connection)
        self.finance = FinanceRepository(self.connection)
        self.checks = PaymentCheckRepository(self.connection)
        self.refunds = RefundRepository(self.connection)
        self.reports = PaymentReportRepository(self.connection)
        self.admin = AdminRepository(self.connection)
        self.nodes = NodeRepository(self.connection)
        self.audit = AuditRepository(self.connection)
        self.maintenance = MaintenanceRepository(self.connection)
        return self

    async def commit(self) -> None:
        if self._transaction is not None and self._transaction.is_active:
            await self._transaction.commit()

    async def rollback(self) -> None:
        if self._transaction is not None and self._transaction.is_active:
            await self._transaction.rollback()

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        try:
            if exc is not None:
                await self.rollback()
            else:
                await self.commit()
        finally:
            if self.connection is not None:
                await self.connection.close()
