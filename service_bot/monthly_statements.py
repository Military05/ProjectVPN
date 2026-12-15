"""One private statement for the ninth, with live payments and page navigation."""

from datetime import date

import payment_views
from cycle_model import advance, period_amounts
from shop_views import price
from storage import rows

# Keep the normal photo window even for a long payment history.
PAGE_UNITS = 980


def units(text):
    return len(text.encode("utf-16-le")) // 2


def rub(amount):
    return price(amount, "₽")


def movement_line(item):
    day = date.fromisoformat(item["day"])
    label, sign = ("Получено", "−") if item["kind"] == "payment" else ("Возврат", "+")
    return f"{label} {day:%d.%m.%Y}   {sign}{rub(item['amount'])}"


def balance_lines(bill):
    remaining = bill["remaining_minor"]
    if not remaining:
        return ["Счёт оплачен полностью. К оплате 0 ₽."]
    if bill["installment"] == "approved":
        lines = [f"Остаток по счёту · {rub(remaining)}", "Рассрочка · осталось внести"]
        for part in bill["parts"]:
            if part["remaining_minor"]:
                day = date.fromisoformat(part["due_on"])
                lines.append(f"{day:%d.%m.%Y}   {rub(part['remaining_minor'])}")
        return lines
    deadline = max(
        (d for d in (bill["due_on"], bill["promised_on"]) if d), default=None
    )
    label = f"К оплате до {deadline:%d.%m.%Y}" if deadline else "К оплате"
    lines = [f"{label} · {rub(remaining)}"]
    if bill["installment"] == "pending":
        lines.append("Запрос на рассрочку рассматривается.")
    elif bill["decision"] == "pending":
        lines.append("Запрос на отсрочку рассматривается.")
    return lines


def breakdown(bill, cycle, name, *, compact=False):
    rate = bill["monthly_minor"]
    start = bill["start_on"]
    joining = cycle == bill["first_due"] and start < cycle
    through = advance(cycle, 1)
    lines = [name]
    if joining:
        months, last, days, length, partial = period_amounts(start, cycle, rate)
        # Reconstruct the explanation, but never substitute a new calculation
        # for the actual price posted on the invoice.
        if months * rate + partial == bill["expected_minor"] - rate:
            if months:
                lines += [
                    f"{start:%d.%m.%Y} — {last:%d.%m.%Y}",
                    f"{months} мес. × {rub(rate)} = {rub(months * rate)}",
                ]
            if days:
                lines += [
                    f"{last:%d.%m.%Y} — {cycle:%d.%m.%Y}",
                    f"{days} дн. из {length} · {rub(rate)} × {days}/{length} = {rub(partial)}",
                ]
        else:
            lines.append(f"До {cycle:%d.%m.%Y} · {rub(bill['expected_minor'] - rate)}")

    if compact:
        paid = sum(m["amount"] for m in bill["movements"] if m["kind"] == "payment")
        refunds = sum(m["amount"] for m in bill["movements"] if m["kind"] == "refund")
        entries = [f"Получено   −{rub(paid)}"]
        if refunds:
            entries.append(f"Возвращено   +{rub(refunds)}")
    else:
        entries = [movement_line(m) for m in bill["movements"]]
    if entries:
        lines.append("")
        lines.extend(entries)
    if joining:
        before = bill["remaining_minor"] - rate
        label = (
            "Аванс на новый месяц"
            if before < 0
            else f"Остаток за период до {cycle:%d.%m.%Y}"
        )
        lines += [f"{label} · {rub(abs(before))}", ""]
    month = f"Месяц с {cycle:%d.%m.%Y} до {through:%d.%m.%Y}   +{rub(rate)}"
    if joining:
        lines.append(month)
    else:
        lines.insert(1, month)
    lines += ["", *balance_lines(bill)]
    return lines


def header(cycle):
    # Also identifies already delivered 9th-of-the-month outbox rows.
    return f"Расчёт на {cycle:%d.%m.%Y}"


def pages_for(names, bills, cycle):
    title = header(cycle)
    blocks = []
    for bill in bills:
        name = names[bill["service"]]
        lines = breakdown(bill, cycle, name)
        if units("\n".join(lines)) <= PAGE_UNITS - 60:
            blocks.append("\n".join(lines))
            continue
        # Put totals first. Keep every dated movement reachable in the same window.
        compact = breakdown(bill, cycle, name, compact=True)
        blocks.append("\n".join(compact))
        for i in range(0, len(bill["movements"]), 16):
            blocks.append(
                "\n".join(
                    [
                        f"{name} · Платежи и возвраты",
                        *(movement_line(m) for m in bill["movements"][i : i + 16]),
                    ]
                )
            )
    pages = []
    for block in blocks:
        if not pages or units(pages[-1] + "\n\n" + block) > PAGE_UNITS:
            pages.append(title + "\n\n" + block)
        else:
            pages[-1] += "\n\n" + block
    return pages


def action(cycle, page=0):
    return f"stmt:{cycle:%Y%m%d}:{page}"


async def load(db, uid, cycle):
    return await rows(
        db, "SELECT * FROM customer_monthly_statements(%s::bigint,%s::date)", uid, cycle
    )


def render(names, bills, cycle, today, page=0):
    pages = pages_for(names, bills, cycle)
    page = min(page, len(pages) - 1)
    text = pages[page]
    buttons = []
    if len(pages) > 1:
        text = text.replace("\n", f" · {page + 1}/{len(pages)}\n", 1)
        if page:
            buttons.append(("‹ Назад", action(cycle, page - 1)))
        if page + 1 < len(pages):
            buttons.append(("Далее ›", action(cycle, page + 1)))
    if len(bills) == 1:
        b = bills[0]
        if (
            b["remaining_minor"]
            and not b["promised_on"]
            and b["installment"] != "approved"
        ):
            buttons.extend(payment_views.options(b, today))
        else:
            buttons.append(("Поддержка", f"support:{b['service']}"))
    buttons.extend([payment_views.PAYMENTS, ("Разделы", "home")])
    return text, buttons
