"""Support use cases. Call within a transaction, never call Telegram here."""

import dialog_view
import people
import private_window
import views
from storage import queue, row
from vpn_bridge import cases as vpn_cases


async def open_ticket(db, uid, tid):
    return await row(
        db,
        """SELECT * FROM tickets WHERE id=%s AND client=%s
        AND closed_at IS NULL FOR UPDATE""",
        tid,
        uid,
    )


async def notify(
    db,
    cfg,
    ticket,
    text,
    buttons=None,
    *,
    receipt_for=None,
    cleanup_id=None,
    message_id=None,
    photo_id=None,
    keep_original=False,
):
    service = ticket["service"]
    actions = list(buttons or views.conversation(ticket["id"]))
    if message_id is not None:
        preview = next(dialog_view.parts(text))
        if preview != text:
            text = preview + "…"
            actions.insert(0, ("Читать полностью", dialog_view.cursor(message_id, 0)))
    entry = await queue(
        db,
        ticket["client"],
        f"{cfg.names[service]} · Поддержка\n{text}",
        actions,
        cover=service,
        cleanup_id=cleanup_id,
        notify_client=message_id is not None,
        ticket=ticket["id"],
        receipt_for=receipt_for,
        photo_id=photo_id,
        return_id=keep_original,
    )
    if keep_original and cleanup_id:
        await private_window.keep_customer_message(db, entry)


async def owner(db, tid):
    assignment = await row(
        db, "SELECT agent FROM assignments WHERE ticket=%s AND ended_at IS NULL", tid
    )
    return assignment["agent"] if assignment else None


def card_text(header, text, photo_id):
    """Keep long captions complete in the transcript, even if a header won't fit."""
    content = f"{header}\n\n{text}"
    if not photo_id or len(content.encode("utf-16-le")) <= 2048:
        return content
    preview = next(dialog_view.parts(text, budget=800))
    return f"{header}\n\n{preview}…\nПолная подпись в истории."


async def card(db, cfg, ticket, text, *, photo_id=None):
    agent = await owner(db, ticket["id"])
    tid = ticket["id"]
    client = await people.label(db, ticket["client"])
    label = "Открыта"
    if agent:
        label = f"В работе у {await people.label(db, agent)}"
    buttons = views.assignment(tid, agent)
    await queue(
        db,
        cfg.group,
        card_text(f"{client} · {label}", text, photo_id),
        buttons,
        cfg.topics[ticket["service"]],
        tid,
        photo_id=photo_id,
    )


async def ensure_ticket(db, uid, service):
    await db.execute(
        """INSERT INTO tickets(client,service) VALUES(%s,%s)
        ON CONFLICT(client,service) WHERE closed_at IS NULL DO NOTHING""",
        (uid, service),
    )
    return await row(
        db,
        """SELECT * FROM tickets
        WHERE client=%s AND service=%s AND closed_at IS NULL FOR UPDATE""",
        uid,
        service,
    )


async def incoming(db, cfg, uid, service, text, *, cleanup_id=None, photo_id=None):
    if service == "vpn" and vpn_cases.enabled(cfg, uid) and vpn_cases.PRIVATE.search(text or ""):
        return await queue(
            db, uid, "Скрывайте ключи, QR и ссылки. Пришлите вопрос без данных подключения.",
            [("Мой VPN", "menu:vpn"), ("‹ В Family", "home")], prompt="vpn", cover="vpn",
        )
    ticket = await ensure_ticket(db, uid, service)
    await record(db, ticket, uid, text, photo_id=photo_id)
    await card(db, cfg, ticket, text, photo_id=photo_id)
    await notify(
        db,
        cfg,
        ticket,
        "Фото принято. Ответим здесь." if photo_id else "Сообщение принято. Ответим здесь.",
        cleanup_id=cleanup_id,
        keep_original=True,
    )


async def record(db, ticket, uid, text, *, from_staff=False, photo_id=None):
    saved = await row(
        db,
        "INSERT INTO messages(ticket,sender,body,from_staff,photo_id) VALUES(%s,%s,%s,%s,%s) RETURNING id",
        ticket["id"],
        uid,
        text,
        from_staff,
        photo_id,
    )
    return saved["id"]


async def end_assignment(db, tid):
    await db.execute(
        "UPDATE assignments SET ended_at=CURRENT_TIMESTAMP WHERE ticket=%s AND ended_at IS NULL",
        (tid,),
    )


async def close(db, cfg, uid, ticket):
    tid = ticket["id"]
    await db.execute(
        """UPDATE tickets SET closed_at=CURRENT_TIMESTAMP,closed_by=%s
        WHERE id=%s AND closed_at IS NULL""",
        (uid, tid),
    )
    await end_assignment(db, tid)
    await vpn_cases.advance(db, cfg, ticket, "closed")
    await notify(
        db,
        cfg,
        ticket,
        "Заявка закрыта. Следующее обращение откроет новую заявку.",
        [("Разделы", "home")],
    )
    await queue(
        db,
        cfg.group,
        f"{await people.label(db, ticket['client'])} · Заявка закрыта.",
        [("История", f"thread:{tid}")],
        topic=cfg.topics[ticket["service"]],
        ticket=tid,
        ticket_summary=True,
    )


async def release(db, cfg, ticket):
    tid = ticket["id"]
    await end_assignment(db, tid)
    if await row(db, "SELECT 1 FROM staff_work_cards WHERE ticket=%s LIMIT 1", tid):
        return await notify(
            db, cfg, ticket, "Заявка передана в общую очередь поддержки."
        )
    last = await row(
        db,
        "SELECT body,photo_id FROM messages WHERE ticket=%s AND sender=%s AND NOT from_staff ORDER BY id DESC LIMIT 1",
        tid,
        ticket["client"],
    )
    await card(
        db,
        cfg,
        ticket,
        "Возвращена в очередь. Последнее обращение клиента:\n"
        + (last["body"] if last else "—"),
        photo_id=last["photo_id"] if last else None,
    )
    await notify(db, cfg, ticket, "Заявка передана в общую очередь поддержки.")


async def active_assignment(db, tid):
    return await row(
        db, "SELECT id,agent FROM assignments WHERE ticket=%s AND ended_at IS NULL", tid
    )


async def prompt(db, cfg, uid, ticket, assignment):
    await queue(
        db,
        uid,
        f"Ответ для {await people.label(db, ticket['client'])} · {cfg.names[ticket['service']]}\n"
        "Используйте «Ответить» на это сообщение. Фото отправляйте по одному. "
        "Текст или фото получат клиент и группа поддержки.",
        reply_assignment=assignment["id"],
    )


def valid_answer(text, photo_id=None):
    return bool(
        text
        and text.strip()
        and len(text) <= 3800
        and (photo_id or not text.lstrip().startswith("/"))
    )


async def answer(db, cfg, uid, ticket, text, *, receipt_for=None, photo_id=None):
    if not valid_answer(text, photo_id):
        return "Ответ не отправлен. Пришлите текст до 3800 символов или фото."
    if (ticket["service"] == "vpn" and vpn_cases.enabled(cfg, ticket["client"])
            and vpn_cases.PRIVATE.search(text or "")):
        return "Удалите из ответа ключи, токены и ссылки."
    message_id = await record(db, ticket, uid, text, from_staff=True, photo_id=photo_id)
    await vpn_cases.advance(db, cfg, ticket, "answered")
    await notify(
        db,
        cfg,
        ticket,
        text,
        receipt_for=receipt_for,
        message_id=message_id,
        photo_id=photo_id,
    )


async def private_reply(db, cfg, uid, text, *, assignment_id=None, photo_id=None):
    """Explicit staff command or reply to a private prompt. Never change client selection."""
    if uid not in cfg.agents:
        return await queue(db, uid, "Команда доступна только сотрудникам.")
    if assignment_id is not None:
        link = await row(
            db, "SELECT ticket FROM assignments WHERE id=%s", assignment_id
        )
        tid = link["ticket"] if link else None
    else:
        parts = text.split(maxsplit=2)
        if (
            len(parts) < 2
            or not parts[1].isascii()
            or not parts[1].isdigit()
            or len(parts[1]) > 18
        ):
            return await queue(
                db, uid, "Нажмите «Ответить» на карточке клиента в группе поддержки."
            )
        tid = int(parts[1])
        text = parts[2] if len(parts) == 3 else None
    ticket = await row(
        db, "SELECT * FROM tickets WHERE id=%s AND closed_at IS NULL FOR UPDATE", tid
    )
    if not ticket:
        return await queue(
            db, uid, "Заявка закрыта или не найдена. Ответ не отправлен."
        )
    assignment = await active_assignment(db, tid)
    if not assignment or (
        assignment_id is not None and assignment_id != assignment["id"]
    ):
        return await queue(
            db, uid, "Ответ не отправлен. Откройте актуальную карточку принятой заявки."
        )
    if text is None and assignment_id is None:
        return await prompt(db, cfg, uid, ticket, assignment)
    error = await answer(db, cfg, uid, ticket, text, photo_id=photo_id)
    if error:
        return await queue(db, uid, error)
    client = await people.label(db, ticket["client"])
    await queue(
        db,
        cfg.group,
        card_text(
            f"{client} · Ответ сотрудника {await people.label(db, uid)}", text, photo_id
        ),
        views.assignment(tid, assignment["agent"]),
        cfg.topics[ticket["service"]],
        tid,
        photo_id=photo_id,
    )
    await queue(
        db,
        uid,
        f"Ответ для {client} поставлен в очередь. Чтобы продолжить, ответьте на это сообщение.",
        reply_assignment=assignment["id"],
    )
