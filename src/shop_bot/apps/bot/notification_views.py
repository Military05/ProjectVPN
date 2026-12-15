from __future__ import annotations

from typing import Any

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from shop_bot.apps.bot.keyboards import _callback_button
from shop_bot.schemas.bot import NotificationSettings


_ZONES = {
    "utc": ("UTC", "UTC"), "ams": ("Амстердам", "Europe/Amsterdam"),
    "msk": ("Москва", "Europe/Moscow"), "ekb": ("Екатеринбург", "Asia/Yekaterinburg"),
    "nsk": ("Новосибирск", "Asia/Novosibirsk"), "vvo": ("Владивосток", "Asia/Vladivostok"),
}
_HOURS = {"night": (22, 9), "late": (23, 8), "early": (21, 7), "off": (0, 0)}


def notifications_entry(keyboard: InlineKeyboardMarkup) -> InlineKeyboardMarkup:
    rows = list(keyboard.inline_keyboard)
    rows.insert(max(0, len(rows) - 1), [_callback_button("Уведомления", "ui2:msg:open")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def preference_change(action: str) -> dict[str, Any]:
    if action in {"open", "zones", "quiet"}:
        return {}
    if action.startswith("zone-") and action[5:] in _ZONES:
        return {"timezone": _ZONES[action[5:]][1]}
    if action.startswith("hours-") and action[6:] in _HOURS:
        start, end = _HOURS[action[6:]]
        return {"quiet_from": start, "quiet_to": end}
    if action in {"ru", "en"}:
        return {"language": action}
    for key in ("news", "reminders"):
        if action in {f"{key}-1", f"{key}-0"}:
            return {key: action.endswith("-1")}
    raise ValueError("Invalid preferences action")


def notification_view(prefs: NotificationSettings, action: str) -> tuple[str, InlineKeyboardMarkup]:
    def button(title: str, value: str) -> InlineKeyboardButton:
        return _callback_button(title, "ui2:msg:" + value)

    def toggle(title: str, key: str, enabled: bool) -> InlineKeyboardButton:
        return button(title + (" · вкл." if enabled else " · выкл."), f"{key}-{int(not enabled)}")

    rows: list[list[InlineKeyboardButton]] = []
    if action == "zones":
        text = "<b>Часовой пояс</b>\n\nВыберите время, по которому приходят напоминания."
        buttons = [button(("✓ " if prefs.timezone == tz else "") + label, f"zone-{key}")
                   for key, (label, tz) in _ZONES.items()]
        rows.extend(buttons[i:i+2] for i in range(0, len(buttons), 2))
    elif action == "quiet":
        text = "<b>Тихие часы</b>\n\nВ это время напоминания откладываются до утра."
        for key, (start, end) in _HOURS.items():
            label = f"{start:02d}:00 – {end:02d}:00" if start != end else "Без ограничений"
            selected = (prefs.quiet_from, prefs.quiet_to) == (start, end)
            rows.append([button(("✓ " if selected else "") + label, "hours-" + key)])
    else:
        text = ("<b>Уведомления</b>\n\nСообщения об оплате, выдаче и возврате приходят отдельно. "
                "Напоминания об окончании подписки и новости можно отключить.\n\n"
                "Тихие часы действуют на напоминания. Язык меняется только для уведомлений.")
        hours = (f"{prefs.quiet_from:02d}:00 – {prefs.quiet_to:02d}:00"
                 if prefs.quiet_from != prefs.quiet_to else "выкл.")
        rows.extend([
            [toggle("Напоминания", "reminders", prefs.reminders), toggle("Новости", "news", prefs.news)],
            [button(f"Время · {prefs.timezone}", "zones")],
            [button(f"Тихие часы · {hours}", "quiet")],
            [button(("✓ " if prefs.language == lang else "") + label, lang)
             for lang, label in (("ru", "Русский"), ("en", "English"))],
        ])
    if action in {"zones", "quiet"}:
        rows.append([button("Назад", "open")])
    rows.append([_callback_button("Главное меню", "ui2:h")])
    return text, InlineKeyboardMarkup(inline_keyboard=rows)
