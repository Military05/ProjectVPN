"""One async PostgreSQL session per poller. The API uses a separate pool."""

import asyncio
import json
import re
from contextlib import asynccontextmanager
from html import unescape

from psycopg import AsyncConnection
from psycopg.rows import dict_row


GROUPED_CALLBACK = re.compile(r"[A-Za-z0-9._:-]{1,64}")
LINK = re.compile(r"[A-Za-z][A-Za-z0-9+.-]*://")


def has_row_indices(buttons):
    return isinstance(buttons, (list, tuple)) and any(
        isinstance(button, (list, tuple)) and len(button) > 2 for button in buttons
    )


def grouped_buttons(buttons):
    """Validate all rows together before rendering or authorizing a callback."""
    if not isinstance(buttons, (list, tuple)) or not buttons:
        return False
    previous = -1
    for button in buttons:
        if not isinstance(button, (list, tuple)) or len(button) != 3:
            return False
        text, action, index = button
        if (
            not isinstance(text, str)
            or not text
            or not isinstance(action, str)
            or not GROUPED_CALLBACK.fullmatch(action)
            or action == "news"
            or type(index) is not int
            or index < 0
            or index not in (previous, previous + 1)
        ):
            return False
        previous = index
    return True


async def row(db, sql, *args):
    cursor = await db.execute(sql, args or None)
    return await cursor.fetchone()


async def rows(db, sql, *args):
    cursor = await db.execute(sql, args or None)
    return await cursor.fetchall()


@asynccontextmanager
async def database(dsn):
    # Session ownership ends on disconnect. Never reuse this session in a pool
    # or reconnect without reacquiring the poller lock.
    async with await AsyncConnection.connect(
        dsn,
        autocommit=True,
        row_factory=dict_row,
        connect_timeout=10,
        application_name="service_bot",
    ) as db:
        await db.execute("SET statement_timeout = '15s'")
        await db.execute("SET lock_timeout = '5s'")
        await db.execute("SET idle_in_transaction_session_timeout = '30s'")
        yield Store(db)


class Store:
    def __init__(self, db):
        self.db = db
        self.lock = asyncio.Lock()
        self.delivery_lock = asyncio.Lock()
        self.menu_files = {}

    async def lock_poller(self):
        lock = await row(
            self.db,
            """SELECT pg_try_advisory_lock(
                hashtextextended('service_bot:poller:' || current_schema(), 0)
            ) AS acquired""",
        )
        if not lock["acquired"]:
            raise RuntimeError("В этой базе уже работает другой экземпляр бота")

    @asynccontextmanager
    async def transaction(self):
        # Bot events and outbox changes share one connection. Network delivery
        # and Telegram polling run outside these short transactions.
        async with self.lock, self.db.transaction():
            yield self.db


async def select(db, uid, service, mode):
    await db.execute(
        """INSERT INTO selection(user_id,service,mode) VALUES(%s,%s,%s)
        ON CONFLICT(user_id) DO UPDATE SET service=excluded.service,mode=excluded.mode""",
        (uid, service, mode),
    )


async def queue(
    db,
    destination,
    text,
    buttons=None,
    topic=None,
    ticket=None,
    *,
    order=None,
    prompt=None,
    reply_assignment=None,
    group_prompt_for=None,
    group_reply_to=None,
    receipt_for=None,
    return_id=False,
    cover=None,
    edit_of=None,
    cleanup_id=None,
    notify_client=False,
    photo_id=None,
    staff_reader=None,
    ticket_summary=False,
):
    """Enqueue inside the same transaction as the state change."""
    if has_row_indices(buttons) and (
        cover != "vpn"
        or destination <= 0
        or any(
            value is not None
            for value in (topic, ticket, group_prompt_for, reply_assignment, photo_id)
        )
        or not grouped_buttons(buttons)
        or LINK.search(unescape(text))
        or any(LINK.search(unescape(button[0])) for button in buttons)
    ):
        raise ValueError("Invalid grouped VPN window")
    cursor = await db.execute(
        """INSERT INTO outbox(destination,topic,ticket,payload,keyboard,order_id,prompt_service,reply_assignment,
            group_prompt_for,group_reply_to,receipt_for,group_prompt_at,cover,edit_of,cleanup_id,notify_client,
            photo_id,staff_reader,history_at,ticket_summary)
        VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,CASE WHEN %s THEN clock_timestamp() END,%s,%s,%s,%s,
            %s,%s,CASE WHEN %s THEN clock_timestamp() END,%s) RETURNING id""",
        (
            destination,
            topic,
            ticket,
            text,
            json.dumps(buttons) if buttons else None,
            order,
            prompt,
            reply_assignment,
            group_prompt_for,
            group_reply_to,
            receipt_for,
            group_prompt_for is not None,
            cover,
            edit_of,
            cleanup_id,
            notify_client,
            photo_id,
            staff_reader,
            staff_reader is not None,
            ticket_summary,
        ),
    )
    if return_id:
        return (await cursor.fetchone())["id"]


async def screen(db, event, text, buttons, *, service=None, photo_id=None, cover=None):
    # A callback carries the bot's own message ID. Only a typed command
    # supplies an incoming ID eligible for cleanup after a successful delivery.
    command = "" if getattr(event, "photo_id", None) else (event.text or "")
    navigation = command in {
        "/admin",
        "/start",
        "/menu",
        "/orders",
        "/payments",
        "/cart",
    } or command.startswith(("/start ", "/parts ", "/parts\n"))
    cleanup = event.message_id if navigation else None
    await queue(
        db,
        event.uid,
        text,
        buttons,
        prompt=service,
        cover=cover or service or "home",
        edit_of=event.edit_of,
        cleanup_id=cleanup,
        photo_id=photo_id,
    )


async def menu_source(db, event):
    return await row(
        db,
        """SELECT s.id,s.sent_id,s.keyboard,s.cover,s.destination,s.topic,EXISTS(
            SELECT 1 FROM outbox n WHERE n.destination=s.destination AND n.cover IS NOT NULL
              AND n.sent_id IS NULL AND n.failed IS NULL AND n.retired_sent_id IS NULL
        ) AS updating
        FROM outbox s WHERE s.destination=%s AND s.sent_id IS NOT NULL
          AND s.window_started_at IS NOT NULL""",
        event.uid,
    )


async def anchor(db, destination, topic, reference):
    return await row(
        db,
        """SELECT id,ticket,order_id,prompt_service,reply_assignment,group_prompt_for,group_prompt_at,
        staff_reader,keyboard FROM outbox
        WHERE destination=%s AND topic IS NOT DISTINCT FROM %s AND sent_id=%s
        AND NOT EXISTS (SELECT 1 FROM staff_cleanup c WHERE c.entry=outbox.id)""",
        destination,
        topic,
        reference,
    )


async def delivered_button(db, e):
    if not e.reference:
        return False
    source = await row(
        db,
        """SELECT keyboard,cover,destination,topic FROM outbox WHERE destination=%s AND topic IS NULL
        AND sent_id=%s AND keyboard IS NOT NULL""",
        e.uid,
        e.reference,
    )
    return has_button(source, e.action)


def has_button(source, action):
    if not source:
        return False
    try:
        buttons = json.loads(source["keyboard"])
    except (TypeError, ValueError, RecursionError):
        return False
    if has_row_indices(buttons):
        if (
            source.get("cover") != "vpn"
            or source.get("destination", 0) <= 0
            or source.get("topic") is not None
            or not grouped_buttons(buttons)
        ):
            return False
        from vpn_bridge.devices import URLS

        return (
            isinstance(action, str)
            and action not in URLS
            and any(button[1] == action for button in buttons)
        )
    return isinstance(buttons, list) and any(
        isinstance(button, list) and len(button) == 2 and button[1] == action
        for button in buttons
    )
