"""Private handoff from the existing Family bot to the isolated ProjectVPN payment API."""

from __future__ import annotations

from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from shop_bot.apps.api.deps import get_container
from shop_bot.apps.api.routes.family import PRIVATE_HEADERS, profile_response
from shop_bot.bootstrap.container import ServiceContainer
from shop_bot.core.security import require_internal_api_key

router = APIRouter(prefix="/bot/family", dependencies=[Depends(require_internal_api_key)])


class CheckoutLink(BaseModel, extra="forbid"):
    telegram_id: int = Field(strict=True, gt=0, lt=2**63)
    payment_order_id: int = Field(strict=True, gt=0, lt=2**63)


class PaidProfile(BaseModel, extra="forbid"):
    telegram_id: int = Field(strict=True, gt=0, lt=2**63)
    kind: Literal["key", "qr"]


@router.get("/checkout")
async def checkout_capability(telegram_id: Annotated[int, Query(gt=0, lt=2**63)]) -> JSONResponse:
    # The router dependency checks both the key and this single query identity.
    return JSONResponse({"enabled": True}, headers=PRIVATE_HEADERS)


@router.post("/checkout-link")
async def checkout_link(
    payload: CheckoutLink,
    request: Request,
    container: Annotated[ServiceContainer, Depends(get_container)],
) -> JSONResponse:
    if request.url.query:
        raise HTTPException(400, "Unexpected query")
    url = await container.applications.check_order.checkout_link(
        telegram_id=payload.telegram_id, order_id=payload.payment_order_id,
    )
    return JSONResponse({"url": url}, headers=PRIVATE_HEADERS)


@router.post("/paid-profile")
async def paid_profile(
    payload: PaidProfile,
    request: Request,
    container: Annotated[ServiceContainer, Depends(get_container)],
) -> JSONResponse:
    if request.url.query:
        raise HTTPException(400, "Unexpected query")
    dashboard = await container.queries.bot.get_dashboard(telegram_id=payload.telegram_id)
    configuration = dashboard.get("vpn_configuration")
    if not dashboard.get("subscription") or not configuration or not configuration.get("uri"):
        raise HTTPException(404, "Access unavailable")
    return profile_response(payload.kind, configuration["uri"])
