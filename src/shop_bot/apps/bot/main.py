from __future__ import annotations

from contextlib import AsyncExitStack

from aiogram import Bot, Dispatcher, F
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode

from shop_bot.apps.bot.clients.backend_api import BackendApiClient
from shop_bot.apps.bot.handlers import setup_router
from shop_bot.bootstrap.container import build_container
from shop_bot.core.shutdown import BotDrain, close_resource


async def run_bot() -> None:
    container = await build_container(include_arq_pool=False, service_name="shopbot-bot")

    async with AsyncExitStack() as cleanup:
        cleanup.push_async_callback(container.close)
        bot = Bot(
            token=container.settings.bot_token,
            default=DefaultBotProperties(parse_mode=ParseMode.HTML),
        )
        cleanup.push_async_callback(close_resource, "bot", bot.session.close)
        dispatcher = Dispatcher()
        backend = BackendApiClient(container.settings)
        cleanup.push_async_callback(close_resource, "bot_backend", backend.close)
        draining = BotDrain(container.settings.shutdown_grace_seconds)
        dispatcher.update.outer_middleware(draining)
        cleanup.push_async_callback(draining.drain)
        if container.settings.closed_beta_enabled:
            allowed = frozenset(container.settings.beta_telegram_ids)
            dispatcher.message.filter(F.from_user.id.in_(allowed))
            dispatcher.callback_query.filter(F.from_user.id.in_(allowed))
        dispatcher.include_router(
            setup_router(
                backend=backend, deduplicator=container.deduplicator,
                provider=container.settings.payment_default_provider,
                dedup_ttl_seconds=container.settings.bot_dedup_ttl_seconds,
                support_username=container.settings.bot_support_username,
            )
        )
        await dispatcher.start_polling(bot, close_bot_session=False)
