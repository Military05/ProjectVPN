from __future__ import annotations

from fastapi import APIRouter, Depends, Query

from shop_bot.apps.api.deps import get_container
from shop_bot.application.queries.bot import get_user_dashboard, list_bot_tariffs
from shop_bot.bootstrap.container import ServiceContainer
from shop_bot.core.security import require_internal_api_key
from shop_bot.schemas.bot import BotDashboardResponse, BotOrderHistory, BotPeriodHistory, NotificationSettings, TariffResponse

router = APIRouter(prefix="/bot", tags=["bot-query"], dependencies=[Depends(require_internal_api_key)])


@router.get("/tariffs", response_model=list[TariffResponse])
async def list_tariffs_endpoint(container: ServiceContainer = Depends(get_container)) -> list[TariffResponse]:
    rows = await list_bot_tariffs(container)
    return [TariffResponse.model_validate(row) for row in rows]


@router.get("/dashboard", response_model=BotDashboardResponse)
async def dashboard_endpoint(
    telegram_id: int,
    container: ServiceContainer = Depends(get_container),
) -> BotDashboardResponse:
    payload = await get_user_dashboard(container, telegram_id=telegram_id)
    if container.settings.family_checkout_enabled:
        # Family obtains a profile separately, after the current entitlement is rechecked.
        payload = {**payload, "vpn_configuration": None}
    return BotDashboardResponse.model_validate(payload)


@router.get("/notifications", response_model=NotificationSettings)
async def get_notifications(
    telegram_id: int = Query(gt=0, lt=2**63), container: ServiceContainer = Depends(get_container),
) -> NotificationSettings:
    return NotificationSettings.model_validate(await container.applications.notifications.settings(telegram_id))


@router.get("/periods", response_model=BotPeriodHistory)
async def period_history(
    telegram_id: int = Query(gt=0, lt=2**63), before: int | None = Query(default=None, gt=0, lt=2**63),
    container: ServiceContainer = Depends(get_container),
) -> BotPeriodHistory:
    result = await container.queries.bot.periods(telegram_id=telegram_id, before=before)
    return BotPeriodHistory.model_validate(result)


@router.get("/orders", response_model=BotOrderHistory)
async def order_history_endpoint(
    telegram_id: int = Query(gt=0, lt=2**63),
    before: int | None = Query(default=None, gt=0, lt=2**63),
    container: ServiceContainer = Depends(get_container),
) -> BotOrderHistory:
    result = await container.applications.check_order.history(telegram_id=telegram_id, before=before)
    return BotOrderHistory.model_validate(result)
