import asyncio
import logging
import secrets
from contextlib import asynccontextmanager
from urllib.parse import urlsplit

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from psycopg import Error as PostgresError
from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool

from . import auth, billing, cycles, finance, news, reports, shifts, soter, tariffs, vpn
from .accounts import HASHER
from .settings import ROOT, Settings


async def configure(conn):
    await conn.execute("SET TIME ZONE 'UTC'")
    await conn.execute("SET statement_timeout = '10s'")
    await conn.execute("SET lock_timeout = '4s'")
    await conn.execute("SET idle_in_transaction_session_timeout = '15s'")
    await conn.commit()


def create_app(settings: Settings | None = None):
    cfg = settings or Settings.load()
    host = urlsplit(cfg.origin).netloc

    @asynccontextmanager
    async def lifespan(app):
        app.state.hash_slots = asyncio.Semaphore(2)
        app.state.dummy = await asyncio.to_thread(
            HASHER.hash, secrets.token_urlsafe(32)
        )
        pool = AsyncConnectionPool(
            cfg.database_url,
            min_size=1,
            max_size=8,
            timeout=4,
            open=False,
            configure=configure,
            check=AsyncConnectionPool.check_connection,
            kwargs={
                "row_factory": dict_row,
                "connect_timeout": 3,
                "application_name": "service_panel",
            },
        )
        await pool.open()
        try:
            app.state.pool = pool
            async with pool.connection() as conn:
                await conn.execute("SELECT id FROM bill_ledger LIMIT 0")
            yield
        finally:
            await pool.close(timeout=1.5)

    app = FastAPI(
        lifespan=lifespan,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
        redirect_slashes=False,
    )
    app.state.settings = cfg

    @app.exception_handler(RequestValidationError)
    async def validation(request, exc):
        if request.scope.get("path", "").startswith("/api/finance"):
            return JSONResponse(
                {"detail": "Проверьте сумму, даты и параметры операции."}, 422
            )
        if request.scope.get("path", "").startswith("/api/tariffs"):
            return JSONResponse({"detail": "Проверьте поля и формат тарифа."}, 422)
        if request.scope.get("path", "").startswith("/api/news"):
            return JSONResponse(
                {"detail": "Проверьте длину и формат текста новости."},
                422,
            )
        return JSONResponse({"detail": "Проверьте поля и формат дат."}, 422)

    async def check(request, call_next):
        if request.headers.get("host") != host:
            return JSONResponse({"detail": "Недопустимый адрес"}, 400)
        if request.method not in {"GET", "HEAD"}:
            if request.headers.get("origin") != cfg.origin:
                return JSONResponse({"detail": "Недопустимый источник"}, 403)
            if (
                request.headers.get("content-type", "").split(";")[0].strip().lower()
                != "application/json"
            ):
                return JSONResponse({"detail": "Ожидается JSON"}, 415)
            length = request.headers.get("content-length", "")
            # A news body may contain 3,600 four-byte Unicode characters.
            max_size = 32768 if news.accepts_long_text(request) else 8192
            if (
                not length.isascii()
                or not length.isdecimal()
                or len(length) > 5
                or int(length) > max_size
                or "transfer-encoding" in request.headers
            ):
                return JSONResponse({"detail": "Проверьте размер запроса"}, 413)
        return await call_next(request)

    @app.middleware("http")
    async def guard(request: Request, call_next):
        try:
            response = await check(request, call_next)
        except Exception as exc:  # noqa: BLE001 - sanitize at the HTTP boundary
            # Never log submitted passwords, search strings, DSNs or SQL parameters.
            logging.getLogger(__name__).error(
                "Panel request failed: %s", type(exc).__name__
            )
            response = JSONResponse(
                {"detail": "Операция не выполнена. Обновите список и повторите."}, 503
            )
        response.headers.update(
            {
                "Cache-Control": "no-store",
                "Content-Security-Policy": "default-src 'self'; base-uri 'none'; frame-ancestors 'none'; object-src 'none'; form-action 'self'; script-src 'self'; style-src 'self'; connect-src 'self'",
                "Referrer-Policy": "no-referrer",
                "X-Content-Type-Options": "nosniff",
                "X-Frame-Options": "DENY",
                "Permissions-Policy": "camera=(), microphone=(), geolocation=()",
            }
        )
        if cfg.secure:
            response.headers["Strict-Transport-Security"] = "max-age=31536000"
        return response

    @app.get("/api/healthz")
    async def health():
        # Read through the panel's own restricted role and real connection
        # pool. Never expose table contents, database errors or user IDs.
        try:
            async with asyncio.timeout(2), app.state.pool.connection() as conn:
                await conn.execute("SELECT 1 FROM bill_ledger LIMIT 1")
        except (TimeoutError, PostgresError):
            return JSONResponse({"ok": False}, 503)
        return {"ok": True}

    app.include_router(auth.router)
    app.include_router(billing.router)
    app.include_router(shifts.router)
    app.include_router(cycles.router)
    app.include_router(finance.router)
    app.include_router(reports.router)
    app.include_router(news.router)
    app.include_router(tariffs.router)
    app.include_router(vpn.router)
    app.include_router(soter.router)
    dist = ROOT / "web" / "dist"
    app.mount(
        "/assets",
        StaticFiles(directory=dist / "assets", check_dir=False),
        name="assets",
    )

    @app.get("/")
    async def index():
        if not (dist / "index.html").is_file():
            return JSONResponse({"detail": "Нужна сборка web"}, 503)
        return FileResponse(dist / "index.html")

    return app
