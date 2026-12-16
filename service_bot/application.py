"""Transactional application boundary. No Telegram SDK dependencies."""

import re
from dataclasses import dataclass, replace

import cycle_admin
import dialog_view
import group_replies
import orders
import payment_promises
import payment_requests
import shift_admin
import shop
import shop_views
import staff_controls
import support
import views
from config import Config
from storage import (
    anchor,
    has_button,
    menu_source,
    queue,
    row,
    rows,
    screen,
    select,
)
from vpn_bridge import devices
from vpn_bridge import routes as vpn


@dataclass(frozen=True)
class Event:
    update_id: int
    uid: int
    first_name: str
    chat: int
    private: bool
    username: str | None = None
    last_name: str | None = None
    language_code: str | None = None
    is_premium: bool | None = None
    added_to_attachment_menu: bool | None = None
    topic: int | None = None
    reference: int | None = None
    action: str | None = None
    text: str | None = None
    message_id: int | None = None
    anonymous_group: bool = False
    edit_of: int | None = (
        None  # Internal outbox ID, resolved only after a private click.
    )
    photo_id: str | None = None


async def save_profile(db, e: Event):
    await db.execute(
        """INSERT INTO users(id,username,first_name,last_name,language_code,is_premium,added_to_attachment_menu)
        VALUES(%s,%s,%s,%s,%s,%s,%s) ON CONFLICT(id) DO UPDATE SET username=excluded.username,
        first_name=excluded.first_name,last_name=excluded.last_name,
        language_code=excluded.language_code,is_premium=excluded.is_premium,
        added_to_attachment_menu=excluded.added_to_attachment_menu,
        updated_at=CURRENT_TIMESTAMP""",
        (
            e.uid,
            e.username,
            e.first_name,
            e.last_name,
            e.language_code,
            e.is_premium,
            e.added_to_attachment_menu,
        ),
    )


async def client_action(db, cfg, e):
    uid, action = e.uid, e.action
    if action == "home":
        return await home(db, cfg, e)
    mode, _, service = action.partition(":")
    if mode == "ui2":
        return await vpn.start(db, cfg, e)
    if mode == "cycle":
        return await cycle_admin.handle(db, cfg, e)
    if mode == "shift":
        return await shift_admin.handle(db, cfg, e)
    if mode == "replypart":
        return await dialog_view.show(db, cfg, e)
    if mode in {"dialog", "dialogs", "archive"}:
        return "Эта кнопка устарела. Откройте /menu."
    if mode in payment_promises.ACTIONS:
        return await payment_promises.handle(db, cfg, e)
    if mode in shop.ACTIONS:
        return await shop.handle(db, cfg, e)
    if mode in ("close", "resume", "cancel"):
        source = await anchor(db, uid, None, e.reference)
        if not source:
            return "Откройте /menu"
        if mode == "cancel":
            return await orders.resolve(db, cfg, uid, source["order_id"], action, None)
        ticket = await support.open_ticket(db, uid, source["ticket"])
        if not ticket or str(ticket["id"]) != service:
            return "Заявка уже закрыта или не найдена"
        if mode == "close":
            return await support.close(db, cfg, uid, ticket)
        mode, service = "support", ticket["service"]
    if service not in cfg.names or mode not in ("menu", "support", "order"):
        return "Откройте /menu"
    # Buttons from before the catalog must also show the current offer.
    if mode in ("order", "menu"):
        return await shop.catalog(db, cfg, e, service)
    await select(db, uid, service, "support")
    ticket = await row(
        db,
        "SELECT * FROM tickets WHERE client=%s AND service=%s AND closed_at IS NULL",
        uid,
        service,
    )
    prompt = (
        "Напишите вопрос или пришлите фото. Подпись по желанию. Ответим здесь же.\n"
        "Скройте на снимке пароли, коды и личные данные."
    )
    choices = None
    if service == "vpn" and vpn.enabled(cfg, uid) and not action.startswith("resume:"):
        prompt, choices = devices.support_menu(ticket, vpn.endpoint_for(cfg, uid).mode == "private")
    if ticket:
        return await support.notify(
            db,
            cfg,
            ticket,
            prompt,
            buttons=choices,
            cleanup_id=e.message_id
            if e.text and e.text.startswith("/start ")
            else None,
        )
    return await screen(
        db,
        e,
        f"{cfg.names[service]} · Поддержка\n\n{prompt}",
        choices or [
            ("‹ К сервису", f"menu:{service}"),
            ("Разделы", "home"),
        ],
        service=service,
    )


async def home(db, cfg, e):
    await db.execute("DELETE FROM selection WHERE user_id=%s", (e.uid,))
    current = await orders.current(db, e.uid)
    buttons = views.sections(cfg.names)
    if e.uid in cfg.agents and e.uid in cfg.billing_staff:
        buttons.append(("Оплата и рассрочка", "shift:list:0"))
    approved = await rows(
        db,
        """SELECT p.id,p.version,p.service FROM customer_payments(%s::bigint) p
           JOIN payment_requests r ON (r.bill_id,r.revision)=(p.id,p.version)
           WHERE r.decision='approved' ORDER BY p.due_on,p.id LIMIT 2""",
        e.uid,
    )
    if len(approved) == 1:
        bill = approved[0]
        buttons.insert(
            0,
            (
                f"📅 Выбрать дату · {cfg.names[bill['service']]}",
                f"promise:{bill['id']}:{bill['version']}",
            ),
        )
    elif approved:
        buttons.insert(0, ("📅 Выбрать дату оплаты", "payments"))
    await screen(
        db,
        e,
        shop_views.home(cfg, current),
        buttons,
    )


async def client_text(db, cfg, e):
    uid, text = e.uid, e.text
    if (
        cycle_admin.allowed(cfg, e)
        and not e.photo_id
        and text
        and not text.startswith("/")
        and await row(
            db,
            """SELECT 1 FROM cycle_drafts d JOIN outbox o ON d.window_id=o.id
            WHERE d.actor=%s AND o.destination=d.actor AND o.window_started_at IS NOT NULL AND o.sent_id IS NOT NULL""",
            uid,
        )
    ):
        return await cycle_admin.handle(db, cfg, e)
    if e.photo_id:
        # Captions are never commands, even when they start with /reply.
        return await client_message(db, cfg, e)
    if (
        text
        and (text == "/admin" or text.split(maxsplit=1)[:1] == ["/parts"])
        and uid in cfg.agents
        and uid in cfg.billing_staff
    ):
        return await shift_admin.handle(db, cfg, e)
    if text in ("/payments", "/start payments"):
        return await payment_promises.show(db, cfg, e)
    if text and text.startswith("/start "):
        payload = text.removeprefix("/start ")
        if payload in cfg.names:
            return await client_action(db, cfg, replace(e, action=f"menu:{payload}"))
        intent, _, service = payload.partition("_")
        if service not in cfg.names:
            return await home(db, cfg, e)
        if intent == "help":
            return await client_action(db, cfg, replace(e, action=f"support:{service}"))
        if intent == "buy":
            return await shop.catalog(db, cfg, e, service)
        return await home(db, cfg, e)
    if text in ("/cart", "/orders"):
        return await shop.handle(
            db, cfg, replace(e, action="cart" if text == "/cart" else "orders")
        )
    if text in ("/start", "/menu"):
        return await home(db, cfg, e)
    if text and text.split(maxsplit=1)[:1] == ["/reply"]:
        if uid not in cfg.agents:
            return await screen(
                db, e, "Команда доступна только сотрудникам.", views.sections(cfg.names)
            )
        if e.reference is not None:
            return await queue(
                db,
                uid,
                "Отправьте /reply отдельно или ответьте на подсказку текстом или фото.",
            )
        return await support.private_reply(db, cfg, uid, text)
    if not text or len(text) > 3800 or text.startswith("/"):
        return await screen(
            db,
            e,
            "Пришлите текст до 3800 символов или фото. Можно добавить подпись.",
            views.sections(cfg.names),
        )
    return await client_message(db, cfg, e)


async def client_message(db, cfg, e):
    uid, text = e.uid, e.text
    if e.reference is not None:
        # Never fall back to the selected service on an ambiguous reply.
        source = await anchor(db, uid, None, e.reference)
        if source and source["reply_assignment"] is not None:
            return await support.private_reply(
                db,
                cfg,
                uid,
                text,
                assignment_id=source["reply_assignment"],
                photo_id=e.photo_id,
            )
        ticket = source and await support.open_ticket(db, uid, source["ticket"])
        if ticket:
            service = ticket["service"]
        elif source and source["order_id"]:
            order = await row(
                db,
                "SELECT service FROM order_access WHERE client=%s AND id=%s",
                uid,
                source["order_id"],
            )
            if not order:
                return await screen(
                    db, e, "Заказ не найден.", views.sections(cfg.names)
                )
            service = order["service"]
        elif source and source["prompt_service"]:
            service = source["prompt_service"]
        else:
            return await screen(
                db,
                e,
                "Сообщение не отправлено. Выберите сервис, чтобы продолжить.",
                views.sections(cfg.names),
            )
        await select(db, uid, service, "support")
    else:
        # A reply from a different service may have replaced the card while
        # the customer was typing. Never silently send their text there.
        state = await row(
            db,
            """SELECT s.service FROM selection s
            LEFT JOIN outbox a ON a.destination=s.user_id AND a.window_started_at IS NOT NULL
                 AND a.sent_id IS NOT NULL
            LEFT JOIN tickets t ON t.id=a.ticket AND t.client=s.user_id AND t.closed_at IS NULL
            LEFT JOIN order_access o ON o.id=a.order_id AND o.client=s.user_id
            WHERE s.user_id=%s AND (a.id IS NULL OR
               s.service=COALESCE(a.prompt_service,t.service,o.service))""",
            uid,
        )
        if not state:
            return await screen(
                db,
                e,
                "По какому сервису у вас вопрос?\nВыберите его и напишите сообщение ещё раз.",
                views.sections(cfg.names),
            )
        service = state["service"]
    await support.incoming(
        db, cfg, uid, service, text, cleanup_id=e.message_id, photo_id=e.photo_id
    )


async def staff_event(db, cfg, e):
    source = await anchor(db, cfg.group, e.topic, e.reference)
    if not source:
        return "Заявка не найдена. Ответьте на карточку бота."
    if e.action and e.action.partition(":")[0] in staff_controls.ACTIONS:
        return await staff_controls.handle(db, cfg, e, source)
    if e.action and e.action.startswith(("papprove:", "pdeny:")):
        return await payment_requests.decide(
            db, cfg, e, source, payment_promises.today(cfg)
        )
    if source["order_id"] is not None:
        if e.action is None:
            return "Нажмите «Написать покупателю» на карточке заказа и ответьте на подсказку."
        if e.action.startswith("contact:"):
            return await group_replies.contact_buyer(db, cfg, e, source["order_id"])
        return await orders.resolve(
            db, cfg, e.uid, source["order_id"], e.action, e.topic
        )
    if not source["ticket"]:
        return await group_replies.decide(db, cfg, e, source)
    return await group_replies.staff(db, cfg, e, source)


async def dispatch(store, cfg: Config, e: Event):
    result = await _dispatch(store, cfg, e)
    if isinstance(result, vpn.Request):
        # Both deduplication and intent recording must commit before any HTTP call.
        return await vpn.resolve(store, cfg, result)
    return result


async def _dispatch(store, cfg: Config, e: Event):
    if e.anonymous_group and (e.private or e.action is not None or e.chat != cfg.group):
        return "Нет доступа"
    if e.private:
        if e.chat != e.uid:
            return "Нет доступа"
        if e.action in (shop_views.CLAUDE_INACTIVE, shop_views.VPN_INACTIVE):
            # The poller acknowledges the tap silently without changing the window.
            return
    elif e.chat != cfg.group:
        return "Нет доступа"
    elif not e.anonymous_group and e.uid not in cfg.agents:
        return "Этот аккаунт не добавлен в сотрудники бота. Переключитесь на рабочий аккаунт Telegram."
    elif e.reference is None or (
        e.topic is not None and e.topic not in cfg.topics.values()
    ):
        return "Неверная тема или сообщение"
    if e.action == "":
        return "Неверная кнопка"
    if e.photo_id is not None:
        if e.action is not None:
            return "Неверная кнопка"
        if not e.text or not e.text.strip():
            e = replace(e, text="📷 Фото")
    async with store.transaction() as db:
        if not e.private and e.topic is None:
            # Only the bot's own recorded delivery can supply a missing thread.
            sent = await row(
                db,
                "SELECT topic FROM outbox WHERE destination=%s AND sent_id=%s",
                cfg.group,
                e.reference,
            )
            if not sent or sent["topic"] not in cfg.topics.values():
                return (
                    "Не удалось определить тему. Откройте карточку в группе поддержки."
                )
            e = replace(e, topic=sent["topic"])
        inserted = await db.execute(
            "INSERT INTO processed(id) VALUES(%s) ON CONFLICT(id) DO NOTHING",
            (e.update_id,),
        )
        if not inserted.rowcount:
            return
        # A file ID must be an opaque Telegram ID, never a URL or a path.
        # A bad photo must not roll back polling or send its caption alone.
        if e.photo_id is not None and not re.fullmatch(
            r"[A-Za-z0-9_-]{1,512}", e.photo_id
        ):
            note = "Фото не отправлено. Прикрепите его заново как фотографию."
            if e.private:
                return await screen(db, e, note, views.sections(cfg.names))
            if await anchor(db, cfg.group, e.topic, e.reference):
                await queue(db, cfg.group, note, topic=e.topic)
            return
        if e.anonymous_group:
            source = await anchor(db, cfg.group, e.topic, e.reference)
            note = await group_replies.anonymous(db, cfg, e, source)
            if note:
                await queue(db, cfg.group, note, topic=e.topic)
            return
        await save_profile(db, e)
        if e.private:
            if e.action is not None:
                source = await menu_source(db, e)
                if vpn.notice_button(cfg, e):
                    # An authenticated notice is separate from the current Family menu.
                    if source and source["updating"]:
                        return "Меню обновляется…"
                    return vpn.Request(replace(e, edit_of=source["id"] if source else None), e.action)
                if source:
                    if source["updating"]:
                        return "Меню обновляется…"
                    if source["sent_id"] != e.reference or not has_button(
                        source, e.action
                    ):
                        return "Кнопка устарела. Откройте актуальное меню через /menu."
                    e = replace(e, edit_of=source["id"])
                return await client_action(db, cfg, e)
            return await client_text(db, cfg, e)
        note = await staff_event(db, cfg, e)
        if e.action is not None:
            return note
        if note:
            await queue(db, cfg.group, note, topic=e.topic)


async def bind_installation(store, cfg, bot_id):
    async with store.transaction() as db:
        await db.execute(
            "INSERT INTO installation VALUES(1,%s,%s) ON CONFLICT(id) DO NOTHING",
            (bot_id, cfg.group),
        )
        installation = await row(db, "SELECT bot_id,group_id FROM installation")
        if installation["bot_id"] != bot_id or installation["group_id"] != cfg.group:
            raise RuntimeError("База привязана к другому боту или группе")
        for service, topic in cfg.topics.items():
            await db.execute(
                "INSERT INTO forum_topics VALUES(%s,%s) ON CONFLICT DO NOTHING",
                (service, topic),
            )
        topics = await rows(db, "SELECT service,topic FROM forum_topics")
        existing = {item["service"]: item["topic"] for item in topics}
        if existing != cfg.topics:
            raise RuntimeError("Темы изменились. Проверьте привязки в forum_topics")
        routes = await rows(
            db,
            """SELECT DISTINCT destination, topic FROM outbox
            WHERE destination<0 AND sent_id IS NULL AND failed IS NULL""",
        )
        if any(
            item["destination"] != cfg.group or item["topic"] not in cfg.topics.values()
            for item in routes
        ):
            raise RuntimeError("В очереди есть сообщения для другой группы или темы")
        revoked = await rows(
            db,
            """SELECT t.* FROM tickets t JOIN assignments a ON a.ticket=t.id
            WHERE t.closed_at IS NULL AND a.ended_at IS NULL
            AND a.agent <> ALL(%s::bigint[]) FOR UPDATE OF t""",
            list(cfg.agents),
        )
        for ticket in revoked:
            await support.release(db, cfg, ticket)
