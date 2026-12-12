"""Delivery hints for work that PostgreSQL can reconstruct after commit."""
from __future__ import annotations

import logging
from collections.abc import Iterable

from shop_bot.application.job_names import JobName
from shop_bot.application.ports import JobQueue

logger = logging.getLogger(__name__)


class QueueUnavailable(ConnectionError):
    """The broker did not acknowledge a delivery."""


async def notify_committed(queue: JobQueue, job: JobName, entity_id: int, *args: str) -> None:
    """Only for persisted intents covered by a due scan or reconciliation."""
    try:
        await queue.enqueue(job, entity_id, *args)
    except (ConnectionError, TimeoutError) as exc:
        # A lost acknowledgement can also mean the broker already accepted it.
        logger.warning("delivery_deferred job=%s id=%d error=%s", job, entity_id, type(exc).__name__)


async def recover_batch(
    queue: JobQueue, job: JobName, ids: Iterable[int], *, count_key: str = "queued",
) -> dict[str, int]:
    """Isolate failures by ID. Cron will read still-due rows on its next pass."""
    sent = failures = 0
    for entity_id in ids:
        try:
            await queue.enqueue(job, entity_id)
        except Exception as exc:
            failures += 1
            logger.warning("recovery_enqueue_failed job=%s id=%d error=%s", job, entity_id, type(exc).__name__)
        else:
            sent += 1
    result = {count_key: sent}
    if failures:
        result["enqueue_failures"] = failures
    return result
