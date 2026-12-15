"""One join invoice with historical receipts and a stable monthly ninth."""

from uuid import UUID, uuid5

from fastapi import APIRouter, HTTPException, Request
from psycopg.types.json import Jsonb
from pydantic import BaseModel, ConfigDict, Field

import cycle_model
from cycle_model import Enrollment, Receipt, upcoming

from . import billing, finance
from .auth import Identity
from .billing import BillId, one

router = APIRouter(prefix="/api/cycles")


def calculate(data, day):
    try:
        return cycle_model.calculate(data, day)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc


@router.get("")
async def list_series(request: Request, user: Identity):
    day = billing.today(request)
    async with request.app.state.pool.connection() as conn:
        series = await (
            await conn.execute("""SELECT s.id,s.first_due,s.service,s.monthly_minor,
            coalesce('@'||u.username,u.first_name) AS client, last.bill_id,last.cycle_on
            FROM billing_series s JOIN users u ON u.id=s.customer
            JOIN LATERAL (SELECT bill_id,cycle_on FROM series_bills WHERE series_id=s.id
                ORDER BY cycle_on DESC LIMIT 1) last ON true
            WHERE s.stopped_at IS NULL ORDER BY client,s.service""")
        ).fetchall()
        pending = await (
            await conn.execute("""SELECT b.id,b.client,b.service,b.remaining_minor,b.currency
            FROM finance_balances b JOIN installment_status i ON i.bill_id=b.id
            WHERE i.decision='pending' AND b.paid_on IS NULL AND b.remaining_minor>0
            AND b.order_state IS DISTINCT FROM 'cancelled' ORDER BY i.requested_at""")
        ).fetchall()
    return {
        "today": day,
        "first_due": upcoming(day),
        "items": series,
        "pending": pending,
    }


async def available(conn, data):
    code = await cycle_model.availability(conn, data)
    if code != "ok":
        raise HTTPException(404 if code == "missing" else 409, cycle_model.ERRORS[code])


@router.post("/preview")
async def preview(data: Enrollment, request: Request, user: Identity):
    result = calculate(data, billing.today(request))
    async with request.app.state.pool.connection() as conn:
        await available(conn, data)
    return result


@router.post("/confirm")
async def enroll(data: Enrollment, request: Request, user: Identity):
    day = billing.today(request)
    q = calculate(data, day)
    actor = user.admin_id
    async with request.app.state.pool.connection() as conn:
        await conn.execute(
            "SELECT pg_advisory_xact_lock(hashtextextended(%s,0))",
            (f"monthly:{data.customer}:{data.service}",),
        )
        existing = await one(
            conn, "SELECT id FROM billing_series WHERE id=%s", (data.request_id,)
        )
        if existing:
            raise HTTPException(409, "Эта операция уже выполнена. Обновите список.")
        await available(conn, data)
        await conn.execute(
            """INSERT INTO billing_series(id,customer,service,start_on,first_due,monthly_minor,admin_id)
           VALUES (%s,%s,%s,%s,%s,%s,%s)""",
            (
                data.request_id,
                data.customer,
                data.service,
                data.start_on,
                data.first_due,
                data.monthly_minor,
                actor,
            ),
        )
        bid = (
            await one(
                conn,
                """INSERT INTO bills(manual_user,manual_service,manual_created_at,request_id)
            VALUES(%s,%s,now(),%s) RETURNING id""",
                (data.customer, data.service, uuid5(data.request_id, "join")),
            )
        )["id"]
        await billing.append(conn, bid, 1, actor, (data.first_due, None, None))
        quote = finance.BillOperation(
            kind="quote",
            amount_minor=q["total"],
            currency="RUB",
            request_id=uuid5(data.request_id, "quote"),
            version=1,
            day=day.isoformat(),
            note="Переход на оплату 9-го числа",
        )
        op, _ = await finance.register(conn, quote, actor, day, bid)
        await finance.quote(conn, op, bid, q["total"], "RUB")
        for idx, p in enumerate(sorted(data.payments, key=lambda p: p.day)):
            command = finance.BillOperation(
                kind="payment",
                amount_minor=p.amount,
                currency="RUB",
                day=p.day.isoformat(),
                version=idx + 1,
                request_id=uuid5(data.request_id, f"payment:{idx}"),
                note="Платёж за переходный период",
            )
            op, created = await finance.register(conn, command, actor, day, bid)
            if not created:
                raise HTTPException(409, "Поступление уже учтено.")
            bill = await billing.fetch_bill(conn, bid)
            paid = await finance.post_movement(conn, op, bill, command, False)
            await billing.append(
                conn, bid, idx + 2, actor, (data.first_due, None, paid)
            )
        await conn.execute(
            "INSERT INTO series_bills(series_id,cycle_on,bill_id) VALUES(%s,%s,%s)",
            (data.request_id, data.first_due, bid),
        )
    return {"bill_id": bid}


@router.post("/{series_id}/stop")
async def stop(series_id: UUID, request: Request, user: Identity):
    async with request.app.state.pool.connection() as conn:
        await conn.execute(
            "UPDATE billing_series SET stopped_at=now() WHERE id=%s AND stopped_at IS NULL",
            (series_id,),
        )
    return {"stopped": True}


class Decision(BaseModel):
    model_config = ConfigDict(extra="forbid")
    version: int = Field(gt=0, lt=2**31, strict=True)
    deny: bool = Field(strict=True)
    parts: list[Receipt] = Field(max_length=12)


@router.post("/installments/{bill_id}")
async def decide(bill_id: BillId, data: Decision, request: Request, user: Identity):
    if (data.deny and data.parts) or (not data.deny and len(data.parts) < 2):
        raise HTTPException(422, "Укажите от 2 до 12 частей.")
    async with request.app.state.pool.connection() as conn:
        result = await one(
            conn,
            """SELECT decide_installments(
            %s::bigint,%s::integer,%s::bigint,%s::jsonb,%s::text) AS state""",
            (
                bill_id,
                data.version,
                user.admin_id,
                Jsonb([p.model_dump(mode="json") for p in data.parts]),
                request.app.state.settings.timezone.key,
            ),
        )
        if result["state"] == "stale":
            raise HTTPException(409, "Счёт или заявка изменились. Обновите список.")
        if result["state"] != "saved":
            raise HTTPException(
                422,
                "Проверьте даты по возрастанию и сумму частей. Она должна совпадать с остатком.",
            )
    return {"saved": True}
