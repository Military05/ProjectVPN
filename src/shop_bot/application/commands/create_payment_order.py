from __future__ import annotations

from collections.abc import Mapping
from typing import Any
from uuid import UUID


async def create_payment_order(
    container: Any,
    *,
    telegram_id: int,
    tariff_id: int,
    provider: str | None = None,
    server_id: int | None = None,
    transition_id: UUID | None = None,
    confirmed_offer: str | None = None,
    idempotency_key: str | None = None,
    username: str | None = None,
    name_or_nick: str | None = None,
) -> Mapping[str, Any]:
    return await container.applications.create_payment.execute(
        telegram_id=telegram_id,
        tariff_id=tariff_id,
        provider=provider,
        **({"server_id": server_id} if server_id is not None else {}),
        **({"transition_id": transition_id} if transition_id else {}),
        **({"confirmed_offer": confirmed_offer} if confirmed_offer else {}),
        idempotency_key=idempotency_key,
        username=username,
        name_or_nick=name_or_nick,
    )
