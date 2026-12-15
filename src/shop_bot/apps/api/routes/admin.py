from __future__ import annotations

from typing import Annotated, Any, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Path, Query, Response, status

from shop_bot.apps.api.deps import get_container
from shop_bot.apps.api.pagination import set_pagination_headers
from shop_bot.bootstrap.container import ServiceContainer
from shop_bot.core.security import require_admin_token
from shop_bot.core.telemetry import history
from shop_bot.schemas.admin import (
    CreateServerEndpointRequest, CreateServerRequest, CreateTariffRequest, ExpiryActionRequest,
    PaymentCaseAction, PilotAction, PilotReply, RecordRefundRequest, RefundLookupRequest, CapacitySales, CapacityCompensation,
)
from shop_bot.schemas.bot import TariffResponse

router = APIRouter(prefix="/admin", tags=["admin"], dependencies=[Depends(require_admin_token)])


@router.get("/runtime")
async def runtime_info(container: ServiceContainer = Depends(get_container)) -> dict[str, Any]:
    settings = container.settings
    pilot = await container.applications.capacity_control.pilot_status()
    return {
        "version": settings.ops_revision, "environment": settings.app_env,
        "closed_beta": settings.closed_beta_enabled, "participants": len(settings.beta_telegram_ids),
        "simulated_payments": settings.beta_simulation,
        "new_sales_paused": settings.new_sales_paused or pilot["paused"],
        "deployment_pause": settings.new_sales_paused, "pilot": pilot,
        "capacity_enabled": settings.capacity_reservations_enabled,
        "notifications_enabled": settings.capacity_notifications_enabled,
        "customer_messages_enabled": settings.customer_messages_enabled,
        "payment_checks": settings.payment_reconciliation_enabled,
        "expiry_mode": settings.vpn_expiry_mode, "grace_seconds": settings.shutdown_grace_seconds,
    }


@router.get("/pilot/summary")
async def pilot_summary(container: ServiceContainer = Depends(get_container)) -> dict[str, Any]:
    settings = container.settings
    participants = settings.beta_telegram_ids if settings.closed_beta_enabled else []
    return await container.applications.admin.pilot_summary(participants)


@router.get("/pilot/buyers")
async def pilot_buyers(
    container: Annotated[ServiceContainer, Depends(get_container)],
) -> list[dict[str, Any]]:
    """Small closed cohort only. Return no profile, recipient names or payment URLs."""
    settings = container.settings
    if not settings.closed_beta_enabled or len(settings.beta_telegram_ids) != 4:
        raise HTTPException(404, "Group unavailable")
    buyers = []
    for uid in settings.beta_telegram_ids:
        history = await container.applications.check_order.history(telegram_id=uid)
        buyers.append({
            "telegram_id": str(uid),
            "orders": [{key: row[key] for key in ("payment_order_id", "state", "issuance",
                       "currency", "amount_minor", "refunded_minor", "created_at")} for row in history["orders"]],
        })
    return buyers


@router.post("/pilot")
async def pilot_action(
    payload: PilotAction, container: ServiceContainer = Depends(get_container),
) -> dict[str, Any]:
    return await container.applications.capacity_control.pilot_action(**payload.model_dump())


@router.get("/notifications")
async def notification_counts(container: ServiceContainer = Depends(get_container)) -> dict[str, Any]:
    async with container.uow() as uow:
        return {"enabled": container.settings.customer_messages_enabled, "counts": await uow.notifications.counts()}


@router.get("/capacity")
async def capacity_overview(container: ServiceContainer = Depends(get_container)) -> dict[str, Any]:
    return await container.applications.capacity_control.overview()


@router.post("/capacity/{pool_id}/sales")
async def capacity_sales(
    pool_id: int, payload: CapacitySales, container: ServiceContainer = Depends(get_container),
) -> dict[str, Any]:
    return await container.applications.capacity_control.set_sales(pool_id, **payload.model_dump())


@router.post("/capacity/compensations")
async def capacity_compensation(
    payload: CapacityCompensation, container: ServiceContainer = Depends(get_container),
) -> dict[str, Any]:
    return await container.applications.capacity_control.compensate(**payload.model_dump())


@router.get("/tariffs", response_model=list[TariffResponse])
async def list_tariffs(container: ServiceContainer = Depends(get_container)) -> list[TariffResponse]:
    rows = await container.applications.admin.list_tariffs()
    return [TariffResponse.model_validate(row) for row in rows]


@router.post("/tariffs", response_model=TariffResponse, status_code=status.HTTP_201_CREATED)
async def create_tariff(
    payload: CreateTariffRequest,
    container: ServiceContainer = Depends(get_container),
) -> TariffResponse:
    created = await container.applications.admin.create_tariff(**payload.model_dump())
    return TariffResponse.model_validate(created)


@router.get("/servers")
async def list_servers(container: ServiceContainer = Depends(get_container)) -> list[dict[str, Any]]:
    return await container.applications.admin.list_servers()


@router.post("/servers", status_code=status.HTTP_201_CREATED)
async def create_server(
    payload: CreateServerRequest,
    container: ServiceContainer = Depends(get_container),
) -> dict[str, Any]:
    return await container.applications.admin.create_server(**payload.model_dump(mode="python"))


@router.get("/server-endpoints")
async def list_server_endpoints(
    container: ServiceContainer = Depends(get_container),
) -> list[dict[str, Any]]:
    return await container.applications.admin.list_server_endpoints()


@router.post("/server-endpoints", status_code=status.HTTP_201_CREATED)
async def create_server_endpoint(
    payload: CreateServerEndpointRequest,
    container: ServiceContainer = Depends(get_container),
) -> dict[str, Any]:
    return await container.applications.admin.create_server_endpoint(**payload.model_dump(mode="python"))


@router.get("/subscriptions")
async def list_subscriptions(
    response: Response,
    limit: int = Query(100, ge=1, le=200),
    offset: int = Query(0, ge=0),
    container: ServiceContainer = Depends(get_container),
) -> list[dict[str, Any]]:
    rows = await container.applications.admin.list_subscriptions(limit=limit + 1, offset=offset)
    set_pagination_headers(response, limit=limit, offset=offset, has_more=len(rows) > limit)
    return rows[:limit]


@router.get("/vpn-configurations")
async def list_vpn_configurations(
    response: Response,
    limit: int = Query(100, ge=1, le=200),
    offset: int = Query(0, ge=0),
    container: ServiceContainer = Depends(get_container),
) -> list[dict[str, Any]]:
    rows = await container.applications.admin.list_vpn_configurations(limit=limit + 1, offset=offset)
    set_pagination_headers(response, limit=limit, offset=offset, has_more=len(rows) > limit)
    return rows[:limit]


@router.get("/pilot/requests")
async def support_queue(container: ServiceContainer = Depends(get_container)) -> list[dict[str, Any]]:
    return await container.applications.check_order.queue()


@router.post("/payment-orders/{payment_order_id}/support")
async def respond_to_order(
    payload: PilotReply, payment_order_id: int = Path(gt=0, lt=2**63),
    container: ServiceContainer = Depends(get_container),
) -> dict[str, Any]:
    return await container.applications.check_order.respond(payment_order_id, **payload.model_dump())


@router.get("/payment-orders/{payment_order_id}")
async def payment_order_summary(
    payment_order_id: int = Path(gt=0, lt=2**63), container: ServiceContainer = Depends(get_container),
    telegram_id: int | None = Query(default=None, gt=0, lt=2**63),
) -> dict[str, Any]:
    if telegram_id is not None:
        if not container.settings.closed_beta_enabled or telegram_id not in container.settings.beta_telegram_ids:
            raise HTTPException(404, "Order not found")
        return await container.applications.check_order.for_support(payment_order_id, telegram_id=telegram_id)
    return await container.applications.check_order.for_support(payment_order_id)


@router.get("/payment-orders/{payment_order_id}/operations")
async def order_operations(
    payment_order_id: int = Path(gt=0, lt=2**63), container: ServiceContainer = Depends(get_container),
) -> dict[str, Any]:
    return await history(container.settings, payment_order_id)


@router.get("/payment-orders")
async def list_payment_orders(
    response: Response,
    limit: int = Query(100, ge=1, le=200),
    offset: int = Query(0, ge=0),
    container: ServiceContainer = Depends(get_container),
) -> list[dict[str, Any]]:
    rows = await container.applications.admin.list_payment_orders(limit=limit + 1, offset=offset)
    set_pagination_headers(response, limit=limit, offset=offset, has_more=len(rows) > limit)
    return rows[:limit]


@router.get("/payment-cases")
async def payment_cases(
    response: Response,
    q: str = Query("", max_length=150),
    state: Literal["active", "open", "assigned", "closed", "all"] = "active",
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
    container: ServiceContainer = Depends(get_container),
) -> list[dict[str, Any]]:
    rows = await container.applications.finance_review.search(query=q, state=state, limit=limit + 1, offset=offset)
    set_pagination_headers(response, limit=limit, offset=offset, has_more=len(rows) > limit)
    return rows[:limit]


@router.get("/payment-cases/{case_id}")
async def payment_case_detail(case_id: int, container: ServiceContainer = Depends(get_container)) -> dict[str, Any]:
    return await container.applications.finance_review.detail(case_id)


@router.post("/payment-cases/{case_id}/actions")
async def payment_case_action(
    case_id: int, payload: PaymentCaseAction, container: ServiceContainer = Depends(get_container),
) -> dict[str, Any]:
    return await container.applications.finance_review.act(case_id, **payload.model_dump())


@router.get("/payment-reports")
async def payment_reports(container: ServiceContainer = Depends(get_container)) -> dict[str, Any]:
    return await container.applications.finance_review.summary()


@router.post("/payment-orders/{payment_order_id}/refund-requests")
async def register_refund_request(
    payment_order_id: int, payload: RecordRefundRequest, container: ServiceContainer = Depends(get_container),
) -> dict[str, Any]:
    return await container.applications.refund_requests.register(order_id=payment_order_id, **payload.model_dump())


@router.post("/refund-requests/{request_id}/check")
async def check_refund_request(
    request_id: UUID, payload: RefundLookupRequest, container: ServiceContainer = Depends(get_container),
) -> dict[str, Any]:
    return await container.applications.refund_requests.check(request_id=request_id, **payload.model_dump())


@router.post("/payment-orders/{payment_order_id}/mark-paid")
async def mark_payment_order_paid(
    payment_order_id: int,
    container: ServiceContainer = Depends(get_container),
) -> dict[str, int | str]:
    return await container.applications.admin.mark_payment_order_paid(payment_order_id)


@router.post("/subscriptions/{subscription_id}/provision")
async def queue_provisioning(
    subscription_id: int,
    container: ServiceContainer = Depends(get_container),
) -> dict[str, int | str]:
    return await container.applications.admin.queue_provisioning(subscription_id)


@router.post("/vpn-configurations/{vpn_configuration_id}/revoke")
async def queue_revoke(
    vpn_configuration_id: int,
    container: ServiceContainer = Depends(get_container),
) -> dict[str, int | str]:
    return await container.applications.admin.queue_revoke(vpn_configuration_id)


@router.get("/vpn-expiry/metrics")
async def expiry_metrics(
    container: ServiceContainer = Depends(get_container),
) -> dict[str, int | str]:
    return await container.applications.reconcile_vpn_expiry.metrics()


@router.post("/vpn-configurations/{vpn_configuration_id}/expiry/check")
async def check_vpn_expiry(
    vpn_configuration_id: int, payload: ExpiryActionRequest,
    container: ServiceContainer = Depends(get_container),
) -> dict[str, str]:
    result = await container.applications.reconcile_vpn_expiry.check(
        vpn_configuration_id, repair=False, reason=payload.reason,
    )
    return {"status": result}


@router.post("/vpn-configurations/{vpn_configuration_id}/expiry/retry")
async def retry_vpn_expiry(
    vpn_configuration_id: int, payload: ExpiryActionRequest,
    container: ServiceContainer = Depends(get_container),
) -> dict[str, str]:
    result = await container.applications.reconcile_vpn_expiry.check(
        vpn_configuration_id, repair=True, reason=payload.reason,
    )
    return {"status": result}


@router.post("/reconcile")
async def reconcile_now(
    container: ServiceContainer = Depends(get_container),
) -> dict[str, int | str]:
    return await container.applications.admin.reconcile()
