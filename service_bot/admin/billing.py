"""Payment ledger. All writes append revisions, delivery and payment are independent."""

from datetime import date, datetime
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, HTTPException, Path, Query, Request
from psycopg.errors import LockNotAvailable, UniqueViolation
from pydantic import BaseModel, ConfigDict, Field, field_validator

from .auth import Identity

router = APIRouter(prefix="/api")
Search = Annotated[str, Query(max_length=100)]
Page = Annotated[int, Query(ge=1, le=1_000_000)]
Limit = Annotated[int, Query(ge=1, le=100)]
BillId = Annotated[int, Path(gt=0, le=2**63 - 1)]
Service = Literal["claude", "chatgpt", "vpn"]
Status = Literal["", "paid", "unpaid", "overdue", "promised", "cancelled", "deleted"]


class Dates(BaseModel):
    model_config = ConfigDict(extra="forbid")
    due_on: date | None
    promised_on: date | None
    paid_on: date | None

    @field_validator("due_on", "promised_on", "paid_on", mode="before")
    @classmethod
    def calendar_day(cls, value):
        if value is not None and (
            not isinstance(value, str)
            or len(value) != 10
            or date.fromisoformat(value).isoformat() != value
        ):
            raise ValueError("Ожидается календарная дата")
        return value

    def values(self, today):
        if self.paid_on and self.paid_on > today:
            raise HTTPException(422, "Дата фактической оплаты не может быть в будущем")
        return self.due_on, self.promised_on, self.paid_on


class NewBill(Dates):
    user_id: int = Field(gt=0, le=2**53 - 1, strict=True)
    service: Service
    request_id: UUID


class Revision(Dates):
    version: int = Field(gt=0, lt=2**31 - 1, strict=True)


class VisibilityChange(BaseModel):
    model_config = ConfigDict(extra="forbid")
    version: int = Field(gt=0, lt=2**31 - 1, strict=True)
    order_state: Literal["requested", "fulfilled", "cancelled"] | None = None
    confirm_fulfilled: bool = Field(default=False, strict=True)


def today(request):
    return datetime.now(request.app.state.settings.timezone).date()


def filters(q, page, limit):
    if "\0" in q:
        raise HTTPException(422, "Некорректный запрос")
    return {
        "q": q.strip().removeprefix("@").lower(),
        "limit": limit,
        "offset": (page - 1) * limit,
    }


# substring instead of LIKE: user input is always literal, even % or _.
SEARCH = """(%(q)s='' OR strpos(lower(translate(concat_ws(' ',u.first_name,u.last_name,u.username,u.id),
    'АБВГДЕЁЖЗИЙКЛМНОПРСТУФХЦЧШЩЪЫЬЭЮЯ','абвгдеёжзийклмнопрстуфхцчшщъыьэюя')), %(q)s)>0)"""
PROFILE = (
    "u.id,u.username,u.first_name,u.last_name,u.language_code,u.is_premium,u.created_at"
)
BILL = (
    """SELECT b.id,b.service,b.order_id,b.order_state,b.created_at,b.version,
        b.due_on,b.promised_on,b.paid_on,
        (SELECT row_to_json(i) FROM installment_status i WHERE i.bill_id=b.id) AS installment,
        (SELECT cycle_on FROM series_bills WHERE bill_id=b.id) AS cycle_on,
        (SELECT min(due_on) FROM installment_balances i WHERE i.bill_id=b.id AND outstanding>0) AS next_due,
        rev.visibility_action IS NOT DISTINCT FROM 'delete' AS deleted,
        EXISTS(SELECT 1 FROM shift_history h WHERE h.bill_id=b.id AND h.extra_days>0) AS extended,
        json_build_object('expected_minor',b.expected_minor,'currency',b.currency,
            'payments',b.payments,'refunds',b.refunds,'remaining_minor',b.remaining_minor,
            'entry_count',b.entry_count,'last_entry_id',b.last_entry_id) AS balance,
        (SELECT json_build_object('title',v.title,'duration_months',v.duration_months,
                'price_minor',v.price_minor,'currency',v.currency)
         FROM order_tariffs t JOIN tariff_versions v USING (tariff_id,version)
         WHERE t.order_id=b.order_id) AS tariff,
        (SELECT row_to_json(profile) FROM (SELECT """
    + PROFILE
    + """) profile) AS "user"
        FROM bill_ledger b JOIN users u ON u.id=b.user_id
        JOIN bill_versions rev ON rev.bill_id=b.id AND rev.version=b.version"""
)


async def one(conn, query, params):
    return await (await conn.execute(query, params)).fetchone()


@router.get("/users")
async def users(
    request: Request, user: Identity, q: Search = "", page: Page = 1, limit: Limit = 20
):
    params = filters(q, page, limit)
    async with request.app.state.pool.connection() as conn:
        result = await one(
            conn,
            f"""WITH matched AS (
                SELECT {PROFILE} FROM users u WHERE {SEARCH}
            ), visible AS (SELECT * FROM matched ORDER BY created_at DESC,id DESC
                          LIMIT %(limit)s OFFSET %(offset)s)
            SELECT (SELECT count(*) FROM matched) AS total,
                   COALESCE(json_agg(visible ORDER BY created_at DESC,id DESC),'[]') AS items
            FROM visible""",
            params,
        )
    return dict(result, today=today(request))


@router.get("/bills")
async def bills(
    request: Request,
    user: Identity,
    q: Search = "",
    page: Page = 1,
    limit: Limit = 20,
    service: Service | Literal[""] = "",
    status: Status = "",
):
    day = today(request)
    params = dict(filters(q, page, limit), service=service, status=status, today=day)
    async with request.app.state.pool.connection() as conn:
        result = await one(
            conn,
            f"""WITH matched AS (
                SELECT b.id,b.created_at,coalesce((SELECT min(due_on) FROM installment_balances i
                        WHERE i.bill_id=b.id AND outstanding>0),b.due_on) AS due_on,b.paid_on,b.promised_on,
                       v.visibility_action IS NOT DISTINCT FROM 'delete' AS deleted,
                       v.visibility_action IS DISTINCT FROM 'delete'
                         AND b.order_state IS DISTINCT FROM 'cancelled' AS active
                FROM bill_register b JOIN users u ON u.id=b.user_id
                JOIN bill_versions v ON v.bill_id=b.id AND v.version=b.version
                WHERE (%(service)s='' OR b.service=%(service)s) AND {SEARCH}
            ), flags AS (
                SELECT id,created_at,due_on,active,deleted,active AND paid_on IS NOT NULL AS paid,
                    active AND paid_on IS NULL AS unpaid,
                    active AND paid_on IS NULL AND due_on<%(today)s AS overdue,
                    active AND paid_on IS NULL AND promised_on IS NOT NULL AS promised
                FROM matched
            ), chosen AS (
                SELECT * FROM flags WHERE CASE %(status)s
                    WHEN 'paid' THEN paid WHEN 'unpaid' THEN unpaid
                    WHEN 'overdue' THEN overdue WHEN 'promised' THEN promised
                    WHEN 'deleted' THEN deleted
                    WHEN 'cancelled' THEN NOT active AND NOT deleted ELSE NOT deleted END
            ), visible AS (
                SELECT id FROM chosen ORDER BY created_at DESC,id DESC
                LIMIT %(limit)s OFFSET %(offset)s
            ), items AS ({BILL} JOIN visible ON visible.id=b.id)
            SELECT count(*) FILTER(WHERE active) AS total,
                   count(*) FILTER(WHERE paid) AS paid,
                   count(*) FILTER(WHERE unpaid) AS unpaid,
                   count(*) FILTER(WHERE overdue) AS overdue,
                   count(*) FILTER(WHERE promised) AS promised,
                   (SELECT count(*) FROM chosen) AS selected,
                   (SELECT COALESCE(json_agg(items ORDER BY created_at DESC,id DESC),'[]') FROM items) AS items
            FROM flags""",
            params,
        )
    return {
        "items": result.pop("items"),
        "total": result.pop("selected"),
        "stats": result,
        "today": day,
    }


async def fetch_bill(conn, bill_id):
    bill = await one(conn, BILL + " WHERE b.id=%s", (bill_id,))
    if not bill:
        raise HTTPException(404, "Начисление не найдено")
    return bill


async def lock_bill(conn, bill_id, *, allow_deleted=False):
    # Positive keys match the cancellation trigger. Negative keys serialize manual bills.
    await conn.execute(
        "SELECT pg_advisory_xact_lock(coalesce(order_id,-id)) FROM bills WHERE id=%s",
        (bill_id,),
    )
    bill = await fetch_bill(conn, bill_id)
    if bill["deleted"] and not allow_deleted:
        raise HTTPException(409, "Начисление удалено. Сначала восстановите его.")
    return bill


@router.get("/bills/{bill_id}")
async def detail(bill_id: BillId, request: Request, user: Identity):
    async with request.app.state.pool.connection() as conn:
        return dict(await fetch_bill(conn, bill_id), today=today(request))


async def append(conn, bill_id, version, actor, dates, *, visibility_action=None):
    await conn.execute(
        """INSERT INTO bill_versions(bill_id,version,admin_id,due_on,promised_on,paid_on,visibility_action)
        VALUES(%s,%s,%s,%s,%s,%s,%s)""",
        (bill_id, version, actor, *dates, visibility_action),
    )


@router.post("/bills", status_code=201)
async def create(data: NewBill, request: Request, user: Identity):
    dates = data.values(today(request))
    async with request.app.state.pool.connection() as conn:
        if not await one(conn, "SELECT id FROM users WHERE id=%s", (data.user_id,)):
            raise HTTPException(404, "Пользователь не найден")
        bill = await one(
            conn,
            """INSERT INTO bills(manual_user,manual_service,manual_created_at,request_id)
            VALUES(%s,%s,now(),%s) ON CONFLICT(request_id) DO NOTHING RETURNING id""",
            (data.user_id, data.service, data.request_id),
        )
        if bill:
            await append(conn, bill["id"], 1, user.admin_id, dates)
        else:
            bill = await one(
                conn,
                """SELECT b.id FROM bills b JOIN bill_versions v
                ON b.id=v.bill_id AND version=1 WHERE request_id=%s AND manual_user=%s
                AND manual_service=%s AND admin_id=%s AND (due_on,promised_on,paid_on)
                IS NOT DISTINCT FROM (%s::date,%s::date,%s::date)""",
                (data.request_id, data.user_id, data.service, user.admin_id, *dates),
            )
            if not bill:
                raise HTTPException(
                    409, "Номер операции уже использован для другого начисления"
                )
        return await fetch_bill(conn, bill["id"])


@router.put("/bills/{bill_id}")
async def update(bill_id: BillId, data: Revision, request: Request, user: Identity):
    dates = data.values(today(request))
    async with request.app.state.pool.connection() as conn:
        current = await lock_bill(conn, bill_id)
        if current["order_state"] == "cancelled":
            raise HTTPException(409, "Заказ отменён. Обновите список.")
        if data.version != current["version"]:
            raise HTTPException(
                409, "Запись уже изменена. Обновите список и откройте её заново."
            )
        if (current["installment"] or {}).get("decision") in ("pending", "approved"):
            raise HTTPException(
                409, "При рассрочке записывайте платежи через поступления."
            )
        if current["cycle_on"] and data.paid_on != current["paid_on"]:
            raise HTTPException(
                409, "Запишите сумму поступления вместо отметки без суммы."
            )
        if current["balance"]["payments"] and data.paid_on != current["paid_on"]:
            raise HTTPException(409, "Дату оплаты определяют поступления и возвраты.")
        if dates == tuple(current[k] for k in ("due_on", "promised_on", "paid_on")):
            return current
        await append(conn, bill_id, data.version + 1, user.admin_id, dates)
        return await fetch_bill(conn, bill_id)


@router.post("/bills/{bill_id}/{action}")
async def visibility(
    bill_id: BillId,
    action: Literal["delete", "restore"],
    data: VisibilityChange,
    request: Request,
    user: Identity,
):
    async with request.app.state.pool.connection() as conn:
        bill = await lock_bill(conn, bill_id, allow_deleted=True)
        if bill["version"] != data.version or bill["deleted"] != (action == "restore"):
            raise HTTPException(409, "Начисление уже изменено. Обновите список.")
        # A Telegram fulfilment changes order_state without changing bill.version.
        if (
            "order_state" in data.model_fields_set
            and data.order_state != bill["order_state"]
        ):
            raise HTTPException(409, "Статус заказа изменился. Обновите список.")
        if (
            action == "delete"
            and bill["order_state"] == "fulfilled"
            and not (data.confirm_fulfilled and data.order_state == "fulfilled")
        ):
            raise HTTPException(
                409,
                "Заказ уже выдан. Обновите страницу и подтвердите повторную покупку.",
            )
        try:
            await append(
                conn,
                bill_id,
                data.version + 1,
                user.admin_id,
                (bill["due_on"], bill["promised_on"], bill["paid_on"]),
                visibility_action=action,
            )
        except UniqueViolation as exc:
            if exc.diag.constraint_name not in {
                "one_request",
                "customer_subscription_active",
            }:
                raise
            raise HTTPException(
                409,
                "Восстановление невозможно. У клиента уже есть заказ в работе или действующая подписка на этот сервис.",
            ) from None
        except LockNotAvailable:
            raise HTTPException(
                409, "Клиент или заказ сейчас обновляется. Повторите попытку."
            ) from None
        return await fetch_bill(conn, bill_id)


@router.get("/bills/{bill_id}/history")
async def history(bill_id: BillId, request: Request, user: Identity):
    async with request.app.state.pool.connection() as conn:
        items = await (
            await conn.execute(
                """SELECT v.version,visibility_action,h.extra_days,h.extra_minor,h.delivery,
            CASE WHEN v.shift_staff IS NOT NULL THEN 'Сотрудник · '||coalesce('@'||u.username,u.first_name)
            WHEN v.client_promise THEN 'Клиент · Telegram'
            ELSE coalesce(a.username,'Telegram') END AS actor,
            changed_at,due_on,promised_on,paid_on FROM bill_versions v
            LEFT JOIN shift_history h ON (h.bill_id,h.revision)=(v.bill_id,v.version)
            LEFT JOIN users u ON u.id=v.shift_staff
            LEFT JOIN admins a ON a.id=v.admin_id WHERE v.bill_id=%s ORDER BY v.version DESC""",
                (bill_id,),
            )
        ).fetchall()
    if not items:
        raise HTTPException(404, "Начисление не найдено")
    return {"items": items}
