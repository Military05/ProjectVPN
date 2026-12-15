"""Interactive first setup. No delivery, webhook changes or update acknowledgement."""

import asyncio
import getpass
import os
import secrets
import sys
import tempfile
from pathlib import Path

from aiogram import Bot
from aiogram.exceptions import TelegramAPIError
from aiogram.utils.token import TokenValidationError
from dotenv import dotenv_values

ENV = Path(__file__).resolve().with_name(".env")
EXPECTED = "Wood_Family_bot"
SERVICES = ("claude", "chatgpt", "vpn")


def save(path, values):
    """Replace only managed keys and publish the completed file atomically."""
    lines = path.read_text(encoding="utf-8").splitlines()
    kept = [line for line in lines if line.partition("=")[0].strip() not in values]
    with tempfile.NamedTemporaryFile(
        mode="w", dir=path.parent, encoding="utf-8", delete=False
    ) as out:
        tmp = Path(out.name)
        try:
            for key, value in values.items():
                if any(c in str(value) for c in "'\r\n"):
                    raise ValueError("Недопустимый формат")
                kept.append(f"{key}='{value}'")
            out.write("\n".join(kept) + "\n")
            out.flush()
            os.fsync(out.fileno())
            os.replace(tmp, path)
        finally:
            tmp.unlink(missing_ok=True)


def commands(code):
    return {f"/{service}@{EXPECTED} {code}": service for service in SERVICES}


def discover(updates, code):
    found = {}
    expected = commands(code)
    for update in updates:
        msg = update.message
        if not msg or not msg.from_user or msg.from_user.is_bot or msg.sender_chat:
            continue
        if (
            not msg.chat.is_forum
            or not msg.is_topic_message
            or not msg.message_thread_id
        ):
            continue
        key = expected.get((msg.text or "").strip())
        if key:
            found.setdefault((msg.chat.id, msg.from_user.id), {})[key] = (
                msg.message_thread_id
            )
    candidates = [
        (group, staff, topics)
        for (group, staff), topics in found.items()
        if len(set(topics.values())) == len(SERVICES)
    ]
    return candidates[0] if len(candidates) == 1 else None


async def setup():
    if not sys.stdin.isatty() or not sys.stdout.isatty():
        raise SystemExit("Требуется интерактивный терминал.")
    current = dotenv_values(ENV, interpolate=False)
    if not current.get("DATABASE_URL"):
        raise SystemExit("Сначала настройте DATABASE_URL.")
    print(
        f"Подключение @{EXPECTED}. В @BotFather используйте /revoke и выберите этого бота."
    )
    print("Скопируйте новый токен. При вставке символы не видны.")
    token = getpass.getpass("Новый токен: ").strip()
    if not token:
        token = current.get("BOT_TOKEN")
    if not token:
        raise SystemExit("Настройка отменена.")
    async with Bot(token) as bot:
        me = await bot.get_me()
        if (me.username or "").lower() != EXPECTED.lower():
            raise SystemExit("Токен другого бота. Конфигурация не изменена.")
        save(ENV, {"BOT_TOKEN": token})
        print(f"Telegram подтвердил @{EXPECTED}. Токен записан локально.")
        fields = (
            "STAFF_GROUP_ID",
            "STAFF_IDS",
            *(s.upper() + "_TOPIC" for s in SERVICES),
        )
        if any(current.get(field) for field in fields):
            print("Настройки группы уже существуют. Оставлены без изменений.")
            return
        if (await bot.get_webhook_info()).url:
            raise SystemExit("У бота настроен webhook. Он оставлен без изменений.")
        code = secrets.token_hex(5)
        print(
            "Добавьте бота в закрытую группу с темами. От своего имени администратора"
        )
        print(
            "отправьте в каждую из трёх тем соответствующую строку справа, включая код."
        )
        for text, service in commands(code).items():
            print(f"{service.upper():8}  {text}")
        while True:
            input("После отправки всех трёх команд нажмите Enter. Для выхода Ctrl+C. ")
            updates = await bot.get_updates(limit=100, timeout=0)
            match = discover(updates, code)
            if not match:
                print(
                    "Нужны три разные темы одной группы и один отправитель. Проверьте команды."
                )
                continue
            group, staff, topics = match
            admins = await bot.get_chat_administrators(chat_id=group)
            if not any(a.user.id == staff for a in admins):
                raise SystemExit("Отправитель должен быть администратором этой группы.")
            print(f"ID группы {group}. Ваш Telegram ID {staff}.")
            print("Первоначально отвечать в поддержке сможете только вы.")
            if (
                input("Сохранить группу и запустить бота? Введите да для запуска: ")
                .strip()
                .lower()
                != "да"
            ):
                return
            save(
                ENV,
                {
                    "STAFF_GROUP_ID": group,
                    "STAFF_IDS": staff,
                    **{s.upper() + "_TOPIC": t for s, t in topics.items()},
                },
            )
            return True


if __name__ == "__main__":
    os.umask(0o077)
    try:
        if asyncio.run(setup()):
            script = str(ENV.with_name("local.sh"))
            os.execl(script, script, "bot")
    except (TelegramAPIError, TokenValidationError, TimeoutError) as error:
        raise SystemExit(
            f"Проверьте токен, доступ к Telegram и права в группе ({type(error).__name__})."
        ) from None
    except (KeyboardInterrupt, EOFError):
        raise SystemExit("Настройка остановлена.") from None
