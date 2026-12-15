"""Non-billable staff access. Never put keys, images or credentials into the Family outbox."""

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
from .client import Client, Rejected, Unavailable, enabled

KEY_HEAD = "Ваш ключ подключения Family"
QR_HEAD = "Ваш QR-код подключения Family"
HIDE = "ui2:hide"
CONNECT = ("Как подключиться", "ui2:guide")


def active(cfg, uid):
    return enabled(cfg, uid) and cfg.vpn.mode == "private" and uid in cfg.agents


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
        CONNECT,
        ("Обновить", "ui2:v"),
        views.HELP,
        views.HOME,
    ]


def guide():
    return (
        (
            "Как подключить VPN\n\n"
            "На этом устройстве\n"
            "1. Нажмите «Получить ключ» и скопируйте его целиком.\n"
            "2. В Happ или Hiddify добавьте профиль из буфера обмена.\n"
            "3. Выберите Family NL и включите подключение.\n\n"
            "На другом устройстве\n"
            "Откройте QR-код здесь и отсканируйте его в приложении VPN на втором устройстве. "
            "После импорта удалите сообщение с кодом. Сохраните прежний профиль до проверки нового."
        ),
        [
            ("Получить ключ", "ui2:key"),
            ("Показать QR-код", "ui2:qr"),
            views.CABINET,
            views.HELP,
            views.HOME,
        ],
    )


@dataclass(frozen=True, repr=False)
class Delivery:
    uid: int
    kind: str


def is_own_message(cfg, bot, callback):
    msg = callback.message
    uid = callback.from_user.id
    return (
        msg
        and msg.chat.type == "private"
        and msg.chat.id == uid
        and active(cfg, uid)
        and getattr(getattr(msg, "from_user", None), "id", None) == bot.id
    )


async def hide(cfg, bot, callback):
    if not is_own_message(cfg, bot, callback):
        return "Нет доступа"
    msg = callback.message
    text = msg.caption or msg.text or ""
    if text.partition("\n")[0] not in {KEY_HEAD, QR_HEAD} or not msg.has_protected_content:
        return "Проверьте выбранное сообщение."
    try:
        await bot.delete_message(msg.chat.id, msg.message_id, request_timeout=5)
        return "Сообщение удалено"
    except (TelegramAPIError, TimeoutError, OSError):
        return "Удалите сообщение вручную."


async def deliver(cfg, bot, callback, request):
    if (
        not is_own_message(cfg, bot, callback)
        or request.uid != callback.from_user.id
        or request.kind not in ("key", "qr")
        or callback.data != "ui2:" + request.kind
    ):
        return "Нет доступа"
    try:
        async with Client(cfg.vpn, request.uid) as api:
            response = await api.post("family/profile", kind=request.kind)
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
    except (
        TelegramAPIError,
        TimeoutError,
        OSError,
        Unavailable,
        Rejected,
        TypeError,
        ValueError,
        AttributeError,
    ):
        # A timeout may mean Telegram accepted the message. Do not retry automatically.
        return "Не удалось подтвердить отправку. Сначала проверьте личный чат."
