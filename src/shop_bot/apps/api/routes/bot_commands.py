from __future__ import annotations

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Path, Query

from shop_bot.apps.api.deps import get_container
from shop_bot.application.commands.create_payment_order import create_payment_order
from shop_bot.application.commands.register_bot_user import register_bot_user
from shop_bot.bootstrap.container import ServiceContainer
from shop_bot.core.security import require_internal_api_key
from shop_bot.schemas.bot import (
    BotCheckOrderRequest, BotDeliveryChoice, BotSeatNotice, NotificationSettings, NotificationUpdate,
    BotOrderStatus, BotSupportRequest, PilotTicket,
    BotCreateOrderRequest, BotIntentLookup,
    BotCreateOrderResponse,
    BotRegisterRequest,
    BotUserResponse, BotTransitionQuote, BotTransitionDecision,
)

router = APIRouter(prefix="/bot", tags=["bot-command"], dependencies=[Depends(require_internal_api_key)])


@router.post("/notifications", response_model=NotificationSettings)
async def set_notifications(
    payload: NotificationUpdate, container: ServiceContainer = Depends(get_container),
) -> NotificationSettings:
    changes = payload.model_dump(exclude_none=True, exclude={"telegram_id"})
    result = await container.applications.notifications.settings(payload.telegram_id, changes)
    return NotificationSettings.model_validate(result)


@router.post("/register", response_model=BotUserResponse)
async def register_bot_user_endpoint(
    payload: BotRegisterRequest,
    container: ServiceContainer = Depends(get_container),
) -> BotUserResponse:
    row = await register_bot_user(
        container,
        telegram_id=payload.telegram_id,
        username=payload.username,
        name_or_nick=payload.name_or_nick,
    )
    return BotUserResponse.model_validate(row)


@router.get("/offers/{tariff_id}")
async def capacity_offer(
    tariff_id: int = Path(gt=0), telegram_id: int = Query(gt=0, lt=2**63),
    server_id: int | None = Query(default=None, gt=0, lt=2**63), container: ServiceContainer = Depends(get_container),
) -> dict:
    offer = await container.applications.capacity.offer(
        telegram_id=telegram_id, tariff_id=tariff_id, server_id=server_id,
    )
    return {**offer, "notifications": container.applications.capacity_control.notifications}


@router.post("/capacity/notify")
async def subscribe_to_seat(
    payload: BotSeatNotice, container: ServiceContainer = Depends(get_container),
) -> dict[str, bool]:
    return await container.applications.capacity_control.subscribe(**payload.model_dump())


@router.post("/orders/{payment_order_id}/delivery")
async def choose_delivery(
    payload: BotDeliveryChoice, payment_order_id: int = Path(gt=0, lt=2**63),
    container: ServiceContainer = Depends(get_container),
) -> dict[str, str]:
    return await container.applications.capacity_control.choose(order_id=payment_order_id, **payload.model_dump())


@router.post("/transitions")
async def quote_transition(
    payload: BotTransitionQuote, container: ServiceContainer = Depends(get_container),
) -> dict:
    return await container.applications.plan_switch.quote(**payload.model_dump())


@router.get("/transitions/{transition_id}")
async def transition_detail(
    transition_id: UUID, telegram_id: int = Query(gt=0, lt=2**63), container: ServiceContainer = Depends(get_container),
) -> dict:
    return await container.applications.plan_switch.detail(telegram_id=telegram_id, transition_id=transition_id)


@router.post("/orders/{payment_order_id}/transition")
async def decide_transition(
    payload: BotTransitionDecision, payment_order_id: int = Path(gt=0, lt=2**63),
    container: ServiceContainer = Depends(get_container),
) -> dict[str, str]:
    result = await container.applications.plan_switch.reconcile(payment_order_id, **payload.model_dump())
    return {"status": result}


@router.post("/orders", response_model=BotCreateOrderResponse)
async def create_order_endpoint(
    payload: BotCreateOrderRequest,
    container: ServiceContainer = Depends(get_container),
) -> BotCreateOrderResponse:
    settings = container.settings
    if settings.closed_beta_enabled and payload.provider not in (None, settings.payment_default_provider):
        raise HTTPException(status_code=422, detail="Provider unavailable in this beta")
    order = await create_payment_order(
        container,
        telegram_id=payload.telegram_id,
        tariff_id=payload.tariff_id,
        provider=payload.provider,
        server_id=payload.server_id,
        transition_id=payload.transition_id,
        confirmed_offer=payload.confirmed_offer,
        idempotency_key=payload.idempotency_key,
        username=payload.username,
        name_or_nick=payload.name_or_nick,
    )
    if settings.family_checkout_enabled:
        # Family reads the confirmation URL only through the dedicated owner-checked endpoint.
        order = {**order, "payment_url": None, "provider_payment_id": None}
    return BotCreateOrderResponse.model_validate(order)


def _require_beta_participant(container: ServiceContainer, telegram_id: int) -> None:
    settings = container.settings
    if not settings.closed_beta_enabled or telegram_id not in settings.beta_telegram_ids:
        raise HTTPException(404, "Order not found")


@router.post("/orders/lookup")
async def lookup_order(
    payload: BotIntentLookup, container: Annotated[ServiceContainer, Depends(get_container)],
) -> dict[str, int | None]:
    # The key is reconstructed on the server. Never include a key in a URL or return a checkout link.
    _require_beta_participant(container, payload.telegram_id)
    number = await container.applications.check_order.by_intent(**payload.model_dump())
    return {"payment_order_id": number}


@router.post("/orders/{payment_order_id}/support", response_model=PilotTicket)
async def request_support(
    payload: BotSupportRequest, payment_order_id: int = Path(gt=0, lt=2**63),
    container: ServiceContainer = Depends(get_container),
) -> PilotTicket:
    if payload.family_ticket_id is not None:
        _require_beta_participant(container, payload.telegram_id)
    return PilotTicket.model_validate(await container.applications.check_order.ask(
        telegram_id=payload.telegram_id, order_id=payment_order_id,
        **({"family_ticket_id": payload.family_ticket_id, "family_state": payload.family_state}
           if payload.family_ticket_id is not None else {}),
    ))


@router.post("/orders/{payment_order_id}/check", response_model=BotOrderStatus)
async def check_order_endpoint(
    payload: BotCheckOrderRequest,
    payment_order_id: int = Path(gt=0, lt=2**63),
    container: ServiceContainer = Depends(get_container),
) -> BotOrderStatus:
    state = await container.applications.check_order.execute(
        telegram_id=payload.telegram_id, order_id=payment_order_id, request_id=payload.request_id,
    )
    return BotOrderStatus.model_validate(state)
