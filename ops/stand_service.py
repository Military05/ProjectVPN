"""Child process of the disposable Mac stand. The payment transport only reads fixture files."""
from __future__ import annotations

import json
import os
import re
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlsplit

import httpx

from shop_bot.__main__ import main
from shop_bot.core.config import get_settings
from shop_bot.infrastructure.payments import yookassa


def mock_transport(request: httpx.Request) -> httpx.Response:
    """Emulate an invoice, a verified payment or a full refund. No network fallback."""
    catalog = Path.cwd() / "shop"
    path = request.url.path
    if request.url.host != "api.yookassa.ru":
        return httpx.Response(404)
    if path == "/v3/me":
        return httpx.Response(200, json={"account_id": "stand", "status": "enabled", "test": True})
    if path == "/v3/payments" and request.method == "POST":
        body = json.loads(request.content)
        order = int(body["metadata"]["payment_order_id"])
        invoice = {"id": f"p-{order}", "amount": body["amount"], "metadata": body["metadata"], "test": True,
                   "paid": False, "status": "pending", "confirmation": {"confirmation_url": f"https://shop.invalid/checkout/{order}"}}
        record = catalog / f"invoice-{order}"
        if not record.is_file():
            from vault import atomic
            atomic(record, json.dumps(invoice))
        return httpx.Response(200, json=json.loads(record.read_text()))
    match = re.fullmatch(r"/v3/(payments/p|refunds/r)-([1-9][0-9]*)", path)
    if request.method != "GET" or not match:
        return httpx.Response(404)
    order = int(match[2])
    record = catalog / f"invoice-{order}"
    if not record.is_file():
        return httpx.Response(404)
    invoice = json.loads(record.read_text())
    if match[1] == "refunds/r":
        if not (catalog / f"refund-{order}").is_file():
            return httpx.Response(404)
        return httpx.Response(200, json={"id": f"r-{order}", "payment_id": invoice["id"], "test": True,
                                        "status": "succeeded", "amount": invoice["amount"]})
    if (catalog / f"paid-{order}").is_file():
        invoice.update(status="succeeded", paid=True)
    return httpx.Response(200, json=invoice)


def simulated_client(**options):
    return httpx.AsyncClient(transport=httpx.MockTransport(mock_transport), trust_env=False, **options)


async def local_delivery(_token, chat_id, message, *, allowed=None):
    """Only count local test deliveries. Do not retain message text, addresses or keys."""
    from shop_bot.domain.services.notifications import DeliveryResult

    if not allowed or chat_id not in allowed or "vless://" in message.body:
        raise RuntimeError("stand_destination_rejected")
    with (Path.cwd() / "delivery-sink").open("a") as out:
        out.write("1\n")
    return DeliveryResult("sent", "accepted")


if __name__ == "__main__":
    settings = get_settings()
    folder = Path.cwd()
    local_urls = (settings.xui_base_url, settings.database_url, settings.redis_url, settings.backend_base_url)
    if not (
        settings.app_env == "staging" and settings.host == "127.0.0.1" and settings.closed_beta_enabled
        and settings.yookassa_shop_id == "stand" and settings.payment_default_provider == "yookassa"
        and settings.service_mode in ("worker", "api", "node_agent") and settings.bot_token.startswith("123456:")
        and not settings.capacity_notifications_enabled
        and (not settings.customer_messages_enabled or (
            (folder / "delivery-sink").is_file() and not (folder / "delivery-sink").is_symlink()
        ))
        and settings.yookassa_webhook_allowed_networks == ["127.0.0.1/32"]
        and all(urlsplit(str(url)).hostname == "127.0.0.1" for url in local_urls)
        and folder.name.startswith("projectvpn-stand-") and folder.stat().st_uid == os.getuid()
        and (folder / "shop").is_dir() and (folder / "x-ui.db").is_file()
        and not (folder / ".env").exists()
    ):
        raise SystemExit("Use the disposable stand launcher only")
    if settings.customer_messages_enabled:
        from shop_bot.apps.worker import notify

        notify.deliver_telegram = local_delivery
    yookassa.httpx = SimpleNamespace(AsyncClient=simulated_client, HTTPError=httpx.HTTPError,
                                     HTTPStatusError=httpx.HTTPStatusError)
    main()
