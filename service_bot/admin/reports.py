"""Cash reports by operation date, plus today's outstanding balances."""

from datetime import date, timedelta
from typing import Annotated, Literal, get_args

from fastapi import APIRouter, HTTPException, Query, Request

from .auth import Identity
from .billing import Limit, Page, Service, one, today

router = APIRouter(prefix="/api/finance")
Period = Literal["day", "week", "month", "custom"]
Currency = Literal["RUB", "EUR", "USD"]
ServiceFilter = Service | Literal[""]
Kind = Literal["", "payment", "refund", "expense"]
DebtStatus = Literal["outstanding", "overdue", "unknown", "unrecorded"]
Day = Annotated[str | None, Query(pattern=r"^[0-9]{4}-[0-9]{2}-[0-9]{2}$")]


def window(period, start, end, day):
    if period == "custom":
        try:
            if not start or not end:
                raise ValueError
            start = date.fromisoformat(start)
            end = date.fromisoformat(end)
        except ValueError:
            raise HTTPException(422, "Укажите начало и конец периода.") from None
        if not date(1900, 1, 1) <= start <= end <= day or (end - start).days >= 366:
            raise HTTPException(422, "Выберите до 366 дней без будущих дат.")
        return start, end
    if start is not None or end is not None:
        raise HTTPException(422, "Даты доступны только для своего периода.")
    if period == "month":
        return day.replace(day=1), day
    if period == "week":
        return day - timedelta(days=6), day
    return day, day


def checked(record):
    # PostgreSQL SUM(bigint) is exact. Do not silently round it in the browser.
    if any(isinstance(v, int) and abs(v) > 2**53 - 1 for v in record.values()):
        raise HTTPException(422, "Слишком большая сумма. Уточните фильтры отчёта.")
    return record


# Both the KPI and its drill-down use the same classification. A cancelled
# order can still carry a historical paid mark that needs a receipt recorded.
BALANCES = """SELECT id AS bill_id, service, client,
        coalesce(plan.next_due,b.due_on) AS due_on, promised_on, paid_on,
        remaining_minor, coalesce(plan.overdue_minor,remaining_minor) AS overdue_minor,
        CASE WHEN paid_on IS NOT NULL AND payments=0 THEN 'unrecorded'
             WHEN order_state IS DISTINCT FROM 'cancelled' AND paid_on IS NULL THEN
                CASE WHEN expected_minor IS NULL THEN 'unknown'
                     WHEN currency=%(currency)s AND remaining_minor>0 THEN 'outstanding'
                END
        END AS status
    FROM finance_balances b LEFT JOIN LATERAL (
        SELECT min(due_on) AS next_due, sum(outstanding) FILTER(WHERE due_on<%(today)s) AS overdue_minor
        FROM installment_balances p WHERE p.bill_id=b.id AND outstanding>0
    ) plan ON true WHERE (%(service)s='' OR service=%(service)s)"""

IN_PERIOD = """currency=%(currency)s AND day BETWEEN %(start)s AND %(end)s
    AND (%(service)s='' OR service=%(service)s)"""

# One statement gives each breakdown and the debt snapshot a common MVCC view.
# GROUPING(service) distinguishes a shared expense from the grand total.
SUMMARY = f"""WITH balances AS ({BALANCES}), debt AS (
    SELECT coalesce(sum(remaining_minor) FILTER (WHERE status='outstanding'),0) AS amount,
        count(*) FILTER (WHERE status='outstanding') AS count,
        coalesce(sum(overdue_minor) FILTER (
            WHERE status='outstanding' AND due_on<%(today)s),0) AS overdue,
        count(*) FILTER (WHERE status='unknown') AS unknown,
        count(*) FILTER (WHERE status='unrecorded') AS unrecorded
    FROM balances
), breakdown AS (
    SELECT service, day, grouping(service) AS all_services,
        coalesce(sum(amount_minor) FILTER (WHERE kind='payment'),0) AS payments,
        coalesce(sum(amount_minor) FILTER (WHERE kind='refund'),0) AS refunds,
        coalesce(sum(amount_minor) FILTER (WHERE kind='expense'),0) AS expenses,
        count(DISTINCT bill_id) FILTER (WHERE kind='payment') AS sales
    FROM finance_history WHERE NOT voided AND {IN_PERIOD}
    GROUP BY GROUPING SETS ((),(service),(day))
)
SELECT (SELECT row_to_json(debt) FROM debt) AS debt,
       (SELECT json_agg(breakdown) FROM breakdown) AS breakdown"""


@router.get("/summary")
async def summary(
    request: Request,
    user: Identity,
    period: Period = "month",
    currency: Currency = "RUB",
    service: ServiceFilter = "",
    start: Day = None,
    end: Day = None,
):
    day = today(request)
    first, last = window(period, start, end, day)
    async with request.app.state.pool.connection() as conn:
        result = await one(
            conn,
            SUMMARY,
            {
                "today": day,
                "start": first,
                "end": last,
                "currency": currency,
                "service": service,
            },
        )

    empty = {"payments": 0, "refunds": 0, "expenses": 0, "profit": 0, "sales": 0}
    services = {
        key: empty for key in get_args(Service) if not service or key == service
    }
    days = {
        (first + timedelta(days=i)).isoformat(): empty
        for i in range((last - first).days + 1)
    }
    for row in result["breakdown"]:
        key = row.pop("service")
        report_day = row.pop("day")
        all_services = row.pop("all_services")
        row["profit"] = row["payments"] - row["refunds"] - row["expenses"]
        checked(row)
        if report_day:
            days[report_day] = row
        elif not all_services:
            services[key] = row
        else:
            totals = row
    return {
        "today": day,
        "start": first,
        "end": last,
        "totals": totals,
        "by_service": [dict(service=k, **values) for k, values in services.items()],
        "daily": [dict(day=d, **values) for d, values in days.items()],
        "debt": checked(result["debt"]),
    }


async def page_of(request, query, order, params, page, limit):
    # Only module constants are interpolated. Aggregate after limiting the page.
    async with request.app.state.pool.connection() as conn:
        result = await one(
            conn,
            f"""WITH matched AS ({query}), visible AS (
                SELECT * FROM matched ORDER BY {order} LIMIT %(limit)s OFFSET %(offset)s
            )
            SELECT (SELECT count(*) FROM matched) AS total,
                coalesce(json_agg(visible ORDER BY {order}),'[]') AS items FROM visible""",
            dict(params, limit=limit, offset=(page - 1) * limit),
        )
    for row in result["items"]:
        checked(row)
    return checked(result)


@router.get("/entries")
async def entries(
    request: Request,
    user: Identity,
    period: Period = "month",
    currency: Currency = "RUB",
    service: ServiceFilter = "",
    start: Day = None,
    end: Day = None,
    kind: Kind = "",
    bill_id: Annotated[int | None, Query(gt=0, le=2**53 - 1)] = None,
    page: Page = 1,
    limit: Limit = 20,
):
    # A bill drawer always shows its lifetime history, including older payments.
    if bill_id is not None:
        predicate = "bill_id=%(bill_id)s"
        params = {"bill_id": bill_id}
    else:
        first, last = window(period, start, end, today(request))
        predicate = IN_PERIOD + " AND (%(kind)s='' OR kind=%(kind)s)"
        params = {
            "start": first,
            "end": last,
            "currency": currency,
            "service": service,
            "kind": kind,
        }
    return await page_of(
        request,
        """SELECT id,kind,day,amount_minor,currency,service,note,actor,bill_id,client,
                  voided,voided_by,voided_at
           FROM finance_history WHERE """
        + predicate,
        "day DESC,id DESC",
        params,
        page,
        limit,
    )


@router.get("/debts")
async def debts(
    request: Request,
    user: Identity,
    currency: Currency = "RUB",
    service: ServiceFilter = "",
    status: DebtStatus = "outstanding",
    page: Page = 1,
    limit: Limit = 20,
):
    return await page_of(
        request,
        f"""SELECT bill_id,service,client,due_on,promised_on,paid_on,
                   CASE WHEN %(overdue)s THEN overdue_minor WHEN status='outstanding' THEN remaining_minor END AS remaining_minor
            FROM ({BALANCES}) balances WHERE status=%(status)s
            AND (NOT %(overdue)s OR due_on<%(today)s)""",
        "due_on ASC NULLS LAST,bill_id DESC",
        {
            "currency": currency,
            "service": service,
            "status": "outstanding" if status == "overdue" else status,
            "overdue": status == "overdue",
            "today": today(request),
        },
        page,
        limit,
    )
