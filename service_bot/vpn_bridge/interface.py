"""Reuse Soter's original Telegram screens in Family's managed private window."""

import re
import sys
from html import escape
from importlib.util import find_spec
from pathlib import Path
from urllib.parse import urlsplit

# The Linux Family bundle contains only the pure view package. Local checkouts
# use its original files from src without starting or importing a Telegram poller.
if find_spec("shop_bot") is None:
    source = Path(__file__).resolve().parents[2] / "src"
    if (source / "shop_bot" / "__init__.py").is_file():
        sys.path.insert(0, str(source))

from shop_bot.apps.bot import account_views, keyboards, notification_views, payment_views
from shop_bot.schemas.bot import (
    BotDashboardResponse,
    BotOrderHistory,
    BotOrderStatus,
    BotPeriodHistory,
    NotificationSettings,
    TariffResponse,
)

from . import views

_ACTIONS = {
    "ui2:b:h": "ui2:h",
    "ui2:help": "support:vpn",
    "ui2:i": "ui2:guide",
}


def action_for(button):
    action = button.callback_data
    if action:
        if match := re.fullmatch(r"ui2:o:([1-9][0-9]{0,18}):[A-Za-z0-9_-]{10}", action):
            return "ui2:o:" + match[1]
        if match := re.fullmatch(r"ui2:dc:([1-9][0-9]{0,18}):ask", action):
            return f"ui2:dc:{match[1]}:confirm"
        return _ACTIONS.get(action, action)
    if button.url:
        # External support buttons in the original UI use Telegram. Use
        # Family's existing support thread with the same client identity.
        url = urlsplit(button.url)
        if url.scheme == "https" and url.netloc == "t.me":
            return "support:vpn"
    return None


def grouped(caption, rows, *, first=(), last=()):
    """Translate a shared keyboard while preserving the original row layout."""
    output = []
    for group in (*first, *rows, *last, (views.HOME,)):
        # Convert nonempty rows to adjacent indices after dropping unsupported
        # external URL buttons. Only callback tokens are stored in the outbox.
        buttons = [item for item in group if item[1]]
        if not buttons:
            continue
        row_index = output[-1][2] + 1 if output else 0
        output.extend((label, action, row_index) for label, action in buttons)
    return caption, output


def native(caption, markup, *, first=(), last=()):
    rows = ([(button.text, action_for(button)) for button in buttons]
            for buttons in markup.inline_keyboard)
    return grouped(caption, rows, first=first, last=last)


def home(dashboard=None, *, free=False):
    model = BotDashboardResponse.model_validate(dashboard or {})
    body, _ = account_views._home_screen(model)
    if free:
        body = (
            "<b>Soter VPN</b>\n\nВаш профиль VPN активен.\n"
            "Откройте «Мой VPN», чтобы получить ключ или QR-код.\n\n"
            "Доступ администратора бесплатный. Продажи пока закрыты."
        )
    buttons = account_views.account_navigation(model)
    return native(body, buttons)


def subscription(dashboard=None, *, free=False):
    if free:
        return grouped(
            "<b>Моя подписка</b>\n\nДля вашего аккаунта включён бесплатный профиль Soter VPN."
            "\nАвтосписаний и оплаченных периодов нет.",
            [[views.CABINET, views.PERIODS], [views.ORDERS, ("Главное меню", "ui2:h")]],
        )
    return native(*account_views.subscription_view(BotDashboardResponse.model_validate(dashboard)))


def my_vpn(dashboard, *, artifacts):
    model = BotDashboardResponse.model_validate(dashboard)
    body, keyboard = account_views._my_vpn_screen(model, show_key=False)
    if not artifacts:
        keyboard = keyboard.model_copy(update={
            "inline_keyboard": [
                [button for button in buttons if button.callback_data != "ui2:qr"]
                for buttons in keyboard.inline_keyboard
            ]
        })
    key = ()
    if artifacts and model.subscription and account_views._profile_ready(model):
        key = ((("Получить ключ", "ui2:key"),),)
    return native(body, keyboard, first=key)


def free_profile(caption):
    _, _, detail = caption.partition("\n")
    return native(
        "<b>Мой VPN · Нидерланды</b>\n" + escape(detail),
        keyboards.my_vpn_ready_keyboard(),
        first=((("Получить ключ", "ui2:key"),),),
    )


def tariffs(plans):
    items = [TariffResponse.model_validate(plan) for plan in plans]
    markup = keyboards.tariffs_keyboard(items)
    return native(account_views._tariffs_text(items), markup)


def history(data, kind):
    if kind == "periods":
        return native(*account_views.period_view(BotPeriodHistory.model_validate(data)))
    return native(*payment_views.history_view(BotOrderHistory.model_validate(data)))


def order(item, *, training):
    order = BotOrderStatus.model_validate(item)
    body, markup = payment_views.order_view(order)
    first = ()
    if order.state in ("pending", "checking", "unavailable"):
        name, code = ("Оплатить · учебно", "standpay") if training else ("Перейти к оплате", "pay")
        first = (((name, f"ui2:{code}:{order.payment_order_id}"),),)
    last = ((("Помощь по заказу", f"ui2:ask:{order.payment_order_id}"),),)
    if any(b.callback_data == last[0][0][1] for row in markup.inline_keyboard for b in row):
        last = ()
    return native(body, markup, first=first, last=last)


def quote(plan, place, uid, token, *, training):
    location = views.title(place["name"])
    body, markup = account_views.payment_preview(
        uid, TariffResponse.model_validate(plan), token, place["server_id"], location,
    )
    if training:
        body += "\n\nУчебный заказ. Деньги не списываются."
    if place["renewal"]:
        body += "\nОстаток оплаченного срока сохранится."
    rows = [
        [(button.text, "ui2:ok:" + token if (button.callback_data or "").startswith("ui2:ok:")
          else action_for(button)) for button in buttons]
        for buttons in markup.inline_keyboard
    ]
    return grouped(body, rows)


def transition_quote(offer, token):
    return native(*account_views.transition_quote(offer, callback=f"ui2:ok:{token}"))


preference_change = notification_views.preference_change


def paused_notifications():
    return grouped(
        "<b>Настройки</b>\n\nУведомления пока выключены. "
        "Проверить состояние заказа можно в разделе «Платежи».",
        [[("Платежи", "ui2:orders")], [("Домой", "ui2:h")]],
    )


def settings(prefs, action):
    return native(*notification_views.notification_view(NotificationSettings.model_validate(prefs), action))
