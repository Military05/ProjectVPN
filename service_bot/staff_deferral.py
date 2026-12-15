"""Grant a payment calendar from an existing, delivered staff card."""

from psycopg import Rollback

import payment_promises
import payment_requests
import payment_views
import people
import staff_reminders
from shop_views import price
from storage import anchor, has_button, row, rows

STALE = "Карточка устарела или платёж изменился. Откройте актуальную карточку."
ALREADY = "Отсрочка уже разрешена. Клиенту доступно «Мои платежи → Выбрать дату»."


async def _scope(db, cfg, e, source):
    if not source or not e.topic or not e.reference:
        return None
    card = await anchor(db, cfg.group, e.topic, e.reference)
    if (
        not card
        or card["id"] != source.get("id")
        or not card["keyboard"]
        or card["staff_reader"] is not None
        or card["group_prompt_for"] is not None
    ):
        return None

    # Older cards receive the deferral button through a Telegram markup edit.
    # Only the original order / conversation controls can identify such cards.
    oid, tid = card["order_id"], card["ticket"]
    if (
        oid
        and not tid
        and (has_button(card, f"contact:{oid}") or has_button(card, "defer"))
    ):
        target = await row(
            db,
            """SELECT client,service FROM orders
               WHERE id=%s AND NOT archived AND state IN ('requested','fulfilled')""",
            oid,
        )
    elif (
        tid
        and not oid
        and (has_button(card, f"respond:{tid}") or has_button(card, f"write:{tid}"))
    ):
        target = await row(
            db,
            "SELECT client,service FROM tickets WHERE id=%s AND closed_at IS NULL FOR SHARE",
            tid,
        )
    else:
        return None
    if not target or cfg.topics.get(target["service"]) != e.topic:
        return None
    return target["client"], target["service"], oid


def _choice(bill):
    kind = "Подписка" if bill["order_id"] else "Начисление"
    due = bill["due_on"]
    deadline = f"до {due:%d.%m.%Y}" if due else "без срока"
    amount = price(bill["remaining_minor"], bill["currency"])
    return f"{kind} · {deadline} · {amount}"


async def allow(db, cfg, e, source) -> tuple[str, list[tuple[str, str]] | None]:
    if e.private or e.anonymous_group or e.uid not in cfg.agents or e.chat != cfg.group:
        return "Нет доступа", None
    scope = await _scope(db, cfg, e, source)
    if not scope:
        return STALE, None
    customer, service, order = scope
    bills = await rows(
        db,
        """SELECT * FROM customer_payments(%s::bigint,NULL,%s::bigint)
           WHERE service=%s ORDER BY due_on NULLS LAST,id DESC LIMIT 91""",
        customer,
        order,
        service,
    )
    if e.action == "defer":
        if not bills:
            name = await people.label(db, customer)
            text = (
                f"Нет неоплаченного начисления за {cfg.names[service]}. "
                "Создайте его в админке → Платежи → Новое начисление."
            )
            return (f"{name} · {text}" if len(text) + len(name) <= 197 else text), None
        if len(bills) > 90:
            return "Слишком много начислений. Уточните платёж в админке.", None
        if len(bills) > 1:
            return "Выберите начисление для отсрочки.", [
                (_choice(b), f"defer:{b['id']}:{b['version']}") for b in bills
            ]
        target = bills[0]
    else:
        # Match the entire callback against this card's own current candidates.
        target = next(
            (b for b in bills if e.action == f"defer:{b['id']}:{b['version']}"), None
        )
        if target is None:
            return STALE, None

    # As in the customer-request flow, lock against payments, edits and archival,
    # then fetch the current version again before recording the decision.
    bill = await payment_requests.current(db, customer, target["id"], target["version"])
    if not bill or bill["service"] != service or bill["order_id"] != target["order_id"]:
        return STALE, None
    if bill.get("installment") in ("pending", "approved"):
        return "По этому счёту уже оформлена или запрошена рассрочка.", None
    if bill["decision"] == "approved":
        return ALREADY, None
    day = payment_promises.today(cfg)
    if payment_views.first_day(bill, day) is None:
        return "Для этого срока выбрать более позднюю дату нельзя.", None

    # The outbox row and decision commit together. Even a concurrent grant must
    # not leave an extra calendar queued when its conditional update loses.
    async with db.transaction() as savepoint:
        calendar = await payment_requests.send_calendar(db, cfg, bill, day)
        changed = await db.execute(
            """INSERT INTO payment_requests
                   (bill_id,revision,origin,calendar_entry,decision,decided_by,decided_at)
               VALUES (%s,%s,%s,%s,'approved',%s,clock_timestamp())
               ON CONFLICT (bill_id,revision) DO UPDATE SET
                   decision='approved', decided_by=EXCLUDED.decided_by,
                   decided_at=EXCLUDED.decided_at, origin=EXCLUDED.origin,
                   calendar_entry=EXCLUDED.calendar_entry
               WHERE payment_requests.decision IN ('pending','denied')
               RETURNING preview""",
            (bill["id"], bill["version"], source["id"], calendar, e.uid),
        )
        if not changed.rowcount:
            raise Rollback(savepoint)
        decision = await changed.fetchone()
        if decision["preview"]:
            await db.execute(
                "INSERT INTO staff_cleanup(entry) VALUES (%s) ON CONFLICT DO NOTHING",
                (decision["preview"],),
            )
        if source["ticket"]:
            await staff_reminders.set_waiting(db, source["ticket"], True)
        return "Отсрочка разрешена. Клиент получит календарь в личном чате.", None
    return ALREADY, None
