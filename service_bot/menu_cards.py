"""Private Telegram screens. Artwork is bundled locally and never user-selected by path."""

from pathlib import Path

from aiogram.exceptions import TelegramBadRequest
from aiogram.types import FSInputFile, InputMediaPhoto, MessageEntity

from shop_views import CHATGPT_ACCEPTED_TEXT, CLAUDE_INACTIVE, ORDER_ACCEPTED, VPN_INACTIVE

ASSETS = Path(__file__).resolve().parent / "assets"
CARDS = {
    key: ASSETS / "cards" / f"{key}.jpg"
    for key in ("home", "chatgpt", "claude", "vpn")
}
CARDS["chatgpt-welcome"] = ASSETS / "mascots" / "chatgpt-welcome.jpg"
CARDS["chatgpt-plan"] = ASSETS / "mascots" / "chatgpt-plan.jpg"
CARDS["chatgpt-accepted"] = ASSETS / "mascots" / "chatgpt-accepted.jpg"
CARDS["claude-preview"] = ASSETS / "mascots" / "claude-preview.jpg"
CARDS["vpn-preview"] = ASSETS / "cards" / "vpn-preview.jpg"


def card_key(cover, keyboard, caption=""):
    """Keep separate Telegram file IDs for each illustration."""
    if cover not in {"chatgpt", "claude", "vpn"}:
        return cover
    actions = {
        button.callback_data
        for row in getattr(keyboard, "inline_keyboard", ())
        for button in row
        if button.callback_data
    }
    if cover == "vpn":
        return "vpn-preview" if VPN_INACTIVE in actions else cover
    if cover == "claude":
        return "claude-preview" if CLAUDE_INACTIVE in actions else cover
    # An order reopened from "Мои заказы" can have the same cancel button.
    accepted = caption == CHATGPT_ACCEPTED_TEXT or caption.partition("\n")[0].endswith(
        f" · {ORDER_ACCEPTED}"
    )
    if accepted and any(a.startswith("cancel:") for a in actions):
        return "chatgpt-accepted"
    if any(a.startswith("add:") for a in actions):
        return "chatgpt-plan"
    catalog = "cart" in actions and "menu:chatgpt" not in actions
    existing = "payments" in actions and any(a.startswith("receipt:") for a in actions)
    if "support:chatgpt" in actions and (catalog or existing):
        return "chatgpt-welcome"
    return cover


def units(text):
    return len(text.encode("utf-16-le")) // 2


async def deliver_card(bot, item, options, file_ids):
    """Return a delivered ID, or None to send all the text with its keyboard."""
    caption = item["payload"]
    key = card_key(item["cover"], options.get("reply_markup"), caption)
    path = CARDS.get(key)
    if not path or units(caption) > 1024 or not hasattr(bot, "send_photo"):
        return None
    target = item["target"] if hasattr(bot, "edit_message_media") else None
    content = {"caption": caption}
    if key == "vpn-preview":
        # A photo cannot become plain text in place. Only use the blank cover
        # when editing an existing window. Direct entry can stay text-only.
        if not target:
            return None
    else:
        content["caption_entities"] = [
            MessageEntity(
                type="bold", offset=0, length=units(caption.partition("\n")[0])
            )
        ]
    route = dict(chat_id=item["destination"], request_timeout=15, **options)
    # A cached file_id is scoped to this bot process. Retry a rejected ID with
    # the bundled file, and a deleted/uneditable message as a new card.
    while True:
        cached = file_ids.get(key)
        if not cached and not path.is_file():
            return None
        photo = cached or FSInputFile(path)
        try:
            if target:
                response = await bot.edit_message_media(
                    message_id=target,
                    media=InputMediaPhoto(media=photo, **content),
                    **route,
                )
            else:
                response = await bot.send_photo(photo=photo, **content, **route)
        except TelegramBadRequest as exc:
            if target and "message is not modified" in exc.message.lower():
                return target  # Telegram already applied this edit before a retry.
            if cached:
                file_ids.pop(key)
            elif target:
                target = None
            else:
                return None
        except (FileNotFoundError, PermissionError, IsADirectoryError):
            return None
        else:
            if getattr(response, "photo", None):
                file_ids[key] = response.photo[-1].file_id
            return target or response.message_id


async def deliver_text(bot, item, options):
    """Keep long conditions intact even when they exceed the photo caption limit."""
    if not hasattr(bot, "edit_message_text"):
        return None
    try:
        await bot.edit_message_text(
            chat_id=item["destination"],
            message_id=item["target"],
            text=item["payload"],
            disable_web_page_preview=True,
            request_timeout=15,
            **options,
        )
    except TelegramBadRequest as exc:
        if "message is not modified" not in exc.message.lower():
            return None
    return item["target"]


async def deliver_photo(bot, item, options):
    """Reuse a Telegram attachment without leaking it into the artwork cache."""
    content = {"caption": item["payload"]}
    route = {"chat_id": item["destination"], "request_timeout": 15, **options}
    target = item["target"]
    if target and hasattr(bot, "edit_message_media"):
        try:
            await bot.edit_message_media(
                message_id=target,
                media=InputMediaPhoto(media=item["photo_id"], **content),
                **route,
            )
            return target
        except TelegramBadRequest as exc:
            if "message is not modified" in exc.message.lower():
                return target
            # The old window may be missing. Only replace it after Telegram
            # confirms delivery of the actual photo with its caption.
    if item["topic"] is not None:
        route["message_thread_id"] = item["topic"]
    result = await bot.send_photo(photo=item["photo_id"], **content, **route)
    return result.message_id
