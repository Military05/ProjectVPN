"""Repaint only known staff cards. Never post a new message as an edit fallback."""

import logging

from aiogram.exceptions import (
    TelegramAPIError,
    TelegramBadRequest,
    TelegramForbiddenError,
    TelegramRetryAfter,
)

import people
import views
from delivery import markup
from lifecycle import sleep, tick
from storage import row

logger = logging.getLogger(__name__)


async def _render(db, item):
    if item["menu_open"]:
        buttons = [
            (label, f"tool:{item['token']}:{i}")
            for i, (label, _) in enumerate(item["choices"])
        ]
        return None, markup(buttons)
    if item["order_id"]:
        if item["state"] == "requested":
            return None, markup(views.review_order(item["order_id"]))
        return None, None
    tid, agent = item["ticket"], item["agent"]
    buttons = views.assignment(tid, agent, waiting=item["waiting"])
    client = await people.label(db, item["client"])
    who = await people.label(db, agent) if agent else None
    status = f"В работе у {who}" if who else "Открыта"
    if item["waiting"]:
        status = "⏳ Ждём клиента" + (f" · {who}" if who else "")
    header, separator, body = item["payload"].partition("\n")
    # Change the status only, preserving every customer line and the photo.
    if "Ответ сотрудника" in header:
        status = header.split(" · ", 1)[-1] + " · " + status
    text = f"{client} · {status}{separator}{body}"
    if len(text.encode("utf-16-le")) > (2048 if item["photo"] else 8192):
        text = None
    return text, markup(buttons, compact=True)


async def refresh(store, bot, cfg):
    async with store.transaction() as db:
        item = await row(
            db,
            """SELECT j.entry,j.revision,j.attempts,j.token,j.choices,
               j.expires_at>clock_timestamp() AS menu_open, c.*
               FROM staff_card_edits j LEFT JOIN staff_work_cards c ON c.id=j.entry
               WHERE j.due<=clock_timestamp()
               ORDER BY j.due,j.entry LIMIT 1 FOR UPDATE OF j SKIP LOCKED""",
        )
        if not item:
            return False
        if (
            not item["id"]
            or item["destination"] != cfg.group
            or cfg.topics.get(item["service"]) != item["topic"]
        ):
            await db.execute(
                "DELETE FROM staff_card_edits WHERE entry=%s", (item["entry"],)
            )
            return True
        text, keyboard = await _render(db, item)
    params = {
        "chat_id": cfg.group,
        "message_id": item["sent_id"],
        "reply_markup": keyboard,
        "request_timeout": 5,
    }
    delay = None
    failed = False
    try:
        if text is None:
            await bot.edit_message_reply_markup(**params)
        elif item["photo"]:
            await bot.edit_message_caption(**params, caption=text)
        else:
            await bot.edit_message_text(
                **params, text=text, disable_web_page_preview=True
            )
    except TelegramRetryAfter as exc:
        delay = max(1, exc.retry_after)
    except (TelegramBadRequest, TelegramForbiddenError) as exc:
        failed = "message is not modified" not in exc.message.lower()
    except (TelegramAPIError, OSError):
        if item["attempts"] < 6:
            delay = 2 ** (item["attempts"] + 1)
        else:
            failed = True
    # A new click, customer reply or assignment change outranks this edit.
    key = (item["entry"], item["revision"])
    async with store.transaction() as db:
        if delay is not None:
            await db.execute(
                """UPDATE staff_card_edits SET attempts=attempts+1,
                   due=now()+%s*interval '1 second' WHERE entry=%s AND revision=%s""",
                (delay, *key),
            )
        elif item["menu_open"]:
            await db.execute(
                """UPDATE staff_card_edits SET due=expires_at,attempts=0
                   WHERE entry=%s AND revision=%s""",
                key,
            )
        else:
            await db.execute(
                "DELETE FROM staff_card_edits WHERE entry=%s AND revision=%s",
                key,
            )
    if failed:
        logger.warning("Staff controls unavailable for outbox %s", item["entry"])
    return True


async def worker(store, bot, cfg):
    while tick():
        worked = await refresh(store, bot, cfg)
        await sleep(0.2 if worked else 0.5)
