from __future__ import annotations

from aiogram import Bot
from aiogram.exceptions import (
    TelegramBadRequest, TelegramForbiddenError, TelegramNetworkError, TelegramNotFound,
    TelegramRetryAfter, TelegramUnauthorizedError,
)
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
from aiohttp import ClientConnectorError

from shop_bot.domain.services.notifications import DeliveryResult, Message


async def deliver_telegram(
    token: str, chat_id: int, message: Message, *, allowed: list[int] | None = None,
) -> DeliveryResult:
    if allowed is not None and chat_id not in allowed:
        return DeliveryResult("failed", "outside_beta")
    try:
        async with Bot(token=token) as bot:
            await bot.send_message(
                chat_id, message.body, parse_mode=None,
                reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                    InlineKeyboardButton(text=message.button, callback_data=message.callback),
                ]]),
            )
    except TelegramRetryAfter as exc:
        return DeliveryResult("temporary", "rate_limit", max(1, exc.retry_after))
    except (TelegramForbiddenError, TelegramNotFound):
        return DeliveryResult("unreachable", "blocked")
    except (TelegramBadRequest, TelegramUnauthorizedError):
        return DeliveryResult("failed", "invalid")
    except TelegramNetworkError as exc:
        # Only a failure to establish the connection proves the request was never sent.
        if isinstance(exc.__cause__, ClientConnectorError):
            return DeliveryResult("temporary", "connection")
        return DeliveryResult("uncertain", "no_ack")
    return DeliveryResult("sent", "accepted")
