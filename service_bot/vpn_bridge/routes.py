"""Resolve only private VPN buttons, after the Family update is committed."""
import re
from dataclasses import dataclass

from storage import menu_source, screen, select

from . import views
from .client import Client, Rejected, Unavailable, enabled


@dataclass(frozen=True)
class Request:
    event: object
    action: str = "ui2:v"


async def start(db, cfg, event):
    if not enabled(cfg, event.uid):
        return "Откройте /menu"
    if not event.edit_of:
        return "Откройте актуальное меню через /menu."
    return Request(event, event.action)


async def read(api, cfg, action):
    if action in ("ui2:h", "ui2:v", "ui2:sub"):
        return views.account(cfg, *await api.account())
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
        async with Client(cfg.vpn, event.uid) as api:
            content = await read(api, cfg, action)
    except Rejected:
        content = "Запись недоступна.", [views.CABINET, views.HELP, views.HOME]
    except (Unavailable, KeyError, TypeError, ValueError, AttributeError):
        content = views.unavailable(action)
    async with store.transaction() as db:
        if event.edit_of:
            current = await menu_source(db, event)
            if not current or current["id"] != event.edit_of or current["updating"]:
                return "Меню обновилось. Откройте /menu."
        await select(db, event.uid, "vpn", "menu")
        await screen(db, event, *content, service="vpn")
