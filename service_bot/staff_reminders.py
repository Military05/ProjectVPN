"""One silent, editable reminder per staff topic. No message bodies or names."""

import logging

from aiogram.exceptions import (
    TelegramAPIError,
    TelegramBadRequest,
    TelegramForbiddenError,
    TelegramRetryAfter,
)
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
from psycopg.errors import DeadlockDetected, LockNotAvailable, QueryCanceled

from lifecycle import sleep, tick
from storage import row

logger = logging.getLogger(__name__)


async def set_waiting(db, tid, waiting: bool) -> bool:
    """Caller owns the ticket lock and has checked the current assignee."""
    result = await db.execute(
        """UPDATE support_status s SET waiting=%s,
               unanswered_since=CASE WHEN NOT %s THEN statement_timestamp() END
           FROM tickets t WHERE t.id=s.ticket AND t.id=%s AND t.closed_at IS NULL
             AND s.waiting IS DISTINCT FROM %s""",
        (waiting, waiting, tid, waiting),
    )
    return bool(result.rowcount)


SNAPSHOT = """
    SELECT i.group_id,f.service,f.topic,r.sent_id,r.displayed,r.card,r.uncertain,
           r.due<=now() AS ready,r.attempts,coalesce(q.total,0) AS total,
           (SELECT b.sent_id FROM outbox b WHERE b.ticket=q.id
              AND b.destination=i.group_id AND b.topic=f.topic AND b.sent_id>0
              AND b.failed IS NULL AND b.keyboard IS NOT NULL AND NOT b.ticket_summary
              AND b.group_prompt_for IS NULL AND b.staff_reader IS NULL
              AND NOT EXISTS (SELECT 1 FROM staff_cleanup c WHERE c.entry=b.id)
            ORDER BY b.id DESC LIMIT 1) AS target
    FROM installation i CROSS JOIN forum_topics f
    LEFT JOIN support_reminders r ON r.service=f.service
    LEFT JOIN LATERAL (
        SELECT t.id,count(*) OVER () AS total
        FROM tickets t JOIN support_status s ON s.ticket=t.id
        WHERE t.service=f.service AND t.closed_at IS NULL AND NOT s.waiting
          AND s.unanswered_since<=now()-interval '15 minutes'
        ORDER BY s.unanswered_since,t.id LIMIT 1
    ) q ON true
    WHERE i.id=1 AND i.group_id=%s AND f.service=%s AND f.topic=%s
      AND (r.service IS NULL OR (r.destination=i.group_id AND r.topic=f.topic))
"""


async def _plan(db, group, service, topic):
    task = await row(db, SNAPSHOT, group, service, topic)
    if not task:
        return None
    if not task["total"] and not task["sent_id"]:
        if task["displayed"] is not None:
            await db.execute(
                "DELETE FROM support_reminders WHERE service=%s AND sent_id IS NULL",
                (service,),
            )
        return None
    if task["uncertain"] or task["ready"] is False:
        return None
    if (
        task["total"] == task["displayed"]
        and task["target"] == task["card"]
        and not task["attempts"]
    ):
        return None

    # Reserve before HTTP. A crash or timeout on sendMessage has an unknown
    # outcome. Never send a second copy for the same nonempty queue. Edits and
    # deletes, by contrast, can safely be retried against the same message ID.
    await db.execute(
        """INSERT INTO support_reminders(service,destination,topic,uncertain,attempts)
           VALUES(%s,%s,%s,true,1)
           ON CONFLICT(service) DO UPDATE SET uncertain=support_reminders.sent_id IS NULL,
               attempts=support_reminders.attempts+1,due=now()+interval '30 seconds'""",
        (service, group, topic),
    )
    return task


def _link(task):
    group = str(task["group_id"])
    if not group.startswith("-100") or not group[4:] or not task["target"]:
        return None
    url = f"https://t.me/c/{group[4:]}/{task['topic']}/{task['target']}"
    return InlineKeyboardMarkup(
        inline_keyboard=[[InlineKeyboardButton(text="Открыть обращение", url=url)]]
    )


async def _publish(bot, task):
    options = {"chat_id": task["group_id"], "request_timeout": 5}
    text = f"⏳ Без ответа 15 минут и дольше · {task['total']}"
    if not task["sent_id"]:
        message = await bot.send_message(
            **options,
            message_thread_id=task["topic"],
            text=text,
            reply_markup=_link(task),
            disable_notification=True,
        )
        if message.message_id <= 0:
            raise OSError("Unconfirmed reminder")
        return message.message_id

    options["message_id"] = task["sent_id"]
    if not task["total"]:
        try:
            await bot.delete_message(**options)
            return None
        except (TelegramBadRequest, TelegramForbiddenError) as error:
            if "message to delete not found" in error.message.lower():
                return None
            # Telegram may still allow editing after the deletion window.
            text = "Сейчас нет обращений без ответа дольше 15 минут."
    try:
        await bot.edit_message_text(**options, text=text, reply_markup=_link(task))
    except TelegramBadRequest as error:
        if "message to edit not found" in error.message.lower():
            return None
        if "message is not modified" not in error.message.lower():
            raise
    return task["sent_id"] if task["total"] else None


async def _sync_topic(store, bot, group, service, topic):
    async with store.transaction() as db:
        task = await _plan(db, group, service, topic)
    if not task:
        return False

    delay = None
    try:
        sent_id = await _publish(bot, task)
    except TelegramRetryAfter as error:
        delay = max(1, error.retry_after)
    except (TelegramAPIError, OSError) as error:
        logger.warning("Support reminder %s failed (%s)", service, type(error).__name__)
        if not task["sent_id"] and not isinstance(
            error, (TelegramBadRequest, TelegramForbiddenError)
        ):
            return False
        delay = min(3600, 30 * 2 ** min(task["attempts"] or 0, 7))

    async with store.transaction() as db:
        route = (service, group, topic)
        if delay is not None:
            await db.execute(
                """UPDATE support_reminders SET uncertain=false,due=now()+%s*interval '1 second'
                   WHERE service=%s AND destination=%s AND topic=%s""",
                (delay, *route),
            )
            return False
        if sent_id is None:
            await db.execute(
                """DELETE FROM support_reminders
                   WHERE service=%s AND destination=%s AND topic=%s""",
                route,
            )
        else:
            await db.execute(
                """UPDATE support_reminders SET sent_id=%s,displayed=%s,card=%s,
                       attempts=0,uncertain=false,due=now()
                   WHERE service=%s AND destination=%s AND topic=%s""",
                (sent_id, task["total"], task["target"], *route),
            )
    return True


async def sync(store, bot, cfg):
    changed = False
    for service, topic in cfg.topics.items():
        if not tick():
            break
        if await _sync_topic(store, bot, cfg.group, service, topic):
            changed = True
    return changed


async def worker(store, bot, cfg):
    while tick():
        try:
            await sync(store, bot, cfg)
        except (DeadlockDetected, LockNotAvailable, QueryCanceled) as error:
            # Retry contention. Connection loss must still stop the poller,
            # because the advisory lock belongs to the lost session.
            logger.warning("Support reminder delayed (%s)", type(error).__name__)
        await sleep(15)
