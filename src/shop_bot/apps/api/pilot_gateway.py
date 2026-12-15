"""Opt-in HTTPS service for staging. Only readiness, a return page and the YooKassa webhook."""
from __future__ import annotations

import os
from pathlib import Path
from urllib.parse import urlsplit

from fastapi import Depends, FastAPI, Request
from fastapi.responses import HTMLResponse
from starlette.middleware.trustedhost import TrustedHostMiddleware

from shop_bot.apps.api.deps import get_container
from shop_bot.apps.api.main import lifespan
from shop_bot.apps.api.routes import health, webhooks
from shop_bot.bootstrap.container import ServiceContainer
from shop_bot.core.config import Settings, get_settings
from shop_bot.core.pilot import RETURN_PATH, WEBHOOK_PATH, gateway_issues
from shop_bot.core.shutdown import DrainRequests, DrainServer
from shop_bot.core.telemetry import OperationMiddleware

PAGE = Path(__file__).parent / "static" / "payment" / "return.html"


def create_gateway(settings: Settings, *, origin: str, webhook: str, username: str) -> FastAPI:
    issues = gateway_issues(settings, origin, webhook, username)
    if issues:
        raise ValueError("Invalid pilot profile: " + ", ".join(issues))
    host = urlsplit(origin).hostname
    assert host
    app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None, redirect_slashes=False)
    app.state.settings = settings
    app.add_middleware(OperationMiddleware)
    app.add_middleware(DrainRequests)
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=[host], www_redirect=False)
    app.add_api_route("/health/ready", health.ready, methods=["GET"])
    body = PAGE.read_text(encoding="utf-8").replace("{{username}}", username)

    @app.get(RETURN_PATH, response_class=HTMLResponse)
    async def return_to_bot() -> HTMLResponse:
        # Never interpret query strings, invoice IDs or browser redirects as evidence of payment.
        return HTMLResponse(body, headers={
            "Cache-Control": "no-store",
            "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; frame-ancestors 'none'; "
                                       "base-uri 'none'; form-action 'none'",
            "X-Content-Type-Options": "nosniff",
            "Referrer-Policy": "no-referrer",
            "X-ProjectVPN-Return": "v1",
        })

    @app.post(WEBHOOK_PATH)
    async def receive(request: Request, container: ServiceContainer = Depends(get_container)) -> dict[str, bool]:
        await webhooks.yookassa_webhook(request, container)
        return {"accepted": True}

    return app


def main() -> None:
    settings = get_settings()
    app = create_gateway(settings, origin=os.environ["PUBLIC_API_BASE_URL"],
                         webhook=os.environ["PUBLIC_PAYMENT_WEBHOOK_URL"], username=os.environ["BOT_PUBLIC_USERNAME"])
    cert = os.environ["PILOT_TLS_CERT"]
    key = os.environ["PILOT_TLS_KEY"]
    if not all(name and Path(name).is_file() for name in (cert, key)):
        raise SystemExit("Pilot TLS certificate and key required")
    DrainServer(app, settings, tls=(cert, key)).run()


if __name__ == "__main__":
    main()
