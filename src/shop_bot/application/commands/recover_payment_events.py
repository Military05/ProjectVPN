from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from shop_bot.application.delivery import recover_batch
from shop_bot.application.job_names import JobName


async def recover_payment_events(container: Any, *, limit: int = 100) -> Mapping[str, int]:
    async with container.uow() as uow:
        event_ids = await uow.payments.list_received_payment_event_ids(limit=limit)
    return await recover_batch(
        container.job_queue, JobName.PROCESS_PAYMENT_EVENT, event_ids, count_key="enqueued",
    )
