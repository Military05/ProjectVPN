"""Replies inside a shared forum topic. No implicit 'last customer' routing."""

import people
import staff_cleanup
import staff_history
import support
import views
from storage import queue, row


async def locked_ticket(db, cfg, tid, topic):
    ticket = await row(
        db, "SELECT * FROM tickets WHERE id=%s AND closed_at IS NULL FOR UPDATE", tid
    )
    if ticket and cfg.topics[ticket["service"]] == topic:
        return ticket


class DraftDecision(str):
    """Only a committed decision should remove the draft's Telegram keyboard."""


async def claim(db, cfg, ticket, uid, *, explicit=False):
    """The caller holds the ticket lock. Never reassign it on a second reply."""
    tid = ticket["id"]
    result = await db.execute(
        """INSERT INTO assignments(ticket,agent) VALUES(%s,%s)
        ON CONFLICT(ticket) WHERE ended_at IS NULL DO NOTHING""",
        (tid, uid),
    )
    if not result.rowcount:
        return False
    # A reply to an order can create a ticket with no customer card yet.
    # Otherwise the UI worker updates the existing card in place.
    if not await row(db, "SELECT 1 FROM staff_work_cards WHERE ticket=%s LIMIT 1", tid):
        client = await people.label(db, ticket["client"])
        staff = await people.label(db, uid)
        await queue(
            db,
            cfg.group,
            f"{client} · В работе у {staff}\nОтвечайте на сообщения клиента здесь.",
            views.assignment(tid, uid),
            cfg.topics[ticket["service"]],
            tid,
        )
    if explicit:
        await support.notify(db, cfg, ticket, "Сотрудник принял заявку.")
    return True


async def prompt_is_current(db, tid, created):
    return not await row(
        db,
        """SELECT 1 FROM assignments
        WHERE ticket=%s AND ended_at>=%s LIMIT 1""",
        tid,
        created,
    )


async def reply(db, cfg, ticket, uid, text, original, *, photo_id=None):
    if not support.valid_answer(text, photo_id):
        return "Ответ не отправлен. Пришлите текст до 3800 символов или фото."
    await claim(db, cfg, ticket, uid)
    return await support.answer(
        db, cfg, uid, ticket, text, receipt_for=original, photo_id=photo_id
    )


async def prompt(db, cfg, e, ticket, *, order=None):
    tid = ticket["id"]
    context = " по заказу" if order is not None else ""
    await queue(
        db,
        cfg.group,
        f"ответьте клиенту {await people.label(db, ticket['client'])}{context}. "
        "Фото отправляйте по одному.",
        topic=e.topic,
        ticket=tid,
        group_prompt_for=e.uid,
        group_reply_to=e.reference,
    )
    return "Напишите ответ в этой теме. Если поле не открылось, ответьте на подсказку бота."


async def contact_buyer(db, cfg, e, oid):
    # oid comes from the delivered staff card, never from untrusted callback data.
    if e.uid not in cfg.agents or e.action != f"contact:{oid}":
        return "Нет доступа"
    order = await row(
        db,
        "SELECT client,service FROM orders WHERE id=%s AND state='requested' AND NOT archived FOR UPDATE",
        oid,
    )
    if not order or e.topic != cfg.topics[order["service"]]:
        return "Заказ уже обработан или не найден в этой теме."
    ticket = await support.ensure_ticket(db, order["client"], order["service"])
    return await prompt(db, cfg, e, ticket, order=oid)


async def staff(db, cfg, e, source):
    if e.uid not in cfg.agents:
        return "Нет доступа"
    if e.action and e.action.startswith("thread:"):
        return await staff_history.show(db, cfg, e, source)
    if source.get("staff_reader") not in (None, e.uid):
        return "Это история другого сотрудника. Откройте её с карточки клиента."
    tid = source["ticket"]
    ticket = await locked_ticket(db, cfg, tid, e.topic)
    if not ticket:
        return "Заявка закрыта или не найдена"
    if source["group_prompt_for"] is not None:
        if e.uid != source["group_prompt_for"]:
            return "Это поле ответа другого сотрудника. Нажмите «Ответить» на сообщении клиента."
        if not await prompt_is_current(db, tid, source["group_prompt_at"]):
            return "Заявку передали. Ответьте на актуальную карточку клиента."
    if e.action == f"take:{tid}":
        if await claim(db, cfg, ticket, e.uid, explicit=True):
            return "Заявка закреплена за вами"
        return f"Заявка {await people.label(db, ticket['client'])} уже в работе. Вы тоже можете ответить на сообщение клиента."
    if e.action in (f"respond:{tid}", f"write:{tid}"):
        return await prompt(db, cfg, e, ticket)
    command = e.text if not e.action and not e.photo_id else None
    releasing = e.action == f"release:{tid}" or command == "/release"
    closing = e.action == f"finish:{tid}" or command == "/close"
    if releasing or closing:
        if await support.owner(db, tid) != e.uid:
            return f"Закрыть или освободить заявку {await people.label(db, ticket['client'])} может только ответственный сотрудник."
        await staff_cleanup.used_prompt(db, source)
        if releasing:
            await support.release(db, cfg, ticket)
            return "Заявка освобождена" if e.action else None
        await support.close(db, cfg, e.uid, ticket)
        return "Заявка закрыта" if e.action else None
    if e.action:
        return "Неверная кнопка"
    result = await reply(
        db, cfg, ticket, e.uid, e.text, e.message_id, photo_id=e.photo_id
    )
    if result is None:
        await staff_cleanup.used_prompt(db, source)
    return result


async def anonymous(db, cfg, e, source):
    """Telegram identifies only the group. Never authorize the synthetic sender."""
    if (
        not source
        or not source["ticket"]
        or not e.message_id
        or source.get("staff_reader") is not None
    ):
        return
    tid = source["ticket"]
    ticket = await locked_ticket(db, cfg, tid, e.topic)
    if not ticket:
        return "Ответ не отправлен. Заявка закрыта."
    if not support.valid_answer(e.text, e.photo_id):
        return "Анонимно можно подготовить текст до 3800 символов или фото. Для управления используйте кнопки."
    if source["group_prompt_for"] and not await prompt_is_current(
        db, tid, source["group_prompt_at"]
    ):
        return "Заявку передали. Ответьте на актуальную карточку клиента."
    if await row(db, "SELECT 1 FROM group_drafts WHERE original=%s", e.message_id):
        return
    # The preview contains the exact frozen text. Do not copy subsequent edits.
    client = await people.label(db, ticket["client"])
    content = (
        f"Черновик · {client}\n"
        "Telegram скрыл автора. Подтвердите ответ в течение 10 минут.\n\n" + e.text
    )
    if e.photo_id and len(content.encode("utf-16-le")) > 2048:
        return "Фото не отправлено. Подпись не помещается в черновик. Сократите её или отправьте текст отдельно."
    preview = await queue(
        db,
        cfg.group,
        content,
        [(f"Отправить {client}", f"send:{tid}"), ("Отменить", f"discard:{tid}")],
        topic=e.topic,
        group_reply_to=e.message_id,
        return_id=True,
        photo_id=e.photo_id,
    )
    await db.execute(
        """INSERT INTO group_drafts(preview,ticket,original,required_agent,body)
        VALUES(%s,%s,%s,%s,%s)""",
        (preview, tid, e.message_id, source["group_prompt_for"], e.text),
    )
    await staff_cleanup.used_prompt(db, source)


async def decide(db, cfg, e, source):
    if e.uid not in cfg.agents:
        return "Нет доступа"
    draft = await row(
        db,
        """SELECT d.*, o.photo_id, d.created_at > clock_timestamp()-interval '10 minutes' AS fresh
        FROM group_drafts d JOIN outbox o ON o.id=d.preview
        WHERE d.preview=%s FOR UPDATE OF d""",
        source["id"],
    )
    if not draft:
        return "Откройте карточку ответа."
    tid = draft["ticket"]
    if e.action not in (f"send:{tid}", f"discard:{tid}"):
        return "Подтвердите ответ кнопкой на этом черновике."
    if draft["required_agent"] not in (None, e.uid):
        return "Этот ответ подготовлен для другого сотрудника."
    if draft["decision"]:
        return "Черновик уже обработан."
    ticket = await locked_ticket(db, cfg, tid, e.topic)
    if (
        not ticket
        or not draft["fresh"]
        or not await prompt_is_current(db, tid, draft["created_at"])
    ):
        return "Черновик устарел. Ответьте на актуальное сообщение клиента."
    decision = e.action.partition(":")[0]
    await db.execute(
        "UPDATE group_drafts SET decision=%s,decided_by=%s WHERE preview=%s",
        (decision, e.uid, source["id"]),
    )
    if decision == "discard":
        return DraftDecision("Черновик отменён.")
    await reply(
        db,
        cfg,
        ticket,
        e.uid,
        draft["body"],
        draft["original"],
        photo_id=draft["photo_id"],
    )
    client = await people.label(db, ticket["client"])
    return DraftDecision(f"Ответ для {client} поставлен в очередь.")
