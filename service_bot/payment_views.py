"""Private payment schedule and date picker. The caller supplies the business date."""

from calendar import Calendar
from datetime import date, timedelta

from shop_views import price

MONTHS = (
    "Январь",
    "Февраль",
    "Март",
    "Апрель",
    "Май",
    "Июнь",
    "Июль",
    "Август",
    "Сентябрь",
    "Октябрь",
    "Ноябрь",
    "Декабрь",
)
WEEKDAYS = ("Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс")
BLANK = ("·", "pblank")
PAYMENTS = ("Мои платежи", "payments")


def countdown(day: date, today: date) -> str:
    delta = (day - today).days
    if delta == 0:
        return "сегодня"
    if delta == 1:
        return "завтра"
    count = abs(delta)
    noun = "дней"
    if count % 100 not in (11, 12, 13, 14):
        if count % 10 == 1:
            noun = "день"
        elif count % 10 in (2, 3, 4):
            noun = "дня"
    if delta < 0:
        return f"просрочено на {count} {noun}"
    verb = "остался" if noun == "день" else "осталось"
    return f"{verb} {count} {noun}"


def _dated(day: date, today: date) -> str:
    return f"{day:%d.%m.%Y} ({countdown(day, today)})"


def summary(bill: dict, today: date) -> str:
    amount = bill["remaining_minor"]
    lines = [
        f"К оплате · {price(amount, bill['currency'])}"
        if amount is not None
        else "Сумму уточнит сотрудник."
    ]
    state = bill.get("installment")
    if state == "approved":
        lines.append("Рассрочка · осталось внести")
        for p in bill["parts"]:
            if p["remaining_minor"]:
                d = date.fromisoformat(p["due_on"])
                lines.append(
                    f"{d:%d.%m.%Y} · {price(p['remaining_minor'], bill['currency'])} · {countdown(d, today)}"
                )
        return "\n".join(lines)
    if state == "pending":
        lines.append("Запрос на рассрочку у сотрудника. Пока действует прежний срок.")
    elif state == "denied":
        lines.append("Рассрочка не одобрена. Можно обратиться в поддержку.")
    due = bill["due_on"]
    lines.append(
        f"Срок оплаты · {_dated(due, today)}" if due else "Срок оплаты пока не указан."
    )
    if promised := bill["promised_on"]:
        lines.append(f"Обещанная дата · {_dated(promised, today)}")
    if bill.get("decision") == "pending":
        lines.append("Запрос на отсрочку у сотрудника. Ответ придёт сюда.")
    elif bill.get("decision") == "denied":
        lines.append(
            "Отсрочка не одобрена. Если остались вопросы, напишите в поддержку."
        )
    return "\n".join(lines)


def _title(name: str, bill: dict) -> str:
    kind = "Подписка" if bill["order_id"] is not None else "Начисление"
    return f"{name} · {kind}"


def _key(bill: dict) -> str:
    return f"{bill['id']}:{bill['version']}"


def first_day(bill, today):
    due = bill["due_on"]
    if due and due >= today:
        return due + timedelta(days=1) if due < date.max else None
    return today


def can_split(bill):
    return (
        not bill.get("installment")
        and (bill["remaining_minor"] or 0) >= 2
        and not bill["promised_on"]
        and bill.get("decision") not in ("pending", "approved")
    )


def options(bill, today, title=""):
    key = _key(bill)
    prefix = f"{title} · " if title else ""
    buttons = []
    if bill.get("installment") == "approved":
        return [(prefix + "Как оплатить", f"payinfo:{key}")]
    if bill["due_on"] and bill["due_on"] >= today:
        buttons.append((prefix + "Оплачу в срок", f"ontime:{key}"))
    else:
        buttons.append((prefix + "Как оплатить", f"payinfo:{key}"))
    if bill.get("installment") == "pending":
        return buttons
    if can_split(bill):
        buttons.append((prefix + "Запросить рассрочку", f"isplit:{key}"))
    if first_day(bill, today) is not None:
        if bill.get("decision") == "approved":
            buttons.append((prefix + "Выбрать дату", f"promise:{key}"))
        elif not bill.get("decision"):
            buttons.append((prefix + "Попросить отсрочку", f"prequest:{key}"))
    return buttons


def payment_info(name, bill, today):
    reminder = ""
    if (
        bill.get("installment") != "approved"
        and bill["due_on"]
        and bill["due_on"] >= today
    ):
        reminder = f"Оплатите до {bill['due_on']:%d.%m.%Y} включительно. "
    return (
        (
            f"{_title(name, bill)}\n{summary(bill, today)}\n\n"
            f"{reminder}За реквизитами обратитесь в поддержку. "
            "Сотрудник отметит оплату после поступления денег."
        ),
        [
            ("Связаться с поддержкой", f"support:{bill['service']}"),
            PAYMENTS,
            ("Разделы", "home"),
        ],
    )


def schedule(names: dict, bills: list[dict], today: date, page: int, more: bool):
    heading = f"Мои платежи · {today:%d.%m.%Y}"
    if more or page:
        heading += f" · стр. {page + 1}"
    lines = [heading]
    buttons = []
    for bill in bills:
        title = _title(names[bill["service"]], bill)
        lines.append(title + "\n" + summary(bill, today))
        buttons.extend(options(bill, today, title if len(bills) > 1 else ""))
        if bill.get("decision") == "denied":
            name = names[bill["service"]]
            buttons.append((f"Поддержка · {name}", f"support:{bill['service']}"))
    if not bills:
        lines.append("Сейчас нет неоплаченных начислений.")
    if page:
        buttons.append(("‹ Назад", f"payments:{page - 1}"))
    if more:
        buttons.append(("Далее ›", f"payments:{page + 1}"))
    if bills:
        buttons.append(("Обновить счётчик", f"payments:{page}"))
    buttons.append(("Разделы", "home"))
    return "\n\n".join(lines), buttons


def _month_key(day: date) -> str:
    return f"{day.year:04d}{day.month:02d}"


def calendar_view(name: str, bill: dict, today: date, month: date):
    first = month.replace(day=1)
    earliest = first_day(bill, today)
    text = (
        f"{_title(name, bill)}\n{summary(bill, today)}\n\n"
        "Отсрочка одобрена. Когда сможете оплатить?\n\n"
        f"{MONTHS[first.month - 1]} {first.year} · Сегодня {today:%d.%m.%Y}"
    )
    return text, calendar_buttons(bill, today, first, earliest)


def calendar_buttons(bill, today, first, earliest):
    key = _key(bill)
    # Delivery groups the weekday headers and complete weeks into seven columns.
    buttons = [(label, "pblank") for label in WEEKDAYS]
    for week in Calendar().monthdayscalendar(first.year, first.month):
        for number in week:
            if (
                not number
                or not earliest
                or (day := first.replace(day=number)) < earliest
            ):
                buttons.append(BLANK)
                continue
            label = f"•{number}" if day == today else str(number)
            buttons.append((label, f"pday:{key}:{_month_key(day)}{number:02d}"))

    previous = BLANK
    following = BLANK
    if earliest and first > earliest.replace(day=1):
        before = first - timedelta(days=1)
        previous = (
            f"‹ {MONTHS[before.month - 1]}",
            f"pmonth:{key}:{_month_key(before)}",
        )
    if first < date.max.replace(day=1):
        after = (first + timedelta(days=31)).replace(day=1)
        following = (
            f"{MONTHS[after.month - 1]} ›",
            f"pmonth:{key}:{_month_key(after)}",
        )
    buttons.extend([previous, following, PAYMENTS])
    return buttons


def confirm(name: str, bill: dict, today: date, chosen: date):
    key = _key(bill)
    month = _month_key(chosen)
    text = (
        f"{_title(name, bill)}\n{summary(bill, today)}\n\n"
        f"Вы планируете оплатить {_dated(chosen, today)}.\n"
        "Срок оплаты не изменится. Для повторного выбора потребуется новое одобрение."
    )
    return text, [
        ("Подтвердить дату", f"psave:{key}:{month}{chosen.day:02d}"),
        ("Выбрать другую дату", f"pmonth:{key}:{month}"),
        PAYMENTS,
        ("Поддержка", f"support:{bill['service']}"),
    ]


def saved(name: str, bill: dict, today: date, chosen: date):
    updated = dict(bill, promised_on=chosen)
    text = (
        f"{_title(name, bill)}\nОбещанная дата сохранена.\n\n"
        f"{summary(updated, today)}\n\nСрок оплаты не изменился."
    )
    return text, [
        PAYMENTS,
        ("Поддержка", f"support:{bill['service']}"),
        ("Разделы", "home"),
    ]
