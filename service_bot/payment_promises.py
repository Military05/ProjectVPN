"""Private payment calendar. A selection is only a preview until confirmed."""

import re
from datetime import date, datetime

import monthly_statements
import payment_requests
import payment_views
from storage import delivered_button, row, rows, screen

ACTIONS = {
    "stmt",
    "payments",
    "prequest",
    "isplit",
    "ontime",
    "payinfo",
    "promise",
    "pmonth",
    "pday",
    "psave",
    "pblank",
}
PAGE_SIZE = 1
STALE = "Данные изменились или кнопка устарела. Откройте /payments."
PAST = "Эта дата уже прошла. Выберите другую дату через /payments."
DATE_BUTTON = re.compile(
    r"(isplit|prequest|ontime|payinfo|promise|pmonth|pday|psave):([1-9][0-9]{0,18}):([1-9][0-9]{0,9})(?::([0-9]{6,8}))?"
)


def today(cfg):
    return datetime.now(cfg.billing_timezone).date()


async def show(db, cfg, event, page=0):
    uid = event.uid
    bills = await rows(
        db,
        """SELECT b.*,r.decision,s.decision AS installment,s.parts FROM customer_payments(%s::bigint) b
        LEFT JOIN installment_status s ON s.bill_id=b.id
        LEFT JOIN payment_requests r ON (r.bill_id,r.revision)=(b.id,b.version)
        ORDER BY coalesce(r.decision='approved',false) DESC,
                 due_on NULLS LAST, b.id DESC LIMIT %s OFFSET %s""",
        uid,
        PAGE_SIZE + 1,
        page * PAGE_SIZE,
    )
    if page and not bills:
        return await show(db, cfg, event)
    await db.execute("DELETE FROM selection WHERE user_id=%s", (uid,))
    day = today(cfg)
    text, buttons = payment_views.schedule(
        cfg.names, bills[:PAGE_SIZE], day, page, len(bills) > PAGE_SIZE
    )
    if not page:
        latest = await row(
            db,
            """SELECT max(cycle_on) AS cycle FROM monthly_statement_targets
            WHERE user_id=%s AND cycle_on<=%s""",
            uid,
            day,
        )
        if latest and (cycle := latest["cycle"]):
            buttons.insert(
                -1, (f"Расчёт на {cycle:%d.%m.%Y}", monthly_statements.action(cycle))
            )
    await screen(db, event, text, buttons)


def parse_action(action, day):
    match = DATE_BUTTON.fullmatch(action)
    if not match:
        return None
    kind, raw_id, raw_version, digits = match.groups()
    bill_id, version = int(raw_id), int(raw_version)
    if bill_id >= 2**63 or version >= 2**31:
        return None
    if kind in {"isplit", "prequest", "ontime", "payinfo", "promise"}:
        return None if digits else (kind, bill_id, version, day.replace(day=1))
    if not digits or len(digits) != (6 if kind == "pmonth" else 8):
        return None
    try:
        chosen = date.fromisoformat(digits + "01" if kind == "pmonth" else digits)
    except ValueError:
        return None
    return kind, bill_id, version, chosen


async def handle(db, cfg, event):
    action, uid = event.action, event.uid
    if action == "pblank":
        return
    if action == "payments":
        return await show(db, cfg, event)
    if not await delivered_button(db, event):
        return STALE
    if page := re.fullmatch(r"payments:([0-9]{1,7})", action):
        return await show(db, cfg, event, int(page[1]))

    day = today(cfg)
    if match := re.fullmatch(r"stmt:([0-9]{8}):([0-9]{1,7})", action):
        try:
            cycle = date.fromisoformat(match[1])
        except ValueError:
            return STALE
        if not event.private or event.chat != uid or cycle > day or cycle.day != 9:
            return STALE
        statements = await monthly_statements.load(db, uid, cycle)
        if not statements:
            return STALE
        await db.execute("DELETE FROM selection WHERE user_id=%s", (uid,))
        return await screen(
            db,
            event,
            *monthly_statements.render(
                cfg.names, statements, cycle, day, int(match[2])
            ),
        )
    parsed = parse_action(action, day)
    if not parsed:
        return STALE
    kind, bill_id, version, chosen = parsed
    bill = await payment_requests.current(db, uid, bill_id, version)
    if not bill:
        return STALE
    name = cfg.names[bill["service"]]
    earliest = payment_views.first_day(bill, day)
    if kind in {"ontime", "payinfo"}:
        view = payment_views.payment_info(name, bill, day)
    elif kind == "isplit":
        if not payment_views.can_split(bill):
            return STALE
        await payment_requests.split(db, cfg, bill, day)
        view = (
            (
                f"{name} · Запрос на рассрочку отправлен.\n"
                "Сотрудник рассмотрит заявку. До решения действует прежний срок."
            ),
            [payment_views.PAYMENTS, ("Разделы", "home")],
        )
    elif bill.get("installment") in ("pending", "approved"):
        return STALE
    elif kind == "prequest":
        if bill["decision"] or earliest is None:
            return STALE
        view = await payment_requests.request(db, cfg, bill, day)
    elif bill["decision"] != "approved" or earliest is None:
        return STALE
    elif kind in {"promise", "pmonth"}:
        if kind == "pmonth" and chosen < earliest.replace(day=1):
            return PAST
        view = payment_views.calendar_view(
            name, bill, day, earliest if kind == "promise" else chosen
        )
    elif chosen < earliest:
        return PAST
    elif kind == "pday":
        view = payment_views.confirm(name, bill, day, chosen)
    else:
        status = await row(
            db,
            """SELECT promise_payment(%s::bigint,%s::bigint,%s::integer,
                   %s::date,%s::bigint,%s::text) AS result""",
            uid,
            bill_id,
            version,
            chosen,
            event.reference,
            cfg.billing_timezone.key,
        )
        if status["result"] == "past":
            return PAST
        if status["result"] not in ("saved", "same"):
            return STALE
        view = payment_views.saved(name, bill, day, chosen)

    # A date typed while using the picker must not reach a previous support chat.
    await db.execute("DELETE FROM selection WHERE user_id=%s", (uid,))
    await screen(db, event, *view)
