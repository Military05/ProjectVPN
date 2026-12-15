"""Preview and explicitly confirm a single revised deadline."""

from datetime import date

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field, StrictBool, field_validator

from payment_shifts import ShiftError, calculate
from .auth import Identity
from .billing import BillId, Dates

router = APIRouter(prefix="/api/shifts")


class Proposal(BaseModel):
    model_config = ConfigDict(extra="forbid")
    version: int = Field(strict=True, gt=0, lt=2**31 - 1)
    chosen: date
    extend: StrictBool

    @field_validator("chosen", mode="before")
    @classmethod
    def calendar(cls, value):
        return Dates.calendar_day(value)


class Confirmation(Proposal):
    stamp: str = Field(pattern=r"^[a-f0-9]{11}$")


async def process(request, bill_id, data, actor=None):
    try:
        async with request.app.state.pool.connection() as conn:
            return await calculate(
                conn,
                bill_id,
                data.version,
                data.chosen,
                data.extend,
                request.app.state.settings.timezone.key,
                actor=actor,
                confirmation=getattr(data, "stamp", None),
            )
    except ShiftError as error:
        raise HTTPException(
            409 if error.code in {"stale", "busy"} else 422, str(error)
        ) from None


@router.post("/{bill_id}/preview")
async def preview(bill_id: BillId, data: Proposal, request: Request, user: Identity):
    return await process(request, bill_id, data)


@router.post("/{bill_id}/confirm")
async def confirm(
    bill_id: BillId, data: Confirmation, request: Request, user: Identity
):
    return await process(request, bill_id, data, user.admin_id)
