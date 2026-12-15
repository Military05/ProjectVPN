"""Translate Telegram updates to application events."""

import logging

from aiogram.exceptions import (
    TelegramAPIError,
    TelegramConflictError,
    TelegramUnauthorizedError,
)

from application import Event, dispatch
from group_replies import DraftDecision
from lifecycle import idle_poll, progress, sleep, tick
from payment_requests import PaymentDecision
from setup_bot import EXPECTED
from vpn_bridge import private as vpn_private

logger = logging.getLogger(__name__)


def text_field(value: str | None) -> str | None:
    """PostgreSQL text rejects NUL and malformed Unicode. Keep polling on bad input."""
    if value is None:
        return None
    return value.replace("\x00", "\ufffd").encode("utf-8", "replace").decode("utf-8")


async def handle(store, cfg, update):
    cb = update.callback_query
    # Retired public keyboards may still be visible on a previous post.
    # Acknowledge the click only to its sender. Never create an order here.
    if cb and (cb.data or "").startswith("family:"):
        return f"Покупки и поддержка — в личном чате с @{EXPECTED}."
    msg = cb.message if cb else update.message
    if not msg or (msg.chat.type != "private" and msg.chat.id != cfg.group):
        return
    user = cb.from_user if cb else msg.from_user
    private = msg.chat.type == "private"
    # Telegram may supply a synthetic bot identity for anonymous administrators.
    # Only an explicit reply from the configured group can become a draft.
    anonymous = bool(
        not cb
        and msg.sender_chat
        and not private
        and msg.sender_chat.id == msg.chat.id == cfg.group
        and not msg.is_automatic_forward
    )
    if not anonymous and (not user or user.is_bot or (not cb and msg.sender_chat)):
        return
    original = msg if cb else msg.reply_to_message
    if not private and (
        not original
        or not getattr(original, "from_user", None)
        or not original.from_user.is_bot
    ):
        return "Ответьте на карточку бота" if cb else None
    if cb and not cb.data:
        return "Неверная кнопка"
    reference = original.message_id if original else None
    if not cb and (msg.external_reply or (msg.quote and not original)):
        # A reply without a usable local message ID must not use the active chat.
        reference = -1
    # Callback messages can contain a menu cover or a previous photo. Neither
    # belongs to the person tapping the button. Only accept incoming PhotoSize.
    photo = None if cb else getattr(msg, "photo", None)
    photo_id = photo[-1].file_id if photo else None
    body = None if cb else (msg.caption if photo_id else msg.text)
    return await dispatch(
        store,
        cfg,
        Event(
            update_id=update.update_id,
            uid=0 if anonymous else user.id,
            first_name="" if anonymous else text_field(user.first_name),
            username=None if anonymous else text_field(user.username),
            last_name=None if anonymous else text_field(user.last_name),
            language_code=None if anonymous else text_field(user.language_code),
            is_premium=None if anonymous else user.is_premium,
            added_to_attachment_menu=None
            if anonymous
            else user.added_to_attachment_menu,
            anonymous_group=anonymous,
            message_id=msg.message_id,
            chat=msg.chat.id,
            private=private,
            topic=getattr(msg, "message_thread_id", None),
            reference=reference,
            action=cb.data if cb else None,
            text=text_field(body),
            photo_id=photo_id,
        ),
    )


async def poll(store, bot, cfg):
    offset = None
    delay = 2
    while tick():
        try:
            with idle_poll():
                updates = await bot.get_updates(
                    offset=offset,
                    timeout=25,
                    allowed_updates=["message", "callback_query"],
                    request_timeout=45,
                )
            delay = 2
            progress("poll")
        except (TelegramConflictError, TelegramUnauthorizedError):
            raise RuntimeError(
                "Проверьте токен, webhook и другие экземпляры бота"
            ) from None
        except (TelegramAPIError, TimeoutError) as error:
            logger.warning("Polling: %s", type(error).__name__)
            retry_after = getattr(error, "retry_after", None)
            await sleep(max(delay, retry_after or 0), rate_limit=bool(retry_after))
            delay = min(60, 2 * delay)
            continue
        for update in updates:
            if not tick():
                return
            cb = update.callback_query
            if cb and cb.data == vpn_private.HIDE and cb.message is not None:
                note = await vpn_private.hide(cfg, bot, cb)
            else:
                note = await handle(store, cfg, update)
                if isinstance(note,vpn_private.Delivery):
                    note = await vpn_private.deliver(cfg, bot, cb, note) if cb else None
            # Only acknowledge a batch after the per-update transaction commits.
            offset = update.update_id + 1
            progress("update")
            if not tick():
                return
            if update.callback_query:
                cb = update.callback_query
                taking = (cb.data or "").startswith("take:")
                if taking:
                    if note == "Заявка закреплена за вами":
                        note += ". Нажмите «Ответить» на карточке и отправьте текст или фото."
                    elif note is None:
                        note = "Проверьте статус заявки в теме поддержки."
                    logger.info(
                        "Взять: сотрудник=%s, тема передана=%s, результат=%s",
                        cb.from_user.id in cfg.agents,
                        getattr(cb.message, "message_thread_id", None) is not None,
                        "назначено"
                        if note.startswith("Заявка закреплена")
                        else "без изменения",
                    )
                action = (cb.data or "").partition(":")[0]
                draft_done = isinstance(note, DraftDecision)
                alert = (
                    action == "family"
                    or (
                        action in {"defer", "tool", "quick", "wait", "work"}
                        and bool(note)
                    )
                    or (
                        action
                        in {
                            "promise",
                            "pmonth",
                            "pday",
                            "psave",
                            "prequest",
                            "ontime",
                            "payinfo",
                            "papprove",
                            "pdeny",
                        }
                        and bool(note)
                    )
                    or taking
                    or (
                        action
                        in {
                            "contact",
                            "respond",
                            "write",
                            "send",
                            "discard",
                            "finish",
                            "release",
                        }
                        and bool(note)
                        and not note.startswith("Напишите ответ в этой теме")
                        and not draft_done
                    )
                )
                try:
                    await bot.answer_callback_query(
                        cb.id, text=note, show_alert=alert, request_timeout=5
                    )
                except (TelegramAPIError, TimeoutError):
                    logger.warning("Callback expired")
                if (
                    isinstance(note, PaymentDecision)
                    and cb.message
                    and cb.message.chat.id == cfg.group
                ):
                    try:
                        heading = (cb.message.text or "").partition("\n\n")[0]
                        await bot.edit_message_text(
                            chat_id=cfg.group,
                            message_id=cb.message.message_id,
                            text=f"{heading}\n\n{note}",
                            reply_markup=None,
                            request_timeout=4,
                        )
                    except (TelegramAPIError, TimeoutError):
                        logger.info("Не удалось обновить карточку отсрочки")
