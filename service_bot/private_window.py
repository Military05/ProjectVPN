"""One private Telegram window per customer and recoverable cleanup of old messages."""

import logging
import time

from aiogram.exceptions import (
    TelegramAPIError,
    TelegramBadRequest,
    TelegramForbiddenError,
    TelegramRetryAfter,
)

from storage import row, rows

logger = logging.getLogger(__name__)


async def current(db, uid):
    return await row(
        db,
        """SELECT id,sent_id,window_started_at,
                  window_started_at > CURRENT_TIMESTAMP - interval '46 hours' AS recent
           FROM outbox WHERE destination=%s AND window_started_at IS NOT NULL
             AND sent_id IS NOT NULL""",
        uid,
    )


async def adopt_history(db, uid, new_id):
    """Retire old keyboards on first successful display, per customer.

    Only menu output and content backed by this customer's own order or
    support history qualify. Staff prompts and unlinked messages stay intact.
    """
    await db.execute(
        """WITH archived AS (
          UPDATE outbox o SET retired_sent_id=o.sent_id,sent_id=NULL
          WHERE o.destination=%s AND o.destination>0 AND o.sent_id>0 AND o.sent_id<>%s
            AND o.topic IS NULL AND o.reply_assignment IS NULL AND o.keyboard IS NOT NULL
            AND o.window_started_at IS NULL AND (
                (o.ticket IS NULL AND o.order_id IS NULL AND
                  (o.cover IS NOT NULL OR o.keyboard LIKE '%%"home"%%'
                   OR o.keyboard LIKE '%%"menu:%%'))
                OR EXISTS (SELECT 1 FROM orders p
                           WHERE p.client=o.destination AND p.id=o.order_id)
                OR EXISTS (SELECT 1 FROM tickets t JOIN messages m ON m.ticket=t.id
                           WHERE t.client=o.destination AND t.id=o.ticket)
            )
          RETURNING id
        )
        INSERT INTO window_cleanup(entry,incoming) SELECT id,false FROM archived
        ON CONFLICT DO NOTHING""",
        (uid, new_id),
    )


async def keep_customer_message(db, entry):
    """Reserve this accepted input, including a photo, until its successor arrives."""
    # svc_bot can set due only by UPDATE. Both writes share the incoming
    # message transaction, so the cleanup worker never sees the default due.
    await db.execute(
        "INSERT INTO window_cleanup(entry,incoming) VALUES (%s,true)",
        (entry,),
    )
    await db.execute(
        """UPDATE window_cleanup SET due='Infinity'::double precision
           WHERE entry=%s AND incoming""",
        (entry,),
    )


async def replace(db, item, previous, sent):
    """Move the interactive anchor only in the successful delivery transaction."""
    uid = item["destination"]
    started = None
    if previous:
        await db.execute(
            """UPDATE outbox SET retired_sent_id=sent_id,sent_id=NULL
            WHERE id=%s AND destination=%s AND sent_id=%s AND window_started_at IS NOT NULL""",
            (previous["id"], uid, previous["sent_id"]),
        )
        if previous["sent_id"] == sent:
            started = previous["window_started_at"]
        else:
            await db.execute(
                "INSERT INTO window_cleanup(entry,incoming) VALUES(%s,false)",
                (previous["id"],),
            )
    else:
        await adopt_history(db, uid, sent)
    await db.execute(
        """UPDATE outbox SET window_started_at=COALESCE(%s,clock_timestamp()) WHERE id=%s""",
        (started, item["id"]),
    )
    if item["cleanup_id"] and item["cleanup_id"] != sent:
        enqueued = await db.execute(
            "INSERT INTO window_cleanup(entry,incoming) VALUES(%s,true) ON CONFLICT DO NOTHING",
            (item["id"],),
        )
        if not enqueued.rowcount and item["ticket"] is not None:
            # Only support acknowledgements reserve an input. A menu command,
            # an employee reply and an unsuccessful edit never retire it.
            await db.execute(
                """UPDATE window_cleanup c SET due=0
                   FROM outbox old
                   WHERE old.id=c.entry AND c.incoming AND c.due='Infinity'
                     AND old.destination=%s AND old.destination>0
                     AND old.topic IS NULL AND old.reply_assignment IS NULL
                     AND old.ticket IS NOT NULL AND old.cleanup_id IS NOT NULL
                     AND old.cleanup_id<>%s AND old.id<%s
                     AND EXISTS (SELECT 1 FROM window_cleanup latest
                                 WHERE latest.entry=%s AND latest.incoming
                                   AND latest.due='Infinity')""",
                (uid, item["cleanup_id"], item["id"], item["id"]),
            )


async def clean(store, bot):
    """One bounded batch, scoped to a recorded private delivery.

    A Telegram refusal or rate limit here must never replay a purchase,
    support answer, or previously accepted send.
    """
    async with store.transaction() as db:
        tasks = await rows(
            db,
            """SELECT c.entry,c.incoming,c.attempts,o.destination,
                   CASE WHEN c.incoming THEN o.cleanup_id ELSE o.retired_sent_id END AS mid,
                   active.sent_id AS keep
               FROM window_cleanup c JOIN outbox o ON o.id=c.entry
               JOIN outbox active ON active.destination=o.destination
                 AND active.window_started_at IS NOT NULL AND active.sent_id IS NOT NULL
               WHERE o.destination>0 AND o.topic IS NULL AND o.reply_assignment IS NULL
                 AND c.due<=%s ORDER BY c.due,c.entry LIMIT 100""",
            time.time(),
        )
    if not tasks:
        return False
    first = tasks[0]
    uid = first["destination"]
    batch = [t for t in tasks if t["destination"] == uid]
    delete_many = getattr(bot, "delete_messages", None)
    if not delete_many or first["attempts"]:
        batch = [first]
    ids = list(
        dict.fromkeys(t["mid"] for t in batch if t["mid"] and t["mid"] != t["keep"])
    )
    delay = None
    try:
        if len(ids) > 1:
            await delete_many(chat_id=uid, message_ids=ids, request_timeout=5)
        elif ids:
            await bot.delete_message(chat_id=uid, message_id=ids[0], request_timeout=5)
    except TelegramRetryAfter as exc:
        delay = exc.retry_after
    except (TelegramBadRequest, TelegramForbiddenError):
        # Split an unsuccessful batch. A single inaccessible/deleted/expired
        # message is final. Its archived buttons already have no authority.
        if len(ids) > 1:
            delay = 1
        elif ids and not first["incoming"]:
            try:
                await bot.edit_message_reply_markup(
                    chat_id=uid,
                    message_id=ids[0],
                    reply_markup=None,
                    request_timeout=3,
                )
            except (OSError, TelegramAPIError):
                logger.info("Old private keyboard is no longer editable")
    except (OSError, TelegramAPIError):
        if first["attempts"] < 4:
            delay = 2 ** (first["attempts"] + 1)
    entries = [t["entry"] for t in batch]
    kinds = [t["incoming"] for t in batch]
    async with store.transaction() as db:
        keys = " WHERE (entry,incoming) IN (SELECT * FROM unnest(%s::bigint[],%s::boolean[]))"
        if delay is None:
            await db.execute("DELETE FROM window_cleanup" + keys, (entries, kinds))
        else:
            await db.execute(
                "UPDATE window_cleanup SET attempts=attempts+1,due=%s" + keys,
                (time.time() + delay, entries, kinds),
            )
    return True
