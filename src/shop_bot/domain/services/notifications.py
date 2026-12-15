"""Small, closed message vocabulary. The renderer never receives a profile, URL or bot token."""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Literal
from zoneinfo import ZoneInfo


@dataclass(frozen=True, slots=True)
class Preferences:
    language: str = "ru"
    timezone: str = "UTC"
    quiet_from: int = 22
    quiet_to: int = 9
    reminders: bool = False
    news: bool = False

    def quiet_until(self, now: datetime) -> datetime | None:
        start, end = self.quiet_from, self.quiet_to
        if start == end:
            return None
        zone = ZoneInfo(self.timezone)
        local = now.astimezone(zone)
        quiet = start <= local.hour < end if start < end else local.hour >= start or local.hour < end
        if not quiet:
            return None
        wake = local.replace(hour=end, minute=0, second=0, microsecond=0, fold=0)
        if wake <= local:
            wake += timedelta(days=1)
        return wake.astimezone(UTC)


@dataclass(frozen=True, slots=True)
class Message:
    body: str
    button: str
    callback: str


@dataclass(frozen=True, slots=True)
class DeliveryResult:
    outcome: Literal["sent", "temporary", "unreachable", "uncertain", "failed"]
    reason: Literal["accepted", "connection", "rate_limit", "blocked", "invalid", "no_ack"]
    retry_seconds: int = 0


def reminder_kind(until: datetime, now: datetime) -> str | None:
    remaining = until - now
    if remaining <= timedelta(0):
        return "expired"
    for days in (1, 3, 7):
        if remaining <= timedelta(days=days):
            return f"days{days}"
    return None


def render(
    kind: str, preferences: Preferences, *, order_id: int | None = None, until: datetime | None = None,
    amount_minor: int | None = None, currency: str | None = None, location: str | None = None,
    end: datetime | None = None,
) -> Message:
    en = preferences.language == "en"
    label, callback = ("My VPN" if en else "Мой VPN"), "ui2:v"

    def date(value: datetime | None) -> str:
        if not value or value.utcoffset() is None:
            raise ValueError("A timezone-aware boundary is required")
        local = value.astimezone(ZoneInfo(preferences.timezone))
        return f"{local:%d.%m.%Y %H:%M} {preferences.timezone}"

    if kind in {"paid", "delay", "plan", "refund", "scheduled"}:
        if not order_id or not 0 < order_id < 2**63:
            raise ValueError("Missing or invalid order")
        callback = f"ui2:check:{order_id}"
        label = "View order" if en else "Открыть заказ"
    if kind == "paid":
        body = (f"Payment received for order #{order_id}. We are preparing access." if en else
                f"Заказ №{order_id} оплачен. Готовим доступ.")
    elif kind == "scheduled":
        body = (f"Order #{order_id} is paid. Your plan change is scheduled for {date(until)}." if en else
                f"Заказ №{order_id} оплачен. Переход на новый тариф запланирован на {date(until)}.")
    elif kind == "delay":
        body = (f"Order #{order_id} is paid. Access is delayed. No further payment is needed." if en else
                f"Заказ №{order_id} оплачен. Выдача задерживается. Повторно платить не нужно. "
                "Можно продолжить ожидание или запросить возврат.")
    elif kind == "plan":
        body = (f"The terms of order #{order_id} have changed. Please review them." if en else
                f"Условия перехода по заказу №{order_id} изменились. Проверьте дату и подтвердите решение.")
    elif kind == "seat":
        body = ("A spot is available. We will check availability again at checkout." if en else
                "Появилось свободное место. Наличие проверим ещё раз при выборе локации. Брони пока нет.")
        label, callback = ("Check availability" if en else "Проверить места"), "ui2:t"
    elif kind == "ready":
        body = (f"Your VPN is ready. Access is active until {date(until)}." if en else
                f"VPN готов. Подписка действует до {date(until)}.")
    elif kind == "renewed":
        body = (f"Your current profile has been extended until {date(until)}." if en else
                f"Срок продлён до {date(until)}. Текущий профиль продолжает работать.")
    elif kind == "refund":
        if (not amount_minor or not 0 < amount_minor < 2**63 or not currency
                or not re.fullmatch(r"[A-Z]{3}", currency)):
            raise ValueError("Invalid money")
        amount = f"{amount_minor // 100}.{amount_minor % 100:02d} {currency}"
        body = (f"Total refunded for order #{order_id} is {amount}." if en else
                f"По заказу №{order_id} подтверждён возврат. Всего возвращено {amount}.")
        if until:
            body += (f" Current access is active until {date(until)}." if en else
                     f" Текущий доступ оплачен до {date(until)}.")
        else:
            body += (" Check current access in My VPN." if en else " Проверьте текущий доступ в разделе «Мой VPN».")
    elif kind in {"days7", "days3", "days1", "expired"}:
        if kind == "expired":
            body = (f"Your subscription ended on {date(until)}." if en else
                    f"Срок подписки закончился {date(until)}.")
        else:
            body = (f"Your subscription ends on {date(until)}. You can renew it now." if en else
                    f"Подписка действует до {date(until)}. Её можно продлить заранее.")
        label = ("Choose a plan" if en else "Выбрать тариф") if kind == "expired" else (
            "Renew" if en else "Продлить"
        )
        callback = "ui2:t"
    elif kind == "maintenance":
        if not location or not re.fullmatch(r"[\w .()-]{1,60}", location) or not end or not until or end <= until:
            raise ValueError("Invalid maintenance window")
        body = (f"Maintenance in {location} from {date(until)} to {date(end)}. Check your profile afterwards." if en else
                f"Работы в локации «{location}» с {date(until)} до {date(end)}. После работ проверьте доступ в «Мой VPN».")
    else:
        raise ValueError("Unsupported template")
    if len(body) > 500 or len(callback.encode()) > 64:
        raise ValueError("Oversized notification")
    return Message(body, label, callback)
