"""One authoritative quote for both administrator interfaces."""

import hashlib
import json
from datetime import date

from psycopg.types.json import Jsonb

from storage import row

ERRORS = {
    "split": "По этому счёту уже есть запрос или график рассрочки.",
    "stale": "Начисление изменилось или уже закрыто. Откройте его заново.",
    "actor": "Недостаточно прав для переноса.",
    "due": "Сначала укажите основной срок оплаты в панели.",
    "price": "Сначала укажите стоимость начисления в панели.",
    "date": "Выберите дату позже срока, не раньше сегодняшнего дня и обещанной даты.",
    "period": "Продление доступно только для выданной подписки с известным периодом.",
    "expired": "Подписка закончилась. Оформите новый период или выберите отсрочку.",
    "limit": "Проверьте срок и итоговую стоимость продления.",
    "busy": "Клиент сейчас обновляет данные. Повторите расчёт.",
}


class ShiftError(ValueError):
    def __init__(self, code):
        self.code = code
        super().__init__(ERRORS[code])


def stamp(quote):
    # Optimistic concurrency marker, never a substitute for authorization.
    data = json.dumps(quote, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(data.encode()).hexdigest()[:11]


async def calculate(
    db,
    bill_id: int,
    version: int,
    chosen: date,
    extend: bool,
    zone: str,
    *,
    actor=None,
    confirmation=None,
):
    if actor is not None:
        await db.execute(
            "SELECT pg_advisory_xact_lock(lock_key) FROM billing_lock_keys WHERE id=%s",
            (bill_id,),
        )
    if await row(
        db,
        "SELECT 1 FROM installment_status WHERE bill_id=%s AND decision IN ('pending','approved')",
        bill_id,
    ):
        raise ShiftError("split")
    args = (bill_id, version, chosen, extend, zone)
    result = await row(
        db,
        """SELECT preview_payment_shift(
        %s::bigint,%s::integer,%s::date,%s::boolean,%s::text) AS quote""",
        *args,
    )
    quote = result["quote"]
    if "error" in quote:
        raise ShiftError(quote["error"])
    marker = stamp([bill_id, version, extend, quote])
    if actor is not None:
        if confirmation != marker:
            raise ShiftError("stale")
        result = await row(
            db,
            """SELECT confirm_payment_shift(
            %s::bigint,%s::integer,%s::date,%s::boolean,%s::text,%s::bigint,%s::jsonb) AS quote""",
            *args,
            actor,
            Jsonb(quote),
        )
        if "error" in result["quote"]:
            raise ShiftError(result["quote"]["error"])
    return dict(quote, stamp=marker)
