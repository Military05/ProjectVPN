from __future__ import annotations

import base64
import re
import struct
from datetime import UTC, datetime
from html import escape

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from shop_bot.apps.bot.keyboards import _callback_button as button
from shop_bot.apps.bot.keyboards import (
    _format_price as _keyboard_price,
    expiry_pending_keyboard,
    home_active_pending_keyboard,
    home_active_ready_keyboard,
    home_inactive_keyboard,
    my_vpn_inactive_keyboard,
    my_vpn_pending_keyboard,
    my_vpn_ready_keyboard,
)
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


def _profile_ready(dashboard: BotDashboardResponse) -> bool:
    profile = dashboard.vpn_configuration
    if profile is not None and profile.uri:
        return True
    account = dashboard.account
    return bool(dashboard.subscription and account and account.profile_state == "ready")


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
    elif current and not _profile_ready(dashboard):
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
        elif _profile_ready(dashboard):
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
    price = _keyboard_price(tariff.price_minor, tariff.currency)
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


def _format_datetime(value: datetime) -> str:
    aware = (
        value
        if value.tzinfo is not None and value.utcoffset() is not None
        else value.replace(tzinfo=UTC)
    )
    offset = aware.strftime("%z")
    offset_display = f"{offset[:3]}:{offset[3:]}" if offset else "+00:00"
    return f"{aware.strftime('%d.%m.%Y %H:%M')} UTC{offset_display}"


def _paid_term(dashboard: BotDashboardResponse) -> str:
    subscription = dashboard.subscription
    if subscription is None:
        return ""
    until = subscription.access_until or subscription.expires_at
    text = f"Оплачено до <b>{escape(_format_datetime(until))}</b>"
    if dashboard.expiry_sync and dashboard.expiry_sync.status == "confirmed":
        text += "\nСервер подтвердил срок VPN."
    if dashboard.next_starts_at:
        text += f"\nСледующий период с <b>{escape(_format_datetime(dashboard.next_starts_at))}</b>"
    return text


def _pending_expiry(
    dashboard: BotDashboardResponse, *, show_key: bool, on_home: bool,
) -> tuple[str, InlineKeyboardMarkup] | None:
    sync, vpn = dashboard.expiry_sync, dashboard.vpn_configuration
    if not sync or sync.status == "confirmed" or not _profile_ready(dashboard):
        return None
    lines = ["<b>Оплата подтверждена</b>", "", _paid_term(dashboard)]
    if sync.server_until:
        lines.append(f"Последний срок на сервере — <b>{escape(_format_datetime(sync.server_until))}</b>")
    if sync.status == "needs_review":
        lines.append("Срок VPN требует проверки. Обратитесь в поддержку.")
    else:
        lines.append("Сервер ещё не подтвердил новый срок VPN. Повторно платить не нужно.")
    lines.append("Существующий ключ сохранён.")
    if show_key and vpn and vpn.uri:
        lines.extend(["", "<b>Ключ подключения</b>", f"<code>{escape(vpn.uri)}</code>"])
    return "\n".join(lines), expiry_pending_keyboard(
        support_username=sync.support_username, on_home=on_home,
    )


def _home_screen(
    dashboard: BotDashboardResponse,
) -> tuple[str, InlineKeyboardMarkup]:
    if dashboard.subscription is None:
        if dashboard.account and dashboard.account.latest_status == "paused":
            return "<b>Подписка на паузе</b>\n\nУточните условия возобновления в поддержке.", home_inactive_keyboard()
        if dashboard.account and dashboard.account.delivery_order_id:
            return (f"<b>Заказ №{dashboard.account.delivery_order_id}</b>\n\n"
                    "Оплата получена. Проверьте статус выдачи в заказе. Повторно платить не нужно.",
                    home_active_pending_keyboard())
        if dashboard.next_starts_at:
            return _scheduled_access(dashboard.next_starts_at), home_inactive_keyboard()
        return (
            "<b>Soter VPN</b>\n\n"
            "Активной подписки сейчас нет.\n\n"
            "Выберите тариф — после оплаты бот подготовит ключ подключения.",
            home_inactive_keyboard(),
        )
    if pending := _pending_expiry(dashboard, show_key=False, on_home=True):
        return pending
    term = _paid_term(dashboard)
    if _profile_ready(dashboard):
        return (
            "<b>VPN активен</b>\n\n"
            f"{term}\n"
            "Ключ подключения готов.",
            home_active_ready_keyboard(),
        )
    return (
        "<b>Подписка активна</b>\n\n"
        f"{term}\n"
        "Ключ подключения пока не готов.",
        home_active_pending_keyboard(),
    )


def _scheduled_access(starts_at: datetime) -> str:
    return (
        "<b>Доступ запланирован</b>\n\n"
        f"Начало оплаченного периода — <b>{escape(_format_datetime(starts_at))}</b>.\n"
        "До этого времени подключение недоступно."
    )


def _my_vpn_screen(
    dashboard: BotDashboardResponse, *, show_key: bool = True,
) -> tuple[str, InlineKeyboardMarkup]:
    if dashboard.subscription is None:
        if dashboard.next_starts_at:
            return _scheduled_access(dashboard.next_starts_at), my_vpn_inactive_keyboard()
        return (
            "<b>Мой VPN</b>\n\n"
            "Активной подписки сейчас нет.\n\n"
            "Выберите тариф, чтобы получить ключ подключения.",
            my_vpn_inactive_keyboard(),
        )
    if pending := _pending_expiry(dashboard, show_key=show_key, on_home=False):
        return pending
    term = _paid_term(dashboard)
    vpn = dashboard.vpn_configuration
    if _profile_ready(dashboard):
        key_text = (
            f"<b>Ключ подключения</b>\n<code>{escape(vpn.uri)}</code>\n\n"
            if show_key and vpn and vpn.uri else "Ключ подключения готов.\n\n"
        )
        return (
            "<b>VPN активен</b>\n\n"
            f"{term}\n\n"
            f"{key_text}"
            "Выберите устройство, чтобы открыть инструкцию по подключению.",
            my_vpn_ready_keyboard(),
        )
    return (
        "<b>Подписка активна</b>\n\n"
        f"{term}\n\n"
        "Ключ подключения пока не готов. Обновите статус позже.",
        my_vpn_pending_keyboard(),
    )


def _format_price(price_minor: int, currency: str) -> str:
    amount = price_minor / 100
    return f"{int(amount)} {currency}" if amount.is_integer() else f"{amount:.2f} {currency}"


def _format_period(period_days: int) -> str:
    last_two = period_days % 100
    last = period_days % 10
    if 11 <= last_two <= 14:
        suffix = "дней"
    elif last == 1:
        suffix = "день"
    elif 2 <= last <= 4:
        suffix = "дня"
    else:
        suffix = "дней"
    return f"{period_days} {suffix}"


def _tariffs_text(tariffs: list[TariffResponse]) -> str:
    blocks: list[str] = []
    for tariff in tariffs:
        block_lines = [
            f"<b>{escape(tariff.tariff_name)}</b>",
            (
                f"{escape(_format_price(tariff.price_minor, tariff.currency))} · "
                f"{_format_period(tariff.period_days)}"
            ),
        ]
        if tariff.description and tariff.description.strip():
            block_lines.append(escape(tariff.description.strip()))
        blocks.append("\n".join(block_lines))
    return (
        "<b>Выберите тариф</b>\n\n"
        "После оплаты доступ активируется автоматически. "
        "Ключ подключения появится в разделе «Мой VPN».\n\n"
        + "\n\n".join(blocks)
    )


def transition_quote(offer: dict, *, callback: str) -> tuple[str, InlineKeyboardMarkup]:
    """Show the provider-independent terms before confirming a scheduled change."""
    amount = _format_price(offer["amount_minor"], offer["currency"])
    route = (
        "Текущий профиль сохранится."
        if offer["reuse"]
        else "Вы получите новый профиль. Срок начнётся после выдачи, если место будет доступно."
    )
    lines = [
        "<b>Переход после окончания подписки</b>",
        "",
        f"Сейчас · {_short(offer['current_name'])}. Осталось {_left(offer['remaining_seconds'])}.",
        f"Новый тариф · {_short(offer['new_name'])}, {_format_period(offer['days'])}.",
        f"Локация · {_short(offer['location'])}.",
        f"К оплате · <b>{escape(amount)}</b>.",
        f"Переход · {_date(datetime.fromisoformat(offer['switch_at']))}.",
        "",
        route,
    ]
    return "\n".join(lines), InlineKeyboardMarkup(inline_keyboard=[
        [button(f"Подтвердить и перейти к оплате · {amount}", callback)],
        [button("К тарифам", "ui2:t"), button("История заказов", "ui2:orders")],
    ])
