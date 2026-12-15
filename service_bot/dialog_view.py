"""Split display text. A client can expand only the answer on their current screen."""

import re

import views
from storage import queue, row, select

ACTION = re.compile(r"replypart:([1-9][0-9]{0,18}):([0-9]{1,3})")
STALE = "Откройте текущий ответ поддержки."


def parts(text, budget=880):
    """Keep the original whitespace and prefer breaks between whole words."""
    if budget < 2:
        raise ValueError("A caption part must fit at least one Unicode character")
    if not text:
        yield ""
        return
    while text:
        used = boundary = 0
        for i, char in enumerate(text):
            used += 2 if ord(char) > 0xFFFF else 1
            if used > budget:
                cut = boundary or i
                yield text[:cut]
                text = text[cut:]
                break
            if char.isspace() and used >= budget * 3 // 4:
                boundary = i + 1
        else:
            yield text
            return


def cursor(message_id, part):
    return f"replypart:{message_id}:{part}"


async def show(db, cfg, e):
    # dispatch checks the exact button on this active window. There is no
    # fallback to a previous ticket, to an arbitrary message or to a service.
    match = ACTION.fullmatch(e.action)
    if not match or not e.edit_of or int(match[1]) >= 2**63:
        return STALE
    mid, part = int(match[1]), int(match[2])
    reply = await row(
        db,
        """SELECT m.body,m.photo_id,t.service,t.id AS ticket
           FROM outbox o JOIN tickets t ON t.id=o.ticket AND t.client=o.destination
           JOIN messages m ON m.ticket=t.id AND m.id=%s AND m.from_staff
           WHERE o.id=%s AND o.destination=%s AND o.sent_id=%s
             AND o.window_started_at IS NOT NULL AND o.topic IS NULL""",
        mid,
        e.edit_of,
        e.uid,
        e.reference,
    )
    if not reply:
        return STALE
    pages = list(parts(reply["body"]))
    if part >= len(pages):
        return STALE
    service = reply["service"]
    buttons = []
    if part:
        buttons.append(("‹ Назад", cursor(mid, part - 1)))
    if part + 1 < len(pages):
        buttons.append(("Далее ›", cursor(mid, part + 1)))
    buttons.extend(views.conversation(reply["ticket"]))
    await select(db, e.uid, service, "support")
    await queue(
        db,
        e.uid,
        f"{cfg.names[service]} · Поддержка · {part + 1} из {len(pages)}\n\n{pages[part]}",
        buttons,
        cover=service,
        ticket=reply["ticket"],
        edit_of=e.edit_of,
        photo_id=reply["photo_id"],
    )
