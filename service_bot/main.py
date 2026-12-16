import asyncio
import logging
import os
from pathlib import Path

import payment_reminders
import staff_card_edits
import staff_cleanup
import staff_reminders
from aiogram import Bot
from aiogram.exceptions import (
    TelegramAPIError,
    TelegramNetworkError,
    TelegramRetryAfter,
    TelegramServerError,
)
from aiogram.utils.token import TokenValidationError
from application import bind_installation
from broadcast import news_sender
from config import Config
from delivery import sender
from dotenv import load_dotenv
from lifecycle import Runtime, sleep
from psycopg import Error as PostgresError
from psycopg import OperationalError
from storage import database, rows
from telegram_input import poll
from vpn_bridge import cases, checkout
from vpn_bridge.client import checkout_endpoint

logger = logging.getLogger(__name__)

ROOT = Path(__file__).resolve().parent
RETRY_SECONDS = (2, 5, 10, 30, 60)


async def session(env, runtime):
    # A disconnected session loses its advisory lock. Always reconnect and
    # revalidate identity before creating another set of workers.
    async with database(env["DATABASE_URL"]) as store:
        await store.lock_poller()
        services = await rows(store.db, "SELECT id,title FROM services")
        names = {item["id"]: item["title"] for item in services}
        cfg = Config.from_env(
            env,
            {key: names[key] for key in ("claude", "chatgpt", "vpn") if key in names},
        )
        async with Bot(env["BOT_TOKEN"]) as bot:
            identity = await bot.get_me(request_timeout=15)
            if not (await bot.get_chat(cfg.group, request_timeout=15)).is_forum:
                raise ValueError("В группе должны быть включены темы")
            await bind_installation(store, cfg, identity.id)
            if runtime.stop.is_set():
                return
            logger.info("Бот запущен")
            jobs = {
                "delivery": sender(store, bot, cfg),
                "cleanup": staff_cleanup.worker(store, bot, cfg),
                "cards": staff_card_edits.worker(store, bot, cfg),
                "staff": staff_reminders.worker(store, bot, cfg),
                "payments": payment_reminders.worker(store, cfg),
                "poll": poll(store, bot, cfg),
                "news": news_sender(store, bot, cfg),
            }
            if checkout_endpoint(cfg) is not None:
                jobs["vpn_orders"] = checkout.worker(store, cfg)
                jobs["vpn_support"] = cases.worker(store, cfg)
            await runtime.workers(jobs)


async def supervise(env, runtime):
    attempts = 0
    while not runtime.stop.is_set():
        runtime.data["workers"] = {}
        runtime.publish("starting")
        started = asyncio.get_running_loop().time()
        try:
            await session(env, runtime)
            return
        except (
            OperationalError,
            TelegramNetworkError,
            TelegramServerError,
            TelegramRetryAfter,
            TimeoutError,
        ) as exc:
            if runtime.stop.is_set():
                return
            if asyncio.get_running_loop().time() - started > 180:
                attempts = 0
            if attempts == len(RETRY_SECONDS):
                # For longer outages systemd applies its own capped backoff.
                raise
            delay = max(RETRY_SECONDS[attempts], getattr(exc, "retry_after", 0))
            attempts += 1
            runtime.publish("retry")
            logger.warning("Reconnect in %ss (%s)", delay, type(exc).__name__)
            await sleep(delay)


async def main():
    load_dotenv(ROOT / ".env", interpolate=False)
    env = os.environ
    required = (
        "BOT_TOKEN",
        "DATABASE_URL",
        "STAFF_GROUP_ID",
        "STAFF_IDS",
        "CLAUDE_TOPIC",
        "CHATGPT_TOPIC",
        "VPN_TOPIC",
    )
    missing = [key for key in required if not env.get(key)]
    if missing:
        raise SystemExit("Заполните в .env " + ", ".join(missing))
    runtime = Runtime(env.get("FAMILY_HEARTBEAT_PATH"))
    with runtime.activate():
        control = asyncio.create_task(supervise(env, runtime))
        heartbeat = asyncio.create_task(runtime.heartbeat())
        stopping = asyncio.create_task(runtime.stop.wait())
        try:
            await asyncio.wait(
                [control, heartbeat, stopping], return_when=asyncio.FIRST_COMPLETED
            )
            if not runtime.stop.is_set():
                if heartbeat.done():
                    heartbeat.result()
                    raise RuntimeError("Heartbeat exited")
                control.result()
                raise RuntimeError("Poller exited")
            # During startup a network call may still be pending. During
            # normal service the worker supervisor owns the drain deadline.
            if not runtime.data["workers"]:
                control.cancel()
            await asyncio.gather(control, return_exceptions=True)
        finally:
            for task in [control, heartbeat, stopping]:
                task.cancel()
            await asyncio.gather(control, heartbeat, stopping, return_exceptions=True)


if __name__ == "__main__":
    os.umask(0o077)
    logging.basicConfig(level=logging.INFO)
    try:
        asyncio.run(main())
    except PostgresError as error:
        raise SystemExit(
            f"Ошибка PostgreSQL ({error.sqlstate or type(error).__name__}). Проверьте подключение и миграции."
        ) from None
    except (TelegramAPIError, TokenValidationError) as error:
        raise SystemExit(
            f"Ошибка подключения к Telegram ({type(error).__name__})."
        ) from None
    except Exception as error:  # noqa: BLE001 - sanitized at process boundary
        # Prevent provider messages, DSNs, tokens and database details reaching journald.
        raise SystemExit(f"Бот остановлен ({type(error).__name__})") from None
