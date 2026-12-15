"""Stop accepting new work before releasing live connections."""
from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from typing import Any

import uvicorn
from fastapi import FastAPI

from shop_bot.core.config import Settings

logger = logging.getLogger(__name__)


async def close_resource(name: str, close: Callable[[], Awaitable[Any]]) -> None:
    try:
        async with asyncio.timeout(4):
            await close()
    except Exception as exc:
        # Keep closing the independent resources, even when Redis is unavailable.
        logger.error("resource_cleanup_failed resource=%s error=%s", name, type(exc).__name__)


class DrainRequests:
    def __init__(self, app: Any) -> None:
        self.app = app

    async def __call__(self, scope: dict, receive: Callable, send: Callable) -> None:
        if (scope["type"] == "http" and getattr(scope["app"].state, "draining", False)
                and scope["path"] not in ("/health/live", "/metrics")):
            await send({"type": "http.response.start", "status": 503,
                        "headers": [(b"retry-after", b"10"), (b"content-type", b"application/json")]})
            await send({"type": "http.response.body", "body": b'{"detail":"service draining"}'})
            return
        await self.app(scope, receive, send)


class DrainServer(uvicorn.Server):
    def __init__(
        self, application: FastAPI, settings: Settings, *, tls: tuple[str, str] | None = None,
    ) -> None:
        self.application = application
        application.state.draining = False
        # The dedicated public listener terminates TLS itself. Only the socket peer identifies the sender.
        options = {} if tls is None else dict(
            ssl_certfile=tls[0], ssl_keyfile=tls[1], proxy_headers=False,
            server_header=False, ws="none", limit_concurrency=128,
        )
        super().__init__(uvicorn.Config(
            application, host=settings.host, port=settings.port, reload=False,
            access_log=not settings.closed_beta_enabled,
            timeout_graceful_shutdown=settings.shutdown_grace_seconds, **options,
        ))

    def handle_exit(self, sig: int, frame: Any) -> None:
        self.application.state.draining = True
        super().handle_exit(sig, frame)


class BotDrain:
    """Track only this dispatcher's work, never other tasks in the asyncio loop."""

    def __init__(self, seconds: int) -> None:
        self.seconds = seconds
        self.accepting = True
        self.running: set[asyncio.Task[Any]] = set()

    async def __call__(self, handler: Callable, event: Any, data: dict[str, Any]) -> Any:
        task = asyncio.current_task()
        if not self.accepting or task is None:
            return None
        self.running.add(task)
        try:
            return await handler(event, data)
        finally:
            self.running.discard(task)

    async def drain(self) -> None:
        self.accepting = False
        if not self.running:
            return
        _, pending = await asyncio.wait(tuple(self.running), timeout=self.seconds)
        for task in pending:
            task.cancel()
        if pending:
            await asyncio.wait(pending, timeout=2)
