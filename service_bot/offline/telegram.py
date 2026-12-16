"""Synthetic Telegram updates and a capture-only Family transport."""

import time
from types import SimpleNamespace

from aiogram.exceptions import TelegramBadRequest
from aiogram.methods import EditMessageText
from aiogram.types import Update
from application import bind_installation
from config import Config
from delivery import deliver
from menu_cards import CARDS
from storage import row
from telegram_input import handle
from vpn_bridge.client import BUYERS

from . import news

STAFF = 8_000_000_000_001_100
GROUP = -8_000_000_000_001_200
BOT = 8_000_000_000_001_300
TOPICS = {"claude": 10, "chatgpt": 20, "vpn": 30}


def configuration(endpoint):
    return Config(
        GROUP,
        {STAFF},
        TOPICS,
        {"claude": "Claude", "chatgpt": "ChatGPT", "vpn": "VPN"},
        billing_staff={STAFF},
        vpn=endpoint,
    )


def update(index, uid, *, text=None, data=None, reference=None, photo=False, topic=None):
    if uid not in (*BUYERS, STAFF) or (topic and (uid != STAFF or topic not in TOPICS.values())):
        raise ValueError("Invalid actor")
    who = {"id": uid, "is_bot": False, "first_name": "Участник" if uid != STAFF else "Дежурный"}
    chat = {"id": GROUP if topic else uid, "type": "supergroup" if topic else "private"}
    base = {"date": int(time.time()), "chat": chat, "message_thread_id": topic}
    original = {
        **base,
        "message_id": reference,
        "text": "Family",
        "from": {"id": BOT, "is_bot": True, "first_name": "Family"},
    }
    if data:
        if not reference:
            raise ValueError("Missing card")
        body = {
            "callback_query": {
                "id": str(index),
                "from": who,
                "chat_instance": "offline",
                "data": data,
                "message": original,
            }
        }
    else:
        message = {**base, "from": who, "message_id": index}
        if reference:
            message["reply_to_message"] = original
        if photo:
            message.update(
                caption=text,
                photo=[
                    {
                        "file_id": "local_photo",
                        "file_unique_id": "local",
                        "width": 100,
                        "height": 100,
                    }
                ],
            )
        else:
            message["text"] = text
        body = {"message": message}
    return Update.model_validate({"update_id": index, **body})


class Telegram:
    """There is no network bot object, even on an error path."""

    def __init__(self, store, cfg):
        self.store, self.cfg = store, cfg
        self.windows = {}
        self.staff = {}
        self.deleted = set()
        self.sent = 0

    async def start(self):
        await self.store.lock_poller()
        await bind_installation(self.store, self.cfg, BOT)
        record = await row(self.store.db, "SELECT COALESCE(max(id),0) AS last FROM processed")
        self.counter = record["last"]
        record = await row(self.store.db, "SELECT COALESCE(max(sent_id),0) AS last FROM outbox")
        self.sent = max(100_000, record["last"])

    def capture(
        self,
        chat_id,
        text,
        *,
        reply_markup=None,
        message_id=None,
        message_thread_id=None,
        photo=None,
        **_,
    ):
        if chat_id not in (*BUYERS, STAFF, GROUP):
            raise ValueError("Only synthetic destinations are allowed")
        if not message_id:
            self.sent += 1
            message_id = self.sent
        rows = [
            [
                (b.text, b.callback_data or news.BUTTON)
                for b in line
                if b.callback_data or b.url == f"https://t.me/{news.HANDLE}"
            ]
            for line in getattr(reply_markup, "inline_keyboard", ())
        ]
        cover = next(
            (name for name, path in CARDS.items() if path == getattr(photo, "path", None)), None
        )
        card = {
            "text": text or "",
            "rows": [r for r in rows if r],
            "cover": cover,
            "mid": message_id,
        }
        if chat_id == GROUP:
            self.staff[message_id] = {**card, "topic": message_thread_id}
        else:
            self.windows[chat_id] = card
        return SimpleNamespace(message_id=message_id)

    async def send_message(self, chat_id, text, **kwargs):
        return self.capture(chat_id, text, **kwargs)

    async def edit_message_text(self, chat_id, text, message_id, **kwargs):
        current = self.windows.get(chat_id)
        if current and current["mid"] == message_id and current["cover"] is not None:
            # A native Soter text window replaces the earlier Family photo,
            # rather than editing the photo as a text message in place.
            raise TelegramBadRequest(
                EditMessageText(chat_id=chat_id, message_id=message_id, text=text),
                "there is no text in the message to edit",
            )
        return self.capture(chat_id, text, message_id=message_id, **kwargs)

    async def send_photo(self, chat_id, photo, caption, **kwargs):
        return self.capture(chat_id, caption, photo=photo, **kwargs)

    async def edit_message_media(self, chat_id, media, **kwargs):
        return self.capture(chat_id, media.caption, photo=media.media, **kwargs)

    async def delete_message(self, chat_id, message_id, **_):
        self.deleted.add((chat_id, message_id))
        return True

    async def flush(self):
        for _ in range(100):
            if not await deliver(self.store, self, self.cfg):
                return
        raise RuntimeError("Stand outbox did not drain")

    async def input(self, uid, **fields):
        self.counter += 1
        if fields.get("data") and "reference" not in fields:
            fields["reference"] = self.windows[uid]["mid"]
        note = await handle(self.store, self.cfg, update(self.counter, uid, **fields))
        await self.flush()
        return note
