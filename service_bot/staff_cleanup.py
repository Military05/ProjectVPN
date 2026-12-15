"""Retire exact Telegram deliveries, independently of billing and customer support."""

import logging

from aiogram.exceptions import (
    TelegramAPIError,
    TelegramBadRequest,
    TelegramForbiddenError,
    TelegramRetryAfter,
)

import orders
import people
import views
from lifecycle import sleep, tick
from storage import queue, row

logger = logging.getLogger(__name__)


async def used_prompt(db, source):
    if source.get("group_prompt_for") is not None:
        await db.execute(
            "INSERT INTO staff_cleanup(entry) VALUES (%s) ON CONFLICT DO NOTHING",
            (source["id"],),
        )


async def _restore(db, cfg):
    """Restore a requested order once, with its own immutable tariff."""
    order = await row(
        db,
        """SELECT o.id,o.client,o.service,o.archived,o.state,
                  v.title,v.price_minor,v.currency,v.duration_months
           FROM staff_order_restore r JOIN orders o ON o.id=r.order_id
           LEFT JOIN order_tariffs ot ON ot.order_id=o.id
           LEFT JOIN tariff_versions v ON (v.tariff_id,v.version)=(ot.tariff_id,ot.version)
           ORDER BY r.order_id LIMIT 1 FOR NO KEY UPDATE OF o SKIP LOCKED""",
    )
    if not order:
        return False
    oid = order["id"]
    await db.execute("DELETE FROM staff_order_restore WHERE order_id=%s", (oid,))
    if order["archived"] or order["state"] != "requested":
        return True
    service = order["service"]
    topic = cfg.topics[service]
    if await row(
        db,
        """SELECT 1 FROM outbox b WHERE b.order_id=%s AND b.destination=%s AND b.topic=%s
              AND b.keyboard IS NOT NULL AND b.failed IS NULL
              AND NOT EXISTS (SELECT 1 FROM staff_cleanup c WHERE c.entry=b.id)""",
        oid,
        cfg.group,
        topic,
    ):
        return True
    if order["title"]:
        await orders.card(db, cfg, order, order)
    else:
        # Legacy orders do not carry a tariff snapshot.
        client = await people.label(db, order["client"])
        await queue(
            db,
            cfg.group,
            f"{client} · Заказ · {cfg.names[service]}\nЗаказ восстановлен.",
            views.review_order(oid),
            topic=topic,
            order=oid,
        )
    return True


async def _next(db, cfg):
    await db.execute(
        """INSERT INTO staff_cleanup(entry)
           SELECT pending.entry FROM (
               SELECT d.preview AS entry FROM group_drafts d
               WHERE d.decision IS NULL AND d.created_at <= now()-interval '10 minutes'
               UNION ALL SELECT entry FROM expired_staff_history
           ) pending
           WHERE NOT EXISTS (SELECT 1 FROM staff_cleanup c WHERE c.entry=pending.entry)
           LIMIT 10 ON CONFLICT DO NOTHING"""
    )
    # Revalidate the chat, topic and durable link at deletion time. Never use
    # a group_reply_to, draft.original or a callback-supplied Telegram ID.
    task = await row(
        db,
        """SELECT c.entry,c.attempts,b.sent_id,b.topic,b.order_id,
                  coalesce(o.service,t.service) AS service,
                  b.keyboard IS NOT NULL AS buttons,
                  b.photo_id IS NOT NULL AS photo
           FROM staff_cleanup c JOIN outbox b ON b.id=c.entry
           JOIN installation i ON i.id=1 AND i.group_id=b.destination
           JOIN forum_topics f ON f.topic=b.topic
           LEFT JOIN orders o ON o.id=b.order_id
           LEFT JOIN group_drafts d ON d.preview=b.id
           LEFT JOIN payment_requests p ON p.preview=b.id AND p.decision='approved'
           LEFT JOIN outbox grant_card ON grant_card.id=p.origin
             AND grant_card.destination=b.destination AND grant_card.topic=b.topic
           LEFT JOIN tickets t ON t.id=coalesce(b.ticket,d.ticket,grant_card.ticket)
           WHERE c.result IS NULL AND c.due<=now() AND b.sent_id>0
             AND b.destination=%s AND b.destination<0 AND b.failed IS NULL
             AND NOT b.ticket_summary
             AND f.service=coalesce(o.service,t.service)
             AND (o.archived OR (o.id IS NOT NULL AND c.attempts>0)
                  OR b.group_prompt_for IS NOT NULL OR b.staff_reader IS NOT NULL
                  OR (grant_card.id IS NOT NULL AND b.id<>grant_card.id
                      AND b.ticket IS NULL AND b.keyboard IS NOT NULL)
                  OR (d.preview IS NOT NULL AND (d.decision IS NOT NULL
                       OR d.created_at<=now()-interval '10 minutes' OR t.closed_at IS NOT NULL))
                  OR (t.closed_at IS NOT NULL AND b.ticket=t.id AND b.keyboard IS NOT NULL
                      AND b.staff_reader IS NULL AND b.group_prompt_for IS NULL
                      AND EXISTS (
                          SELECT 1 FROM outbox final WHERE final.ticket=t.id
                            AND final.destination=b.destination AND final.topic=b.topic
                            AND final.ticket_summary AND final.sent_id>0
                            AND final.failed IS NULL AND final.id>b.id
                      )))
           ORDER BY c.due,c.entry LIMIT 1 FOR UPDATE OF c SKIP LOCKED""",
        cfg.group,
    )
    if not task or cfg.topics.get(task["service"]) != task["topic"]:
        return None
    await db.execute(
        """UPDATE staff_cleanup SET attempts=attempts+1,due=now()+interval '60 seconds'
           WHERE entry=%s""",
        (task["entry"],),
    )
    return task


async def _remove(bot, group, task):
    target = {"chat_id": group, "message_id": task["sent_id"], "request_timeout": 5}
    try:
        await bot.delete_message(**target)
        return "deleted"
    except TelegramBadRequest as exc:
        if "message to delete not found" in exc.message.lower():
            return "missing"
    except TelegramForbiddenError:
        pass

    # Telegram may no longer permit deletion. Redact what is still editable.
    text = "Заказ в архиве." if task["order_id"] else "Работа с сообщением завершена."
    try:
        if task["photo"]:
            await bot.edit_message_caption(**target, caption=text, reply_markup=None)
        else:
            await bot.edit_message_text(**target, text=text, reply_markup=None)
        return "edited"
    except (TelegramBadRequest, TelegramForbiddenError) as exc:
        if "message is not modified" in exc.message.lower():
            return "edited"
    if task["buttons"]:
        try:
            await bot.edit_message_reply_markup(**target, reply_markup=None)
            return "disabled"
        except (TelegramBadRequest, TelegramForbiddenError):
            pass
    return "failed"


async def clean(store, bot, cfg):
    """Process one restoration or one deletion. Never hold a DB lock over HTTP."""
    async with store.transaction() as db:
        if await _restore(db, cfg):
            return True
        task = await _next(db, cfg)
    if not task:
        return False
    result, delay = None, 0
    try:
        result = await _remove(bot, cfg.group, task)
    except TelegramRetryAfter as exc:
        delay = max(1, exc.retry_after)
    except (TelegramAPIError, OSError):
        if task["attempts"] >= 7:
            result = "failed"
        else:
            delay = 2 ** (task["attempts"] + 1)
    if result == "failed":
        logger.warning("Telegram declined staff cleanup for outbox %s", task["entry"])
    async with store.transaction() as db:
        await db.execute(
            """UPDATE staff_cleanup SET result=%s,due=now()+%s*interval '1 second'
               WHERE entry=%s AND result IS NULL""",
            (result, delay, task["entry"]),
        )
    return True


async def worker(store, bot, cfg):
    """Keep cleanup I/O independent of delivery latency and Telegram polling."""
    while tick():
        worked = await clean(store, bot, cfg)
        await sleep(0.25 if worked else 1.0)
