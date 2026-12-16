import json
import logging
import re
import time
from html import escape, unescape

from aiogram.exceptions import (
    TelegramAPIError,
    TelegramBadRequest,
    TelegramForbiddenError,
    TelegramRetryAfter,
    TelegramUnauthorizedError,
)
from aiogram.types import (
    ForceReply,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    ReactionTypeEmoji,
    ReplyParameters,
)

import payment_reminders
import private_window
from lifecycle import sleep, tick
from menu_cards import deliver_card, deliver_photo, deliver_text
from shop_views import VPN_INACTIVE
from storage import grouped_buttons, has_row_indices, queue, row
from vpn_bridge import devices


MAX_ATTEMPTS = 10
logger = logging.getLogger(__name__)


# Only short, related actions share a mobile row. Longer product labels
# and individual decisions (checkout, remove, cancel) stay full width.
PAIRS = {
    ("menu", "menu"),
    ("replypart", "replypart"),
    ("payments", "payments"),
    ("cart", "orders"),
    ("receipt", "orders"),
    ("payments", "home"),
    ("payments", "news"),
    ("cart", "home"),
    ("orders", "home"),
    ("home", "orders"),
    ("support", "menu"),
    ("menu", "home"),
    ("payments", "support"),
    ("catalog", "catalog"),
    ("vpn_choice", "vpn_choice"),
}
ACCENTS = {
    "add": "primary",
    "checkout": "success",
    "psave": "primary",
    "defer": "primary",
    "papprove": "primary",
    "promise": "primary",
}
VPN_TAG = re.compile(r"(</?(?:b|code)>)")


def private_rows(items):
    def kind(button):
        action = button.callback_data or "news"
        if action.startswith(("ui2:guide:", "ui2:issue:", "ui2:topic:")):
            return "vpn_choice"
        return action.partition(":")[0]

    rows = []
    for item in items:
        if rows and len(rows[-1]) == 1:
            left = rows[-1][0]
            if (kind(left), kind(item)) in PAIRS and max(
                len(left.text), len(item.text)
            ) <= 16:
                rows[-1].append(item)
                continue
        rows.append([item])
    return rows


def button_markup(name, data, cover, channel_username, vpn_preview):
    if cover == "vpn" and data in devices.URLS:
        return InlineKeyboardButton(text=name, url=devices.URLS[data])
    if data == "news":
        if re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{0,31}", channel_username or ""):
            return InlineKeyboardButton(
                text=name, url=f"https://t.me/{channel_username}"
            )
        return None
    action = data.partition(":")[0]
    style = ACCENTS.get(action)
    if cover == "chatgpt" and action in {"plan", "add"}:
        style = "success"
    elif data.startswith("shift:save:"):
        style = "primary"
    elif vpn_preview and data == "home":
        style = "primary"
    return InlineKeyboardButton(text=name, callback_data=data, style=style)


def markup(buttons, compact=False, channel_username=None, *, cover=None):
    """Keep the original VPN rows and the legacy flat Family contract."""
    if not buttons:
        return None
    if has_row_indices(buttons):
        if cover != "vpn" or compact or not grouped_buttons(buttons):
            return None
        layout = [[] for _ in range(buttons[-1][2] + 1)]
        for name, data, index in buttons:
            item = button_markup(name, data, cover, None, False)
            if item is not None:
                layout[index].append(item)
        if all(layout):
            return InlineKeyboardMarkup(inline_keyboard=layout)
        return None

    vpn_preview = cover == "vpn" and any(data == VPN_INACTIVE for _, data in buttons)
    items = []
    for name, data in buttons:
        item = button_markup(name, data, cover, channel_username, vpn_preview)
        if item is not None:
            items.append(item)
    if not items:
        return None
    # Calendar: headings, whole weeks, navigation pair and a single back button.
    if items[0].callback_data == "pblank" and (len(items) - 3) in (35, 42, 49):
        grid = [items[i : i + 7] for i in range(0, len(items) - 3, 7)]
        return InlineKeyboardMarkup(inline_keyboard=[*grid, items[-3:-1], items[-1:]])
    if (
        compact
        and (items[0].callback_data or "").startswith("respond:")
        and any(button.callback_data == "defer" for button in items)
    ):
        return InlineKeyboardMarkup(
            inline_keyboard=[items[:2], items[2:3], items[3:5], items[5:]]
        )
    layout = (
        [items[i : i + 2] for i in range(0, len(items), 2)]
        if compact
        else private_rows(items)
    )
    return InlineKeyboardMarkup(inline_keyboard=layout)


def vpn_html(content):
    """Preserve native emphasis without accepting links or arbitrary Telegram HTML."""
    active = None
    tokens = VPN_TAG.split(content)
    rendered = []
    for index, token in enumerate(tokens):
        if not index % 2:
            rendered.append(escape(unescape(token), quote=False))
            continue
        if token.startswith("</"):
            if token[2:-1] != active:
                break
            active = None
        else:
            if active is not None:
                break
            active = token[1:-1]
        rendered.append(token)
    else:
        if active is None:
            return "".join(rendered)
    return escape(unescape("".join(tokens[::2])), quote=False)


def message_options(item):
    """Only the fixed staff mention may trigger a selective reply prompt."""
    content = item["payload"]
    options = {}
    if item["group_reply_to"] is not None:
        options["reply_parameters"] = ReplyParameters(
            message_id=item["group_reply_to"], allow_sending_without_reply=True
        )
    actor = item["group_prompt_for"]
    if actor is not None:
        # A plain @username is also a ForceReply target, even in escaped HTML.
        safe = escape(content, quote=False).replace("@", "@\u200b")
        content = f'<a href="tg://user?id={actor}">Сотрудник</a>, {safe}'
        options["parse_mode"] = "HTML"
        options["reply_markup"] = ForceReply(
            selective=True, input_field_placeholder="Ответ клиенту…"
        )
    elif item["keyboard"]:
        buttons = json.loads(item["keyboard"])
        cover = item.get("cover") if item["destination"] > 0 else None
        with_rows = has_row_indices(buttons)
        if with_rows and item.get("topic") is not None:
            cover = None
        options["reply_markup"] = markup(
            buttons,
            cover=cover,
            channel_username=item.get("channel_username")
            if item["destination"] > 0
            else None,
            compact=item["ticket"] is not None and item["destination"] < 0,
        )
        if cover == "vpn" and with_rows and options["reply_markup"] is not None:
            content = vpn_html(content)
            options["parse_mode"] = "HTML"
    return content, options


async def mark_delivered(bot, group_id, message_id):
    """A reaction means Telegram accepted the client's message, not that it was read."""
    react = getattr(bot, "set_message_reaction", None)
    if react is None:
        return
    try:
        await react(
            chat_id=group_id,
            message_id=message_id,
            reaction=[ReactionTypeEmoji(emoji="👍")],
            request_timeout=3,
        )
    except (TimeoutError, TelegramAPIError, OSError) as exc:
        # The client delivery is already committed. Never retry it for a missing reaction.
        logger.info("Delivery receipt unavailable (%s)", type(exc).__name__)


async def deliver(store, bot, cfg=None):
    async with store.delivery_lock:
        delivered = await _deliver(store, bot, cfg)
        if hasattr(bot, "delete_message"):
            cleaned = await private_window.clean(store, bot)
            return delivered or cleaned
        return delivered


async def _deliver(store, bot, cfg=None):
    async with store.transaction() as db:
        item = await row(
            db,
            """SELECT o.*, (SELECT current_notice FROM shift_notice_status
                            WHERE notice=o.id) AS current_shift,
            (SELECT group_id FROM installation WHERE id=1) AS staff_group,
            (SELECT channel_username FROM news_settings
             WHERE id=1 AND connection<>'waiting_for_channel') AS channel_username
            FROM outbox o WHERE sent_id IS NULL AND failed IS NULL AND retired_sent_id IS NULL AND due<=%s
            AND NOT EXISTS (SELECT 1 FROM staff_cleanup c WHERE c.entry=o.id)
            AND NOT EXISTS (SELECT 1 FROM outbox p WHERE p.destination=o.destination
            AND p.topic IS NOT DISTINCT FROM o.topic AND p.id<o.id AND p.sent_id IS NULL AND p.failed IS NULL
            AND p.retired_sent_id IS NULL AND NOT EXISTS
                (SELECT 1 FROM staff_cleanup c WHERE c.entry=p.id))
            ORDER BY o.id LIMIT 1 FOR UPDATE OF o SKIP LOCKED""",
            time.time(),
        )
        if not item:
            return False
        if item.get("current_shift") is False:
            await db.execute(
                "UPDATE outbox SET failed='ShiftStale' WHERE id=%s", (item["id"],)
            )
            return True
        reminder = item.get("reminder_on") is not None
        shift = item.get("current_shift") is True
        if shift:
            await db.execute(
                "UPDATE outbox SET failed='ShiftUnconfirmed' WHERE id=%s", (item["id"],)
            )
        if reminder and not await payment_reminders.prepare(db, cfg, item):
            return True
        # Resolve at send time, after every earlier command and notification
        # in this chat. No inbound message ID is ever used as an edit target.
        managed = item["cover"] and (
            hasattr(bot, "edit_message_media") or hasattr(bot, "edit_message_text")
        )
        previous = (
            await private_window.current(db, item["destination"]) if managed else None
        )
        item["target"] = None
        if (
            previous
            and not reminder
            and not shift
            and not (item["notify_client"] and previous["recent"])
        ):
            item["target"] = previous["sent_id"]
    content, options = message_options(item)
    native_vpn = (
        item["cover"] == "vpn"
        and item["destination"] > 0
        and item["topic"] is None
        and options.get("parse_mode") == "HTML"
    )
    if native_vpn:
        # Native VPN pages use a plain text message with markup. Family's
        # photo cards use caption entities and have a shorter text limit.
        item["payload"] = content
    sent = failed = None
    delay = 0
    try:
        if item["photo_id"]:
            sent = await deliver_photo(bot, item, options)
        elif item["cover"] and not native_vpn:
            sent = await deliver_card(bot, item, options, store.menu_files)
        if sent is None and item["target"]:
            sent = await deliver_text(bot, item, options)
        if sent is None:
            msg = await bot.send_message(
                item["destination"],
                content,
                message_thread_id=item["topic"],
                disable_web_page_preview=True,
                request_timeout=15,
                **options,
            )
            sent = msg.message_id
        if (reminder or shift) and (not sent or sent <= 0):
            # Telegram did not return an actionable message ID. Keep the
            # committed pre-send claim rather than risk sending a duplicate.
            sent = None
            raise OSError("Unconfirmed payment notification")
    except TelegramUnauthorizedError:
        raise RuntimeError("Токен отозван") from None
    except (TelegramBadRequest, TelegramForbiddenError) as error:
        failed = type(error).__name__
        logger.error("Outbox %s: %s", item["id"], failed)
    except (OSError, TelegramAPIError) as error:
        delay = (
            max(1, error.retry_after)
            if isinstance(error, TelegramRetryAfter)
            else min(300, 2 ** min(item["attempts"], 9))
        )
        if (reminder or shift) and not isinstance(error, TelegramRetryAfter):
            # Telegram may already have accepted the notification. Only an
            # explicit rate limit is safe to retry after an uncertain send.
            failed = "ShiftUnconfirmed" if shift else "ReminderUnconfirmed"
            logger.warning(
                "Payment notice %s unconfirmed (%s)", item["id"], type(error).__name__
            )
        elif item["attempts"] + 1 >= MAX_ATTEMPTS and not isinstance(
            error, TelegramRetryAfter
        ):
            failed = type(error).__name__
            logger.error("Outbox %s: %s", item["id"], failed)
        else:
            logger.warning("Outbox %s: retry in %s", item["id"], delay)
    async with store.transaction() as db:
        if sent and managed:
            await private_window.replace(db, item, previous, sent)
        await db.execute(
            "UPDATE outbox SET sent_id=%s,failed=%s,attempts=attempts+1,due=%s WHERE id=%s",
            (sent, failed, time.time() + delay, item["id"]),
        )
        if (
            failed
            and item["group_prompt_for"] is None
            and item["staff_reader"] is None
            and not item["ticket_summary"]
        ):
            await alert(db, item)
    if sent and item["receipt_for"] and item["staff_group"]:
        await mark_delivered(bot, item["staff_group"], item["receipt_for"])
    return True


async def alert(db, item):
    import people

    # Alerts have no correlation IDs so a failed alert cannot generate a loop.
    if item["ticket"]:
        record = await row(
            db, "SELECT client,service FROM tickets WHERE id=%s", item["ticket"]
        )
        label = "Ваше обращение" if item["destination"] < 0 else "Заявка"
    elif item["order_id"]:
        record = await row(
            db, "SELECT client,service FROM orders WHERE id=%s", item["order_id"]
        )
        label = "Ваш заказ" if item["destination"] < 0 else "Заказ"
    else:
        return
    if item["destination"] < 0:
        await queue(
            db,
            record["client"],
            f"{label}. Не удалось доставить сообщение сотрудникам. Запись сохранена. Попробуйте обратиться позднее.",
            [("Поддержка", f"support:{record['service']}"), ("Разделы", "home")],
            cover=record["service"],
        )
    else:
        route = await row(
            db,
            "SELECT group_id,topic FROM installation CROSS JOIN forum_topics WHERE service=%s",
            record["service"],
        )
        if route:
            await queue(
                db,
                route["group_id"],
                f"{await people.label(db, record['client'])} · {label}\nСообщение клиенту не доставлено.",
                topic=route["topic"],
            )


async def sender(store, bot, cfg):
    from order_window import refresh

    while tick():
        if (
            not await deliver(store, bot, cfg)
            and tick()
            and not await refresh(store, cfg)
        ):
            await sleep(0.25)
