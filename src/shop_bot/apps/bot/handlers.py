from __future__ import annotations

import asyncio
import logging
import secrets
import string
from datetime import UTC, datetime
from html import escape
from typing import Any
from urllib.parse import urlparse
from uuid import UUID

import httpx
from aiogram import F, Router
from aiogram.exceptions import TelegramAPIError, TelegramBadRequest
from aiogram.filters import Command
from aiogram.types import BufferedInputFile, CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from shop_bot.core.exceptions import CapacityUnavailable, OfferChanged, SalesPaused

from shop_bot.apps.bot.clients.backend_api import BackendApiClient
from shop_bot.apps.bot.keyboards import (
    BACK_BUTTON,
    CONNECT_BUTTON,
    HELP_BUTTON,
    INSTRUCTIONS_BUTTON,
    KEYS_BUTTON,
    backend_error_keyboard,
    with_support,
    expiry_pending_keyboard,
    help_keyboard,
    home_active_pending_keyboard,
    home_active_ready_keyboard,
    home_inactive_keyboard,
    home_only_keyboard,
    my_vpn_inactive_keyboard,
    my_vpn_pending_keyboard,
    my_vpn_ready_keyboard,
    order_error_keyboard,
    payment_dev_local_keyboard,
    payment_ready_keyboard,
    payment_unavailable_keyboard,
    route_loading_keyboard,
    tariff_refresh_keyboard,
    tariffs_keyboard,
)
from shop_bot.apps.bot.connect import PLATFORMS, QR_CAPTION, STAGES, guide, platform_picker, private_qr, problem
from shop_bot.apps.bot.account_views import (
    account_navigation, parse_confirmation, payment_preview, period_view, subscription_view,
)
from shop_bot.apps.bot.payment_views import history_view, order_view, retry_view
from shop_bot.apps.bot.notification_views import notification_view, notifications_entry, preference_change
from shop_bot.apps.bot.order_flow import OrderFlow, TariffUnavailableError
from shop_bot.infrastructure.redis.dedup import RedisDeduplicator
from shop_bot.schemas.bot import BotCreateOrderResponse, BotDashboardResponse, TariffResponse


logger = logging.getLogger(__name__)

HOME_LOADING_TEXT = "<b>Soter VPN</b>\n\nЗагружаю состояние…"
SALES_PAUSED_TEXT = (
    "Идут технические работы. Новые покупки временно приостановлены. "
    "Действующий доступ сохраняется. Можно продлить текущий профиль и проверить прежние заказы."
)
TARIFF_LOADING_TEXT = "<b>Тарифы</b>\n\nЗагружаю доступные варианты…"
MY_VPN_LOADING_TEXT = "<b>Мой VPN</b>\n\nОбновляю статус…"

HELP_TEXT = """<b>Помощь</b>

Если ключ не появился — откройте «Мой VPN» и обновите статус.

Если VPN не подключается — откройте инструкцию для вашего устройства.

Если после оплаты доступ не появился, откройте «Историю заказов» и нажмите «Проверить оплату».

Для обращения достаточно номера заказа. Не присылайте ключ VPN, пароль или данные карты."""

INSTRUCTIONS_TEXT = """<b>Как подключить VPN</b>

Выберите устройство. Для подключения на одном экране понадобится ключ из раздела «Мой VPN». Если есть второй экран, можно отсканировать QR-код.

Не отправляйте ключ или QR-код другим людям, в том числе в поддержку."""

BACKEND_ERROR_TEXT = """<b>Сервис временно недоступен</b>

Не удалось получить данные. Повторите действие через несколько секунд."""

NETWORK_ERROR_TEXT = """<b>Не удалось связаться с сервисом</b>

Повторите действие через несколько секунд."""

USER_RECOVERABLE_ERROR_TEXT = """<b>Не удалось выполнить действие</b>

Проверьте выбранное состояние и повторите."""

UNKNOWN_ERROR_TEXT = """<b>Что-то пошло не так</b>

Повторите действие."""

UNKNOWN_INPUT_TEXT = """<b>Не понял сообщение</b>

Используйте кнопки интерфейса или откройте главное меню."""

STALE_ACTION_TEXT = """<b>Эта кнопка устарела</b>

Откройте актуальное главное меню и повторите действие."""

TARIFF_EMPTY_TEXT = """<b>Тарифы временно недоступны</b>

Сейчас нет доступных тарифов. Обновите список позже."""

TARIFF_STALE_TEXT = """<b>Тариф больше недоступен</b>

Список тарифов изменился. Обновите его и выберите доступный вариант."""

ORDER_ERROR_TEXT = """<b>Не удалось создать оплату</b>

Запрос не завершился. Повторите действие или вернитесь к тарифам."""

ORDER_CREATING_TEXT = """<b>Создаю оплату</b>

Проверяю актуальный тариф и создаю ссылку на оплату.

Подождите — запрос уже обрабатывается."""


class BotMessagePresenter:
    async def send_message(
        self,
        message: Message,
        text: str,
        *,
        reply_markup: InlineKeyboardMarkup | None = None,
        disable_web_page_preview: bool = True,
    ) -> Message:
        return await message.answer(
            text,
            reply_markup=reply_markup,
            disable_web_page_preview=disable_web_page_preview,
        )

    async def render_callback(
        self,
        callback: CallbackQuery,
        text: str,
        *,
        reply_markup: InlineKeyboardMarkup | None = None,
        disable_web_page_preview: bool = True,
        preserve_source: bool = False,
    ) -> Message | None:
        source = callback.message
        if not isinstance(source, Message):
            if source and callback.bot and source.chat.type == "private" and source.chat.id == callback.from_user.id:
                return await callback.bot.send_message(
                    chat_id=callback.from_user.id, text=text, reply_markup=reply_markup,
                    disable_web_page_preview=disable_web_page_preview,
                )
            return None
        if preserve_source or _requires_new_message(source):
            return await source.answer(
                text,
                reply_markup=reply_markup,
                disable_web_page_preview=disable_web_page_preview,
            )
        return await self.replace_message(
            source, text, reply_markup=reply_markup, disable_web_page_preview=disable_web_page_preview,
        )

    @staticmethod
    async def replace_message(
        message: Message,
        text: str,
        *,
        reply_markup: InlineKeyboardMarkup | None = None,
        disable_web_page_preview: bool = True,
    ) -> Message:
        try:
            await message.edit_text(
                text, reply_markup=reply_markup, disable_web_page_preview=disable_web_page_preview,
            )
        except TelegramBadRequest as exc:
            detail = exc.message.lower()
            if "message is not modified" in detail:
                return message
            if (message.chat.type != "private" or not any(marker in detail for marker in (
                "message to edit not found", "message can't be edited", "message_id_invalid",
            ))):
                raise
            return await message.answer(
                text, reply_markup=reply_markup, disable_web_page_preview=disable_web_page_preview,
            )
        return message


class TelegramBotController:
    def __init__(
        self,
        *,
        backend: BackendApiClient,
        deduplicator: RedisDeduplicator,
        provider: str,
        dedup_ttl_seconds: int,
        presenter: BotMessagePresenter | None = None,
        support_username: str | None = None,
    ) -> None:
        self._backend = backend
        self._support = support_username
        self._deduplicator = deduplicator
        self._dedup_ttl_seconds = dedup_ttl_seconds
        self._presenter = presenter or BotMessagePresenter()
        self._order_flow = OrderFlow(backend=backend, provider=provider)

    def build_router(self) -> Router:
        router = Router()
        # All account, purchase and profile responses belong in the customer's private chat.
        router.message.filter(F.chat.type == "private")
        router.callback_query.filter(F.message.chat.type == "private")

        router.message.register(self.start, Command("start"))
        router.message.register(self.menu, Command("menu"))
        router.message.register(self.menu, F.text == BACK_BUTTON)
        router.message.register(self.plans, Command("plans"))
        router.message.register(self.plans, F.text == CONNECT_BUTTON)
        router.message.register(self.status, Command("status"))
        router.message.register(self.status, F.text == KEYS_BUTTON)
        router.message.register(self.help_message, Command("help"))
        router.message.register(self.help_message, F.text == HELP_BUTTON)
        router.message.register(self.instructions_message, Command("instructions"))
        router.message.register(self.instructions_message, F.text == INSTRUCTIONS_BUTTON)
        router.message.register(self.unknown_message)

        router.callback_query.register(self.home_callback, F.data == "ui2:h")
        router.callback_query.register(self.tariffs_callback, F.data == "ui2:t")
        router.callback_query.register(self.my_vpn_callback, F.data == "ui2:v")
        router.callback_query.register(self.instructions_callback, F.data == "ui2:i")
        router.callback_query.register(self.guide_callback, F.data.startswith("ui2:guide:"))
        router.callback_query.register(self.guide_callback, F.data == "ui2:issue")
        router.callback_query.register(self.guide_callback, F.data.startswith("ui2:issue:"))
        router.callback_query.register(self.qr_callback, F.data.in_({"ui2:qr", "ui2:hide_qr"}))
        router.callback_query.register(self.help_callback, F.data == "ui2:help")
        router.callback_query.register(self.back_callback, F.data.startswith("ui2:b:"))
        router.callback_query.register(self.retry_context_callback, F.data.startswith("ui2:retry:"))
        router.callback_query.register(self.select_tariff_callback, F.data.startswith("ui2:o:"))
        router.callback_query.register(self.location_callback, F.data.startswith("ui2:loc:"))
        router.callback_query.register(self.transition_callback, F.data.startswith("ui2:quote:"))
        router.callback_query.register(self.transition_callback, F.data.startswith("ui2:plan:"))
        router.callback_query.register(self.transition_callback, F.data.startswith("ui2:pc:"))
        router.callback_query.register(self.capacity_callback, F.data.startswith("ui2:watch:"))
        router.callback_query.register(self.capacity_callback, F.data.startswith("ui2:dc:"))
        router.callback_query.register(self.retry_order_callback, F.data.startswith("ui2:r:"))
        router.callback_query.register(self.account_callback, F.data.in_({"ui2:sub", "ui2:periods", "ui2:settings"}))
        router.callback_query.register(self.account_callback, F.data.startswith("ui2:periods:"))
        router.callback_query.register(self.confirm_checkout, F.data.startswith("ui2:ok:"))
        router.callback_query.register(self.message_settings, F.data.startswith("ui2:msg:"))
        if getattr(self._backend, "beta_simulation", False) is True:
            router.callback_query.register(self.payment_callback, F.data.startswith("ui2:simulate:"))
        router.callback_query.register(self.payment_callback, F.data.startswith("ui2:ask:"))
        router.callback_query.register(self.payment_callback, F.data.startswith("ui2:check:"))
        router.callback_query.register(self.payment_callback, F.data == "ui2:orders")
        router.callback_query.register(self.payment_callback, F.data.startswith("ui2:orders:"))

        router.callback_query.register(self.home_callback, F.data == "main_menu")
        router.callback_query.register(self.tariffs_callback, F.data == "tariffs")
        router.callback_query.register(self.my_vpn_callback, F.data == "dashboard")
        router.callback_query.register(self.help_callback, F.data == "help")
        router.callback_query.register(self.instructions_callback, F.data == "instructions")
        router.callback_query.register(self.legacy_buy_callback, F.data.startswith("buy:"))
        router.callback_query.register(self.stale_callback)
        return router

    async def start(self, message: Message) -> None:
        if await self._accept_message(message):
            await self._home_from_message(message)

    async def menu(self, message: Message) -> None:
        if await self._accept_message(message):
            await self._home_from_message(message)

    async def plans(self, message: Message) -> None:
        if await self._accept_message(message):
            await self._tariffs_from_message(message)

    async def status(self, message: Message) -> None:
        if await self._accept_message(message):
            await self._my_vpn_from_message(message)

    async def help_message(self, message: Message) -> None:
        if not await self._accept_message(message):
            return
        await self._presenter.send_message(message, HELP_TEXT, reply_markup=with_support(help_keyboard(), self._support))

    async def instructions_message(self, message: Message) -> None:
        if not await self._accept_message(message):
            return
        await self._presenter.send_message(
            message,
            INSTRUCTIONS_TEXT,
            reply_markup=platform_picker(),
        )

    async def unknown_message(self, message: Message) -> None:
        if not await self._accept_message(message):
            return
        await self._presenter.send_message(
            message,
            UNKNOWN_INPUT_TEXT,
            reply_markup=home_only_keyboard(),
        )

    async def home_callback(self, callback: CallbackQuery) -> None:
        if not await self._accept_callback(callback):
            return
        await self._home_from_callback(callback)

    async def tariffs_callback(self, callback: CallbackQuery) -> None:
        if not await self._accept_callback(callback):
            return
        await self._tariffs_from_callback(callback)

    async def my_vpn_callback(self, callback: CallbackQuery) -> None:
        if not await self._accept_callback(callback):
            return
        await self._my_vpn_from_callback(callback)

    async def help_callback(self, callback: CallbackQuery) -> None:
        if not await self._accept_callback(callback):
            return
        await self._presenter.render_callback(
            callback,
            HELP_TEXT,
            reply_markup=with_support(help_keyboard(), self._support),
            preserve_source=_is_artifact_source(callback),
        )

    async def instructions_callback(self, callback: CallbackQuery) -> None:
        if not await self._accept_callback(callback):
            return
        await self._presenter.render_callback(
            callback,
            INSTRUCTIONS_TEXT,
            reply_markup=platform_picker(),
            preserve_source=_is_artifact_source(callback),
        )

    async def guide_callback(self, callback: CallbackQuery) -> None:
        if not await self._accept_callback(callback):
            return
        parts = (callback.data or "").split(":")
        if parts == ["ui2", "issue"]:
            body, markup = "На каком устройстве возникла проблема?", platform_picker(troubleshoot=True)
        elif len(parts) not in (3, 4) or parts[2] not in PLATFORMS:
            return await self._render_stale_callback(callback)
        elif parts[1] == "guide" and len(parts) == 3:
            body, markup = guide(parts[2])
        elif parts[1] == "issue" and (len(parts) == 3 or parts[3] in STAGES):
            body, markup = problem(parts[2], parts[3] if len(parts) == 4 else None, self._support)
        else:
            return await self._render_stale_callback(callback)
        await self._presenter.render_callback(
            callback, body, reply_markup=markup, preserve_source=_is_artifact_source(callback),
        )

    async def qr_callback(self, callback: CallbackQuery) -> None:
        source = callback.message
        if not isinstance(source, Message) or source.chat.type != "private" or source.chat.id != callback.from_user.id:
            await callback.answer("Откройте «Мой VPN» в личном чате.")
            return
        if not await self._accept_callback(callback):
            return
        if callback.data == "ui2:hide_qr":
            if source.photo and (source.caption or "").startswith(QR_CAPTION):
                try:
                    await source.delete()
                except TelegramBadRequest:
                    await source.answer("Удалите сообщение с QR-кодом вручную.")
            return
        try:
            dashboard = await self._backend.get_dashboard(telegram_id=callback.from_user.id)
            image = await asyncio.to_thread(private_qr, dashboard)
            if not image:
                await source.answer(
                    "Действующий профиль пока недоступен. Проверьте состояние подписки.",
                    reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                        [InlineKeyboardButton(text="Моя подписка", callback_data="ui2:sub")],
                        [InlineKeyboardButton(text="Домой", callback_data="ui2:h")],
                    ]),
                )
                return
            await source.answer_photo(
                photo=BufferedInputFile(image, filename="profile.png"),
                caption=QR_CAPTION + "\n\nОтсканируйте его с другого устройства. Не показывайте код посторонним.",
                protect_content=True,
                reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                    [InlineKeyboardButton(text="Скрыть QR-код", callback_data="ui2:hide_qr")],
                    [InlineKeyboardButton(text="Инструкция", callback_data="ui2:i"),
                     InlineKeyboardButton(text="Домой", callback_data="ui2:h")],
                ]),
            )
        except (ValueError, httpx.HTTPError, TelegramAPIError):
            # Neither the profile nor the image belongs in logs or in a support draft.
            await source.answer("QR-код недоступен. Проверьте текущий профиль в «Мой VPN».",
                                reply_markup=with_support(home_only_keyboard(), self._support))

    async def back_callback(self, callback: CallbackQuery) -> None:
        if not await self._accept_callback(callback):
            return
        route_code = (callback.data or "").removeprefix("ui2:b:")
        if route_code == "h":
            await self._home_from_callback(callback)
            return
        if route_code == "t":
            await self._tariffs_from_callback(callback)
            return
        await self._render_stale_callback(callback)

    async def retry_context_callback(self, callback: CallbackQuery) -> None:
        if not await self._accept_callback(callback):
            return
        context_code = (callback.data or "").removeprefix("ui2:retry:")
        if context_code == "h":
            await self._home_from_callback(callback)
            return
        if context_code == "t":
            await self._tariffs_from_callback(callback)
            return
        if context_code == "v":
            await self._my_vpn_from_callback(callback)
            return
        await self._render_stale_callback(callback)

    async def select_tariff_callback(self, callback: CallbackQuery) -> None:
        if not await self._accept_callback(callback):
            return
        parsed = _parse_order_callback(callback.data, prefix="ui2:o:")
        if parsed is None:
            await self._render_stale_callback(callback)
            return
        tariff_id, intent_id = parsed
        if getattr(self._backend, "capacity_enabled", False) is True:
            target = await self._presenter.render_callback(callback, "Проверяю свободные места…")
            if target:
                await self._show_locations(target, callback.from_user.id, tariff_id, intent_id)
            return
        await self._preview_order(callback, tariff_id, intent_id)

    async def _show_locations(
        self, target: Message, telegram_id: int, tariff_id: int, intent_id: str, *, lost: bool = False,
    ) -> None:
        try:
            offer = await self._backend.capacity_offer(telegram_id, tariff_id)
            if not offer["enabled"]:
                raise RuntimeError("Location selection unavailable")
        except Exception:
            await self._presenter.replace_message(
                target, "Не удалось уточнить наличие мест. Обновите список тарифов.",
                reply_markup=tariff_refresh_keyboard(),
            )
            return
        buttons = []
        for item in offer["locations"][:50]:
            prefix = "Продлить · " if item["renewal"] else ""
            callback_data = f"ui2:loc:{tariff_id}:{item['server_id']}:{intent_id}"
            if item.get("transition"):
                prefix = "Переход · "
                callback_data = f"ui2:quote:{tariff_id}:{item['server_id']}"
            buttons.append([InlineKeyboardButton(text=prefix + item["name"][:48], callback_data=callback_data)])
        message = ("Выберите локацию. Перед сменой тарифа или локации покажем условия и дату перехода."
                   if any(item.get("transition") for item in offer["locations"])
                   else "Выберите локацию. Для новой покупки закрепим место при создании счёта.")
        if lost:
            message = "Это место уже заняли. Счёт не выставлен. Выберите другую локацию."
        if not buttons:
            message = "Сейчас нет свободных мест. Счёт не выставлен."
        if offer.get("paused"):
            message = SALES_PAUSED_TEXT
            buttons.append([InlineKeyboardButton(text="История заказов", callback_data="ui2:orders")])
        elif (not buttons or lost) and offer.get("notifications"):
            buttons.append([InlineKeyboardButton(
                text="Сообщить о свободном месте", callback_data=f"ui2:watch:{tariff_id}",
            )])
        buttons.append([InlineKeyboardButton(text="К тарифам", callback_data="ui2:t")])
        await self._presenter.replace_message(target, message, reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons))

    async def capacity_callback(self, callback: CallbackQuery) -> None:
        if not await self._accept_callback(callback):
            return
        parts = (callback.data or "").split(":")
        watch = len(parts) == 3 and parts[1] == "watch"
        if (not watch and (len(parts) != 4 or parts[1] != "dc" or parts[3] not in ("wait", "ask", "refund"))
                or not parts[2].isascii() or not parts[2].isdecimal() or not 0 < int(parts[2]) < 2**63):
            return await self._render_stale_callback(callback)
        number = int(parts[2])
        target = await self._presenter.render_callback(
            callback, "Уточняю статус…", preserve_source=_is_artifact_source(callback),
        )
        if target is None:
            return
        rows = []
        try:
            if watch:
                await self._backend.notify_seat(callback.from_user.id, number)
                message = "Напишем один раз, когда появится место. Для брони нужно будет выбрать локацию."
                rows.append([InlineKeyboardButton(text="К тарифам", callback_data="ui2:t")])
            else:
                if parts[3] == "ask":
                    message = f"Остановить выдачу по заказу №{number} и передать заявку на возврат сотруднику?"
                    rows.append([InlineKeyboardButton(
                        text="Да, запросить возврат", callback_data=f"ui2:dc:{number}:refund",
                    )])
                else:
                    await self._backend.delivery_choice(callback.from_user.id, number, parts[3])
                    message = ("Остаётесь в очереди. Срок начнётся после выдачи доступа."
                               if parts[3] == "wait" else "Выдача остановлена. Запрос на возврат передан сотруднику.")
                rows.append([InlineKeyboardButton(text="Посмотреть заказ", callback_data=f"ui2:check:{number}")])
        except (httpx.HTTPError, ValueError):
            message = "Статус мог измениться. Проверьте заказ или обновите список тарифов."
            rows = [[InlineKeyboardButton(text="История заказов", callback_data="ui2:orders"),
                     InlineKeyboardButton(text="Тарифы", callback_data="ui2:t")]]
        rows.append([InlineKeyboardButton(text="Главное меню", callback_data="ui2:h")])
        await self._presenter.replace_message(target, message, reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))

    async def transition_callback(self, callback: CallbackQuery) -> None:
        if not await self._accept_callback(callback):
            return
        parts = (callback.data or "").split(":")
        user = callback.from_user.id
        if len(parts) == 3 and parts[1] == "plan":
            try:
                key = UUID(parts[2]).hex
                quote = await self._backend.transition_detail(user, key)
            except (ValueError, httpx.HTTPError):
                return await self._render_stale_callback(callback)
            return await self._create_order(
                callback, tariff_id=quote["tariff_id"], server_id=quote["server_id"],
                intent_id=key, transition_id=key,
            )
        quote_request = len(parts) == 4 and parts[1] == "quote"
        decision = len(parts) == 5 and parts[1] == "pc" and parts[4] in {"agree", "ask", "refund"}
        if not (quote_request or decision) or any(
            not x.isascii() or not x.isdecimal() or not 0 < int(x) < 2**63 for x in parts[2:4]
        ):
            return await self._render_stale_callback(callback)
        target = await self._presenter.render_callback(
            callback, "Уточняю условия…", preserve_source=_is_artifact_source(callback),
        )
        if target is None:
            return
        first, second = int(parts[2]), int(parts[3])
        rows = []
        try:
            if quote_request:
                offer = await self._backend.transition_quote(user, first, second)
                end = datetime.fromisoformat(offer["switch_at"]).astimezone(UTC)
                days, rest = divmod(offer["remaining_seconds"], 86400)
                amount = escape(_format_price(offer["amount_minor"], offer["currency"]))
                route = ("Текущий профиль сохранится." if offer["reuse"] else
                         "Получите новый профиль. Место проверим в день перехода. Срок начнётся после выдачи.")
                message = (
                    f"<b>Переход после окончания подписки</b>\n\n"
                    f"Сейчас — {escape(offer['current_name'])}. Осталось {days} дн. {rest//3600} ч. {rest%3600//60} мин.\n"
                    f"Новый тариф — {escape(offer['new_name'])}, {_format_period(offer['days'])}.\n"
                    f"Локация — {escape(offer['location'])}.\n"
                    f"К оплате — <b>{amount}</b>.\n"
                    f"Переход — {end:%d.%m.%Y %H:%M} UTC.\n\n{route}"
                )
                rows.append([InlineKeyboardButton(
                    text=f"Подтвердить и перейти к оплате · {_format_price(offer['amount_minor'], offer['currency'])}",
                    callback_data=f"ui2:plan:{UUID(offer['transition_id']).hex}",
                )])
            elif parts[4] == "ask":
                message = f"Остановить переход по заказу №{first} и передать заявку на возврат сотруднику? Текущий тариф сохранится."
                rows.append([InlineKeyboardButton(
                    text="Да, запросить возврат", callback_data=f"ui2:pc:{first}:{second}:refund",
                )])
            else:
                status = await self._backend.transition_decision(user, first, second, parts[4])
                message = {
                    "scheduled": "Новая дата подтверждена.",
                    "refund_requested": "Переход остановлен. Сотрудник получил заявку на возврат.",
                    "applied": "Переход начался. Проверьте доступ в заказе.",
                    "retry": "Условия подтверждены. Ждём готовности сервера.",
                }.get(status, "Условия изменились. Проверьте актуальную версию заказа.")
        except (httpx.HTTPError, ValueError):
            message = "Не удалось подтвердить переход. Проверьте ранее созданные заказы или заново выберите тариф."
        if decision:
            rows.append([InlineKeyboardButton(text="Посмотреть заказ", callback_data=f"ui2:check:{first}")])
        rows.append([InlineKeyboardButton(text="К тарифам", callback_data="ui2:t"),
                     InlineKeyboardButton(text="История заказов", callback_data="ui2:orders")])
        await self._presenter.replace_message(target, message, reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))

    async def location_callback(self, callback: CallbackQuery) -> None:
        if not await self._accept_callback(callback):
            return
        parts = (callback.data or "").split(":")
        if len(parts) != 5 or not parts[3].isascii() or not parts[3].isdecimal() or not 0 < int(parts[3]) < 2**63:
            return await self._render_stale_callback(callback)
        parsed = _parse_order_callback(f"ui2:o:{parts[2]}:{parts[4]}", prefix="ui2:o:")
        if not parsed:
            return await self._render_stale_callback(callback)
        await self._preview_order(callback, parsed[0], parsed[1], server_id=int(parts[3]))

    async def retry_order_callback(self, callback: CallbackQuery) -> None:
        if not await self._accept_callback(callback):
            return
        parsed = _parse_order_callback(callback.data, prefix="ui2:r:")
        if parsed is None:
            await self._render_stale_callback(callback)
            return
        tariff_id, intent_id = parsed
        await self._preview_order(callback, tariff_id, intent_id)

    async def account_callback(self, callback: CallbackQuery) -> None:
        if not await self._accept_callback(callback):
            return
        data = callback.data or ""
        if data == "ui2:settings":
            if getattr(self._backend, "messages_enabled", False) is True:
                await self._preferences(callback, "open")
            else:
                await self._presenter.render_callback(
                    callback, "<b>Настройки</b>\n\nУведомления пока выключены. "
                    "Проверить состояние заказа можно в разделе «Платежи».",
                    reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                        [InlineKeyboardButton(text="Платежи", callback_data="ui2:orders")],
                        [InlineKeyboardButton(text="Домой", callback_data="ui2:h")],
                    ]), preserve_source=_is_artifact_source(callback),
                )
            return
        before = None
        if data.startswith("ui2:periods:"):
            raw = data.removeprefix("ui2:periods:")
            if not raw.isascii() or not raw.isdecimal() or len(raw) > 19 or not 0 < int(raw) < 2**63:
                return await self._render_stale_callback(callback)
            before = int(raw)
        target = await self._presenter.render_callback(
            callback, "Обновляю данные…", preserve_source=_is_artifact_source(callback),
        )
        if target is None:
            return
        try:
            if data == "ui2:sub":
                body, markup = subscription_view(await self._backend.get_dashboard(telegram_id=callback.from_user.id))
            else:
                body, markup = period_view(await self._backend.period_history(callback.from_user.id, before))
        except (ValueError, httpx.HTTPError):
            body = "Данные временно недоступны. Подписка и заказы сохранены."
            markup = with_support(InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text="Повторить", callback_data=data)],
                [InlineKeyboardButton(text="Домой", callback_data="ui2:h")],
            ]), self._support)
        await self._presenter.replace_message(target, body, reply_markup=markup)

    async def _preview_order(
        self, callback: CallbackQuery, tariff_id: int, intent_id: str, server_id: int | None = None,
    ) -> None:
        target = await self._presenter.render_callback(
            callback, "Уточняю условия…", preserve_source=_is_artifact_source(callback),
        )
        if target is None:
            return
        try:
            tariffs = await self._backend.list_tariffs()
            tariff = next((item for item in tariffs if item.tariff_id == tariff_id and item.is_enabled), None)
            if not tariff:
                return await self._presenter.replace_message(target, TARIFF_STALE_TEXT, reply_markup=tariff_refresh_keyboard())
            location = None
            if server_id:
                offer = await self._backend.capacity_offer(callback.from_user.id, tariff_id, server_id)
                place = next((item for item in offer["locations"] if item["server_id"] == server_id), None)
                if not place or place.get("transition"):
                    return await self._show_locations(target, callback.from_user.id, tariff_id, intent_id)
                location = place["name"]
            body, markup = payment_preview(callback.from_user.id, tariff, intent_id, server_id, location)
        except (ValueError, httpx.HTTPError):
            body, markup = "Не удалось уточнить условия. Новый счёт не выставлен.", tariff_refresh_keyboard()
        await self._presenter.replace_message(target, body, reply_markup=markup)

    async def confirm_checkout(self, callback: CallbackQuery) -> None:
        if not await self._accept_callback(callback):
            return
        terms = parse_confirmation(callback.data or "")
        if not terms:
            return await self._render_stale_callback(callback)
        tariff_id, server_id, intent, tag = terms
        await self._create_order(
            callback, tariff_id=tariff_id, server_id=server_id, intent_id=intent, confirmed_offer=tag,
        )

    async def message_settings(self, callback: CallbackQuery) -> None:
        if not await self._accept_callback(callback):
            return
        if getattr(self._backend, "messages_enabled", False) is not True:
            await self._home_from_callback(callback)
            return
        await self._preferences(callback, (callback.data or "").removeprefix("ui2:msg:"))

    async def _preferences(self, callback: CallbackQuery, action: str) -> None:
        try:
            changes = preference_change(action)
            prefs = await self._backend.notifications(callback.from_user.id, changes)
            body, markup = notification_view(prefs, action)
        except (ValueError, httpx.HTTPError):
            body = "Не удалось обновить настройки. Откройте их ещё раз, чтобы увидеть текущее состояние."
            markup = notifications_entry(home_only_keyboard())
        await self._presenter.render_callback(callback, body, reply_markup=markup, preserve_source=_is_artifact_source(callback))

    async def payment_callback(self, callback: CallbackQuery) -> None:
        if not await self._accept_callback(callback):
            return
        parts = (callback.data or "").split(":")
        raw = parts[2] if len(parts) == 3 else ""
        simulate = parts[:2] == ["ui2", "simulate"] and getattr(self._backend, "beta_simulation", False) is True
        if parts != ["ui2", "orders"] and (
            len(parts) != 3 or (not simulate and parts[:2] not in (["ui2", "check"], ["ui2", "orders"], ["ui2", "ask"]))
            or not raw.isascii() or not raw.isdecimal() or len(raw) > 19 or not 0 < int(raw) < 2**63
        ):
            await self._render_stale_callback(callback)
            return
        number = int(raw) if raw else None
        order_id = number if simulate or parts[1] in {"check", "ask"} else None
        target = await self._presenter.render_callback(
            callback, "Проверяю оплату…" if order_id else "Загружаю заказы…",
            preserve_source=_is_artifact_source(callback),
        )
        if target is None:
            return
        try:
            if simulate and order_id:
                await self._backend.simulate_payment(callback.from_user.id, order_id, callback.id)
                body = f"Тестовая оплата №{order_id} принята. Списаний нет. Проверить выдачу можно через несколько секунд."
                keyboard = payment_dev_local_keyboard(order_id)
            elif order_id:
                if parts[1] == "ask":
                    await self._backend.request_support(callback.from_user.id, order_id, callback.id)
                result = await self._backend.check_order(
                    telegram_id=callback.from_user.id, order_id=order_id, request_id=callback.id,
                )
                body, keyboard = order_view(result)
            else:
                history = await self._backend.order_history(telegram_id=callback.from_user.id, before=number)
                body, keyboard = history_view(history)
        except httpx.HTTPStatusError as exc:
            body, keyboard = retry_view(
                order_id, missing=exc.response.status_code == 404, support_username=self._support,
            )
        except (httpx.HTTPError, ValueError):
            body, keyboard = retry_view(order_id, support_username=self._support)
        await self._presenter.replace_message(target, body, reply_markup=keyboard)

    async def legacy_buy_callback(self, callback: CallbackQuery) -> None:
        if not await self._accept_callback(callback):
            return
        target = await self._presenter.render_callback(
            callback,
            TARIFF_LOADING_TEXT,
            reply_markup=route_loading_keyboard(),
            preserve_source=_is_artifact_source(callback),
        )
        if target is None:
            return
        try:
            await self._backend.list_tariffs()
        except Exception as exc:
            logger.exception("Telegram UI v2 legacy tariff migration failed")
            await self._presenter.replace_message(
                target,
                _backend_failure_text(exc),
                reply_markup=with_support(backend_error_keyboard("t"), self._support),
            )
            return
        await self._presenter.replace_message(
            target,
            TARIFF_STALE_TEXT,
            reply_markup=tariff_refresh_keyboard(),
        )

    async def stale_callback(self, callback: CallbackQuery) -> None:
        if not await self._accept_callback(callback):
            return
        await self._render_stale_callback(callback)

    async def _home_from_message(self, message: Message) -> None:
        target = await self._presenter.send_message(message, HOME_LOADING_TEXT)
        try:
            await self._register_message_user(message)
            dashboard = await self._backend.get_dashboard(telegram_id=message.from_user.id)
        except Exception as exc:
            logger.exception("Telegram UI v2 home route failed")
            await self._presenter.replace_message(
                target,
                _backend_failure_text(exc),
                reply_markup=with_support(backend_error_keyboard("h"), self._support),
            )
            return
        text, _ = _home_screen(dashboard)
        keyboard = account_navigation(dashboard)
        await self._presenter.replace_message(target, text, reply_markup=keyboard)

    async def _home_from_callback(self, callback: CallbackQuery) -> None:
        target = await self._presenter.render_callback(
            callback,
            HOME_LOADING_TEXT,
            preserve_source=_is_artifact_source(callback),
        )
        if target is None:
            return
        try:
            await self._register_callback_user(callback)
            dashboard = await self._backend.get_dashboard(telegram_id=callback.from_user.id)
        except Exception as exc:
            logger.exception("Telegram UI v2 home callback route failed")
            await self._presenter.replace_message(
                target,
                _backend_failure_text(exc),
                reply_markup=with_support(backend_error_keyboard("h"), self._support),
            )
            return
        text, _ = _home_screen(dashboard)
        keyboard = account_navigation(dashboard)
        await self._presenter.replace_message(target, text, reply_markup=keyboard)

    async def _tariffs_from_message(self, message: Message) -> None:
        target = await self._presenter.send_message(
            message,
            TARIFF_LOADING_TEXT,
            reply_markup=route_loading_keyboard(),
        )
        try:
            await self._register_message_user(message)
            tariffs = _enabled_tariffs(await self._backend.list_tariffs())
        except Exception as exc:
            logger.exception("Telegram UI v2 tariff route failed")
            await self._presenter.replace_message(
                target,
                _backend_failure_text(exc),
                reply_markup=with_support(backend_error_keyboard("t"), self._support),
            )
            return
        await self._render_tariffs(target, telegram_id=message.from_user.id, tariffs=tariffs)

    async def _tariffs_from_callback(self, callback: CallbackQuery) -> None:
        target = await self._presenter.render_callback(
            callback,
            TARIFF_LOADING_TEXT,
            reply_markup=route_loading_keyboard(),
            preserve_source=_is_artifact_source(callback),
        )
        if target is None:
            return
        try:
            await self._register_callback_user(callback)
            tariffs = _enabled_tariffs(await self._backend.list_tariffs())
        except Exception as exc:
            logger.exception("Telegram UI v2 tariff callback route failed")
            await self._presenter.replace_message(
                target,
                _backend_failure_text(exc),
                reply_markup=with_support(backend_error_keyboard("t"), self._support),
            )
            return
        await self._render_tariffs(target, telegram_id=callback.from_user.id, tariffs=tariffs)

    async def _render_tariffs(
        self,
        target: Message,
        *,
        telegram_id: int,
        tariffs: list[TariffResponse],
    ) -> None:
        if not tariffs:
            await self._presenter.replace_message(
                target,
                TARIFF_EMPTY_TEXT,
                reply_markup=tariff_refresh_keyboard(),
            )
            return
        intent_ids = {tariff.tariff_id: _new_intent_id() for tariff in tariffs}
        await self._presenter.replace_message(
            target,
            _tariffs_text(tariffs),
            reply_markup=tariffs_keyboard(tariffs, intent_ids),
        )

    async def _my_vpn_from_message(self, message: Message) -> None:
        target = await self._presenter.send_message(
            message,
            MY_VPN_LOADING_TEXT,
            reply_markup=route_loading_keyboard(),
        )
        try:
            await self._register_message_user(message)
            dashboard = await self._backend.get_dashboard(telegram_id=message.from_user.id)
        except Exception as exc:
            logger.exception("Telegram UI v2 My VPN route failed")
            await self._presenter.replace_message(
                target,
                _backend_failure_text(exc),
                reply_markup=with_support(backend_error_keyboard("v"), self._support),
            )
            return
        text, keyboard = _my_vpn_screen(dashboard)
        await self._presenter.replace_message(target, text, reply_markup=keyboard)

    async def _my_vpn_from_callback(self, callback: CallbackQuery) -> None:
        target = await self._presenter.render_callback(
            callback,
            MY_VPN_LOADING_TEXT,
            reply_markup=route_loading_keyboard(),
            preserve_source=True,
        )
        if target is None:
            return
        try:
            await self._register_callback_user(callback)
            dashboard = await self._backend.get_dashboard(telegram_id=callback.from_user.id)
        except Exception as exc:
            logger.exception("Telegram UI v2 My VPN callback route failed")
            await self._presenter.replace_message(
                target,
                _backend_failure_text(exc),
                reply_markup=with_support(backend_error_keyboard("v"), self._support),
            )
            return
        text, keyboard = _my_vpn_screen(dashboard)
        await self._presenter.replace_message(target, text, reply_markup=keyboard)

    async def _create_order(
        self,
        callback: CallbackQuery,
        *,
        tariff_id: int,
        intent_id: str,
        server_id: int | None = None,
        transition_id: str | None = None,
        confirmed_offer: str | None = None,
    ) -> None:
        target = await self._presenter.render_callback(
            callback,
            ORDER_CREATING_TEXT,
            preserve_source=_is_artifact_source(callback),
        )
        if target is None:
            return
        try:
            await self._register_callback_user(callback)
            result = await self._order_flow.create_or_retry(
                telegram_id=callback.from_user.id,
                tariff_id=tariff_id,
                intent_id=intent_id,
                server_id=server_id,
                **({"transition_id": transition_id} if transition_id else {}),
                **({"confirmed_offer": confirmed_offer} if confirmed_offer else {}),
                username=callback.from_user.username,
                name_or_nick=_display_name(callback),
            )
        except OfferChanged:
            await self._presenter.replace_message(
                target, "Цена или условия изменились. Новый счёт не создан. Выберите актуальный тариф.",
                reply_markup=tariff_refresh_keyboard(),
            )
            return
        except SalesPaused:
            await self._presenter.replace_message(
                target, SALES_PAUSED_TEXT,
                reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                    [InlineKeyboardButton(text="Текущий профиль", callback_data="ui2:v")],
                    [InlineKeyboardButton(text="История заказов", callback_data="ui2:orders")],
                ]),
            )
            return
        except CapacityUnavailable:
            await self._show_locations(target, callback.from_user.id, tariff_id, intent_id, lost=True)
            return
        except httpx.HTTPStatusError as exc:
            if transition_id and exc.response.status_code == 409:
                await self._presenter.replace_message(
                    target, "Условия перехода изменились или предложение истекло. Выберите тариф заново и проверьте дату и цену.",
                    reply_markup=tariff_refresh_keyboard(),
                )
            else:
                await self._presenter.replace_message(
                    target, "Проверьте статус заказа перед повторной оплатой.",
                    reply_markup=with_support(InlineKeyboardMarkup(inline_keyboard=[
                        [InlineKeyboardButton(text="Проверить заказ", callback_data="ui2:orders")],
                        [InlineKeyboardButton(text="Тарифы", callback_data="ui2:t")],
                    ]), self._support),
                )
            return
        except TariffUnavailableError:
            await self._presenter.replace_message(
                target,
                TARIFF_STALE_TEXT,
                reply_markup=tariff_refresh_keyboard(),
            )
            return
        except Exception:
            logger.exception("Telegram UI v2 create order failed")
            await self._presenter.replace_message(
                target,
                ORDER_ERROR_TEXT,
                reply_markup=with_support(InlineKeyboardMarkup(inline_keyboard=[
                    [InlineKeyboardButton(text="Проверить заказ", callback_data="ui2:orders")],
                    [InlineKeyboardButton(text="Повторить запрос", callback_data=(
                        f"ui2:plan:{transition_id}" if transition_id else f"ui2:loc:{tariff_id}:{server_id}:{intent_id}"
                    ))],
                ]) if server_id else order_error_keyboard(tariff_id, intent_id), self._support),
            )
            return

        await self._render_payment_artifact(target, result.order)

    async def _render_payment_artifact(
        self,
        target: Message,
        order: BotCreateOrderResponse,
    ) -> None:
        if order.provider == "dummy" and getattr(self._backend, "beta_simulation", False) is True:
            number = order.payment_order_id
            await self._presenter.replace_message(
                target,
                f"<b>Закрытая бета · заказ №{number}</b>\n\n"
                "Тестовая оплата без списания денег. Профиль учебный, подключения к интернету не будет.",
                reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                    [InlineKeyboardButton(text="Подтвердить без списания", callback_data=f"ui2:simulate:{number}")],
                    [InlineKeyboardButton(text="К заказу", callback_data=f"ui2:check:{number}")],
                ]),
            )
            return
        payment_url = order.payment_url
        if not payment_url:
            await self._presenter.replace_message(
                target,
                _payment_url_unavailable_text(order),
                reply_markup=with_support(
                    payment_unavailable_keyboard(order.payment_order_id), self._support, order.payment_order_id,
                ),
            )
            return
        if _is_local_url(payment_url):
            if _backend_is_production(self._backend):
                await self._presenter.replace_message(
                    target,
                    _payment_url_unavailable_text(order),
                    reply_markup=with_support(
                        payment_unavailable_keyboard(order.payment_order_id), self._support, order.payment_order_id,
                    ),
                )
                return
            await self._presenter.replace_message(
                target,
                _payment_dev_local_text(order),
                reply_markup=payment_dev_local_keyboard(order.payment_order_id),
            )
            return
        if not _is_valid_external_url(payment_url):
            await self._presenter.replace_message(
                target,
                _payment_url_unavailable_text(order),
                reply_markup=with_support(
                    payment_unavailable_keyboard(order.payment_order_id), self._support, order.payment_order_id,
                ),
            )
            return
        await self._presenter.replace_message(
            target,
            _payment_ready_text(order),
            reply_markup=payment_ready_keyboard(
                payment_url,
                order.amount_minor,
                order.currency,
                order.payment_order_id,
            ),
        )

    async def _render_stale_callback(self, callback: CallbackQuery) -> None:
        try:
            dashboard = await self._backend.get_dashboard(telegram_id=callback.from_user.id)
            summary, _ = _home_screen(dashboard)
            body = "Эта кнопка устарела. Показываю текущее состояние.\n\n" + summary
            markup = account_navigation(dashboard)
        except (ValueError, httpx.HTTPError, AttributeError):
            body, markup = STALE_ACTION_TEXT, home_only_keyboard()
        await self._presenter.render_callback(
            callback, body, reply_markup=markup, preserve_source=_is_artifact_source(callback),
        )

    async def _register_message_user(self, message: Message) -> None:
        await self._backend.register_user(
            telegram_id=message.from_user.id,
            username=message.from_user.username,
            name_or_nick=_display_name(message),
        )

    async def _register_callback_user(self, callback: CallbackQuery) -> None:
        await self._backend.register_user(
            telegram_id=callback.from_user.id,
            username=callback.from_user.username,
            name_or_nick=_display_name(callback),
        )

    async def _accept_message(self, message: Message) -> bool:
        return await self._deduplicator.ensure_once(
            key=f"telegram:message:{message.chat.id}:{message.message_id}",
            ttl_seconds=self._dedup_ttl_seconds,
        )

    async def _accept_callback(self, callback: CallbackQuery) -> bool:
        # UI contract: acknowledge Telegram before Redis/backend/network work.
        try:
            await callback.answer()
        except TelegramBadRequest as exc:
            if "query is too old" not in exc.message.lower() and "query id is invalid" not in exc.message.lower():
                raise
            await self._render_stale_callback(callback)
            return False
        return await self._deduplicator.ensure_once(
            key=f"telegram:callback:{callback.from_user.id}:{callback.id}",
            ttl_seconds=self._dedup_ttl_seconds,
        )


def setup_router(
    backend: BackendApiClient,
    deduplicator: RedisDeduplicator,
    provider: str,
    dedup_ttl_seconds: int,
    support_username: str | None = None,
) -> Router:
    return TelegramBotController(
        backend=backend,
        deduplicator=deduplicator,
        provider=provider,
        dedup_ttl_seconds=dedup_ttl_seconds,
        support_username=support_username,
    ).build_router()


def _paid_term(dashboard: BotDashboardResponse) -> str:
    subscription = dashboard.subscription
    if subscription is None:
        return ""
    until = subscription.access_until or subscription.expires_at
    text = f"Оплачено до <b>{escape(_format_datetime(until))}</b>"
    if dashboard.expiry_sync and dashboard.expiry_sync.status == "confirmed":
        text += "\nСервер подтвердил срок VPN."
    if dashboard.next_starts_at:
        text += f"\nСледующий период с <b>{escape(_format_datetime(dashboard.next_starts_at))}</b>"
    return text


def _pending_expiry(
    dashboard: BotDashboardResponse, *, show_key: bool,
) -> tuple[str, InlineKeyboardMarkup] | None:
    sync, vpn = dashboard.expiry_sync, dashboard.vpn_configuration
    if not sync or sync.status == "confirmed" or not vpn or not vpn.uri:
        return None
    lines = ["<b>Оплата подтверждена</b>", "", _paid_term(dashboard)]
    if sync.server_until:
        lines.append(f"Последний срок на сервере — <b>{escape(_format_datetime(sync.server_until))}</b>")
    if sync.status == "needs_review":
        lines.append("Срок VPN требует проверки. Обратитесь в поддержку.")
    else:
        lines.append("Сервер ещё не подтвердил новый срок VPN. Повторно платить не нужно.")
    lines.append("Существующий ключ сохранён.")
    if show_key:
        lines.extend(["", "<b>Ключ подключения</b>", f"<code>{escape(vpn.uri)}</code>"])
    return "\n".join(lines), expiry_pending_keyboard(
        support_username=sync.support_username, on_home=not show_key,
    )


def _home_screen(
    dashboard: BotDashboardResponse,
) -> tuple[str, InlineKeyboardMarkup]:
    if dashboard.subscription is None:
        if dashboard.account and dashboard.account.latest_status == "paused":
            return "<b>Подписка на паузе</b>\n\nУточните условия возобновления в поддержке.", home_inactive_keyboard()
        if dashboard.account and dashboard.account.delivery_order_id:
            return (f"<b>Заказ №{dashboard.account.delivery_order_id}</b>\n\n"
                    "Оплата получена. Проверьте статус выдачи в заказе. Повторно платить не нужно.",
                    home_active_pending_keyboard())
        if dashboard.next_starts_at:
            return _scheduled_access(dashboard.next_starts_at), home_inactive_keyboard()
        return (
            "<b>Soter VPN</b>\n\n"
            "Активной подписки сейчас нет.\n\n"
            "Выберите тариф — после оплаты бот подготовит ключ подключения.",
            home_inactive_keyboard(),
        )
    if pending := _pending_expiry(dashboard, show_key=False):
        return pending
    term = _paid_term(dashboard)
    vpn = dashboard.vpn_configuration
    if vpn is not None and vpn.uri:
        return (
            "<b>VPN активен</b>\n\n"
            f"{term}\n"
            "Ключ подключения готов.",
            home_active_ready_keyboard(),
        )
    return (
        "<b>Подписка активна</b>\n\n"
        f"{term}\n"
        "Ключ подключения пока не готов.",
        home_active_pending_keyboard(),
    )


def _scheduled_access(starts_at: datetime) -> str:
    return (
        "<b>Доступ запланирован</b>\n\n"
        f"Начало оплаченного периода — <b>{escape(_format_datetime(starts_at))}</b>.\n"
        "До этого времени подключение недоступно."
    )


def _my_vpn_screen(
    dashboard: BotDashboardResponse,
) -> tuple[str, InlineKeyboardMarkup]:
    if dashboard.subscription is None:
        if dashboard.next_starts_at:
            return _scheduled_access(dashboard.next_starts_at), my_vpn_inactive_keyboard()
        return (
            "<b>Мой VPN</b>\n\n"
            "Активной подписки сейчас нет.\n\n"
            "Выберите тариф, чтобы получить ключ подключения.",
            my_vpn_inactive_keyboard(),
        )
    if pending := _pending_expiry(dashboard, show_key=True):
        return pending
    term = _paid_term(dashboard)
    vpn = dashboard.vpn_configuration
    if vpn is not None and vpn.uri:
        return (
            "<b>VPN активен</b>\n\n"
            f"{term}\n\n"
            "<b>Ключ подключения</b>\n"
            f"<code>{escape(vpn.uri)}</code>\n\n"
            "Выберите устройство, чтобы открыть инструкцию по подключению.",
            my_vpn_ready_keyboard(),
        )
    return (
        "<b>Подписка активна</b>\n\n"
        f"{term}\n\n"
        "Ключ подключения пока не готов. Обновите статус позже.",
        my_vpn_pending_keyboard(),
    )


def _tariffs_text(tariffs: list[TariffResponse]) -> str:
    blocks: list[str] = []
    for tariff in tariffs:
        block_lines = [
            f"<b>{escape(tariff.tariff_name)}</b>",
            (
                f"{escape(_format_price(tariff.price_minor, tariff.currency))} · "
                f"{_format_period(tariff.period_days)}"
            ),
        ]
        if tariff.description and tariff.description.strip():
            block_lines.append(escape(tariff.description.strip()))
        blocks.append("\n".join(block_lines))
    return (
        "<b>Выберите тариф</b>\n\n"
        "После оплаты доступ активируется автоматически. "
        "Ключ подключения появится в разделе «Мой VPN».\n\n"
        + "\n\n".join(blocks)
    )


def _payment_ready_text(order: BotCreateOrderResponse) -> str:
    duration = f"Длительность · {order.period_days} дн.\n" if order.period_days else ""
    hold = ""
    if order.switch_at:
        hold = f"Переход после оплаченного срока — {order.switch_at.astimezone(UTC):%d.%m.%Y %H:%M} UTC.\n\n"
    if order.reserved_until:
        hold = f"Место забронировано до {order.reserved_until.astimezone(UTC):%d.%m %H:%M} UTC.\n\n"
    return (
        f"<b>Заказ #{order.payment_order_id}</b>\n\n"
        f"Тариф · {escape(order.tariff_name)}\n"
        f"{duration}К оплате · <b>{escape(_format_price(order.amount_minor, order.currency))}</b>\n\n"
        f"{hold}1. Откройте страницу оплаты.\n"
        "2. Вернитесь в бот и нажмите «Проверить оплату»."
    )


def _payment_url_unavailable_text(order: BotCreateOrderResponse) -> str:
    return (
        "<b>Не удалось открыть оплату</b>\n\n"
        f"Заказ #{order.payment_order_id} создан, но ссылка на оплату недоступна.\n\n"
        "Нажмите «Проверить оплату», прежде чем оформлять новый заказ."
    )


def _payment_dev_local_text(order: BotCreateOrderResponse) -> str:
    return (
        "<b>Тестовая оплата</b>\n\n"
        "Локальная ссылка недоступна из Telegram-клиента:\n"
        f"<code>{escape(order.payment_url or '')}</code>\n\n"
        "Откройте её вручную в среде разработки."
    )


def _parse_order_callback(data: str | None, *, prefix: str) -> tuple[int, str] | None:
    if not data or not data.startswith(prefix):
        return None
    parts = data[len(prefix) :].split(":")
    if len(parts) != 2:
        return None
    tariff_raw, intent_id = parts
    if not tariff_raw.isascii() or not tariff_raw.isdecimal() or not 0 < int(tariff_raw) < 2**63 or len(intent_id) != 10:
        return None
    allowed = set(string.ascii_letters + string.digits + "_-")
    if any(char not in allowed for char in intent_id):
        return None
    return int(tariff_raw), intent_id


def _new_intent_id() -> str:
    alphabet = string.ascii_letters + string.digits + "_-"
    return "".join(secrets.choice(alphabet) for _ in range(10))


def _enabled_tariffs(tariffs: list[TariffResponse]) -> list[TariffResponse]:
    return [tariff for tariff in tariffs if tariff.is_enabled]


def _display_name(message_or_callback: Message | CallbackQuery) -> str:
    user = message_or_callback.from_user
    joined = " ".join(
        part for part in (user.first_name or "", user.last_name or "") if part
    ).strip()
    return joined or user.username or f"telegram-{user.id}"


def _format_price(price_minor: int, currency: str) -> str:
    amount = price_minor / 100
    return f"{int(amount)} {currency}" if amount.is_integer() else f"{amount:.2f} {currency}"


def _format_period(period_days: int) -> str:
    last_two = period_days % 100
    last = period_days % 10
    if 11 <= last_two <= 14:
        suffix = "дней"
    elif last == 1:
        suffix = "день"
    elif 2 <= last <= 4:
        suffix = "дня"
    else:
        suffix = "дней"
    return f"{period_days} {suffix}"


def _format_datetime(value: datetime) -> str:
    aware = (
        value
        if value.tzinfo is not None and value.utcoffset() is not None
        else value.replace(tzinfo=UTC)
    )
    offset = aware.strftime("%z")
    offset_display = f"{offset[:3]}:{offset[3:]}" if offset else "+00:00"
    return f"{aware.strftime('%d.%m.%Y %H:%M')} UTC{offset_display}"


def _backend_failure_text(exc: Exception) -> str:
    if isinstance(exc, (httpx.TimeoutException, httpx.NetworkError)):
        return NETWORK_ERROR_TEXT
    if isinstance(exc, httpx.HTTPStatusError):
        status_code = exc.response.status_code
        if 400 <= status_code < 500:
            return USER_RECOVERABLE_ERROR_TEXT
        return BACKEND_ERROR_TEXT
    return UNKNOWN_ERROR_TEXT


def _is_local_url(url: str) -> bool:
    parsed = urlparse(url)
    return parsed.hostname in {"localhost", "127.0.0.1", "::1"}


def _is_valid_external_url(url: str) -> bool:
    parsed = urlparse(url)
    return parsed.scheme in {"http", "https"} and bool(parsed.netloc) and not _is_local_url(url)


def _backend_is_production(backend: BackendApiClient) -> bool:
    settings: Any = getattr(backend, "_settings", None)
    return bool(getattr(settings, "is_production", True))


def _requires_new_message(message: Message) -> bool:
    return message.text is None


def _is_artifact_source(callback: CallbackQuery) -> bool:
    message = callback.message
    if not isinstance(message, Message):
        return False
    text = message.text or message.caption or ""
    artifact_headers = (
        "Заказ #",
        "🧾 Заказ #",
        "Не удалось открыть оплату",
        "Тестовая оплата",
        "Оплата ещё не подтверждена",
    )
    return text.startswith(QR_CAPTION) or "vless://" in text or any(text.startswith(header) for header in artifact_headers)
