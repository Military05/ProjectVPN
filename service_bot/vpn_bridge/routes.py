"""Resolve only private VPN buttons, after the Family update is committed."""

import re
from dataclasses import dataclass

from storage import menu_source, screen, select

from . import cases, checkout, devices, interface, private, views
from .client import Client, Rejected, Unavailable, endpoint_for
from .client import enabled as enabled


@dataclass(frozen=True)
class Request:
    event: object
    action: str = "ui2:h"


def notice_button(cfg, event):
    endpoint = endpoint_for(cfg, event.uid)
    return (
        endpoint
        and event.private
        and event.chat == event.uid
        and re.fullmatch(r"ui2:(?:v|t|check:[1-9][0-9]{0,18})", event.action or "")
        and endpoint.notices.get(event.uid) == (event.reference, event.action)
    )


async def start(db, cfg, event):
    endpoint = endpoint_for(cfg, event.uid)
    if endpoint is None:
        return "Откройте /menu"
    if not event.edit_of:
        return "Откройте актуальное меню через /menu."
    if event.action.startswith("ui2:send:"):
        return await cases.contact(db, cfg, event.uid, event.action.removeprefix("ui2:send:"))
    if event.action.startswith(("ui2:guide", "ui2:issue", "ui2:topic:")):
        return Request(event, event.action)
    if endpoint.mode == "private":
        if event.action not in {
            "ui2:h", "ui2:v", "ui2:key", "ui2:qr", "ui2:sub", "ui2:t",
            "ui2:settings", "ui2:orders", "ui2:periods",
        }:
            return "Откройте раздел VPN через /menu."
        return Request(event, event.action)
    match = checkout.INTENT.fullmatch(event.action)
    if match and not await checkout.confirm(db, event.uid, match[2]):
        return "Проверьте уже принятый заказ через /start vpn."
    return Request(event, event.action)


async def read(api, action, update_id):
    if action in ("ui2:h", "ui2:v", "ui2:sub"):
        dashboard = await api.dashboard()
        if action == "ui2:h":
            return interface.home(dashboard)
        if action == "ui2:sub":
            return interface.subscription(dashboard)
        return interface.my_vpn(dashboard, artifacts=not api.endpoint.training)
    if action == "ui2:settings":
        return interface.paused_notifications()
    if action.startswith("ui2:msg:"):
        preference = action.removeprefix("ui2:msg:")
        changes = interface.preference_change(preference)
        prefs = await api.post("notifications", **changes) if changes else await api.get("notifications")
        return interface.settings(prefs, preference)
    if action == "ui2:t":
        return await checkout.offer(api)
    if match := re.fullmatch(r"ui2:o:([1-9][0-9]{0,18})", action):
        return await checkout.offer(api, int(match[1]))
    if match := re.fullmatch(r"ui2:loc:([1-9][0-9]{0,18}):([1-9][0-9]{0,18})", action):
        return await checkout.offer(api, int(match[1]), int(match[2]))
    if api.endpoint.mode == "pilot":
        if quote := re.fullmatch(r"ui2:quote:([1-9][0-9]{0,18}):([1-9][0-9]{0,18})", action):
            return await checkout.transition_offer(api, int(quote[1]), int(quote[2]))
        if plan := re.fullmatch(
            r"ui2:pc:([1-9][0-9]{0,18}):([1-9][0-9]{0,18}):(ask|agree|refund)", action
        ):
            return await checkout.plan_choice(api, int(plan[1]), int(plan[2]), plan[3])
    if match := re.fullmatch(r"ui2:dc:([1-9][0-9]{0,18}):(wait|confirm|refund)", action):
        number, choice = int(match[1]), match[2]
        if choice == "confirm":
            return (
                f"Запросить возврат по заказу №{number}?\nВыдача будет остановлена.",
                [
                    ("Да, запросить возврат", f"ui2:dc:{number}:refund"),
                    ("Вернуться к заказу", f"ui2:check:{number}"),
                ],
            )
        await api.post(f"orders/{number}/delivery", choice=choice)
        action = f"ui2:check:{number}"
    if match := re.fullmatch(r"ui2:ask:([1-9][0-9]{0,18})", action):
        number = int(match[1])
        return await cases.Link.verify(api, number, f"family-support-{number}-{update_id}")
    if match := re.fullmatch(r"ui2:check:([1-9][0-9]{0,18})", action):
        number = int(match[1])
        item = await api.post(f"orders/{number}/check", request_id=f"family-{number}-{update_id}")
        return interface.order(item, training=api.endpoint.training)
    match = re.fullmatch(r"ui2:(orders|periods)(?::([1-9][0-9]{0,18}))?", action)
    if match:
        before = int(match[2] or 0)
        if before < 2**63:
            data = await api.get(match[1], **({"before": before} if before else {}))
            return interface.history(data, match[1])
    return "Откройте актуальный раздел VPN.", [views.CABINET, views.HOME]


async def staff_screen(api, cfg, action):
    if action == "ui2:h":
        return interface.home(free=True)
    if action == "ui2:v":
        info = await api.get("family")
        if info.get("slot") != api.endpoint.members.index(api.uid) + 1:
            raise Unavailable()
        caption, _ = private.account(cfg, info)
        return interface.free_profile(caption)
    if action == "ui2:sub":
        return interface.subscription(free=True)
    if action in ("ui2:orders", "ui2:periods"):
        return interface.history({action.removeprefix("ui2:"): []}, action.removeprefix("ui2:"))
    if action == "ui2:settings":
        return interface.paused_notifications()
    return interface.grouped(
        "<b>Тарифы</b>\n\nПродажи пока закрыты.", [[views.CONNECT, ("Главное меню", "ui2:h")]],
    )


async def resolve(store, cfg, request):
    event, action = request.event, request.action
    endpoint = endpoint_for(cfg, event.uid)
    if endpoint is None:
        return "Откройте /menu"
    try:
        if action.startswith(("ui2:guide", "ui2:issue", "ui2:topic:")):
            content = devices.page(action, endpoint.mode == "private", artifacts=not endpoint.training)
            if content is None:
                return "Выберите устройство или тему заново."
        elif not endpoint.training and event.edit_of and action in ("ui2:key", "ui2:qr"):
            return private.Delivery(event.uid, action.removeprefix("ui2:"))
        elif endpoint.mode == "pilot" and event.edit_of and (
            pay := re.fullmatch(r"ui2:pay:([1-9][0-9]{0,18})", action)
        ):
            return private.Delivery(event.uid, "pay", int(pay[1]))
        elif endpoint.mode == "private":
            async with Client(endpoint, event.uid) as api:
                content = await staff_screen(api, cfg, action)
        elif match := checkout.INTENT.fullmatch(action):
            content = await checkout.outcome(store, cfg, event.uid, match[2])
        else:
            async with Client(endpoint, event.uid) as api:
                content = await read(api, action, event.update_id)
    except Rejected as exc:
        content = checkout.rejection(exc.code)
    except (Unavailable, KeyError, TypeError, ValueError, AttributeError, OSError):
        content = views.unavailable(action)
    async with store.transaction() as db:
        if event.edit_of:
            current = await menu_source(db, event)
            if not current or current["id"] != event.edit_of or current["updating"]:
                return "Меню обновилось. Откройте /menu."
        if isinstance(content, cases.Link):
            return await content.attach(db, cfg, event.uid)
        if isinstance(content, checkout.Quote):
            content = await content.save(db, event.uid, training=endpoint.training)
        await select(db, event.uid, "vpn", "menu")
        await screen(db, event, *content, service="vpn")
