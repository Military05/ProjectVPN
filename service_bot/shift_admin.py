"""Private Telegram billing menu. Scope is checked again on every click."""

import logging
import re
from datetime import date, timedelta

from psycopg import Error as PostgresError

import cycle_admin
import installments
import payment_shifts
import payment_views
import views
from payment_promises import today
from shop_views import price
from storage import delivered_button, row, rows, screen

BACK = ("‹ К начислениям", "shift:list:0")
STALE = "Начисление изменилось. Откройте /admin заново."
SIZE = 6
logger = logging.getLogger(__name__)


def show_date(value):
    return value.strftime("%d.%m.%Y") if value else "не задан"


async def listing(db, cfg, e, page=0):
    bills = await rows(
        db,
        """SELECT b.*,u.username,u.first_name,s.decision AS installment,s.parts
      FROM shift_open_bills b JOIN users u ON u.id=b.user_id LEFT JOIN installment_status s ON s.bill_id=b.id
      ORDER BY (s.decision='pending') DESC NULLS LAST,(b.promised_on IS NOT NULL) DESC,b.due_on NULLS LAST,b.id
      LIMIT %s OFFSET %s""",
        SIZE + 1,
        page * SIZE,
    )
    if not bills and page:
        return await listing(db, cfg, e)
    text = "Администратор · Платежи и рассрочки\nВыберите неоплаченное начисление."
    buttons = [cycle_admin.START]
    for b in bills[:SIZE]:
        amount = price(b["remaining_minor"], b["currency"])
        day = b["promised_on"] or b["due_on"]
        stamp = day.strftime("%d.%m") if day else "нет даты"
        user = views.person(b)[:20]
        label = f"{user} · {cfg.names[b['service']]} · {amount} · {stamp}"
        if b["installment"] == "pending":
            label = "Рассрочка · " + label
        buttons.append((label, f"shift:bill:{b['id']}:{b['version']}"))
    if not bills:
        text = "Администратор · Платежи и рассрочки\nНет открытых начислений."
    if page:
        buttons.append(("‹ Назад", f"shift:list:{page - 1}"))
    if len(bills) > SIZE:
        buttons.append(("Далее ›", f"shift:list:{page + 1}"))
    buttons.append(("Разделы", "home"))
    return await screen(db, e, text, buttons)


async def handle(db, cfg, e):
    if (
        not e.private
        or e.chat != e.uid
        or e.uid not in cfg.agents
        or e.uid not in cfg.billing_staff
    ):
        return "Нет доступа"
    if e.action and not await delivered_button(db, e):
        return STALE
    try:
        # Isolate a billing failure from polling and roll back the notice and
        # the calculation together if the administrator screen cannot be saved.
        async with db.transaction():
            return await _menu(db, cfg, e)
    except PostgresError as error:
        if db.closed:
            raise
        logger.error("Payment shift unavailable (%s)", error.sqlstate)
        note = "Перенос не выполнен. Откройте /admin и повторите расчёт."
        if e.action:
            return note
        return await screen(db, e, note, [("Разделы", "home")])


async def _menu(db, cfg, e):
    await db.execute("DELETE FROM selection WHERE user_id=%s", (e.uid,))
    command = not e.action and (e.text or "").startswith("/parts")
    if command:
        draft = await row(
            db,
            "SELECT bill_id,version FROM installment_drafts WHERE actor=%s AND expires_at>now()",
            e.uid,
        )
        if not draft:
            return await screen(
                db, e, "Сначала откройте запрос на рассрочку в /admin.", [BACK]
            )
        action = f"shift:parts:{draft['bill_id']}:{draft['version']}"
    elif not e.action:
        return await listing(db, cfg, e)
    else:
        action = e.action
    if page := re.fullmatch(r"shift:list:([0-9]{1,8})", action):
        return await listing(db, cfg, e, int(page[1]))
    match = re.fullmatch(
        r"shift:(bill|month|calc|save|parts|deny|reject|plan):([0-9]{1,19}):([0-9]{1,10})(?::([0-9]{6,8}))?(?::([01]))?(?::([a-f0-9]{11}))?",
        action,
    )
    if not match:
        return STALE
    op, num, rev, digits, mode, proof = match.groups()
    bid, version = int(num), int(rev)
    if bid >= 2**63 or version >= 2**31:
        return STALE
    b = await row(
        db,
        """SELECT b.*,u.username,u.first_name,s.decision AS installment,s.parts,
        EXISTS(SELECT 1 FROM open_cycle_invoices c WHERE c.id=b.id) AS monthly FROM shift_open_bills b
        JOIN users u ON u.id=b.user_id LEFT JOIN installment_status s ON s.bill_id=b.id WHERE b.id=%s AND b.version=%s""",
        bid,
        version,
    )
    if not b or (
        op in ("parts", "deny", "reject", "plan") and b["installment"] != "pending"
    ):
        return await screen(db, e, STALE, [BACK]) if command else STALE
    key = f"{bid}:{version}"
    day = today(cfg)
    head = f"{views.person(b)} · {cfg.names[b['service']]}"
    due, promised = b["due_on"], b["promised_on"]
    info = f"{head}\nСрок · {show_date(due)}\nК оплате · {price(b['remaining_minor'], b['currency'])}"
    if promised:
        info += f"\nОбещал · {show_date(promised)}"
    back = ("‹ К начислению", f"shift:bill:{key}")
    payments = [cycle_admin.invoice_button(b)] if b["monthly"] else []
    if b["installment"] in ("pending", "approved"):
        return await installments.edit(db, cfg, e, b, info, day, op, proof, payments)
    if not due or b["base_minor"] is None or due == date.max:
        return await screen(
            db, e, info + "\n\nПроверьте срок и цену в веб-панели.", [*payments, BACK]
        )
    earliest = max(day, due + timedelta(days=1), promised or day)
    if op == "bill":
        buttons = payments
        if promised and promised >= earliest:
            buttons.append(
                (
                    f"На обещанную дату · {show_date(promised)}",
                    f"shift:calc:{key}:{promised:%Y%m%d}:0",
                )
            )
        buttons.extend([("Выбрать дату", f"shift:month:{key}:{earliest:%Y%m}"), BACK])
        return await screen(
            db,
            e,
            info + "\n\nСначала покажем расчёт. Отправка только после подтверждения.",
            buttons,
        )
    try:
        chosen = date.fromisoformat((digits or "") + ("01" if op == "month" else ""))
    except ValueError:
        return STALE
    if op == "month":
        if chosen < earliest.replace(day=1):
            return STALE
        buttons = payment_views.calendar_buttons(b, day, chosen, earliest)
        converted = []
        for label, action in buttons[:-1]:
            if action.startswith("pday:"):
                action = "shift:calc:" + action[5:] + ":0"
            elif action.startswith("pmonth:"):
                action = "shift:month:" + action[7:]
            converted.append((label, action))
        title = f"{payment_views.MONTHS[chosen.month - 1]} {chosen.year}"
        return await screen(
            db, e, info + f"\n\nНовый срок · {title}", [*converted, back]
        )
    extend = mode == "1"
    try:
        q = await payment_shifts.calculate(
            db,
            bid,
            version,
            chosen,
            extend,
            cfg.billing_timezone.key,
            actor=e.uid if op == "save" else None,
            confirmation=proof,
        )
    except payment_shifts.ShiftError as error:
        return str(error)
    total = price(q["total_minor"], q["currency"])
    if op == "save":
        if b["user_id"] == e.uid:
            # The personal receipt is already queued for this same chat.
            return "Срок перенесён. Расчёт придёт сюда."
        return await screen(
            db,
            e,
            f"{head}\nСрок перенесён на {show_date(chosen)}. К оплате · {total}\nУведомление в очереди отправки.",
            [BACK, ("Разделы", "home")],
        )
    data = f"{key}:{chosen:%Y%m%d}"
    text = info + f"\nНовый срок · {show_date(chosen)} (+{q['days']} дн.)"
    buttons = []
    if extend:
        text += f"\n\nПродление · {q['extra_days']} дн.\nТариф · {price(q['base_minor'], q['currency'])} за {q['period_days']} дн."
        text += f"\nДоплата · {price(q['extra_minor'], q['currency'])}\nДоступ до {show_date(date.fromisoformat(q['expires_on']))}"
        buttons.append(("Только отсрочка", f"shift:calc:{data}:0"))
    else:
        text += "\n\nОтсрочка без доплаты. Срок доступа прежний."
        if b["period_days"]:
            buttons.append(
                (
                    f"Продлить доступ на {q['days']} дн. с доплатой",
                    f"shift:calc:{data}:1",
                )
            )
    text += (
        f"\n\nИтого к оплате · {total}\nПосле подтверждения клиент получит сообщение."
    )
    buttons.extend(
        [
            (
                "Подтвердить и отправить",
                f"shift:save:{data}:{int(extend)}:{q['stamp']}",
            ),
            back,
            BACK,
        ]
    )
    return await screen(db, e, text, buttons)
