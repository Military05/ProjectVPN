"""One temporary transcript per employee and ticket in the original forum topic."""

import re

import dialog_view
import people
from storage import has_button, queue, row

STALE = "Откройте историю с карточки обращения."
ACTION = re.compile(r"thread:([1-9][0-9]{0,18})(?::([1-9][0-9]{0,18}):([0-9]{1,3}))?")
ENTRY = """
    SELECT m.id,m.body,m.sender,m.from_staff,m.created_at,m.photo_id,
        (SELECT id FROM messages WHERE ticket=m.ticket AND id<m.id ORDER BY id DESC LIMIT 1) AS older,
        (SELECT id FROM messages WHERE ticket=m.ticket AND id>m.id ORDER BY id LIMIT 1) AS newer
    FROM messages m WHERE m.ticket=%s AND (%s::bigint IS NULL OR m.id=%s)
    ORDER BY m.id DESC LIMIT 1
"""


async def show(db, cfg, e, source):
    tid = source["ticket"]
    if e.uid not in cfg.agents or e.chat != cfg.group or e.private:
        return "Нет доступа"
    if source["staff_reader"] not in (None, e.uid):
        return "Откройте свою историю с карточки клиента."
    if not has_button(source, e.action):
        return STALE
    ticket = await row(
        db, "SELECT client,service,closed_at FROM tickets WHERE id=%s", tid
    )
    if not ticket or cfg.topics[ticket["service"]] != e.topic:
        return STALE
    hide = f"thread:{tid}:hide"
    if e.action == hide and source["staff_reader"] == e.uid:
        await db.execute(
            "INSERT INTO staff_cleanup(entry) VALUES (%s) ON CONFLICT DO NOTHING",
            (source["id"],),
        )
        return
    match = ACTION.fullmatch(e.action)
    if not match or str(tid) != match[1]:
        return STALE
    mid = int(match[2]) if match[2] else None
    part = int(match[3] or 0)
    if mid is not None and mid >= 2**63:
        return STALE
    if await row(
        db,
        """SELECT 1 FROM outbox w WHERE w.ticket=%s AND w.staff_reader=%s
        AND w.sent_id IS NULL AND w.failed IS NULL
        AND NOT EXISTS (SELECT 1 FROM staff_cleanup c WHERE c.entry=w.id)""",
        tid,
        e.uid,
    ):
        return "История загружается…"
    item = await row(db, ENTRY, tid, mid, mid)
    if not item:
        return "В этом обращении пока нет сообщений."
    pages = list(
        dialog_view.parts(item["body"], budget=740 if item["photo_id"] else 3600)
    )
    if part >= len(pages):
        return STALE
    client = await people.label(db, ticket["client"])
    writer = "Клиент"
    if item["from_staff"]:
        writer = "Сотрудник " + await people.label(db, item["sender"])
    stamp = item["created_at"].astimezone(cfg.billing_timezone)
    suffix = f" · {part + 1} из {len(pages)}" if len(pages) > 1 else ""
    text = f"История · {client} · {cfg.names[ticket['service']]}\n{writer} · {stamp:%d.%m.%Y %H:%M}{suffix}\n\n{pages[part]}"
    buttons = []
    if part:
        buttons.append(("‹ Назад", f"thread:{tid}:{mid}:{part - 1}"))
    elif item["older"]:
        buttons.append(("‹ Раньше", f"thread:{tid}:{item['older']}:0"))
    if part + 1 < len(pages):
        buttons.append(("Далее ›", f"thread:{tid}:{item['id']}:{part + 1}"))
    elif item["newer"]:
        buttons.append(("Новее ›", f"thread:{tid}:{item['newer']}:0"))
    if not ticket["closed_at"]:
        buttons.append(("Ответить", f"respond:{tid}"))
    buttons.append(("Скрыть историю", hide))
    await queue(
        db,
        cfg.group,
        text,
        buttons,
        topic=e.topic,
        ticket=tid,
        staff_reader=e.uid,
        photo_id=item["photo_id"],
    )
