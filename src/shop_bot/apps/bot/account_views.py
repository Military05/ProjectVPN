from __future__ import annotations

import base64
import re
import struct
from datetime import UTC, datetime
from html import escape

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from shop_bot.apps.bot.keyboards import _callback_button as button, _format_price
from shop_bot.domain.services.offer import offer_tag
from shop_bot.schemas.bot import BotDashboardResponse, BotPeriodHistory, TariffResponse


def _date(value: datetime) -> str:
    return value.astimezone(UTC).strftime("%d.%m.%Y %H:%M UTC")


def _left(seconds: int) -> str:
    days, minutes = divmod(max(0, seconds) // 60, 1440)
    hours, minutes = divmod(minutes, 60)
    if days:
        return f"{days} дн. {hours} ч."
    if hours:
        return f"{hours} ч. {minutes} мин."
    return f"{minutes} мин." if minutes else "меньше минуты"


def _short(text: str | None, limit: int = 72) -> str:
    value = " ".join((text or "—").split())
    return escape(value if len(value) <= limit else value[:limit-1] + "…")


def account_navigation(dashboard: BotDashboardResponse) -> InlineKeyboardMarkup:
    current = bool(dashboard.subscription)
    account = dashboard.account
    if account and account.delivery_order_id:
        primary = button("Проверить заказ", f"ui2:check:{account.delivery_order_id}")
    elif account and account.plan_order_id and account.plan_state == "review":
        primary = button("Проверить условия", f"ui2:check:{account.plan_order_id}")
    elif dashboard.next_starts_at and not current:
        primary = button("Будущий период", "ui2:periods")
    elif account and account.latest_status == "paused":
        primary = button("Уточнить условия паузы", "ui2:help")
    elif dashboard.expiry_sync and dashboard.expiry_sync.status == "needs_review":
        primary = button("Уточнить статус", "ui2:help")
    elif current and not dashboard.vpn_configuration:
        primary = button("Обновить статус", "ui2:h")
    else:
        primary = button("Продлить подписку" if current else "Выбрать тариф", "ui2:t")
    rows = [
        [primary],
        [button("Моя подписка", "ui2:sub"), button("Мой VPN", "ui2:v")],
        [button("Платежи", "ui2:orders"), button("Поддержка", "ui2:help")],
        [button("Как подключиться", "ui2:i"), button("Настройки", "ui2:settings")],
    ]
    return InlineKeyboardMarkup(inline_keyboard=rows)


def subscription_view(dashboard: BotDashboardResponse) -> tuple[str, InlineKeyboardMarkup]:
    info, sub = dashboard.account, dashboard.subscription
    lines = ["<b>Моя подписка</b>", ""]
    rows: list[list[InlineKeyboardButton]] = []
    if sub:
        lines.extend([f"Тариф · <b>{_short(sub.tariff_name)}</b>", f"Оплачено до {_date(sub.access_until or sub.expires_at)}"])
        if info and info.remaining_seconds is not None:
            lines.append(f"Осталось {_left(info.remaining_seconds)}")
        if dashboard.expiry_sync and dashboard.expiry_sync.status != "confirmed":
            lines.append("Срок на сервере ещё не подтверждён. Повторно платить не нужно.")
        elif dashboard.vpn_configuration:
            lines.append("Доступ выдан.")
        else:
            lines.append("Профиль готовится.")
        rows.append([button("Мой VPN", "ui2:v"), button("Продлить", "ui2:t")])
    elif info and info.latest_status == "paused":
        lines.append(f"Подписка «{_short(info.last_tariff)}» на паузе.")
        rows.append([button("Поддержка", "ui2:help")])
    elif not dashboard.next_starts_at and not (info and info.delivery_order_id):
        lines.append("Действующего оплаченного периода нет.")
        rows.append([button("Выбрать тариф", "ui2:t")])
    if dashboard.next_starts_at:
        lines.append(f"Следующий оплаченный период начнётся {_date(dashboard.next_starts_at)}.")
    if info:
        if info.location:
            lines.append(f"Локация · {_short(info.location)}")
        if info.last_verified_at:
            lines.append(f"Дата на сервере сверена {_date(info.last_verified_at)}.")
        if info.delivery_order_id:
            state = {"paid_waiting": "Оплата получена. Ожидаем свободное место.",
                     "issuing": "Готовим доступ. Срок начнётся после выдачи.",
                     "refund_requested": "Заявка на возврат у сотрудника.",
                     "review": "Условия выдачи проверяет сотрудник."}.get(info.delivery_status, "Уточняем статус.")
            lines.extend(["", f"Заказ №{info.delivery_order_id} · {state}"])
            rows.append([button("Открыть заказ", f"ui2:check:{info.delivery_order_id}")])
        if info.plan_order_id:
            lines.extend(["", f"Переход на тариф «{_short(info.plan_name)}»"])
            if info.plan_state == "scheduled" and info.switch_at:
                lines.append(f"Дата перехода · {_date(info.switch_at)}")
            elif info.plan_state == "refund_requested":
                lines.append("Переход отменён. Возврат на проверке.")
            else:
                lines.append("Переход приостановлен. Проверьте условия.")
            if info.plan_order_id != info.delivery_order_id:
                rows.append([button("Условия перехода", f"ui2:check:{info.plan_order_id}")])
        usage = "данные обновляются" if info.traffic_bytes is None else f"{info.traffic_bytes / 2**30:.2f} ГБ"
        if info.traffic_bytes is not None and info.traffic_limit_bytes is not None:
            usage += f" из {info.traffic_limit_bytes / 2**30:.2f} ГБ"
        devices = "данные обновляются" if info.devices is None else str(info.devices)
        if info.devices is not None and info.device_limit is not None:
            devices += f" из {info.device_limit}"
        lines.extend(["", f"Трафик · {usage}", f"Устройства · {devices}", f"Сводка на {_date(info.as_of)}"])
    rows.extend([[button("История периодов", "ui2:periods"), button("Платежи", "ui2:orders")],
                 [button("Обновить", "ui2:sub"), button("Домой", "ui2:h")]])
    return "\n".join(lines), InlineKeyboardMarkup(inline_keyboard=rows)


def period_view(page: BotPeriodHistory) -> tuple[str, InlineKeyboardMarkup]:
    lines, rows = ["<b>История периодов</b>"], []
    reasons = {"payment": "Оплата", "manual": "Оплата подтверждена сотрудником", "refund": "Возврат",
               "unpaid": "Не оплачено", "compensation": "Продление с компенсацией", "recorded": "Период подписки"}
    for row in page.periods:
        source = reasons[row.reason]
        if row.payment_order_id:
            source += f" · заказ №{row.payment_order_id}"
        if row.subscription_status == "paused":
            source += " · пауза"
        lines.extend(["", f"<b>{_short(row.tariff_name)}</b> · {source}",
                      f"{_date(row.starts_at)} — {_date(row.expires_at)}"])
    if not page.periods:
        lines.extend(["", "Периодов подписки пока нет."])
    if page.next_before:
        rows.append([button("Более ранние периоды", f"ui2:periods:{page.next_before}")])
    rows.append([button("Моя подписка", "ui2:sub"), button("Домой", "ui2:h")])
    return "\n".join(lines), InlineKeyboardMarkup(inline_keyboard=rows)


def payment_preview(
    owner: int, tariff: TariffResponse, intent: str, server_id: int | None, location: str | None,
) -> tuple[str, InlineKeyboardMarkup]:
    tag = offer_tag(owner, tariff.tariff_id, server_id, tariff.tariff_name, tariff.price_minor,
                    tariff.currency, tariff.period_days)
    packed = base64.urlsafe_b64encode(struct.pack(">QQ", tariff.tariff_id, server_id or 0)).decode().rstrip("=")
    callback = f"ui2:ok:{packed}:{intent}:{tag}"
    price = _format_price(tariff.price_minor, tariff.currency)
    lines = ["<b>Проверьте заказ</b>", "", f"Тариф · {_short(tariff.tariff_name)}",
             f"Длительность · {tariff.period_days} дн."]
    if location:
        lines.append(f"Локация · {_short(location)}")
    lines.extend([f"К оплате · <b>{escape(price)}</b>", "",
                  "Счёт появится после подтверждения. Сначала проверим цену и доступность ещё раз."])
    return "\n".join(lines), InlineKeyboardMarkup(inline_keyboard=[
        [button(f"Подтвердить · {price}", callback)],
        [button("Назад", "ui2:t"), button("Домой", "ui2:h")],
    ])


def parse_confirmation(data: str) -> tuple[int, int | None, str, str] | None:
    match = re.fullmatch(r"ui2:ok:([A-Za-z0-9_-]{22}):([A-Za-z0-9_-]{10}):([A-Za-z0-9_-]{16})", data)
    if not match:
        return None
    tariff_id, server = struct.unpack(">QQ", base64.urlsafe_b64decode(match[1] + "=="))
    if not 0 < tariff_id < 2**63 or server >= 2**63:
        return None
    return tariff_id, server or None, match[2], match[3]
