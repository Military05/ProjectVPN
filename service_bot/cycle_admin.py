"""Private, one-window Telegram editor for monthly billing."""

import logging
import re
from datetime import date, datetime
from uuid import uuid4

from psycopg import Error as PostgresError
from psycopg.types.json import Jsonb

import cycle_model as model
from shop_views import price
from storage import has_button, menu_source, queue, row, rows, screen
from views import person

BACK = ("‹ В админку", "shift:list:0")
START = ("Оплата 9-го", "cycle:open")
STALE = "Данные изменились. Откройте /admin заново."
logger = logging.getLogger(__name__)


def rub(minor):
    return price(minor, "₽")


def date_text(day):
    return date.fromisoformat(day).strftime("%d.%m.%Y")


def amount(text):
    match = re.fullmatch(
        r"([0-9]{1,8})(?:[,.]([0-9]{1,2}))?\s*(?:₽|руб\.?)?", text.strip()
    )
    if not match:
        raise ValueError
    minor = int(match[1]) * 100 + int((match[2] or "").ljust(2, "0"))
    if not minor:
        raise ValueError
    return minor


def parse_line(line):
    raw, value = line.strip().split(maxsplit=1)
    day = datetime.strptime(raw, "%d.%m.%Y").date()
    if day.year < 1900:
        raise ValueError
    return {"day": day.isoformat(), "amount": amount(value)}


def identity(u):
    return f"{person(u)} · ID {u['id']}"


def invoice_button(b):
    return ("Записать платёж", f"cycle:pay:{b['id']}:{b['version']}")


def allowed(cfg, e):
    return (
        e.private
        and e.uid == e.chat
        and e.uid in cfg.agents
        and e.uid in cfg.billing_staff
    )


async def clear(db, uid):
    await db.execute("DELETE FROM cycle_drafts WHERE actor=%s", (uid,))


async def show(db, e, draft, text, buttons):
    # A reply is accepted only while THIS private window is still on screen.
    entry = await queue(
        db,
        e.uid,
        text,
        [*buttons, BACK],
        cover="home",
        edit_of=e.edit_of,
        cleanup_id=e.message_id if not e.action else None,
        return_id=True,
    )
    if draft is None:
        await clear(db, e.uid)
        return
    await db.execute(
        """INSERT INTO cycle_drafts(actor,window_id,draft,expires_at)
        VALUES(%s,%s,%s,now()+interval '15 minutes')
        ON CONFLICT(actor) DO UPDATE SET window_id=excluded.window_id,
        draft=excluded.draft,expires_at=excluded.expires_at""",
        (e.uid, entry, Jsonb(draft)),
    )


async def overview(db, cfg, e, page=0):
    bills = await rows(
        db,
        """SELECT b.*,u.first_name,u.username FROM open_cycle_invoices b
        JOIN users u ON u.id=b.user_id ORDER BY b.cycle_on,b.id LIMIT 7 OFFSET %s""",
        page * 6,
    )
    if page and not bills:
        return await overview(db, cfg, e)
    buttons = [("Подключить клиента", "cycle:new")]
    for b in bills[:6]:
        label = f"{person(b)[:20]} · {cfg.names[b['service']]} · {b['cycle_on']:%d.%m} · {rub(b['remaining_minor'])}"
        buttons.append((label, invoice_button(b)[1]))
    if page:
        buttons.append(("‹ Назад", f"cycle:list:{page - 1}"))
    if len(bills) > 6:
        buttons.append(("Далее ›", f"cycle:list:{page + 1}"))
    note = (
        "Выберите счёт, чтобы записать платёж."
        if bills
        else "Пока нет неоплаченных счетов на 9-е."
    )
    await show(db, e, None, "Оплата 9-го\n" + note, buttons)


async def search(db, e, query=""):
    q = query.strip().removeprefix("@").lower()
    users = await rows(
        db,
        """SELECT id,username,first_name FROM users
        WHERE %s='' OR id::text=%s OR strpos(lower(username),%s)>0
          OR strpos(lower(translate(concat_ws(' ',first_name,last_name),
              'АБВГДЕЁЖЗИЙКЛМНОПРСТУФХЦЧШЩЪЫЬЭЮЯ','абвгдеёжзийклмнопрстуфхцчшщъыьэюя')),%s)>0
        ORDER BY (id::text=%s) DESC,(lower(username)=%s) DESC NULLS LAST,updated_at DESC,id LIMIT 7""",
        q,
        q,
        q,
        q,
        q,
        q,
    )
    text = "Подключить клиента\nВыберите профиль или пришлите @username, имя или Telegram ID."
    if not users:
        text += "\n\nНикого не нашёл. Клиенту нужно хотя бы раз открыть бота."
    elif len(users) > 6 and q:
        text += "\n\nПоказаны первые 6. Уточните поиск, если клиента нет в списке."
    await show(
        db,
        e,
        {"step": "search"},
        text,
        [(identity(u), f"cycle:user:{u['id']}") for u in users[:6]],
    )


def head(d):
    return f"{d['client']}\n{d['title']}"


async def terms(db, e, d, note=""):
    d["step"] = "terms"
    await show(
        db,
        e,
        d,
        head(d)
        + "\n\n"
        + note
        + "Введите дату начала доступа и цену в рублях за месяц.\nНапример\n29.10.2026 1000",
        [("‹ Сменить сервис", f"cycle:user:{d['customer']}")],
    )


def history(d, page):
    receipts = d["payments"]
    end = len(receipts) - 8 * page
    begin = max(0, end - 8)
    lines = [f"{date_text(p['day'])} · {rub(p['amount'])}" for p in receipts[begin:end]]
    if len(receipts) > 8:
        lines.insert(0, f"Платежи {begin + 1}–{end} из {len(receipts)}")
    return "\n".join(lines)


async def receipts(db, e, d, note="", page=0):
    d["step"] = "receipts"
    text = f"{head(d)} · с {date_text(d['start_on'])} · {rub(d['monthly_minor'])}/мес.\n\n{note}"
    buttons = []
    if d["payments"]:
        text += (
            history(d, page)
            + f"\nВсего внесено · {rub(sum(p['amount'] for p in d['payments']))}\n\n"
        )
        if len(d["payments"]) > (page + 1) * 8:
            buttons.append(("‹ Предыдущие платежи", f"cycle:history:{page + 1}"))
        if page:
            buttons.append(("Следующие платежи ›", f"cycle:history:{page - 1}"))
        buttons.append(("Рассчитать", "cycle:preview"))
        buttons.append(("Убрать последний платёж", "cycle:undo"))
    else:
        buttons.append(("Поступлений не было · рассчитать", "cycle:preview"))
    text += "Пришлите дату и сумму каждого поступления, включая первое. Можно сразу несколько строк.\n29.10.2026 1000\n23.11.2026 666"
    buttons.append(("Исправить дату и цену", "cycle:terms"))
    await show(db, e, d, text, buttons)


async def enrollment(db, cfg, e, d, today, commit):
    data = model.Enrollment.model_validate(
        {k: d[k] for k in model.Enrollment.model_fields}
    )
    try:
        q = model.calculate(data, today)
    except ValueError as exc:
        if data.first_due != model.upcoming(today):
            d["first_due"] = model.upcoming(today).isoformat()
        return await receipts(db, e, d, str(exc) + "\n\n")
    if commit:
        if d["step"] != "confirm" or q["remaining"] != d["approved_total"]:
            return STALE
        status = (
            await row(
                db,
                """SELECT enroll_from_bot(%s::bigint,%s::uuid,%s::bigint,%s::text,
            %s::date,%s::date,%s::bigint,%s::bigint,%s::jsonb,%s::text) AS result""",
                e.uid,
                data.request_id,
                data.customer,
                data.service,
                data.start_on,
                data.first_due,
                data.monthly_minor,
                q["total"],
                Jsonb(d["payments"]),
                cfg.billing_timezone.key,
            )
        )["result"]
    else:
        status = await model.availability(db, data)
    if status != "ok":
        return await receipts(db, e, d, model.ERRORS[status] + "\n\n")
    due = f"{data.first_due:%d.%m.%Y}"
    total = f"К оплате на {due} · {rub(q['remaining'])}"
    if commit:
        return await finished(db, e, d, "График подключён.\n" + total)
    before = "Аванс" if q["before"] < 0 else "Долг до перехода"
    text = (
        f"{head(d)} · с {date_text(d['start_on'])}\n\n"
        f"Полных месяцев · {q['months']} × {rub(data.monthly_minor)}\n"
        f"Дней · {q['days']} из {q['length']} · {rub(q['partial'])}\n"
        f"Платежей · {len(data.payments)} на {rub(q['paid'])}\n"
        f"{before} · {rub(abs(q['before']))}\n"
        f"Месяц с {due} до {q['through']:%d.%m.%Y} · {rub(data.monthly_minor)}\n\n"
        f"{total}\nДальше каждый месяц 9-го · {rub(data.monthly_minor)}."
    )
    d.update(
        step="confirm",
        approved_total=q["remaining"],
        total=q["total"],
        request_id=str(uuid4()),
    )
    await show(
        db,
        e,
        d,
        text,
        [
            ("Подключить и отправить", f"cycle:save:{d['request_id']}"),
            ("‹ Проверить платежи", "cycle:edit"),
        ],
    )


async def finished(db, e, d, note):
    await clear(db, e.uid)
    if e.uid == d["customer"]:
        # The receipt is already queued for this same private window.
        return "Сохранено. Расчёт придёт сюда."
    await show(
        db,
        e,
        None,
        head(d) + "\n\n" + note + "\nУведомление клиенту в очереди.",
        [START],
    )


async def pay_prompt(db, e, d, note=""):
    d["step"] = "payment"
    text = (
        f"{head(d)} · счёт на {d['cycle']}\nОсталось · {rub(d['remaining'])}\n\n" + note
    )
    text += "Введите дату и сумму поступления.\nНапример\n23.11.2026 666"
    if d["last"]:
        text += f"\nДата не раньше {date_text(d['last'])}."
    await show(db, e, d, text, [("Весь остаток сегодня", "cycle:full"), START])


async def pay_preview(db, e, d, p, today):
    if (
        p["day"] > today.isoformat()
        or (d["last"] and p["day"] < d["last"])
        or p["amount"] > d["remaining"]
    ):
        return await pay_prompt(
            db, e, d, "Проверьте дату и сумму. Платёж не должен превышать остаток.\n\n"
        )
    d.update(step="pay_confirm", payment=p, request_id=str(uuid4()))
    text = (
        f"{head(d)} · счёт на {d['cycle']}\n\n"
        f"Получено {date_text(p['day'])} · {rub(p['amount'])}\n"
        f"Останется · {rub(d['remaining'] - p['amount'])}\n\nКлиент получит уведомление в Telegram."
    )
    await show(
        db,
        e,
        d,
        text,
        [
            ("Записать и уведомить", f"cycle:record:{d['request_id']}"),
            ("‹ Исправить", "cycle:change"),
        ],
    )


async def record(db, cfg, e, d):
    p = d["payment"]
    result = await row(
        db,
        """SELECT pay_cycle_from_bot(%s::bigint,%s::uuid,%s::bigint,
           %s::integer,%s::date,%s::bigint,%s::text) AS result""",
        e.uid,
        d["request_id"],
        d["bill"],
        d["version"],
        date.fromisoformat(p["day"]),
        p["amount"],
        cfg.billing_timezone.key,
    )
    if result["result"] != "ok":
        return await show(db, e, None, model.ERRORS[result["result"]], [START])
    return await finished(
        db,
        e,
        d,
        f"Записано · {rub(p['amount'])}\nОстаток · {rub(d['remaining'] - p['amount'])}",
    )


async def typed(db, cfg, e, d, today):
    text = e.text.strip()
    if d["step"] == "search":
        return await search(db, e, text)
    if d["step"] == "terms":
        try:
            p = parse_line(text)
            if p["day"] > model.upcoming(today).isoformat():
                raise ValueError
        except ValueError:
            return await terms(db, e, d, "Проверьте дату и цену.\n\n")
        d.update(
            start_on=p["day"],
            monthly_minor=p["amount"],
            first_due=model.upcoming(today).isoformat(),
        )
        return await receipts(db, e, d)
    if d["step"] == "receipts":
        try:
            added = [parse_line(line) for line in text.splitlines() if line.strip()]
        except ValueError:
            return await receipts(
                db, e, d, "Проверьте формат. Новые строки не добавлены.\n\n"
            )
        payments = d["payments"] + added
        if (
            not added
            or len(payments) > 60
            or any(p["day"] > today.isoformat() for p in added)
        ):
            return await receipts(
                db, e, d, "Укажите до 60 платежей не позже сегодняшнего дня.\n\n"
            )
        if len({(p["day"], p["amount"]) for p in payments}) != len(payments):
            return await receipts(
                db,
                e,
                d,
                "Одинаковые дата и сумма. Проверьте повтор. Новые строки не добавлены.\n\n",
            )
        d["payments"] = payments
        return await receipts(db, e, d)
    if d["step"] == "payment":
        try:
            p = parse_line(text)
        except ValueError:
            return await pay_prompt(db, e, d, "Проверьте формат.\n\n")
        return await pay_preview(db, e, d, p, today)
    if d["step"] == "confirm":
        return await receipts(
            db,
            e,
            d,
            "Сообщение не добавлено. Проверьте платежи перед повторным расчётом.\n\n",
        )
    if d["step"] == "pay_confirm":
        return await pay_prompt(db, e, d, "Запись не подтверждена.\n\n")
    return await show(
        db,
        e,
        d,
        d["client"] + "\nВыберите сервис кнопкой.",
        [(cfg.names[s], "cycle:service:" + s) for s in ("chatgpt", "claude", "vpn")],
    )


async def click(db, cfg, e, d, today):
    op = e.action.removeprefix("cycle:")
    if op == "open":
        return await overview(db, cfg, e)
    if op == "new":
        return await search(db, e)
    if m := re.fullmatch(r"list:([0-9]{1,8})", op):
        return await overview(db, cfg, e, int(m[1]))
    if m := re.fullmatch(r"pay:([0-9]{1,19}):([0-9]{1,10})", op):
        b = await row(
            db,
            """SELECT b.*,u.username,u.first_name
             FROM open_cycle_invoices b JOIN users u ON u.id=b.user_id
             WHERE b.id=%s AND b.version=%s""",
            int(m[1]),
            int(m[2]),
        )
        if not b:
            return STALE
        return await pay_prompt(
            db,
            e,
            {
                "step": "payment",
                "bill": b["id"],
                "version": b["version"],
                "title": cfg.names[b["service"]],
                "client": identity(dict(b, id=b["user_id"])),
                "customer": b["user_id"],
                "cycle": b["cycle_on"].strftime("%d.%m.%Y"),
                "remaining": b["remaining_minor"],
                "last": b["last_on"].isoformat() if b["last_on"] else None,
                "request_id": str(uuid4()),
            },
        )
    if not d:
        return STALE
    if m := re.fullmatch(r"user:([0-9]{1,16})", op):
        u = await row(
            db, "SELECT id,username,first_name FROM users WHERE id=%s", int(m[1])
        )
        if not u or u["id"] >= 2**53:
            return STALE
        return await show(
            db,
            e,
            {"step": "service", "customer": u["id"], "client": identity(u)},
            identity(u) + "\n\nВыберите сервис.",
            [(cfg.names[s], "cycle:service:" + s) for s in ("chatgpt", "claude", "vpn")]
            + [("‹ Выбрать другого", "cycle:new")],
        )
    if op.startswith("service:") and d["step"] == "service":
        service = op.split(":")[1]
        d.update(
            service=service,
            title=cfg.names[service],
            payments=[],
            request_id=str(uuid4()),
        )
        return await terms(db, e, d)
    if op == "terms" and d["step"] == "receipts":
        return await terms(db, e, d)
    if d["step"] == "receipts" and (m := re.fullmatch(r"history:([0-7])", op)):
        return await receipts(db, e, d, page=int(m[1]))
    if op == "undo" and d["step"] == "receipts" and d["payments"]:
        d["payments"].pop()
        return await receipts(db, e, d)
    if op == "edit" and d["step"] == "confirm":
        return await receipts(db, e, d)
    if op == "preview" and d["step"] == "receipts":
        return await enrollment(db, cfg, e, d, today, False)
    if d["step"] == "confirm" and op == f"save:{d['request_id']}":
        return await enrollment(db, cfg, e, d, today, True)
    if op == "full" and d["step"] == "payment":
        return await pay_preview(
            db, e, d, {"day": today.isoformat(), "amount": d["remaining"]}, today
        )
    if op == "change" and d["step"] == "pay_confirm":
        return await pay_prompt(db, e, d)
    if d["step"] == "pay_confirm" and op == f"record:{d['request_id']}":
        return await record(db, cfg, e, d)
    return STALE


async def handle(db, cfg, e):
    if not allowed(cfg, e):
        return "Нет доступа"
    try:
        async with db.transaction():
            source = await menu_source(db, e)
            if not source or source["updating"]:
                return "Меню обновляется…" if e.action else None
            if e.action and (
                source["sent_id"] != e.reference or not has_button(source, e.action)
            ):
                return STALE
            await db.execute("DELETE FROM cycle_drafts WHERE expires_at<=now()")
            active = await row(
                db,
                """SELECT draft FROM cycle_drafts
                WHERE actor=%s AND window_id=%s FOR UPDATE""",
                e.uid,
                source["id"],
            )
            await db.execute("DELETE FROM selection WHERE user_id=%s", (e.uid,))
            today = datetime.now(cfg.billing_timezone).date()
            if e.action:
                return await click(db, cfg, e, active and active["draft"], today)
            if not active:
                return await show(
                    db, e, None, "Черновик истёк. Ничего не записано.", [START]
                )
            return await typed(db, cfg, e, active["draft"], today)
    except PostgresError as error:
        if db.closed:
            raise
        logger.warning("Cycle operation rolled back (%s)", error.sqlstate)
        message = "Не удалось сохранить данные. Откройте /admin и сверьте счёт."
        if e.action:
            return message
        return await screen(db, e, message, [BACK])
