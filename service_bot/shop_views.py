"""Private storefront text and callback labels. Prices always use integer minor units."""

STATES = {"requested": "В работе", "cancelled": "Отменён", "fulfilled": "Выдан"}
ORDER_ACCEPTED = "Заказ принят"
CHATGPT_PLAN_TEXT = '"ты будешь на аккаунте с такими же классными ребятками!!"'
CHATGPT_ACCEPTED_TEXT = '"Спасибо, возвращайся скорее!!"'
CHATGPT_GREETING = (
    "Как здорово, что ты решил(а) прийти к нам!! "
    "Если есть вопросы, скажи мне и я передам с т а р ш и м в поддержку:3"
)
CLAUDE_INACTIVE = "noop:claude"
VPN_INACTIVE = "noop:vpn"
PREVIEWS = {
    "claude": (
        '"...К несчастью, даже моих знаний здесь мало..."\n(находится в разработке)',
        CLAUDE_INACTIVE,
        "🟠 Разделы",
    ),
    "vpn": ('"...здесь пока пусто..."', VPN_INACTIVE, "Разделы"),
}


def preview(service):
    caption, inactive, home = PREVIEWS[service]
    return (
        caption,
        [
            ("Выбрать тариф ›", inactive),
            ("Поддержка", inactive),
            ("Корзина", "cart"),
            (home, "home"),
        ],
    )


def price(minor, currency):
    if minor is None:
        return "Цена по запросу"
    whole, cents = divmod(minor, 100)
    number = f"{whole:,}".replace(",", " ")
    if cents:
        number += f",{cents:02d}"
    return f"{number} {currency}"


def duration(months):
    suffix = "месяцев"
    if months % 100 not in (11, 12, 13, 14):
        last = months % 10
        if last == 1:
            suffix = "месяц"
        elif last in (2, 3, 4):
            suffix = "месяца"
    return f"{months} {suffix}"


def terms(plan):
    return f"{duration(plan['duration_months'])} · {price(plan['price_minor'], plan['currency'])}"


def label(plan):
    return f"{plan['title']} · {terms(plan)}"


def _catalog_options(name, plans):
    """Keep long titles in the caption, short choices on the buttons."""
    if not plans:
        return f"{name}\nСейчас нет доступных тарифов.", []
    if len(plans) == 1:
        plan = plans[0]
        return f"{name} · {plan['title']}\n{terms(plan)}", ["Выбрать тариф ›"]
    titles = {p["title"] for p in plans}
    periods = {p["duration_months"] for p in plans}
    if len(titles) == 1 and len(periods) == len(plans):
        heading = f"{name} · {plans[0]['title']}"
        if all(plan["price_minor"] is None for plan in plans):
            return f"{heading}\nЦена по запросу. Выберите срок.", [
                duration(plan["duration_months"]) for plan in plans
            ]
        return f"{heading}\nВыберите срок.", [terms(plan) for plan in plans]

    lines = [f"{name} · Тарифы"]
    labels = []
    for index, plan in enumerate(plans, 1):
        lines.append(f"{index}. {label(plan)}")
        title = plan["title"]
        short = title if len(title) <= 21 else title[:20] + "…"
        labels.append(f"{index}. {short} · {plan['duration_months']} мес.")
    return "\n".join(lines), labels


def catalog(name, service, plans, page, more):
    heading, labels = _catalog_options(name, plans)
    buttons = [
        (title, f"plan:{plan['id']}:{plan['version']}")
        for title, plan in zip(labels, plans, strict=True)
    ]
    if page:
        buttons.append(("‹ Назад", f"catalog:{service}:{page - 1}"))
    if more:
        buttons.append(("Далее ›", f"catalog:{service}:{page + 1}"))
    buttons.extend(
        [("Поддержка", f"support:{service}"), ("Корзина", "cart"), ("Разделы", "home")]
    )
    if service == "chatgpt" and page == 0:
        return CHATGPT_GREETING, buttons
    return (
        f"{heading}\n\nЕсть вопрос? Напишите сюда или пришлите фото.\nСкройте пароли и коды.",
        buttons,
    )


def detail(name, plan, replaces):
    text = f"{name} · {plan['title']}\n{terms(plan)}"
    if plan["description"]:
        text += "\n\n" + plan["description"]
    elif plan["price_minor"] is None:
        text += "\n\nЧтобы узнать стоимость, напишите в поддержку."
    if replaces:
        text += f"\n\nВ корзине уже есть {name}. Новый тариф заменит прежний."
    service = plan["service"]
    buttons = [
        (
            "Заменить в корзине" if replaces else "В корзину",
            f"add:{plan['id']}:{plan['version']}",
        ),
        ("Поддержка", f"support:{service}"),
        ("‹ Тарифы", f"menu:{service}"),
        ("Корзина", "cart"),
        ("Разделы", "home"),
    ]
    return (CHATGPT_PLAN_TEXT if service == "chatgpt" else text), buttons


def cart(names, items, confirmation, note):
    lines = ["Корзина"]
    if note:
        lines.append(note)
    if not items:
        lines.append("Здесь пока пусто. Начните с выбора услуги.")
        return "\n\n".join(lines), [
            ("Выбрать услугу", "home"),
            ("Мои заказы", "orders"),
        ]
    totals = {}
    unpriced = []
    buttons = []
    for item in items:
        name = names[item["service"]]
        line = f"{name} · {label(item)}"
        if item["blocked_id"]:
            line += "\nУже оформлено. Уберите эту позицию из корзины."
            buttons.append((f"Открыть заказ · {name}", f"receipt:{item['blocked_id']}"))
        elif not item["available"]:
            line += "\nТариф изменился или недоступен. Выберите его заново."
            buttons.append((f"Выбрать тариф · {name}", f"menu:{item['service']}"))
        elif item["price_minor"] is None:
            unpriced.append(name)
        else:
            currency = item["currency"]
            totals[currency] = totals.get(currency, 0) + item["price_minor"]
        lines.append(line)
        buttons.append((f"Убрать · {name}", f"remove:{item['line_id']}"))
    if confirmation:
        if totals and len(items) > 1:
            heading = "По известным ценам" if unpriced else "Итого"
            lines.append(
                heading
                + " · "
                + " + ".join(price(n, c) for c, n in sorted(totals.items()))
            )
        if unpriced:
            lines.append("Стоимость уточнит сотрудник · " + ", ".join(unpriced))
        multiple = len(items) > 1
        lines.append(
            ("Для каждой услуги оформим отдельный заказ. " if multiple else "")
            + "Деньги не спишутся."
        )
        buttons.insert(
            0,
            ("Подтвердить заявки" if multiple else "Подтвердить заявку", confirmation),
        )
    buttons.extend(
        [
            ("Разделы" if len(items) == len(names) else "Другие услуги", "home"),
            ("Мои заказы", "orders"),
        ]
    )
    return "\n\n".join(lines), buttons


def home(cfg, current):
    if not current:
        return "Добро пожаловать в Family!\nВыберите сервис, чтобы посмотреть тарифы или задать вопрос."
    lines = ["Ваши сервисы"]
    for service in ("chatgpt", "claude", "vpn"):
        if order := current.get(service):
            end = order["expires_at"]
            state = "в работе" if not end else f"до {local_time(cfg, end)}"
            lines.append(f"{cfg.names[service]} · {state}")
    if len(current) < len(cfg.names):
        lines.append("\nМожно подключить другой сервис или задать вопрос.")
    else:
        lines.append("\nВыберите сервис для просмотра заказа или связи с поддержкой.")
    return "\n".join(lines)


def local_time(cfg, moment):
    return moment.astimezone(cfg.billing_timezone).strftime("%d.%m.%Y в %H:%M %Z")


def subscription(cfg, service, expires_at):
    return f"{cfg.names[service]} · Подписка активна\nДействует до {local_time(cfg, expires_at)}."


def current_status(cfg, order):
    if order["state"] == "requested":
        return f"{cfg.names[order['service']]} · Заказ в работе\nСотрудник напишет вам здесь."
    return subscription(cfg, order["service"], order["expires_at"])


def blocked(cfg, order):
    service = order["service"]
    current = current_status(cfg, order)
    if order["state"] == "requested":
        hint = f"Чтобы сменить тариф {cfg.names[service]}, сначала отмените этот заказ."
    else:
        hint = f"Снова заказать {cfg.names[service]} можно после окончания подписки."
    buttons = [
        ("Открыть заказ", f"receipt:{order['id']}"),
        (f"Поддержка {cfg.names[service]}", f"support:{service}"),
        ("Мои платежи", "payments"),
        ("Разделы", "home"),
    ]
    return f"{current}\n\n{hint}", buttons


def status(order):
    if order["expires_at"]:
        return "Активна" if order["blocks_purchase"] else "Завершена"
    return STATES[order["state"]]


def active_orders(cfg, current):
    lines = ["Мои заказы"]
    buttons = []
    for service, order in current.items():
        name = cfg.names[service]
        lines.append(current_status(cfg, order))
        label = "В работе" if order["state"] == "requested" else "Активна"
        buttons.append((f"{name} · {label}", f"receipt:{order['id']}"))
    if not current:
        lines.append("Сейчас нет действующих заказов.")
    buttons.append(("Разделы", "home"))
    return "\n\n".join(lines), buttons


def receipt(cfg, order, schedule=None, payment_buttons=()):
    name = cfg.names[order["service"]]
    lines = [f"{name} · {status(order)}"]
    if order["expires_at"]:
        prefix = "Действует до" if order["blocks_purchase"] else "Подписка закончилась"
        lines.append(f"{prefix} {local_time(cfg, order['expires_at'])}")
    if order["title"]:
        lines.append(label(order))
        if order["description"]:
            lines.append(order["description"])
    if order["created_at"]:
        lines.append(f"Заказ создан {local_time(cfg, order['created_at'])}")
    if order["paid_on"]:
        lines.append(f"Оплата отмечена {order['paid_on']:%d.%m.%Y}")
    elif schedule:
        lines.append(schedule)
    buttons = list(payment_buttons)
    if order["state"] == "requested":
        buttons.append(("Отменить заказ", f"cancel:{order['id']}"))
    buttons.extend(
        [
            ("Поддержка", f"support:{order['service']}"),
            ("Мои заказы", "orders"),
            ("Разделы", "home"),
        ]
    )
    return "\n".join(lines), buttons
