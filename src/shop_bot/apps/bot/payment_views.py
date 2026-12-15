from __future__ import annotations

from datetime import UTC, datetime
from html import escape

from aiogram.types import InlineKeyboardMarkup

from shop_bot.apps.bot.keyboards import _callback_button, _format_price, support_button
from shop_bot.schemas.bot import BotOrderHistory, BotOrderStatus

STATES = {
    "pending": "Ожидает оплаты",
    "checking": "Проверяем оплату",
    "paid": "Оплачен",
    "cancelled": "Отменён",
    "unavailable": "Статус временно недоступен",
    "disputed": "Нужна проверка сотрудника",
    "refunded": "Деньги возвращены",
}


def _time(value: datetime) -> str:
    return value.astimezone(UTC).strftime("%d.%m.%Y %H:%M UTC")


def _amount(order: BotOrderStatus) -> str:
    return escape(_format_price(order.amount_minor, order.currency))


def _details(order: BotOrderStatus) -> list[str]:
    parts = []
    if order.tariff_name:
        parts.append(escape(" ".join(order.tariff_name.split())[:80]) +
                     (f" · {order.period_days} дн." if order.period_days else ""))
    if order.refunded_minor:
        refund = escape(_format_price(order.refunded_minor, order.currency))
        if order.refunded_minor <= order.amount_minor and order.state != "disputed":
            net = escape(_format_price(order.amount_minor - order.refunded_minor, order.currency))
            parts.append(f"Возвращено {refund} · Итог {net}")
        else:
            parts.append(f"Возвращено {refund} · Сумма на проверке")
    return parts


def history_view(history: BotOrderHistory) -> tuple[str, InlineKeyboardMarkup]:
    lines = ["<b>История заказов</b>"]
    rows = []
    for order in history.orders:
        reference = f"№{order.payment_order_id}"
        lines.extend(["", f"<b>{reference}</b> · {_amount(order)} · {STATES[order.state]}", _time(order.created_at)])
        lines.extend(_details(order))
        action = "Проверить оплату" if order.state in {"pending", "checking", "unavailable"} else "Подробнее"
        rows.append([_callback_button(f"{action} · {reference}", f"ui2:check:{order.payment_order_id}")])
    if not history.orders:
        lines.extend(["", "У вас пока нет заказов."])
        rows.append([_callback_button("Выбрать тариф", "ui2:t")])
    if history.next_before is not None:
        rows.append([_callback_button("Более ранние заказы", f"ui2:orders:{history.next_before}")])
    rows.append([_callback_button("История периодов", "ui2:periods"), _callback_button("Главное меню", "ui2:h")])
    return "\n".join(lines), InlineKeyboardMarkup(inline_keyboard=rows)


def order_view(order: BotOrderStatus) -> tuple[str, InlineKeyboardMarkup]:
    lines = [f"<b>Оплата заказа №{order.payment_order_id}</b> · {_amount(order)}", "", STATES[order.state]]
    rows = []
    if order.state == "paid":
        if order.plan_revision and order.issuance in {"scheduled", "plan_review"}:
            lines.append(f"Переход на тариф «{escape(order.plan_name or '')}».")
            callback = f"ui2:pc:{order.payment_order_id}:{order.plan_revision}"
            if order.issuance == "scheduled" and order.starts_at:
                lines.append(f"Согласованная дата перехода — {_time(order.starts_at)}.")
            elif order.can_confirm_plan:
                lines.append("Срок или условия выдачи изменились. Переход приостановлен.")
                if order.proposed_at and order.proposed_at > datetime.now(UTC):
                    lines.append(f"Новая дата — {_time(order.proposed_at)}.")
                else:
                    lines.append("Переход начнётся после подтверждения.")
                rows.append([_callback_button("Подтвердить новые условия", callback + ":agree")])
            else:
                lines.append("Переход приостановлен до уточнения условий. Сотрудник получил уведомление.")
            if order.issuance == "scheduled" or order.can_confirm_plan:
                lines.append("Профиль сохранится." if order.plan_reuse else "Понадобится новый профиль.")
            rows.append([_callback_button("Отменить с возвратом", callback + ":ask")])
        elif order.issuance == "scheduled" and order.starts_at:
            lines.append(f"Период начнётся {_time(order.starts_at)}.")
        elif order.issuance == "paid_waiting":
            lines.append("Платёж получен. Ждём свободное место. Срок начнётся, когда профиль будет готов.")
        elif order.issuance == "refund_requested":
            lines.append("Запрос на возврат передан сотруднику. Проверить результат можно в истории заказов.")
        elif order.issuance == "ready":
            lines.append("Доступ выдан. Ключ доступен в разделе «Мой VPN».")
        elif order.issuance == "ended":
            lines.append("Оплаченный период завершён.")
        else:
            lines.append("Готовим доступ. Обновите статус через минуту.")
        if order.offer_choice:
            if order.wait_confirmed:
                lines.append("Сохранили ваше место в очереди. Запросить возврат можно до выдачи.")
            else:
                lines.append("Можно остаться в очереди или остановить выдачу и запросить возврат.")
                rows.append([_callback_button("Продолжить ожидание", f"ui2:dc:{order.payment_order_id}:wait")])
            rows.append([_callback_button("Запросить возврат", f"ui2:dc:{order.payment_order_id}:ask")])
        if order.issuance == "ready":
            rows.append([_callback_button("Мой VPN", "ui2:v")])
    elif order.state == "cancelled":
        lines.append("Отмена подтверждена. Можно оформить новый заказ.")
        rows.append([_callback_button("Создать новый заказ", "ui2:t")])
    elif order.state == "unavailable":
        lines.append("Не удалось подтвердить оплату. Повторите проверку позже. Не платите повторно.")
    elif order.state == "checking":
        lines.append("Запрос уже принят. Обновите статус через минуту.")
    elif order.state == "pending":
        lines.append("Если вы уже оплатили заказ, дождитесь подтверждения.")
    elif order.state == "refunded":
        lines.append("Возврат подтверждён платёжным сервисом.")
    lines.extend(_details(order))
    if order.last_checked_at:
        lines.append(f"Последняя проверка · {_time(order.last_checked_at)}")
    if order.requested_at and (not order.last_checked_at or order.requested_at > order.last_checked_at):
        lines.append(f"Запрос принят · {_time(order.requested_at)}")
    if order.state in {"pending", "checking", "unavailable"} or order.issuance in {"preparing", "paid_waiting", "refund_requested"}:
        rows.append([_callback_button("Обновить статус", f"ui2:check:{order.payment_order_id}")])
    ticket = order.ticket
    if ticket:
        if ticket.status == "none":
            rows.append([_callback_button("Передать номер дежурному", f"ui2:ask:{order.payment_order_id}")])
        else:
            title = {"opened": "Запрос передан дежурному. Ответ появится здесь.",
                     "answered": "Ответ дежурного", "closed": "Обращение закрыто"}[ticket.status]
            lines.extend(["", f"<b>{title}</b>"])
            if ticket.reply:
                lines.append(escape(ticket.reply))
            if ticket.status != "closed" and not rows:
                rows.append([_callback_button("Проверить ответ", f"ui2:check:{order.payment_order_id}")])
    contact = support_button(order.support_username, order.payment_order_id)
    if (order.state in {"disputed", "unavailable", "refunded"} or order.refunded_minor
            or order.issuance in {"preparing", "paid_waiting", "refund_requested", "plan_review"}):
        recipient = f"@{order.support_username}" if contact else "в поддержку"
        lines.extend(["", f"Для проверки напишите {recipient} и укажите заказ №{order.payment_order_id}.",
                      "Ключ VPN и данные карты отправлять не нужно."])
        rows.append([contact or _callback_button("Помощь", "ui2:help")])
    elif contact:
        rows.append([contact])
    rows.append([_callback_button("История заказов", "ui2:orders")])
    rows.append([_callback_button("Главное меню", "ui2:h")])
    return "\n".join(lines), InlineKeyboardMarkup(inline_keyboard=rows)


def retry_view(
    order_id: int | None, *, missing: bool = False, support_username: str | None = None,
) -> tuple[str, InlineKeyboardMarkup]:
    body = "Заказ не найден." if missing else "Сервис временно недоступен. Попробуйте позже."
    rows = []
    if order_id and not missing:
        body = f"Оплата заказа №{order_id}\n\n{body} Не платите повторно."
        rows.append([_callback_button("Проверить оплату", f"ui2:check:{order_id}")])
    # Missing also covers someone else's order. Never confirm or prefill that number.
    contact = support_button(support_username, None if missing else order_id)
    if contact:
        rows.append([contact])
    rows.append([_callback_button("История заказов", "ui2:orders"), _callback_button("Помощь", "ui2:help")])
    return body, InlineKeyboardMarkup(inline_keyboard=rows)
