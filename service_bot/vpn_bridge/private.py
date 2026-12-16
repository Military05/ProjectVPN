"""Deliver secrets directly in an authorized private chat, outside the outbox."""

import asyncio
import base64
import html
import re
from dataclasses import dataclass
from datetime import datetime
from urllib.parse import urlsplit
from uuid import UUID

from aiogram.exceptions import TelegramAPIError
from aiogram.types import (
    BufferedInputFile,
    CopyTextButton,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
)

from . import views
from .client import Client, Rejected, Unavailable, endpoint_for

KEY_HEAD = "Ваш ключ подключения Family"
QR_HEAD = "Ваш QR-код подключения Family"
HIDE = "ui2:hide"


PAY_HEAD = "Оплата Soter VPN"

def active(cfg, uid):
    endpoint = endpoint_for(cfg, uid)
    return endpoint is not None and endpoint.mode == "private"


def volume(value):
    if type(value) is not int or value < 0:
        return "Нет данных"
    size = float(value)
    for unit in ("Б", "КиБ", "МиБ", "ГиБ", "ТиБ"):
        if size < 1024 or unit == "ТиБ":
            return f"{size:.1f}".replace(".", ",") + " " + unit if unit != "Б" else f"{value} Б"
        size /= 1024


def account(cfg, info):
    if info.get("active") is not True:
        raise Unavailable()
    lines = [
        "Мой VPN · Нидерланды",
        "",
        "Личный профиль администратора",
        "Бесплатно · без автосписаний",
    ]
    if info.get("online") is True:
        lines += ["Сервер работает"]
    elif info.get("online") is False:
        lines += ["Сервер временно недоступен"]
    else:
        lines += ["Нет свежих данных о сервере"]
    if type(info.get("updated")) is int:
        stamp = datetime.fromtimestamp(info["updated"], tz=cfg.billing_timezone)
        lines += [
            "",
            "Получено · " + volume(info.get("received")),
            "Отправлено · " + volume(info.get("sent")),
            "Обновлено " + stamp.strftime("%d.%m в %H:%M"),
        ]
    lines += ["", "Ключ и QR-код предназначены только для вас. Не пересылайте их в поддержку."]
    return "\n".join(lines), [
        ("Получить ключ", "ui2:key"),
        ("Показать QR-код", "ui2:qr"),
        views.CONNECT,
        ("Обновить", "ui2:v"),
        views.HELP,
        views.HOME,
    ]


@dataclass(frozen=True, repr=False)
class Delivery:
    uid: int
    kind: str
    order_id: int | None = None


def is_own_message(cfg, bot, callback):
    msg = callback.message
    uid = callback.from_user.id
    endpoint = endpoint_for(cfg, uid)
    return (
        msg
        and msg.chat.type == "private"
        and msg.chat.id == uid
        and endpoint is not None
        and not endpoint.training
        and getattr(getattr(msg, "from_user", None), "id", None) == bot.id
    )


async def hide(cfg, bot, callback):
    if not is_own_message(cfg, bot, callback):
        return "Нет доступа"
    msg = callback.message
    text = msg.caption or msg.text or ""
    if text.partition("\n")[0] not in {KEY_HEAD, QR_HEAD, PAY_HEAD} or not msg.has_protected_content:
        return "Проверьте выбранное сообщение."
    try:
        await bot.delete_message(msg.chat.id, msg.message_id, request_timeout=5)
        return "Сообщение удалено"
    except (TelegramAPIError, TimeoutError, OSError):
        return "Удалите сообщение вручную."


async def payment_link(api, bot, uid, order_id):
    response = await api.post("family/checkout-link", payment_order_id=order_id)
    url = response.get("url")
    if not isinstance(url, str) or not re.fullmatch(
        r"https://yoomoney\.ru/(?:api-pages/v2/payment-confirm/epl|checkout/payments/v2/contract)"
        r"\?orderId=[a-zA-Z0-9_-]{1,128}", url,
    ):
        raise Unavailable()
    await bot.send_message(
        uid,
        f"{PAY_HEAD}\n\nЗаказ №{order_id}",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="Оплатить", url=url)],
            [InlineKeyboardButton(text="Удалить сообщение", callback_data=HIDE)],
        ]),
        protect_content=True,
        disable_notification=True,
        disable_web_page_preview=True,
        request_timeout=8,
    )


async def deliver(cfg, bot, callback, request):
    endpoint = endpoint_for(cfg, request.uid)
    if (
        not is_own_message(cfg, bot, callback)
        or request.uid != callback.from_user.id
        or endpoint is None
        or endpoint.training
    ):
        return "Нет доступа"
    try:
        async with Client(endpoint, request.uid) as api:
            if request.kind == "pay":
                number = request.order_id
                if (
                    endpoint.mode != "pilot"
                    or type(number) is not int
                    or not 0 < number < 2**63
                    or callback.data != f"ui2:pay:{number}"
                ):
                    return "Нет доступа"
                await payment_link(api, bot, request.uid, number)
                return None
            if request.kind not in ("key", "qr") or callback.data != "ui2:" + request.kind:
                return "Нет доступа"
            path = "family/profile" if endpoint.mode == "private" else "family/paid-profile"
            response = await api.post(path, kind=request.kind)
        value = response.get("value")
        if response.get("kind") != request.kind or not isinstance(value, str):
            raise Unavailable()
        buttons = [[InlineKeyboardButton(text="Удалить сообщение", callback_data=HIDE)]]
        warning = "Не пересылайте этот профиль. После импорта удалите сообщение."
        async with asyncio.timeout(9):
            if request.kind == "qr":
                if not 100 <= len(value) <= 150000:
                    raise Unavailable()
                image = base64.b64decode(value, validate=True)
                if not image.startswith(b"\x89PNG\r\n\x1a\n"):
                    raise Unavailable()
                await bot.send_photo(
                    request.uid,
                    BufferedInputFile(image, filename="family.png"),
                    caption=QR_HEAD + "\n\n" + warning,
                    protect_content=True,
                    disable_notification=True,
                    reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons),
                    request_timeout=8,
                )
            else:
                if len(value) > 1024 or re.search(r"[\s<>]", value):
                    raise Unavailable()
                uri = urlsplit(value)
                if (
                    uri.scheme != "vless"
                    or not uri.hostname
                    or not uri.port
                    or not uri.username
                    or uri.password is not None
                    or UUID(uri.username).version != 4
                ):
                    raise Unavailable()
                if len(value) <= 256:
                    buttons.insert(
                        0,
                        [
                            InlineKeyboardButton(
                                text="Скопировать ключ", copy_text=CopyTextButton(text=value)
                            )
                        ],
                    )
                await bot.send_message(
                    request.uid,
                    f"{KEY_HEAD}\n\n<code>{html.escape(value)}</code>\n\n{warning}",
                    parse_mode="HTML",
                    protect_content=True,
                    disable_notification=True,
                    disable_web_page_preview=True,
                    reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons),
                    request_timeout=8,
                )
        return None
    except Rejected as exc:
        if exc.code == "not_found":
            return "Проверьте, готов ли профиль или открыт ли заказ."
        return "Запись недоступна."
    except (
        TelegramAPIError,
        TimeoutError,
        OSError,
        Unavailable,
        TypeError,
        ValueError,
        AttributeError,
    ):
        # A timeout may mean Telegram accepted the message. Do not retry automatically.
        return "Не удалось подтвердить отправку. Сначала проверьте личный чат."
