"""Read-only, authenticated projections for the configured Family cohort."""

import asyncio
import re
from contextlib import asynccontextmanager
from datetime import datetime

from fastapi import APIRouter, HTTPException, Path, Request
from vpn_bridge.client import Client, Rejected, Unavailable
from vpn_bridge.views import ISSUANCE, STATES

from .auth import Identity

router = APIRouter(prefix="/api/vpn")
OFFLINE = "VPN временно недоступен. Остальные разделы Family работают."


def number(value):
    if type(value) is not int or not 0 <= value < 2**63:
        raise Unavailable()
    return value


def currency(value):
    if not isinstance(value, str) or not re.fullmatch("[A-Z]{3}", value):
        raise Unavailable()
    return value


def timestamp(value):
    point = datetime.fromisoformat(value)
    if point.tzinfo is None:
        raise Unavailable()
    return point.isoformat()


def project_order(item):
    return {
        "id": number(item["payment_order_id"]),
        "created": timestamp(item["created_at"]),
        "state": STATES[item["state"]],
        "issuance": ISSUANCE.get(item.get("issuance")),
        "amount_minor": number(item["amount_minor"]),
        "refunded_minor": number(item["refunded_minor"]),
        "currency": currency(item["currency"]),
    }


@asynccontextmanager
async def backend(request, user):
    settings = request.app.state.settings
    if settings.vpn is None:
        raise HTTPException(404, "Раздел отключён")
    if not settings.may_view_vpn(user.username):
        raise HTTPException(403, "Требуется доступ к VPN")
    try:
        async with Client(settings.vpn) as api:
            yield api
    except Rejected as exc:
        if exc.code == "not_found":
            raise HTTPException(404, "Заказ покупателя не найден") from None
        raise HTTPException(503, OFFLINE) from None
    except (Unavailable, ValueError, TypeError, KeyError, AttributeError):
        raise HTTPException(503, OFFLINE) from None


async def links(request):
    async with request.app.state.pool.connection() as conn:
        result = await conn.execute(
            """SELECT DISTINCT ON (client,payment_order_id)
               client,payment_order_id,ticket,desired,synced
               FROM vpn_cases WHERE client=ANY(%s::bigint[])
               ORDER BY client,payment_order_id,ticket DESC""",
            (list(request.app.state.settings.vpn.members),),
        )
        return {
            (r["client"], r["payment_order_id"]): {
                "id": r["ticket"],
                "state": r["desired"],
                "synced": r["desired"] == r["synced"],
            }
            for r in await result.fetchall()
        }


def totals(summary):
    return [
        {
            "currency": currency(t["currency"]),
            **{
                k: number(t[k]) for k in ("paid_minor", "refunded_minor", "payments", "refunds")
            },
        }
        for t in summary["totals"]
    ]


async def private_overview(api):
    """Check grant count and member ordering before assigning anonymous slot numbers."""
    members = api.endpoint.members
    report, summary, roster = await asyncio.gather(
        api.get("family"), api.get("pilot/summary"), api.get("pilot/buyers")
    )
    if (
        report.get("enabled") is not True
        or summary.get("enabled") is not True
        or report["profiles"] != len(members)
        or summary["participants"] != len(members)
        or len(roster) != len(members)
        or [row["telegram_id"] for row in roster] != list(map(str, members))
        or report["online"] is not None
        and type(report["online"]) is not bool
    ):
        raise Unavailable()
    network = {
        "mode": "private",
        "as_of": timestamp(summary["as_of"]),
        "paused": True,
        "participants": len(members),
        "registered": number(summary["registered"]),
        "profiles": number(report["profiles"]),
        "online": report["online"],
        **{
            k: number(report[k]) if report[k] is not None else None
            for k in ("sent", "received", "updated")
        },
    }
    return network, summary, roster


@router.get("")
async def overview(request: Request, user: Identity):
    async with backend(request, user) as api:
        members = api.endpoint.members
        if api.endpoint.mode == "private":
            network, _, _ = await private_overview(api)
            return network
        summary, roster, queue, capacity, notifications = await asyncio.gather(
            api.get("pilot/summary"),
            api.get("pilot/buyers"),
            api.get("pilot/requests"),
            api.get("capacity"),
            api.get("notifications"),
        )
        if (
            summary["enabled"] is not True
            or summary["participants"] != len(members)
            or len(roster) != len(members)
            or {r["telegram_id"] for r in roster} != set(map(str, members))
        ):
            raise Unavailable()
        cases = await links(request)
        active = {number(row["order_id"]) for row in queue}
        buyers = []
        for record in roster:
            uid = int(record["telegram_id"])
            orders = []
            for item in record["orders"]:
                order = project_order(item)
                order["ticket"] = cases.get((uid, order["id"]))
                order["waiting"] = order["id"] in active
                orders.append(order)
            buyers.append({"id": members.index(uid) + 1, "orders": orders})
        return {
            "mode": api.endpoint.mode,
            "as_of": timestamp(summary["as_of"]),
            "buyers": sorted(buyers, key=lambda x: x["id"]),
            "totals": totals(summary),
            **{
                k: number(summary[k])
                for k in (
                    "participants",
                    "registered",
                    "orders",
                    "covered",
                    "with_profile",
                    "upcoming",
                    "renewals",
                    "unresolved",
                )
            },
            "cases": len({case["id"] for case in cases.values() if case["state"] != "closed"}),
            "paused": capacity["sales_paused"] is True,
            "free": sum(number(p["free"]) for p in capacity["pools"]),
            "held": sum(number(p["held"]) for p in capacity["pools"]),
            "notifications": {
                k: number(notifications["counts"].get(k, 0)) for k in ("pending", "uncertain")
            },
        }


@router.get("/buyers/{buyer}/orders/{order_id}")
async def detail(
    request: Request,
    user: Identity,
    buyer: int = Path(ge=1),
    order_id: int = Path(gt=0, lt=2**63),
):
    async with backend(request, user) as api:
        if api.endpoint.mode == "private" or buyer > len(api.endpoint.members):
            raise HTTPException(404, "Покупатель не найден")
        uid = api.endpoint.members[buyer - 1]
        # ProjectVPN verifies contact -> internal owner -> order in its own transaction.
        record = await api.get(f"payment-orders/{order_id}", telegram_id=uid)
        if record["payment_order_id"] != order_id:
            raise Unavailable()
        operations = {}
        for op in record["operations"]:
            src = number(op["source_id"])
            current = {
                "source": f"VPN-{src}",
                "kind": {"payment_paid": "Оплата", "refund_succeeded": "Возврат"}[op["kind"]],
                "amount_minor": number(op["amount_minor"]),
                "currency": currency(op["currency"]),
                "created": timestamp(op["created_at"]),
            }
            if operations.setdefault(src, current) != current:
                raise Unavailable()
        return {
            **project_order(record),
            "buyer": buyer,
            "ticket": (await links(request)).get((uid, order_id)),
            "operations": list(operations.values()),
        }
