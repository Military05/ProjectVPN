"""Client-side setup guidance and a private, in-memory QR for the active account."""
from __future__ import annotations

from dataclasses import dataclass
from io import BytesIO
from urllib.parse import urlencode

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from shop_bot.apps.bot.keyboards import _callback_button as button, support_button
from shop_bot.schemas.bot import BotDashboardResponse


@dataclass(frozen=True, slots=True)
class Platform:
    name: str
    install: str
    permission: str
    camera: bool = False


PLATFORMS = {
    "ios": Platform("iOS", "Выберите iOS на сайте Hiddify и установите приложение из App Store.",
                    "При первом подключении разрешите добавление конфигурации VPN.", True),
    "android": Platform("Android", "На сайте Hiddify выберите Android и перейдите в Google Play.",
                        "Подтвердите системный запрос на подключение VPN.", True),
    "windows": Platform("Windows", "На сайте Hiddify выберите Windows и установите сборку для вашего компьютера.",
                        "Разрешите приложению настроить подключение, если система запросит подтверждение."),
    "mac": Platform("macOS", "Выберите macOS и сборку для своего процессора. Установите приложение.",
                    "Подтвердите добавление подключения, если macOS покажет запрос."),
    "linux": Platform("Linux", "На сайте Hiddify выберите Linux и пакет для своего дистрибутива или AppImage.",
                      "Разрешите создание подключения, если система запросит подтверждение."),
}
STAGES = {"install": "Установка", "import": "Импорт профиля", "connect": "Подключение", "update": "Обновление"}
DOWNLOAD = "https://hiddify.com/"
GUIDE = "https://hiddify.com/app/How-to-use-Hiddify-app/"
QR_CAPTION = "Ваш QR-код подключения"


def platform_picker(*, troubleshoot: bool = False) -> InlineKeyboardMarkup:
    route = "issue" if troubleshoot else "guide"
    options = [button(platform.name, f"ui2:{route}:{key}") for key, platform in PLATFORMS.items()]
    rows = [options[i:i + 2] for i in range(0, len(options), 2)]
    rows.append([button("Мой VPN", "ui2:v"), button("Домой", "ui2:h")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def guide(platform_id: str) -> tuple[str, InlineKeyboardMarkup]:
    platform = PLATFORMS[platform_id]
    camera = (
        "Если ключ открыт на другом экране, нажмите «Показать QR-код» в боте. "
        "На телефоне в Hiddify выберите «+» → QR code и отсканируйте его."
        if platform.camera else
        "Если Telegram открыт на телефоне, откройте с этим же аккаунтом личный чат бота на компьютере "
        "и скопируйте ключ из «Мой VPN». Не отправляйте его в другой чат."
    )
    text = (
        f"<b>Подключение · {platform.name}</b>\n\n"
        f"1. {platform.install}\n\n"
        "2. На этом же устройстве откройте «Мой VPN» и скопируйте ключ целиком. "
        "В Hiddify на главном экране нажмите «+» → Clipboard.\n\n"
        f"{camera}\n\n"
        "3. Выберите добавленный профиль и нажмите кнопку подключения в центре. "
        f"{platform.permission}\n\n"
        "4. Дождитесь статуса Connected и откройте знакомый сайт. "
        "Если профиль был заменён, добавьте новый ключ тем же способом, выберите его и проверьте соединение. "
        "Только после этого удалите устаревшую запись в клиенте."
    )
    markup = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="Установить Hiddify", url=DOWNLOAD), button("Мой VPN", "ui2:v")],
        [InlineKeyboardButton(text="Справка приложения", url=GUIDE)],
        [button("Не получается", f"ui2:issue:{platform_id}")],
        [button("Назад", "ui2:i"), button("Домой", "ui2:h")],
    ])
    return text, markup


def problem(platform_id: str, stage: str | None, username: str | None) -> tuple[str, InlineKeyboardMarkup]:
    platform = PLATFORMS[platform_id].name
    if not stage:
        rows = [[button(label, f"ui2:issue:{platform_id}:{key}")] for key, label in STAGES.items()]
        text = f"<b>{platform}</b>\n\nНа каком этапе возникла проблема?"
    else:
        step = STAGES[stage]
        contact = support_button(username)
        draft = f"Здравствуйте! Нужна помощь с VPN. Устройство — {platform}. Этап — {step}."
        text = (f"<b>{platform} · {step}</b>\n\n{draft}\n\n"
                "Опишите, что произошло. Не присылайте QR-код, ключ, пароль или платёжные данные.")
        if contact:
            contact = InlineKeyboardButton(
                text=contact.text, url=f"{contact.url}?" + urlencode({"text": draft}),
            )
        rows = [[contact or button("Поддержка", "ui2:help")], [button("Изменить этап", f"ui2:issue:{platform_id}")]]
    rows.append([button("К инструкции", f"ui2:guide:{platform_id}"), button("Домой", "ui2:h")])
    return text, InlineKeyboardMarkup(inline_keyboard=rows)


def private_qr(dashboard: BotDashboardResponse) -> bytes | None:
    profile = dashboard.vpn_configuration
    if (not dashboard.subscription or dashboard.subscription.status != "active"
            or not profile or profile.status != "active" or not profile.uri or not profile.uri.startswith("vless://")):
        return None
    if dashboard.account and (dashboard.account.profile_state != "ready" or not dashboard.account.remaining_seconds):
        return None
    if len(profile.uri.encode("utf-8")) > 2000:
        raise ValueError("Unsupported profile length or encoding")
    import segno

    with BytesIO() as data:
        segno.make_qr(profile.uri, error="m", mode="byte", encoding="utf-8").save(
            data, kind="png", scale=6, border=4,
        )
        return data.getvalue()
