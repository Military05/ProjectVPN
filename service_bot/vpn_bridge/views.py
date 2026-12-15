"""Family menu captions. No profile parameters, links or provider identifiers."""

import re
from datetime import datetime

from shop_views import local_time

HOME = ("‹ В Family", "home")
HELP = ("Поддержка VPN", "support:vpn")
CONNECT = ("Как подключиться", "ui2:guide")
CABINET = ("Мой VPN", "ui2:v")
ORDERS = ("Заказы VPN", "ui2:orders")
PERIODS = ("Периоды", "ui2:periods")
UNKNOWN = "Нет данных"

STATES = {
    "pending": "Ожидает оплаты",
    "checking": "Проверяем оплату",
    "paid": "Оплачен",
    "cancelled": "Отменён",
    "unavailable": "Статус уточняется",
    "disputed": "Нужна сверка",
    "refunded": "Возвращён",
}
ISSUANCE = {
    "scheduled": "Запланировано",
    "preparing": "Готовим доступ",
    "ready": "Доступ готов",
    "ended": "Доступ завершён",
    "paid_waiting": "Ожидаем место",
    "refund_requested": "Возврат запрошен",
    "plan_review": "Требуется решение по тарифу",
}
SYNC = {"confirmed": "Срок подтверждён", "pending": "Сверяем срок", "needs_review": "Нужна сверка"}
PROFILE = {
    "ready": "Доступ готов",
    "preparing": "Готовим доступ",
    "absent": "Нет активного доступа",
}


def title(name):
    if (
        isinstance(name, str)
        and re.fullmatch(r"[\w +·(),.₽—–-]{1,60}", name)
        and not re.search(r"[a-fA-F0-9-]{24,}", name)
    ):
        return name
    return "VPN"


def moment(cfg, value):
    return local_time(cfg, datetime.fromisoformat(value)) if value else UNKNOWN


def money(minor, currency):
    if type(minor) is not int or not re.fullmatch("[A-Z]{3}", currency):
        raise ValueError
    whole, part = divmod(minor, 100)
    number = f"{whole},{part:02}" if part else str(whole)
    return f"{number} {'₽' if currency == 'RUB' else currency}"


def account(cfg, dashboard, orders, periods):
    sub = dashboard.get("subscription") or {}
    info = dashboard.get("account") or {}
    sync = dashboard.get("expiry_sync") or {}
    until = sub.get("access_until") or sub.get("expires_at")
    delivery = ISSUANCE.get(info.get("delivery_status"))
    traffic = info.get("traffic_bytes")
    devices = info.get("devices")
    lines = ["Мой VPN", "", PROFILE.get(info.get("profile_state"), "Нет активного доступа")]
    if sub:
        lines += [f"Тариф · {title(sub['tariff_name'])}", f"До {moment(cfg, until)}"]
    if delivery and delivery not in lines:
        lines.append(delivery)
    if sync:
        lines.append(SYNC.get(sync["status"], UNKNOWN))
    if info.get("switch_at"):
        lines.append(f"Смена тарифа · {moment(cfg, info['switch_at'])}")
    if not sub and orders["orders"]:
        order = orders["orders"][0]
        lines.append(f"Последний заказ №{order['payment_order_id']} · {STATES[order['state']]}")
    lines += [
        "",
        f"Трафик · {traffic if traffic is not None else UNKNOWN}"
        + (" Б" if traffic is not None else ""),
        f"Устройства · {devices if devices is not None else UNKNOWN}",
    ]
    primary = ("Продлить" if sub else "Выбрать тариф", "ui2:t")
    actions = [primary, ORDERS, PERIODS, CONNECT, ("Обновить", "ui2:v"), HELP, HOME]
    return "\n".join(lines), actions


def history(cfg, data, kind):
    is_order = kind == "orders"
    lines = ["Заказы VPN" if is_order else "Периоды VPN"]
    actions = []
    for item in data[kind]:
        number = item["payment_order_id"]
        if is_order:
            actions.append((f"Заказ №{number}", f"ui2:check:{number}"))
            lines.append(
                f"№{number} · {STATES[item['state']]} · {money(item['amount_minor'], item['currency'])}"
            )
            if item.get("issuance"):
                lines.append(ISSUANCE[item["issuance"]])
        else:
            label = (
                "Оплачен"
                if item["is_paid"]
                else "Возвращён"
                if item["reason"] == "refund"
                else "Без оплаты"
            )
            lines.append(
                f"{title(item['tariff_name'])} · {label}\n{moment(cfg, item['starts_at'])} — {moment(cfg, item['expires_at'])}"
            )
    if not data[kind]:
        lines.append("Здесь пока пусто.")
    if data.get("next_before"):
        actions.append(("Ранее", f"ui2:{kind}:{data['next_before']}"))
    return "\n\n".join(lines), [*actions, CABINET, HELP, HOME]


def unavailable(retry="ui2:v"):
    text = (
        "VPN временно недоступен\n\nМожно повторить запрос или обратиться в поддержку. "
        "Остальные разделы Family работают."
    )
    return text, [("Повторить", retry), HELP, HOME]


def detail(cfg, item):
    n = item["payment_order_id"]
    lines = [
        f"Заказ VPN №{n}",
        title(item.get("tariff_name")),
        money(item["amount_minor"], item["currency"]),
        STATES[item["state"]],
    ]
    if item.get("issuance"):
        lines.append(ISSUANCE[item["issuance"]])
    if item.get("starts_at"):
        lines.append("Начало · " + moment(cfg, item["starts_at"]))
    if item["refunded_minor"]:
        lines.append("Возвращено · " + money(item["refunded_minor"], item["currency"]))
    actions = []
    if item["state"] in ("pending", "unavailable", "checking"):
        # The offline transport consumes the payment button. The bot never sees a payment URL.
        actions.append(("Оплатить · учебно", f"ui2:standpay:{n}"))
    if item.get("offer_choice"):
        if not item.get("wait_confirmed"):
            actions.append(("Подожду место", f"ui2:dc:{n}:wait"))
        actions.append(("Запросить возврат", f"ui2:dc:{n}:confirm"))
    actions.extend(
        [
            ("Обновить статус", f"ui2:check:{n}"),
            ("Помощь по заказу", f"ui2:ask:{n}"),
            ORDERS,
            CABINET,
            HOME,
        ]
    )
    return "\n".join(lines), actions
