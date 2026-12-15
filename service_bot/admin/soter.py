"""Soter uses the current Family session. No ProjectVPN credentials reach a browser."""

import asyncio
from pathlib import Path

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse
from vpn_bridge.client import Unavailable

from .auth import Identity, authenticate
from .settings import ROOT
from .vpn import backend, number, private_overview, project_order, totals

router = APIRouter()
# In the server jail these are copied verbatim from ProjectVPN by ops/move/build.py.
UI = Path(__file__).with_name("soter_ui")
if not UI.exists():
    UI = ROOT.parent / "src/shop_bot/apps/api/static/admin"
ASSETS = {"app.js", "family.js", "styles.css"}


def permitted(request, user):
    cfg = request.app.state.settings
    if not cfg.vpn or cfg.vpn.mode != "private":
        raise HTTPException(404, "Раздел отключён")
    if not cfg.may_view_vpn(user.username):
        raise HTTPException(403, "Требуется доступ к VPN")


def page():
    # Keep one original shell and navigation. Never offer the token form on Family.
    index = (UI / "index.html").read_text(encoding="utf-8")
    top, start, tail = index.partition("<!-- standalone-login -->")
    _, end, shell = tail.partition("<!-- /standalone-login -->")
    if not start or not end or '<html lang="ru">' not in top or 'id="app-shell"' not in shell:
        raise HTTPException(503, "Не удалось открыть интерфейс Soter")
    top = top.replace('<html lang="ru">', '<html lang="ru" data-family-session>')
    top = top.replace("VLESS ShopBot Admin", "Soter · ProjectVPN")
    return top + '<p id="login-view" role="status">Открываем Soter…</p>' + shell


@router.get("/admin-ui")
@router.get("/admin-ui/")
async def index(request: Request):
    try:
        user = await authenticate(request)
    except HTTPException as exc:
        if exc.status_code == 401:
            return RedirectResponse("/#soter", status_code=303)
        raise
    permitted(request, user)
    return HTMLResponse(page())


@router.get("/admin-ui/assets/{name}")
async def asset(name: str, request: Request, user: Identity):
    permitted(request, user)
    if name not in ASSETS:
        raise HTTPException(404)
    return FileResponse(UI / "assets" / name)


@router.get("/api/vpn/soter")
async def snapshot(request: Request, user: Identity):
    """Only allowlisted fields for this cohort, never a proxy to /admin/*."""
    permitted(request, user)
    async with backend(request, user) as api:
        network, summary, roster = await private_overview(api)
        flags, capacity, notifications = await asyncio.gather(
            api.get("runtime"), api.get("capacity"), api.get("notifications")
        )
        if (
            flags["closed_beta"] is not True
            or flags["participants"] != network["participants"]
            or flags["deployment_pause"] is not True
            or flags["new_sales_paused"] is not True
            or flags["simulated_payments"] is not False
            or flags["customer_messages_enabled"] is not False
            or flags["notifications_enabled"] is not False
            or notifications["enabled"] is not False
            or network["registered"] > network["participants"]
        ):
            raise Unavailable()
        # The grant loader enforces that slots match the allowlist order.
        buyers = [
            {"slot": slot, "orders": [project_order(item) for item in buyer["orders"]]}
            for slot, buyer in enumerate(roster, 1)
        ]
        return {
            "network": network,
            "buyers": buyers,
            "summary": {
                "enabled": True,
                "as_of": network["as_of"],
                "totals": totals(summary),
                **{
                    name: number(summary[name])
                    for name in (
                        "registered",
                        "participants",
                        "orders",
                        "covered",
                        "with_profile",
                        "upcoming",
                        "renewals",
                        "ended",
                        "unresolved",
                    )
                },
            },
            "capacity": {
                name: sum(number(pool[name]) for pool in capacity["pools"])
                for name in ("free", "held", "waiting")
            },
            "notifications": {
                name: number(notifications["counts"].get(name, 0))
                for name in ("pending", "uncertain")
            },
        }
