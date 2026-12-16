from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request, status
from fastapi.responses import JSONResponse, ORJSONResponse

from shop_bot.apps.api.routes import (
    admin,
    admin_ui,
    bot_commands,
    bot_queries,
    health,
    nodes,
    operations,
    sandbox,
    webhooks,
)
from shop_bot.bootstrap.container import build_container
from shop_bot.bootstrap.seed_demo import seed_demo_data
from shop_bot.core.config import Settings, get_settings
from shop_bot.core.exceptions import CapacityUnavailable, ConflictError, NotFoundError, OfferChanged, SalesPaused, ValidationError
from shop_bot.core.observability import instrument_fastapi
from shop_bot.core.shutdown import DrainRequests
from shop_bot.core.telemetry import OperationMiddleware, effect


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    settings: Settings = app.state.settings
    container = await build_container(
        include_arq_pool=True,
        service_name="shopbot-api",
        settings=settings,
    )
    app.state.container = container
    try:
        if settings.auto_seed_demo_data:
            await seed_demo_data(settings=settings)
        yield
    finally:
        app.state.draining = True
        await container.close()


def create_app(settings: Settings | None = None) -> FastAPI:
    resolved_settings = settings or get_settings()
    app = FastAPI(
        title="vless-shopbot API",
        version="3.0.0",
        default_response_class=ORJSONResponse,
        lifespan=lifespan,
    )
    app.state.settings = resolved_settings
    if resolved_settings.family_private:
        from shop_bot.apps.api.routes.family import install_private_api
        install_private_api(app, resolved_settings)
    app.add_middleware(OperationMiddleware)
    app.add_middleware(DrainRequests)
    instrument_fastapi(app)

    app.include_router(health.router)
    app.include_router(bot_queries.router)
    app.include_router(bot_commands.router)
    if resolved_settings.family_checkout_enabled:
        from shop_bot.apps.api.routes import family_checkout
        app.include_router(family_checkout.router)
    app.include_router(admin.router)
    app.include_router(nodes.router)
    app.include_router(operations.router)
    app.include_router(webhooks.router)
    if resolved_settings.beta_simulation:
        app.include_router(sandbox.beta_router)
    elif not resolved_settings.is_production and not resolved_settings.closed_beta_enabled:
        app.include_router(sandbox.router)
    admin_ui.register_admin_ui(app)

    @app.exception_handler(NotFoundError)
    async def not_found_handler(request: Request, exc: NotFoundError) -> JSONResponse:
        return JSONResponse(
            status_code=status.HTTP_404_NOT_FOUND,
            content={"detail": str(exc)},
        )

    @app.exception_handler(ValidationError)
    async def validation_error_handler(request: Request, exc: ValidationError) -> JSONResponse:
        return JSONResponse(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            content={"detail": str(exc)},
        )

    @app.exception_handler(OfferChanged)
    async def offer_changed_handler(request: Request, exc: OfferChanged) -> JSONResponse:
        return JSONResponse(status_code=409, content={"code": "offer_changed", "detail": str(exc)})

    @app.exception_handler(SalesPaused)
    async def sales_paused_handler(request: Request, exc: SalesPaused) -> JSONResponse:
        return JSONResponse(status_code=409, content={"code": "sales_paused", "detail": str(exc)})

    @app.exception_handler(CapacityUnavailable)
    async def capacity_error_handler(request: Request, exc: CapacityUnavailable) -> JSONResponse:
        effect("reservation_rejected")
        return JSONResponse(status_code=409, content={"code": "capacity_unavailable", "detail": str(exc)})

    @app.exception_handler(ConflictError)
    async def conflict_error_handler(request: Request, exc: ConflictError) -> JSONResponse:
        return JSONResponse(
            status_code=status.HTTP_409_CONFLICT,
            content={"detail": str(exc)},
        )

    return app
