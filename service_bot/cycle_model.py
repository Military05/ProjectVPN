"""Shared monthly enrollment validation and integer proration for both interfaces."""

from calendar import monthrange
from datetime import date
from typing import Annotated, Literal
from uuid import UUID

from psycopg.types.json import Jsonb
from pydantic import BaseModel, ConfigDict, Field, field_validator

MinorUnits = Annotated[int, Field(strict=True, ge=1, le=9_999_999_999)]
ERRORS = {
    "missing": "Клиент не найден.",
    "active": "Ежемесячный расчёт для этого клиента и сервиса уже подключён.",
    "open": "У клиента уже есть открытый счёт за этот сервис. Сначала сверьте его в «Платежах».",
    "overlap": "Указанный период уже входит в прежний график.",
    "duplicate": "Такое поступление уже есть в истории. Повторный учёт заблокирован.",
    "stale": "Счёт изменился. Откройте /admin заново.",
    "invalid": "Проверьте даты и суммы платежей.",
}


def calendar_day(value):
    if (
        not isinstance(value, str)
        or len(value) != 10
        or date.fromisoformat(value).isoformat() != value
    ):
        raise ValueError("Ожидается календарная дата")
    return value


async def availability(conn, data):
    cursor = await conn.execute(
        "SELECT enrollment_conflict(%s::bigint,%s::text,%s::date,%s::jsonb) AS result",
        (
            data.customer,
            data.service,
            data.start_on,
            Jsonb(data.model_dump(mode="json")["payments"]),
        ),
    )
    return (await cursor.fetchone())["result"]


FIRST = date(2027, 1, 9)


def advance(start, months):
    # Derive every anniversary from the original start, even after a short February.
    y, m = divmod(start.year * 12 + start.month - 1 + months, 12)
    return date(y, m + 1, min(start.day, monthrange(y, m + 1)[1]))


def upcoming(today):
    return max(FIRST, advance(today.replace(day=9), int(today.day > 9)))


class Receipt(BaseModel):
    model_config = ConfigDict(extra="forbid")
    day: date
    amount: MinorUnits

    @field_validator("day", mode="before")
    @classmethod
    def calendar(cls, v):
        return calendar_day(v)


class Enrollment(BaseModel):
    model_config = ConfigDict(extra="forbid")
    request_id: UUID
    customer: int = Field(gt=0, lt=2**53, strict=True)
    service: Literal["chatgpt", "claude", "vpn"]
    start_on: date
    first_due: date
    monthly_minor: MinorUnits
    payments: list[Receipt] = Field(max_length=60)

    @field_validator("start_on", "first_due", mode="before")
    @classmethod
    def calendar(cls, v):
        return calendar_day(v)


def period_amounts(start, end, rate):
    """Same monthly anniversaries and half-up rounding for quotes and statements."""
    months = (end.year - start.year) * 12 + end.month - start.month
    if advance(start, months) > end:
        months -= 1
    last = advance(start, months)
    length = (advance(start, months + 1) - last).days
    days = (end - last).days
    partial = (rate * days * 2 + length) // (2 * length)
    return months, last, days, length, partial


def calculate(data, day):
    start, end, rate = data.start_on, data.first_due, data.monthly_minor
    if end != upcoming(day) or not date(1900, 1, 1) <= start <= end:
        raise ValueError("Проверьте начало доступа и ближайшее 9-е число.")
    if len({(p.day, p.amount) for p in data.payments}) != len(data.payments):
        raise ValueError(
            "Повтор суммы в один день. Проверьте и объедините поступления за эту дату.",
        )
    if any(not date(1900, 1, 1) <= p.day <= day for p in data.payments):
        raise ValueError("Укажите фактические даты поступлений, не позже сегодня.")
    months, last, days, length, partial = period_amounts(start, end, rate)
    total = (months + 1) * rate + partial
    paid = sum(p.amount for p in data.payments)
    if total > 9_999_999_999:
        raise ValueError("Слишком большая сумма за указанный период.")
    if paid > total:
        raise ValueError(
            "Поступления превышают сумму с учётом месяца вперёд. Проверьте даты и платежи.",
        )
    return {
        "months": months,
        "last": last,
        "days": days,
        "length": length,
        "partial": partial,
        "accrued": total - rate,
        "paid": paid,
        "before": total - rate - paid,
        "total": total,
        "remaining": total - paid,
        "through": advance(end, 1),
    }
