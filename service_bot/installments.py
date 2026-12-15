"""Private staff installment editor, invoked only from the billing menu."""

import re
from datetime import date, datetime

from psycopg.types.json import Jsonb

import payment_views
from payment_shifts import stamp
from shop_views import price
from storage import row, screen

BACK = ("‹ К начислениям", "shift:list:0")
STALE = "Счёт или заявка изменились. Откройте /admin заново."
HELP = (
    "Рассрочка · введите от 2 до 12 дат по порядку, каждую с новой строки. "
    "Можно указать суммы. Остаток разделится поровну между датами без суммы. Пример\n\n"
    "/parts 09.01.2027 800\n23.01.2027"
)


def parse(text, total, today):
    lines = text.removeprefix("/parts").strip().splitlines()
    if not 2 <= len(lines) <= 12:
        raise ValueError
    parts = []
    previous = None
    for line in lines:
        match = re.fullmatch(
            r"(\d{2}\.\d{2}\.\d{4})(?:\s+([0-9]{1,8})(?:[,.]([0-9]{1,2}))?)?",
            line.strip(),
        )
        if not match:
            raise ValueError
        day = datetime.strptime(match[1], "%d.%m.%Y").date()
        if day < today or (previous and day <= previous):
            raise ValueError
        previous = day
        amount = None
        if match[2]:
            amount = int(match[2]) * 100 + int((match[3] or "").ljust(2, "0"))
            if not amount:
                raise ValueError
            total -= amount
        parts.append({"day": day.isoformat(), "amount": amount})
    empty = [p for p in parts if p["amount"] is None]
    if total < len(empty) or (not empty and total):
        raise ValueError
    for i, p in enumerate(empty):
        p["amount"] = total // len(empty) + int(i < total % len(empty))
    return parts


async def edit(db, cfg, e, b, info, day, op, proof, payments=()):
    key = f"{b['id']}:{b['version']}"
    back = ("‹ К графику", f"shift:bill:{key}")
    if b["installment"] == "approved":
        return await screen(
            db, e, info + "\n" + payment_views.summary(b, day), [*payments, BACK]
        )
    if op == "bill":
        await db.execute(
            """INSERT INTO installment_drafts(actor,bill_id,version,parts,expires_at)
          VALUES (%s,%s,%s,'[]',now()+interval '15 minutes')
          ON CONFLICT(actor) DO UPDATE SET bill_id=excluded.bill_id,version=excluded.version,
          parts='[]',expires_at=excluded.expires_at""",
            (e.uid, b["id"], b["version"]),
        )
        return await screen(
            db,
            e,
            info + "\n\n" + HELP,
            [*payments, ("Отклонить заявку", f"shift:deny:{key}"), BACK],
        )
    if op == "deny":
        return await screen(
            db,
            e,
            info + "\n\nОтклонить рассрочку и уведомить клиента?",
            [("Подтвердить отказ", f"shift:reject:{key}"), back],
        )
    draft = await row(
        db,
        """SELECT parts FROM installment_drafts WHERE actor=%s AND bill_id=%s
        AND version=%s AND expires_at>now() FOR UPDATE""",
        e.uid,
        b["id"],
        b["version"],
    )
    if not draft:
        return STALE if e.action else await screen(db, e, STALE, [BACK])
    if op == "parts":
        try:
            parts = parse(e.text, b["remaining_minor"], day)
        except ValueError:
            return await screen(
                db, e, info + "\nПроверьте даты и суммы.\n\n" + HELP, [back, BACK]
            )
        await db.execute(
            "UPDATE installment_drafts SET parts=%s WHERE actor=%s",
            (Jsonb(parts), e.uid),
        )
        schedule = "\n".join(
            f"{date.fromisoformat(p['day']):%d.%m.%Y} · {price(p['amount'], b['currency'])}"
            for p in parts
        )
        return await screen(
            db,
            e,
            info + "\n\n" + schedule + "\n\nОтправить график клиенту?",
            [
                ("Утвердить и отправить", f"shift:plan:{key}:1:{stamp(parts)}"),
                back,
                BACK,
            ],
        )
    if op == "plan" and draft["parts"] and stamp(draft["parts"]) == proof:
        parts = draft["parts"]
    elif op == "reject":
        parts = []
    else:
        return STALE
    result = await row(
        db,
        "SELECT decide_installments(%s::bigint,%s::integer,%s::bigint,%s::jsonb,%s::text) AS result",
        b["id"],
        b["version"],
        e.uid,
        Jsonb(parts),
        cfg.billing_timezone.key,
    )
    if result["result"] != "saved":
        return STALE
    await db.execute("DELETE FROM installment_drafts WHERE actor=%s", (e.uid,))
    if b["user_id"] == e.uid:
        return "Решение сохранено."
    return await screen(
        db, e, info + "\n\nРешение сохранено. Уведомление в очереди.", [BACK]
    )
