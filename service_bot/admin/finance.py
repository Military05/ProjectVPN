"""Append-only cash movements. A date on its own is never evidence of cash."""

import hashlib
from datetime import date
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field, field_validator

from . import billing
from .auth import Identity
from .billing import BillId, Service, one
from .tariffs import MinorUnits

router = APIRouter(prefix="/api/finance")


class Operation(BaseModel):
    model_config = ConfigDict(extra="forbid")
    request_id: UUID
    day: date
    amount_minor: MinorUnits
    currency: Literal["RUB", "EUR", "USD"]
    note: str = Field(default="", max_length=160)

    @field_validator("day", mode="before")
    @classmethod
    def calendar_day(cls, value):
        return billing.Dates.calendar_day(value)

    @field_validator("note")
    @classmethod
    def clean_note(cls, value):
        if not value.isprintable() and value:
            raise ValueError("Недопустимый символ")
        return value.strip()


class Expense(Operation):
    service: Service | None
    note: str = Field(min_length=1, max_length=160)

    @field_validator("note")
    @classmethod
    def require_note(cls, value):
        if not value:
            raise ValueError("Укажите назначение расхода")
        return value


class BillOperation(Operation):
    kind: Literal["quote", "payment", "refund"]
    version: int = Field(strict=True, gt=0, lt=2**31 - 1)
    expected_minor: MinorUnits | None = None


class VoidExpense(BaseModel):
    model_config = ConfigDict(extra="forbid")


class VoidMovement(BaseModel):
    model_config = ConfigDict(extra="forbid")
    version: int = Field(strict=True, gt=0, lt=2**31 - 1)


async def register(conn, data, actor, day, bill_id=None):
    if not date(1900, 1, 1) <= data.day <= day:
        raise HTTPException(422, "Проверьте дату операции. Будущие даты недоступны.")
    # Hash the normalized command, including the target and original bill revision.
    # Replay detection precedes the version check, even after subsequent payments.
    signature = hashlib.sha256(f"{bill_id}:{data.model_dump_json()}".encode()).digest()
    op = await one(
        conn,
        """INSERT INTO finance_operations(request_id,request_hash,admin_id,day,note)
           VALUES (%s,%s,%s,%s,%s) ON CONFLICT(request_id) DO NOTHING RETURNING id""",
        (data.request_id, signature, actor, data.day, data.note),
    )
    if op:
        return op["id"], True
    existing = await one(
        conn,
        """SELECT id FROM finance_operations
           WHERE request_id=%s AND request_hash=%s AND admin_id=%s""",
        (data.request_id, signature, actor),
    )
    if not existing:
        raise HTTPException(409, "Номер операции уже использован. Обновите список.")
    return existing["id"], False


@router.post("/expenses", status_code=201)
async def expense(data: Expense, request: Request, user: Identity):
    async with request.app.state.pool.connection() as conn:
        key, created = await register(conn, data, user.admin_id, billing.today(request))
        if created:
            await conn.execute(
                """INSERT INTO finance_entries
                   (operation_id,kind,amount_minor,expense_currency,expense_service)
                   VALUES (%s,'expense',%s,%s,%s)""",
                (key, data.amount_minor, data.currency, data.service),
            )
        return {"id": key}


@router.post("/expenses/{entry_id}/void")
async def void(entry_id: BillId, data: VoidExpense, request: Request, user: Identity):
    async with request.app.state.pool.connection() as conn:
        if not await one(
            conn,
            "SELECT 1 FROM finance_entries WHERE operation_id=%s AND kind='expense'",
            (entry_id,),
        ):
            raise HTTPException(404, "Расход не найден")
        await conn.execute(
            """INSERT INTO finance_voids(operation_id,admin_id) VALUES (%s,%s)
               ON CONFLICT(operation_id) DO NOTHING""",
            (entry_id, user.admin_id),
        )
        return {"id": entry_id, "voided": True}


async def quote(conn, key, bill_id, amount, currency):
    await conn.execute(
        """INSERT INTO bill_quotes(operation_id,bill_id,amount_minor,currency)
           VALUES (%s,%s,%s,%s)""",
        (key, bill_id, amount, currency),
    )


async def post_movement(conn, key, bill, data, legacy):
    balance = bill["balance"]
    bill_id = bill["id"]
    expected = balance["expected_minor"]
    if expected is None:
        if data.kind != "payment" or data.expected_minor is None:
            raise HTTPException(422, "Укажите полную стоимость начисления.")
        expected = data.expected_minor
        await quote(conn, key, bill_id, expected, data.currency)
    elif data.currency != balance["currency"] or data.expected_minor is not None:
        raise HTTPException(422, "Стоимость и валюта уже зафиксированы.")
    net = balance["payments"] - balance["refunds"]
    if legacy and (data.day != bill["paid_on"] or data.amount_minor != expected):
        raise HTTPException(422, "Подтвердите всю сумму на исходную дату оплаты.")
    if data.kind == "refund":
        if data.amount_minor > net:
            raise HTTPException(422, "Возврат превышает полученную сумму.")
        net -= data.amount_minor
    else:
        if data.amount_minor > expected - net:
            raise HTTPException(422, "Платёж превышает остаток по начислению.")
        net += data.amount_minor
    # Keep every historical running balance in [0, expected]. For the same
    # business day the transaction order under the bill lock is authoritative.
    previous = await one(
        conn,
        "SELECT day FROM finance_operations WHERE id=%s",
        (balance["last_entry_id"],),
    )
    if previous and data.day < previous["day"]:
        raise HTTPException(422, "Дата раньше последней операции по этому начислению.")
    await conn.execute(
        """INSERT INTO finance_entries(operation_id,bill_id,prior_version,kind,amount_minor)
           VALUES (%s,%s,%s,%s,%s)""",
        (key, bill_id, bill["version"], data.kind, data.amount_minor),
    )
    return data.day if net == expected else None


@router.post("/bills/{bill_id}")
async def record(
    bill_id: BillId, data: BillOperation, request: Request, user: Identity
):
    async with request.app.state.pool.connection() as conn:
        bill = await billing.lock_bill(conn, bill_id)
        key, created = await register(
            conn, data, user.admin_id, billing.today(request), bill_id
        )
        if not created:
            return bill
        if data.version != bill["version"]:
            raise HTTPException(409, "Начисление изменилось. Обновите данные.")
        balance = bill["balance"]
        paid_on = bill["paid_on"]
        legacy = paid_on is not None and not balance["payments"]
        if bill["order_state"] == "cancelled" and not (
            data.kind == "refund" or (data.kind == "payment" and legacy)
        ):
            raise HTTPException(409, "Заказ отменён. Новые платежи недоступны.")
        if data.kind == "quote":
            if data.expected_minor is not None:
                raise HTTPException(422, "Для согласованной цены нужна одна сумма.")
            if (
                bill["cycle_on"]
                or (bill["installment"] or {}).get("decision")
                in ("pending", "approved")
                or bill["extended"]
                or balance["payments"]
                or (bill["tariff"] and bill["tariff"]["price_minor"] is not None)
            ):
                raise HTTPException(409, "Стоимость уже зафиксирована.")
            await quote(conn, key, bill_id, data.amount_minor, data.currency)
        else:
            paid_on = await post_movement(conn, key, bill, data, legacy)
        await billing.append(
            conn,
            bill_id,
            data.version + 1,
            user.admin_id,
            (bill["due_on"], bill["promised_on"], paid_on),
        )
        return await billing.fetch_bill(conn, bill_id)


@router.post("/bills/{bill_id}/entries/{entry_id}/void")
async def void_movement(
    bill_id: BillId,
    entry_id: BillId,
    data: VoidMovement,
    request: Request,
    user: Identity,
):
    """Correct a data-entry error. Actual money returned is a separate refund."""
    async with request.app.state.pool.connection() as conn:
        bill = await billing.lock_bill(conn, bill_id)
        movement = await one(
            conn,
            """SELECT prior.paid_on, v.operation_id IS NOT NULL AS voided
               FROM finance_entries e
               JOIN bill_versions prior ON prior.bill_id=e.bill_id AND prior.version=e.prior_version
               LEFT JOIN finance_voids v ON v.operation_id=e.operation_id
               WHERE e.bill_id=%s AND e.operation_id=%s""",
            (bill_id, entry_id),
        )
        if not movement:
            raise HTTPException(404, "Операция по этому начислению не найдена.")
        if movement["voided"]:
            return bill
        # Removing an earlier receipt could leave subsequent refunds unfunded.
        if (
            data.version != bill["version"]
            or bill["balance"]["last_entry_id"] != entry_id
        ):
            raise HTTPException(
                409, "Можно отменить только последнюю операцию. Обновите список."
            )
        await conn.execute(
            "INSERT INTO finance_voids(operation_id,admin_id) VALUES (%s,%s)",
            (entry_id, user.admin_id),
        )
        await billing.append(
            conn,
            bill_id,
            data.version + 1,
            user.admin_id,
            (bill["due_on"], bill["promised_on"], movement["paid_on"]),
        )
        return await billing.fetch_bill(conn, bill_id)
