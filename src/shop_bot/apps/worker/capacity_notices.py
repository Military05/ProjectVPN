from __future__ import annotations

from aiogram import Bot
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from shop_bot.application.use_cases.capacity_control import CapacityControl


async def send_capacity_notices(
    control: CapacityControl, token: str, *, allowed: list[int] | None = None,
) -> dict[str, int]:
    async with Bot(token=token) as bot:
        async def send(telegram_id: int, kind: str, order_id: int | None) -> None:
            if allowed is not None and telegram_id not in allowed:
                raise PermissionError("outside_beta")
            if kind == "seat":
                body = "Появилось свободное место. Наличие проверим ещё раз при выборе локации. Брони пока нет."
                label, callback = "Проверить места", "ui2:t"
            elif kind == "plan":
                body = f"Условия перехода по заказу №{order_id} изменились. Проверьте дату в заказе и подтвердите решение."
                label, callback = "Проверить переход", f"ui2:check:{order_id}"
            else:
                body = (f"Заказ №{order_id} оплачен. Выдача задерживается. Можно подождать или запросить возврат."
                        " Оплаченный срок сохранится полностью.")
                label, callback = "Выбрать действие", f"ui2:check:{order_id}"
            await bot.send_message(
                telegram_id, body,
                reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                    InlineKeyboardButton(text=label, callback_data=callback),
                ]]),
            )

        return await control.send_notices(send)
