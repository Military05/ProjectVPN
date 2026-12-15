"""Check the Telegram identity and forum without consuming updates or posting."""

import asyncio
import os
from pathlib import Path

import psycopg
from aiogram import Bot

from config import Config


async def check():
    cfg = Config.from_env(
        os.environ, dict(chatgpt="ChatGPT", claude="Claude", vpn="VPN")
    )
    token = (
        Path(os.environ["CREDENTIALS_DIRECTORY"], "telegram.token").read_text().strip()
    )
    if not cfg.billing_staff or not cfg.billing_staff.issubset(cfg.agents):
        raise SystemExit("Проверьте список сотрудников с доступом к платежам.")
    async with await psycopg.AsyncConnection.connect(
        os.environ["DATABASE_URL"], connect_timeout=8
    ) as db:
        install = await (
            await db.execute("SELECT bot_id,group_id FROM installation WHERE id=1")
        ).fetchone()
        topics = dict(
            await (
                await db.execute("SELECT service,topic FROM forum_topics")
            ).fetchall()
        )
    async with Bot(token) as bot:
        me = await bot.get_me()
        if install != (me.id, cfg.group) or topics != cfg.topics:
            raise SystemExit("Проверьте бота, группу и темы. Не запускайте.")
        if (await bot.get_webhook_info()).url:
            raise SystemExit(
                "У бота настроен webhook. Не запускайте второй обработчик."
            )
        if not (await bot.get_chat(cfg.group)).is_forum:
            raise SystemExit("Нет доступа к форуму сотрудников.")
    print("Telegram · бот, группа и темы сверены. Webhook отсутствует.")


if __name__ == "__main__":
    try:
        asyncio.run(check())
    except Exception as exc:
        raise SystemExit(
            "Проверка не прошла (" + type(exc).__name__ + "). Данные не выведены."
        ) from None
