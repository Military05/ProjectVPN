from __future__ import annotations

from typing import Any

import httpx

from shop_bot.core.config import Settings
from shop_bot.core.exceptions import CapacityUnavailable, OfferChanged, SalesPaused
from shop_bot.schemas.bot import (
    BotCreateOrderResponse, BotDashboardResponse, BotOrderHistory, BotOrderStatus, BotUserResponse, TariffResponse,
    BotPeriodHistory, NotificationSettings,
)


class BackendApiClient:
    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        self._client = httpx.AsyncClient(
            base_url=str(settings.backend_base_url).rstrip("/"),
            timeout=settings.request_timeout_seconds,
            headers={"X-Internal-Api-Key": settings.internal_api_key},
        )

    @property
    def beta_simulation(self) -> bool:
        return self._settings.beta_simulation

    async def request_support(self, telegram_id: int, order_id: int, request_id: str) -> None:
        response = await self._client.post(
            f"/bot/orders/{order_id}/support", json={"telegram_id": telegram_id, "request_id": request_id},
        )
        response.raise_for_status()

    async def simulate_payment(self, telegram_id: int, order_id: int, request_id: str) -> None:
        response = await self._client.post(
            f"/bot/orders/{order_id}/simulate", json={"telegram_id": telegram_id, "request_id": request_id},
        )
        response.raise_for_status()

    async def close(self) -> None:
        await self._client.aclose()

    async def register_user(
        self,
        *,
        telegram_id: int,
        username: str | None,
        name_or_nick: str,
    ) -> BotUserResponse:
        response = await self._client.post(
            "/bot/register",
            json={
                "telegram_id": telegram_id,
                "username": username,
                "name_or_nick": name_or_nick,
            },
        )
        response.raise_for_status()
        return BotUserResponse.model_validate(response.json())

    async def list_tariffs(self) -> list[TariffResponse]:
        response = await self._client.get("/bot/tariffs")
        response.raise_for_status()
        return [TariffResponse.model_validate(item) for item in response.json()]

    @property
    def messages_enabled(self) -> bool:
        return self._settings.customer_messages_enabled

    async def notifications(self, telegram_id: int, changes: dict[str, Any]) -> NotificationSettings:
        if changes:
            response = await self._client.post("/bot/notifications", json={**changes, "telegram_id": telegram_id})
        else:
            response = await self._client.get("/bot/notifications", params={"telegram_id": telegram_id})
        response.raise_for_status()
        return NotificationSettings.model_validate(response.json())

    @property
    def capacity_enabled(self) -> bool:
        return self._settings.capacity_reservations_enabled

    async def capacity_offer(self, telegram_id: int, tariff_id: int, server_id: int | None = None) -> dict:
        params = {"telegram_id": telegram_id}
        if server_id:
            params["server_id"] = server_id
        response = await self._client.get(f"/bot/offers/{tariff_id}", params=params)
        response.raise_for_status()
        return response.json()

    async def notify_seat(self, telegram_id: int, tariff_id: int) -> None:
        response = await self._client.post(
            "/bot/capacity/notify", json={"telegram_id": telegram_id, "tariff_id": tariff_id},
        )
        response.raise_for_status()

    async def delivery_choice(self, telegram_id: int, order_id: int, choice: str) -> None:
        response = await self._client.post(
            f"/bot/orders/{order_id}/delivery", json={"telegram_id": telegram_id, "choice": choice},
        )
        response.raise_for_status()

    async def transition_quote(self, telegram_id: int, tariff_id: int, server_id: int) -> dict:
        response = await self._client.post(
            "/bot/transitions", json={"telegram_id": telegram_id, "tariff_id": tariff_id, "server_id": server_id},
        )
        response.raise_for_status()
        return response.json()

    async def transition_detail(self, telegram_id: int, transition_id: str) -> dict:
        response = await self._client.get(f"/bot/transitions/{transition_id}", params={"telegram_id": telegram_id})
        response.raise_for_status()
        return response.json()

    async def transition_decision(self, telegram_id: int, order_id: int, revision: int, action: str) -> str:
        response = await self._client.post(
            f"/bot/orders/{order_id}/transition", json={"telegram_id": telegram_id, "revision": revision, "action": action},
        )
        response.raise_for_status()
        return response.json()["status"]

    async def create_order(
        self,
        *,
        telegram_id: int,
        tariff_id: int,
        provider: str | None,
        idempotency_key: str,
        username: str | None,
        name_or_nick: str | None,
        server_id: int | None = None,
        transition_id: str | None = None,
        confirmed_offer: str | None = None,
    ) -> BotCreateOrderResponse:
        response = await self._client.post(
            "/bot/orders",
            json={
                "telegram_id": telegram_id,
                "tariff_id": tariff_id,
                **({"server_id": server_id} if server_id else {}),
                **({"transition_id": transition_id} if transition_id else {}),
                **({"confirmed_offer": confirmed_offer} if confirmed_offer else {}),
                "provider": provider,
                "idempotency_key": idempotency_key,
                "username": username,
                "name_or_nick": name_or_nick,
            },
        )
        if response.status_code == 409 and response.json().get("code") == "offer_changed":
            raise OfferChanged("Refresh the offer")
        if response.status_code == 409 and response.json().get("code") == "sales_paused":
            raise SalesPaused("New sales paused")
        if response.status_code == 409 and response.json().get("code") == "capacity_unavailable":
            raise CapacityUnavailable("No seats for the selected location")
        response.raise_for_status()
        return BotCreateOrderResponse.model_validate(response.json())

    async def check_order(self, *, telegram_id: int, order_id: int, request_id: str) -> BotOrderStatus:
        response = await self._client.post(
            f"/bot/orders/{order_id}/check", json={"telegram_id": telegram_id, "request_id": request_id},
        )
        response.raise_for_status()
        return BotOrderStatus.model_validate(response.json())

    async def order_history(self, *, telegram_id: int, before: int | None = None) -> BotOrderHistory:
        params = {"telegram_id": telegram_id}
        if before is not None:
            params["before"] = before
        response = await self._client.get("/bot/orders", params=params)
        response.raise_for_status()
        return BotOrderHistory.model_validate(response.json())

    async def period_history(self, telegram_id: int, before: int | None = None) -> BotPeriodHistory:
        params = {"telegram_id": telegram_id}
        if before is not None:
            params["before"] = before
        response = await self._client.get("/bot/periods", params=params)
        response.raise_for_status()
        return BotPeriodHistory.model_validate(response.json())

    async def get_dashboard(self, *, telegram_id: int) -> BotDashboardResponse:
        response = await self._client.get("/bot/dashboard", params={"telegram_id": telegram_id})
        response.raise_for_status()
        return BotDashboardResponse.model_validate(response.json())
