"""Versioned catalogue. Existing orders always refer to an immutable revision."""

from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, HTTPException, Path, Request
from pydantic import BaseModel, ConfigDict, Field, StrictBool, field_validator

from .auth import Identity
from .billing import Service

router = APIRouter(prefix="/api/tariffs")
TariffId = Annotated[int, Path(gt=0, le=2**31 - 1)]
MinorUnits = Annotated[int, Field(strict=True, ge=1, le=9_999_999_999)]


class TariffInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    title: str
    description: str
    duration_months: int = Field(strict=True, ge=1, le=120)
    price_minor: MinorUnits | None
    currency: Literal["RUB", "EUR", "USD"]
    active: StrictBool

    @field_validator("title", "description")
    @classmethod
    def clean_text(cls, value, info):
        title = info.field_name == "title"
        allowed = "" if title else "\t\r\n"
        if any(
            (ord(c) < 32 or 127 <= ord(c) <= 159) and c not in allowed for c in value
        ):
            raise ValueError("Недопустимый управляющий символ")
        if title and ("\u2028" in value or "\u2029" in value):
            raise ValueError("Название должно занимать одну строку")
        value = value.strip()
        if title:
            if not 1 <= len(value) <= 48:
                raise ValueError("Проверьте название тарифа")
        elif len(value) > 360:
            raise ValueError("Проверьте длину описания")
        return value


class NewTariff(TariffInput):
    service: Service
    request_id: UUID


class Revision(TariffInput):
    version: int = Field(strict=True, gt=0, lt=2**31 - 1)


CURRENT = """SELECT id,version,service,title,description,duration_months,
    price_minor,currency,active,changed_at FROM current_tariffs"""


async def current(conn, tariff_id):
    result = await conn.execute(CURRENT + " WHERE id=%s", (tariff_id,))
    tariff = await result.fetchone()
    if not tariff:
        raise HTTPException(404, "Тариф не найден")
    return tariff


async def append(conn, tariff_id, version, actor, data):
    await conn.execute(
        """INSERT INTO tariff_versions(tariff_id,version,admin_id,title,description,
            duration_months,price_minor,currency,active)
        VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
        (
            tariff_id,
            version,
            actor,
            data.title,
            data.description,
            data.duration_months,
            data.price_minor,
            data.currency,
            data.active,
        ),
    )


@router.get("")
async def list_tariffs(request: Request, user: Identity):
    async with request.app.state.pool.connection() as conn:
        result = await conn.execute(
            CURRENT
            + """ ORDER BY CASE service WHEN 'claude' THEN 1 WHEN 'chatgpt' THEN 2 ELSE 3 END,
                duration_months,id"""
        )
        items = await result.fetchall()
    return {"items": items, "total": len(items)}


@router.post("", status_code=201)
async def create(data: NewTariff, request: Request, user: Identity):
    async with request.app.state.pool.connection() as conn:
        result = await conn.execute(
            """INSERT INTO tariffs(service,request_id) VALUES(%s,%s)
            ON CONFLICT(request_id) DO NOTHING RETURNING id""",
            (data.service, data.request_id),
        )
        new = await result.fetchone()
        if new:
            tariff_id = new["id"]
            await append(conn, tariff_id, 1, user.admin_id, data)
        else:
            # A retry after a later edit must match the original submission.
            result = await conn.execute(
                """SELECT t.id,t.service,v.title,v.description,v.duration_months,
                       v.price_minor,v.currency,v.active
                FROM tariffs t JOIN tariff_versions v ON v.tariff_id=t.id AND v.version=1
                WHERE t.request_id=%s AND v.admin_id=%s""",
                (data.request_id, user.admin_id),
            )
            original = await result.fetchone()
            tariff_id = original.pop("id") if original else None
            if original != data.model_dump(exclude={"request_id"}):
                raise HTTPException(
                    409, "Номер операции уже использован для другого тарифа"
                )
        return await current(conn, tariff_id)


@router.put("/{tariff_id}")
async def update(tariff_id: TariffId, data: Revision, request: Request, user: Identity):
    async with request.app.state.pool.connection() as conn:
        # Checkout uses the same key. Read the latest version only after taking it.
        await conn.execute(
            "SELECT pg_advisory_xact_lock(7419,%s::integer)", (tariff_id,)
        )
        tariff = await current(conn, tariff_id)
        if data.version != tariff["version"]:
            raise HTTPException(
                409, "Тариф уже изменён. Обновите список и откройте его заново."
            )
        await append(conn, tariff_id, data.version + 1, user.admin_id, data)
        return await current(conn, tariff_id)
