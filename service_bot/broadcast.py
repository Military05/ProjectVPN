"""Publish approved news and refresh native Telegram channel settings."""

import asyncio
import logging
import re
from html import escape

from aiogram.exceptions import (
    AiogramError,
    TelegramBadRequest,
    TelegramForbiddenError,
    TelegramNotFound,
    TelegramRetryAfter,
    TelegramUnauthorizedError,
)
from aiogram.types import LinkPreviewOptions

from channel_access import ChannelError, ChannelRateLimit, inspect_channel
from lifecycle import sleep, tick
from storage import row

logger = logging.getLogger(__name__)
UNCERTAIN = "Не удалось подтвердить отправку. Проверьте канал вручную перед созданием новой публикации."


def post_link(channel, sent_id):
    if re.fullmatch(r"[a-zA-Z0-9_]+", channel.channel_username or ""):
        return f"https://t.me/{channel.channel_username}/{sent_id}"
    target = str(channel.channel_id)
    if target.startswith("-100") and target[4:]:
        return f"https://t.me/c/{target[4:]}/{sent_id}"
    return None


async def recover(store):
    # Run only under the single-poller lock. We cannot prove a crashed send failed.
    async with store.transaction() as db:
        await db.execute(
            """UPDATE news_posts SET state='uncertain',error=%s,version=version+1,
            updated_at=clock_timestamp() WHERE state='sending'""",
            (UNCERTAIN,),
        )


async def take_post(db):
    return await row(
        db,
        """WITH candidate AS (
            SELECT id FROM news_posts WHERE state='queued' AND due<=now()
            ORDER BY due,id LIMIT 1 FOR UPDATE SKIP LOCKED
        ) UPDATE news_posts p SET state='sending',updated_at=clock_timestamp(),version=p.version+1
        FROM candidate c, news_settings s WHERE p.id=c.id AND s.id=1
        RETURNING p.*, s.channel_id AS current_channel, s.bot_id AS current_bot""",
    )


async def finish_post(
    store, item, state, *, error=None, delay=0, sent_id=None, link=None
):
    async with store.transaction() as db:
        await db.execute(
            """UPDATE news_posts SET state=%s,version=version+1,error=%s,sent_id=%s,link=%s,
            published_at=CASE WHEN %s THEN clock_timestamp() END,
            due=now()+make_interval(secs=>%s),updated_at=clock_timestamp()
            WHERE id=%s AND version=%s AND state='sending'""",
            (
                state,
                error,
                sent_id,
                link,
                state == "published",
                delay,
                item["id"],
                item["version"],
            ),
        )


async def verify_target(bot, cfg, item):
    if item["bot_id"] != bot.id or item["channel_id"] == cfg.group:
        raise ChannelError("Привязка бота или канала изменилась. Проверьте настройки.")
    async with asyncio.timeout(25):
        return await inspect_channel(bot, item["channel_id"], cfg.group)


async def send(bot, chat_id, text):
    return await bot.send_message(
        chat_id=chat_id,
        text=text,
        parse_mode="HTML",
        link_preview_options=LinkPreviewOptions(is_disabled=True),
        request_timeout=15,
    )


async def publish(store, bot, cfg, item):
    try:
        if (item["channel_id"], item["bot_id"]) != (
            item["current_channel"],
            item["current_bot"],
        ):
            raise ChannelError(
                "Канал изменился. Проверьте настройки и подтвердите отправку заново."
            )
        channel = await verify_target(bot, cfg, item)
    except ChannelRateLimit as error:
        await finish_post(store, item, "queued", delay=error.retry_after)
        return error.retry_after
    except ChannelError as error:
        return await finish_post(store, item, "failed", error=str(error))
    except TimeoutError:
        return await finish_post(
            store, item, "failed", error="Проверка канала заняла слишком много времени."
        )
    text = f"<b>{escape(item['title'], quote=False)}</b>\n\n{escape(item['body'], quote=False)}"
    try:
        result = await send(bot, channel.channel_id, text)
    except TelegramRetryAfter as error:
        # A rate-limit rejection explicitly means Telegram did not send anything.
        await finish_post(store, item, "queued", delay=max(error.retry_after, 1))
        return error.retry_after
    except (
        TelegramBadRequest,
        TelegramForbiddenError,
        TelegramNotFound,
        TelegramUnauthorizedError,
    ):
        return await finish_post(
            store,
            item,
            "failed",
            error="Telegram отклонил публикацию. Проверьте текст и права бота в канале.",
        )
    except (AiogramError, OSError) as error:
        # Includes transport timeouts and malformed responses. Do not retry blindly.
        logger.warning("News send: %s", type(error).__name__)
        return await finish_post(store, item, "uncertain", error=UNCERTAIN)
    if result.message_id <= 0 or result.chat.id != channel.channel_id:
        return await finish_post(store, item, "uncertain", error=UNCERTAIN)
    await finish_post(
        store,
        item,
        "published",
        sent_id=result.message_id,
        link=post_link(channel, result.message_id),
    )


async def deliver_next(store, bot, cfg):
    async with store.transaction() as db:
        post = await take_post(db)
    if post:
        return max(1, await publish(store, bot, cfg, post) or 1)
    return 1


async def check_pending(store, bot, cfg):
    """Refresh only the pinned numeric channel. Never follow a recycled username."""
    async with store.transaction() as db:
        item = await row(
            db,
            """SELECT bot_id,channel_id,version,connection,channel_title,channel_username,
                discussion_id,discussion_title,reactions_enabled,issue
            FROM news_settings WHERE id=1 AND channel_id IS NOT NULL""",
        )
    if not item:
        return
    try:
        channel = await verify_target(bot, cfg, item)
    except ChannelRateLimit as error:
        return error.retry_after
    except (ChannelError, TimeoutError) as error:
        issue = (
            str(error)
            if isinstance(error, ChannelError)
            else "Проверка канала заняла слишком много времени."
        )
        metadata = (
            "waiting_for_channel",
            item["channel_title"],
            None,
            None,
            None,
            None,
            issue,
        )
    else:
        metadata = (
            "manual" if channel.discussion_id else "waiting_for_group",
            channel.channel_title,
            channel.channel_username,
            channel.discussion_id,
            channel.discussion_title,
            channel.reactions_enabled,
            channel.issue,
        )
    if metadata == (
        item["connection"],
        item["channel_title"],
        item["channel_username"],
        item["discussion_id"],
        item["discussion_title"],
        item["reactions_enabled"],
        item["issue"],
    ):
        return
    # The operator may have rebound the installation while Telegram responded.
    async with store.transaction() as db:
        await db.execute(
            """UPDATE news_settings SET connection=%s,channel_title=%s,channel_username=%s,
            discussion_id=%s,discussion_title=%s,reactions_enabled=%s,issue=%s,version=version+1
            WHERE id=1 AND version=%s AND channel_id=%s AND bot_id=%s""",
            (*metadata, item["version"], item["channel_id"], item["bot_id"]),
        )


async def news_sender(store, bot, cfg):
    loop = asyncio.get_running_loop()
    restart = True
    next_check = 0
    while tick():
        try:
            if restart:
                await recover(store)
                restart = False
            if loop.time() >= next_check:
                next_check = loop.time() + 60
                cooldown = await check_pending(store, bot, cfg)
                if cooldown:
                    await sleep(cooldown, rate_limit=True)
                    continue
            if not tick():
                return
            delay = await deliver_next(store, bot, cfg)
        except Exception as error:  # noqa: BLE001 - supervise the independent queue
            # An isolated delivery error must not take down support polling.
            logger.error("News worker: %s", type(error).__name__)
            restart = True
            delay = 10
        await sleep(delay, rate_limit=delay > 10)
