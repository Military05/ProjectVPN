"""Resolve only private VPN buttons, after the Family update is committed."""

import re
from dataclasses import dataclass

from storage import menu_source, screen, select

from . import cases, checkout, devices, private, views
from .client import Client, Rejected, Unavailable, enabled


@dataclass(frozen=True)
class Request:
    event: object
    action: str = "ui2:v"


def notice_button(cfg, event):
    return (
        enabled(cfg, event.uid)
        and event.private
        and event.chat == event.uid
        and re.fullmatch(r"ui2:(?:v|t|check:[1-9][0-9]{0,18})", event.action or "")
        and cfg.vpn.notices.get(event.uid) == (event.reference, event.action)
    )


async def start(db, cfg, event):
    if not enabled(cfg, event.uid):
        return "Откройте /menu"
    if not event.edit_of:
        return "Откройте актуальное меню через /menu."
    if event.action.startswith("ui2:send:"):
        return await cases.contact(db, cfg, event.uid, event.action.removeprefix("ui2:send:"))
    if event.action.startswith(("ui2:guide", "ui2:issue", "ui2:topic:")):
        return Request(event, event.action)
    if cfg.vpn.mode == "private":
        if not private.active(cfg, event.uid) or event.action not in {
            "ui2:v",
            "ui2:key",
            "ui2:qr",
        }:
            return "Откройте раздел VPN через /menu."
        return Request(event, event.action)
    match = checkout.INTENT.fullmatch(event.action)
    if match and not await checkout.confirm(db, event.uid, match[2]):
        return "Проверьте уже принятый заказ через /start vpn."
    return Request(event, event.action)


async def read(api, cfg, action, update_id):
    if action in ("ui2:h", "ui2:v", "ui2:sub"):
        return views.account(cfg, *await api.account())
    if action == "ui2:t":
        return await checkout.offer(api)
    if match := re.fullmatch(r"ui2:o:([1-9][0-9]{0,18})", action):
        return await checkout.offer(api, int(match[1]))
    if match := re.fullmatch(r"ui2:loc:([1-9][0-9]{0,18}):([1-9][0-9]{0,18})", action):
        return await checkout.offer(api, int(match[1]), int(match[2]))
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
        return views.detail(
            cfg, await api.post(f"orders/{number}/check", request_id=f"family-{number}-{update_id}")
        )
    match = re.fullmatch(r"ui2:(orders|periods)(?::([1-9][0-9]{0,18}))?", action)
    if match:
        before = int(match[2] or 0)
        if before < 2**63:
            data = await api.get(match[1], **({"before": before} if before else {}))
            return views.history(cfg, data, match[1])
    return "Откройте актуальный раздел VPN.", [views.CABINET, views.HOME]


async def resolve(store, cfg, request):
    event, action = request.event, request.action
    if not enabled(cfg, event.uid):
        return "Откройте /menu"
    try:
        if action.startswith(("ui2:guide", "ui2:issue", "ui2:topic:")):
            content = devices.page(action, cfg.vpn.mode == "private")
            if content is None:
                return "Выберите устройство или тему заново."
        elif cfg.vpn.mode == "private":
            if not private.active(cfg, event.uid):
                return "Нет доступа"
            if action in ("ui2:key", "ui2:qr") and event.edit_of:
                return private.Delivery(event.uid, action.partition(":")[2])
            if action == "ui2:v":
                async with Client(cfg.vpn, event.uid) as api:
                    info = await api.get("family")
                    if info.get("slot") != cfg.vpn.members.index(event.uid) + 1:
                        raise Unavailable()
                    content = private.account(cfg, info)
            else:
                return "Откройте раздел VPN через /menu."
        elif match := checkout.INTENT.fullmatch(action):
            content = await checkout.outcome(store, cfg, event.uid, match[2])
        else:
            async with Client(cfg.vpn, event.uid) as api:
                content = await read(api, cfg, action, event.update_id)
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
            content = await content.save(db, event.uid)
        await select(db, event.uid, "vpn", "menu")
        await screen(db, event, *content, service="vpn")
