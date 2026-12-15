"""One private payment summary per customer and local billing day."""

import json
import logging
from datetime import datetime, timedelta

from psycopg import Error as PostgresError

import monthly_statements
import payment_views
from lifecycle import progress, sleep, tick
from shop_views import price
from storage import row, rows

logger = logging.getLogger(__name__)
OFFSETS = (3, 1, 0, -1)
START_HOUR = 10
STOP_HOUR = 20
BATCH_SIZE = 20
DISPLAY_LIMIT = 5


def deadlines(day):
    return [day + timedelta(days=offset) for offset in OFFSETS]


def active_day(cfg):
    now = datetime.now(cfg.billing_timezone)
    if START_HOUR <= now.hour < STOP_HOUR:
        return now.date()
    return None


def statement_cycle(day):
    # The last applicable reminder for a bill due on the ninth is on
    # the tenth. Combine a missed statement with that day's single slot.
    return day.replace(day=9) if day.day in (9, 10) else None


def summary(names, bills, day):
    lines = ["Напоминание об оплате"]
    for bill in bills[:DISPLAY_LIMIT]:
        deadline = bill["deadline"]
        label = "Обещанная дата" if deadline == bill["promised_on"] else "Срок оплаты"
        name = names[bill["service"]]
        amount = bill["remaining_minor"]
        if bill.get("part"):
            label = f"Рассрочка · часть {bill['part']}"
            amount = bill["portion"]
        title = (
            name if amount is None else f"{name} · {price(amount, bill['currency'])}"
        )
        when = payment_views.countdown(deadline, day)
        lines.append(f"{title}\n{label} · {deadline:%d.%m.%Y} ({when})")
    if len(bills) > DISPLAY_LIMIT:
        lines.append("Остальные начисления — в «Моих платежах».")
    lines.append("Если вы уже оплатили, дождитесь подтверждения сотрудника.")
    buttons = []
    if len(bills) == 1:
        bill = bills[0]
        if not bill.get("part") and bill["promised_on"] != bill["deadline"]:
            buttons.extend(payment_views.options(bill, day))
        else:
            buttons.append(("Связаться с поддержкой", f"support:{bill['service']}"))
    buttons.extend([payment_views.PAYMENTS, ("Разделы", "home")])
    return "\n\n".join(lines), buttons


async def snapshot(db, cfg, uid, day):
    # Re-read through the same customer-scoped API as /payments. In particular,
    # an unapproved deferral request never grants access to the calendar.
    cycle = statement_cycle(day)
    statements = []
    if cycle:
        # A retired private window and an uncertain attempt remain consumed.
        # Never confuse a voluntary view from /payments with an automatic one.
        covered = day != cycle and await row(
            db,
            """SELECT 1 FROM outbox WHERE destination=%s AND reminder_on=%s
               AND failed IS DISTINCT FROM 'ReminderStale'
               AND starts_with(payload,%s)""",
            uid,
            cycle,
            monthly_statements.header(cycle),
        )
        if not covered:
            statements = await monthly_statements.load(db, uid, cycle)
    bills = await rows(
        db,
        """SELECT b.*,r.decision,c.deadline,c.amount_minor AS portion,c.part,s.decision AS installment
           FROM customer_payments(%s::bigint) b
           JOIN collection_dates c ON c.bill_id=b.id
           LEFT JOIN installment_status s ON s.bill_id=b.id
           LEFT JOIN payment_requests r ON (r.bill_id,r.revision)=(b.id,b.version)
           WHERE c.deadline=ANY(%s::date[]) AND b.id<>ALL(%s::bigint[])
             AND (b.remaining_minor IS NULL OR b.remaining_minor>0)
           ORDER BY c.deadline,b.service,b.id,c.part LIMIT %s""",
        uid,
        deadlines(day),
        [entry["id"] for entry in statements],
        DISPLAY_LIMIT + 1,
    )
    if statements:
        text, buttons = monthly_statements.render(cfg.names, statements, cycle, day)
        if bills:
            other, _ = summary(cfg.names, bills, day)
            text += "\n\n" + other.replace("Напоминание об оплате", "Другие платежи", 1)
    elif bills:
        text, buttons = summary(cfg.names, bills, day)
    else:
        return None
    return text, json.dumps(buttons)


async def schedule(store, cfg, day):
    # One slot per person. Even a fully paid or rescheduled subscription
    # gets the monthly breakdown. Ordinary reminders require a private window.
    cycle = statement_cycle(day)
    async with store.transaction() as db:
        # Old, never-attempted or rate-limited rows must not hold up a
        # newer payment or a support reply after an interruption.
        await db.execute(
            """UPDATE outbox SET failed='ReminderStale'
               WHERE reminder_on < %s AND failed IS NULL
                 AND sent_id IS NULL AND retired_sent_id IS NULL""",
            (day,),
        )
        targets = await rows(
            db,
            """WITH recipients AS (
                   SELECT t.user_id FROM payment_reminder_targets t
                   JOIN outbox w ON w.destination=t.user_id AND w.window_started_at IS NOT NULL
                                AND w.sent_id IS NOT NULL
                   WHERE t.deadline=ANY(%s::date[])
                   UNION
                   SELECT m.user_id FROM monthly_statement_targets m
                   WHERE m.cycle_on=%s
                     AND NOT EXISTS (
                        SELECT 1 FROM outbox h WHERE h.destination=m.user_id
                            AND h.reminder_on=m.cycle_on
                            AND h.failed IS DISTINCT FROM 'ReminderStale'
                            AND starts_with(h.payload,%s))
               )
               SELECT t.user_id FROM recipients t JOIN users u ON u.id=t.user_id
               WHERE u.updated_at < now()-interval '5 minutes'
                 AND NOT EXISTS (
                     SELECT 1 FROM outbox o WHERE o.destination=u.id
                       AND o.reminder_on=%s AND o.failed IS DISTINCT FROM 'ReminderStale')
                 AND NOT EXISTS (
                     SELECT 1 FROM outbox p WHERE p.destination=u.id AND p.sent_id IS NULL
                       AND p.failed IS NULL AND p.retired_sent_id IS NULL)
               ORDER BY t.user_id LIMIT %s""",
            deadlines(day),
            cycle,
            monthly_statements.header(cycle) if cycle else None,
            day,
            BATCH_SIZE,
        )
    for target in targets:
        if not tick():
            break
        uid = target["user_id"]
        async with store.transaction() as db:
            view = await snapshot(db, cfg, uid, day)
            if view:
                await db.execute(
                    """INSERT INTO outbox(destination,payload,keyboard,cover,notify_client,reminder_on)
                       VALUES (%s,%s,%s,'home',true,%s)
                       ON CONFLICT (destination,reminder_on) WHERE reminder_on IS NOT NULL
                           AND failed IS DISTINCT FROM 'ReminderStale' DO NOTHING""",
                    (uid, *view, day),
                )
    return len(targets)


async def still_current(db, cfg, item):
    day = item["reminder_on"]
    uid = item["destination"]
    if cfg is None or day != active_day(cfg):
        return False
    idle = await row(
        db,
        """SELECT 1 FROM users WHERE id=%s AND updated_at < now()-interval '5 minutes'
           AND NOT EXISTS (SELECT 1 FROM outbox WHERE destination=%s AND id>%s
               AND cover IS NOT NULL AND failed IS NULL)""",
        uid,
        uid,
        item["id"],
    )
    if not idle:
        return False
    current = await snapshot(db, cfg, uid, day)
    return current == (item["payload"], item["keyboard"])


async def prepare(db, cfg, item):
    """Validate queued data immediately before each Telegram attempt."""
    try:
        # A failed billing lookup must not stop support or the main menu.
        async with db.transaction():
            valid = await still_current(db, cfg, item)
    except PostgresError as error:
        if db.closed:
            raise
        logger.warning("Payment reminder check delayed (%s)", error.sqlstate)
        valid = False
    # Claim before network I/O. If the process dies after Telegram accepts the
    # message, a restart cannot send a second one or block later chat messages.
    await db.execute(
        "UPDATE outbox SET failed=%s WHERE id=%s",
        ("ReminderUnconfirmed" if valid else "ReminderStale", item["id"]),
    )
    return valid


async def worker(store, cfg):
    while tick():
        delay = 60 - datetime.now(cfg.billing_timezone).second
        day = active_day(cfg)
        if day:
            try:
                async with store.transaction() as db:
                    issued = await row(
                        db,
                        "SELECT issue_monthly_bills(%s) AS count",
                        cfg.billing_timezone.key,
                    )
                # Each transaction issues at most forty cycles. Finish
                # catching up before consuming any customer's daily slot.
                if issued["count"]:
                    await sleep(1)
                    continue
            except PostgresError as error:
                if store.db.closed:
                    raise
                logger.warning("Monthly billing delayed (%s)", error.sqlstate)
            else:
                if not tick() or active_day(cfg) != day:
                    continue
                try:
                    if await schedule(store, cfg, day) == BATCH_SIZE:
                        delay = 5
                    if tick():
                        progress("payments_ok")
                except PostgresError as error:
                    if store.db.closed:
                        raise
                    logger.warning("Payment reminders delayed (%s)", error.sqlstate)
        await sleep(delay)
