"""Owner-only channel binding. Inspects Telegram without sending or editing posts."""

import argparse
import asyncio
import os
import sys
from pathlib import Path

import psycopg
from aiogram import Bot
from aiogram.exceptions import AiogramError
from aiogram.utils.token import TokenValidationError
from dotenv import dotenv_values
from psycopg.rows import dict_row

from channel_access import Channel, ChannelError, inspect_channel, pending_channel
from setup_bot import EXPECTED

ENV = Path(__file__).resolve().with_name(".env")


async def bind_channel(
    db: psycopg.AsyncConnection,
    channel: Channel,
    staff_group: int,
    *,
    automatic: bool = False,
) -> None:
    """Atomically bind the owner-selected channel without redirecting pending posts."""
    if (
        staff_group >= 0
        or staff_group in (channel.channel_id, channel.discussion_id)
        or channel.channel_id >= 0
        or channel.discussion_id == channel.channel_id
        or (channel.discussion_id is not None and channel.discussion_id >= 0)
        or (channel.discussion_title is not None and channel.discussion_id is None)
    ):
        raise ChannelError(
            "Проверьте раздельные ID канала, обсуждения и группы сотрудников."
        )
    if channel.bot_username.casefold() != EXPECTED.casefold():
        raise ChannelError("Проверен другой бот. Привязка отменена.")

    connection = "manual" if channel.discussion_id is not None else "waiting_for_group"
    if automatic:
        connection = "waiting_for_channel"
    async with db.transaction(), db.cursor(row_factory=dict_row) as cur:
        await cur.execute("SELECT bot_id, group_id FROM installation WHERE id=1")
        install = await cur.fetchone()
        if not install:
            raise ChannelError(
                "Сначала запустите бота и завершите привязку группы сотрудников."
            )
        if install["bot_id"] != channel.bot_id or install["group_id"] != staff_group:
            raise ChannelError(
                "ID бота или группы сотрудников не совпадает с привязкой базы."
            )

        # A rare administrative operation. Keep the queue stable between checking
        # active work and changing the destination, including concurrent inserts.
        await cur.execute(
            "LOCK TABLE news_settings, news_posts IN EXCLUSIVE MODE NOWAIT"
        )
        await cur.execute(
            "SELECT 1 FROM news_posts WHERE state IN ('queued','sending') LIMIT 1"
        )
        if await cur.fetchone():
            raise ChannelError(
                "Есть публикации в очереди или отправка ещё не завершена. Повторите позже."
            )

        await cur.execute(
            """UPDATE news_settings SET version=version+1, bot_id=%s, bot_username=%s,
                channel_id=%s, channel_title=%s, channel_username=%s, discussion_id=%s,
                discussion_title=%s, reactions_enabled=%s, issue=%s, connection=%s WHERE id=1""",
            (
                channel.bot_id,
                channel.bot_username,
                channel.channel_id,
                channel.channel_title,
                channel.channel_username,
                channel.discussion_id,
                channel.discussion_title,
                channel.reactions_enabled,
                channel.issue,
                connection,
            ),
        )
        if cur.rowcount != 1:
            raise ChannelError("Не найдены настройки канала. Проверьте миграции.")


def _display(title: str | None) -> str:
    """Untrusted Telegram titles must not control the owner's terminal."""
    return (
        "".join(c if c.isprintable() else " " for c in title or "")[:128].strip()
        or "Без названия"
    )


async def setup(target: str | None, *, automatic: bool = False) -> None:
    if not sys.stdin.isatty() or not sys.stdout.isatty():
        raise ChannelError("Для подтверждения нужен интерактивный терминал.")
    dsn = os.environ.get("MIGRATION_DATABASE_URL")
    config = dotenv_values(ENV, interpolate=False)
    token = config.get("BOT_TOKEN")
    if not dsn or not token or not config.get("STAFF_GROUP_ID"):
        raise ChannelError(
            "Проверьте MIGRATION_DATABASE_URL, BOT_TOKEN и STAFF_GROUP_ID."
        )
    try:
        staff_group = int(config["STAFF_GROUP_ID"])
    except ValueError:
        raise ChannelError("Некорректный STAFF_GROUP_ID.") from None
    target = target or input(
        "Канал (@username, ссылка https://t.me/username или отрицательный ID): "
    )
    async with Bot(token) as bot:
        resolve = pending_channel if automatic else inspect_channel
        channel = await resolve(bot, target, staff_group)

    print(f"Бот @{channel.bot_username}")
    print(f"Канал «{_display(channel.channel_title)}» (ID {channel.channel_id})")
    if channel.discussion_id is not None:
        print(
            f"Обсуждение «{_display(channel.discussion_title)}» (ID {channel.discussion_id})"
        )
    if channel.issue:
        print(channel.issue)
    if channel.reactions_enabled is not None:
        print(
            "Реакции включены." if channel.reactions_enabled else "Реакции отключены."
        )
    if automatic:
        print("После проверки прав бот автоматически подключит канал для публикаций.")
    if (
        input("Сохранить привязку? Для подтверждения введите да: ").strip().casefold()
        != "да"
    ):
        print("Привязка оставлена без изменений.")
        return

    async with await psycopg.AsyncConnection.connect(
        dsn, autocommit=True, connect_timeout=8
    ) as db:
        await db.execute("SET search_path TO public, pg_temp")
        await bind_channel(db, channel, staff_group, automatic=automatic)
    print("Канал сохранён. Публикаций не отправлено.")


def main():
    parser = argparse.ArgumentParser(
        description="Проверка канала и сохранение привязки Telegram"
    )
    parser.add_argument(
        "channel", nargs="?", help="@username, публичная ссылка или отрицательный ID"
    )
    parser.add_argument(
        "--auto",
        action="store_true",
        help="Сохранить канал и автоматически подключить его при выдаче прав на публикацию",
    )
    args = parser.parse_args()
    try:
        asyncio.run(setup(args.channel, automatic=args.auto))
    except ChannelError as error:
        raise SystemExit(str(error)) from None
    except (KeyboardInterrupt, EOFError):
        raise SystemExit("Настройка остановлена.") from None
    except psycopg.errors.LockNotAvailable:
        raise SystemExit(
            "Настройки заняты другой операцией. Повторите позже."
        ) from None
    except (psycopg.Error, OSError):
        raise SystemExit(
            "Не удалось сохранить привязку. Проверьте конфигурацию и миграции PostgreSQL."
        ) from None
    except (AiogramError, TokenValidationError, ValueError):
        raise SystemExit(
            "Не удалось проверить Telegram. Проверьте токен и настройки бота."
        ) from None


if __name__ == "__main__":
    main()
