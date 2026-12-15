"""Read-only checks for publishing and the channel's native Telegram features."""

import asyncio
import re
from dataclasses import dataclass, replace

from aiogram import Bot
from aiogram.exceptions import (
    AiogramError,
    TelegramBadRequest,
    TelegramForbiddenError,
    TelegramNetworkError,
    TelegramNotFound,
    TelegramRetryAfter,
    TelegramServerError,
    TelegramUnauthorizedError,
)
from aiogram.utils.token import TokenValidationError

from setup_bot import EXPECTED

_TEMPORARY = (TelegramNetworkError, TelegramServerError, OSError)
_UNAVAILABLE = (TelegramBadRequest, TelegramForbiddenError, TelegramNotFound)
_IDENTITY_ERROR = (
    "Не удалось подтвердить бота. Проверьте токен в локальной конфигурации."
)
_STAFF_ERROR = (
    "Группа сотрудников не может использоваться как канал или группа обсуждения."
)


class ChannelError(ValueError):
    """Public diagnostic, never includes a token or Telegram error body."""


class ChannelRateLimit(ChannelError):
    def __init__(self, retry_after):
        super().__init__("Telegram временно ограничил частоту запросов.")
        self.retry_after = retry_after


@dataclass(frozen=True)
class Channel:
    bot_id: int
    bot_username: str
    channel_id: int
    channel_title: str
    channel_username: str | None
    discussion_id: int | None
    discussion_title: str | None = None
    reactions_enabled: bool | None = None
    issue: str | None = None


def _chat_id(value: object) -> bool:
    return type(value) is int and -(2**52) < value < 0


def normalize_channel(channel: int | str) -> int | str:
    """Parse only a literal Telegram handle, public link or signed chat ID."""
    if isinstance(channel, str):
        value = channel.strip()
        link = re.fullmatch(r"(?i:https://t\.me/)([A-Za-z][A-Za-z0-9_]{0,31})/?", value)
        if link:
            return "@" + link[1]
        if re.fullmatch(r"@[A-Za-z][A-Za-z0-9_]{0,31}", value):
            return value
        if re.fullmatch(r"-[1-9][0-9]{0,15}", value):
            channel = int(value)
    if _chat_id(channel):
        return channel
    raise ChannelError(
        "Укажите @username канала, ссылку https://t.me/username или отрицательный числовой ID канала."
    )


async def _discussion_title(
    bot: Bot, discussion_id: int, staff_group: int
) -> str | None:
    # The channel's linked_chat_id establishes the link, even for private groups.
    try:
        async with asyncio.timeout(2):
            group = await bot.get_chat(chat_id=discussion_id)
    except (AiogramError, OSError):
        return None
    if group.id == staff_group:
        raise ChannelError(_STAFF_ERROR)
    if group.id == discussion_id and group.type == "supergroup":
        return group.title
    return None


async def _lookup(
    bot: Bot, channel: int | str, staff_group: int, *, check_rights: bool
) -> Channel:
    target = normalize_channel(channel)
    if not _chat_id(staff_group):
        raise ChannelError("Проверьте ID группы сотрудников.")
    if target == staff_group:
        raise ChannelError(_STAFF_ERROR)
    try:
        me = await bot.get_me()
        if (
            not me.is_bot
            or me.id <= 0
            or me.id != bot.id
            or (me.username or "").casefold() != EXPECTED.casefold()
        ):
            raise ChannelError(_IDENTITY_ERROR)
        chat = await bot.get_chat(chat_id=target)
        if staff_group in (chat.id, chat.linked_chat_id):
            raise ChannelError(_STAFF_ERROR)
        if chat.type != "channel" or not _chat_id(chat.id):
            raise ChannelError(
                "Укажите канал Telegram. Выбранный чат не является каналом."
            )
        if isinstance(target, int) and chat.id != target:
            raise ChannelError("Не удалось подтвердить ID канала.")
        if chat.linked_chat_id is not None and (
            not _chat_id(chat.linked_chat_id) or chat.linked_chat_id == chat.id
        ):
            raise ChannelError("Некорректный ID группы обсуждения.")
        if check_rights:
            member = await bot.get_chat_member(chat_id=chat.id, user_id=me.id)
            if (
                member.user.id != me.id
                or member.status != "administrator"
                or not member.can_post_messages
            ):
                raise ChannelError(
                    "Назначьте бота администратором канала с правом публикации сообщений."
                )
    except (TelegramUnauthorizedError, TokenValidationError):
        raise ChannelError(_IDENTITY_ERROR) from None
    except TelegramRetryAfter as error:
        raise ChannelRateLimit(error.retry_after) from None
    except _TEMPORARY:
        raise ChannelError(
            "Telegram временно недоступен. Повторите проверку канала позже."
        ) from None
    except _UNAVAILABLE:
        raise ChannelError(
            "Канал недоступен. Проверьте его адрес и права бота в канале."
        ) from None
    except AiogramError:
        raise ChannelError(
            "Telegram не подтвердил доступ к каналу. Повторите проверку."
        ) from None

    # Telegram omits available_reactions when it permits every emoji.
    reactions = getattr(chat, "available_reactions", None)
    result = Channel(
        me.id,
        me.username,
        chat.id,
        chat.title or "",
        chat.username,
        chat.linked_chat_id,
        reactions_enabled=reactions is None or bool(reactions),
    )
    if not check_rights:
        return replace(
            result,
            discussion_id=None,
            issue="Ожидаем права на публикацию в канале. Бот проверит доступ автоматически.",
        )
    if result.discussion_id is None:
        return replace(result, issue="К каналу не привязана группа обсуждения.")
    title = await _discussion_title(bot, result.discussion_id, staff_group)
    return replace(result, discussion_title=title)


async def inspect_channel(bot: Bot, channel: int | str, staff_group: int) -> Channel:
    return await _lookup(bot, channel, staff_group, check_rights=True)


async def pending_channel(bot: Bot, channel: int | str, staff_group: int) -> Channel:
    """Resolve the owner-selected numeric target. No permission to send follows from this."""
    return await _lookup(bot, channel, staff_group, check_rights=False)
