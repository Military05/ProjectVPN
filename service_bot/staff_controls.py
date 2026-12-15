"""Authenticated staff actions and short-lived menus on the original card."""

from dataclasses import replace
from secrets import token_hex

from psycopg.types.json import Jsonb

import group_replies
import people
import staff_deferral
import staff_reminders
import support
from storage import row

ACTIONS = {"quick", "wait", "work", "defer", "tool"}
STALE = "Карточка изменилась. Откройте нужное действие заново."
BUSY = "Эту карточку сейчас использует другой сотрудник. Можно ответить обычным ответом Telegram."

# Keep the preview and the approved reply identical, including across restarts.
TEMPLATES = (
    (
        "Уточнить вопрос",
        "Здравствуйте! Расскажите, пожалуйста, на каком шаге возникла проблема и что вы видите на экране.",
    ),
    (
        "Попросить скриншот",
        "Пришлите, пожалуйста, скриншот ошибки. Перед отправкой закройте пароли, коды и личные данные.",
    ),
    (
        "Уточнить устройство",
        "Подскажите, пожалуйста, какое у вас устройство и где возникла ошибка — в приложении или в браузере?",
    ),
    (
        "Взяли в работу",
        "Спасибо за подробности! Уже проверяем ваш вопрос. Напишем сюда, как только разберёмся.",
    ),
    (
        "Проверить результат",
        "Попробуйте ещё раз и напишите, пожалуйста, всё ли теперь работает.",
    ),
)


async def _show(db, entry, actor, choices):
    await db.execute(
        """INSERT INTO staff_card_edits(entry,actor,token,choices,expires_at)
           VALUES (%s,%s,%s,%s,clock_timestamp()+interval '2 minutes')
           ON CONFLICT(entry) DO UPDATE SET revision=staff_card_edits.revision+1,
           due=clock_timestamp(), attempts=0, actor=excluded.actor, token=excluded.token,
           choices=excluded.choices,expires_at=excluded.expires_at""",
        (entry, actor, token_hex(8), Jsonb(choices)),
    )


async def _restore(db, entry):
    await db.execute(
        """UPDATE staff_card_edits SET actor=NULL,token=NULL,choices=NULL,expires_at=NULL,
              due=clock_timestamp(),attempts=0,revision=revision+1 WHERE entry=%s""",
        (entry,),
    )


async def handle(db, cfg, e, source):
    if e.private or e.chat != cfg.group or e.uid not in cfg.agents or e.anonymous_group:
        return "Нет доступа"
    entry, tid = source["id"], source["ticket"]
    ticket = None
    if tid:
        ticket = await group_replies.locked_ticket(db, cfg, tid, e.topic)
        if not ticket:
            return STALE
    card = await row(
        db,
        """SELECT service,agent,waiting FROM staff_work_cards
           WHERE id=%s AND destination=%s AND topic=%s AND sent_id=%s
             AND state IS DISTINCT FROM 'cancelled'""",
        entry,
        cfg.group,
        e.topic,
        e.reference,
    )
    if not card or cfg.topics.get(card["service"]) != e.topic:
        return STALE

    menu = await row(
        db,
        """SELECT actor,token,choices,expires_at>clock_timestamp() AS fresh
           FROM staff_card_edits WHERE entry=%s FOR UPDATE""",
        entry,
    )
    action = e.action
    if menu and menu["fresh"]:
        if menu["actor"] != e.uid:
            return BUSY
        if not action.startswith("tool:"):
            return STALE
    if action.startswith("tool:"):
        if not menu or not menu["fresh"] or menu["actor"] != e.uid:
            return STALE
        selected = next(
            (
                value
                for i, (_, value) in enumerate(menu["choices"])
                if action == f"tool:{menu['token']}:{i}"
            ),
            None,
        )
        if not selected:
            return STALE
        action = selected
        await _restore(db, entry)
    elif action not in {"quick", "defer", "work", "wait"}:
        # A bill revision or a template body is only valid in a stored menu.
        return STALE

    if action == "back":
        return
    if action == "defer" or action.startswith("defer:"):
        note, choices = await staff_deferral.allow(
            db, cfg, replace(e, action=action), source
        )
        if choices:
            await _show(db, entry, e.uid, [*choices, ("‹ Назад", "back")])
        return note

    if not ticket:
        return STALE
    if action in ("wait", "work"):
        if card["agent"] not in (None, e.uid):
            return (
                "Статус меняет ответственный сотрудник. Ответить клиенту можете и вы."
            )
        waiting = action == "wait"
        if waiting == card["waiting"]:
            return STALE
        if not card["agent"]:
            await group_replies.claim(db, cfg, ticket, e.uid)
        await staff_reminders.set_waiting(db, tid, waiting)
        return
    if action == "quick":
        choices = [(label, f"preview:{text}") for label, text in TEMPLATES]
        await _show(db, entry, e.uid, [*choices, ("‹ Назад", "back")])
        return
    if action.startswith("preview:"):
        text = action.removeprefix("preview:")
        client = await people.label(db, ticket["client"])
        await _show(
            db,
            entry,
            e.uid,
            [
                (f"Отправить {client}", f"answer:{text}"),
                ("‹ Шаблоны", "quick"),
                ("Отмена", "back"),
            ],
        )
        return f"Текст ответа\n\n{text}"
    if action.startswith("answer:"):
        text = action.removeprefix("answer:")
        await group_replies.claim(db, cfg, ticket, e.uid)
        error = await support.answer(db, cfg, e.uid, ticket, text)
        if not error and any(
            text == body for title, body in TEMPLATES if title == "Взяли в работу"
        ):
            await staff_reminders.set_waiting(db, tid, False)
        return error or "Ответ поставлен в очередь."
    return STALE
