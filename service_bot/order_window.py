"""Repaint only the private order screen that was open during a panel change."""

import json

import order_history
import payment_promises
import shop
from application import Event, home
from storage import row


async def refresh(store, cfg):
    async with store.transaction() as db:
        # The bot's single sender calls this when its delivery queue is idle.
        # A newer screen (including queued support replies) wins over this edit.
        change = await row(
            db,
            "SELECT * FROM order_window_targets ORDER BY entry,bill_id LIMIT 1",
        )
        if not change:
            return False
        await db.execute(
            "DELETE FROM order_window_refresh WHERE entry=%s AND bill_id=%s",
            (change["entry"], change["bill_id"]),
        )
        card = await row(
            db,
            """SELECT w.id,w.destination,w.order_id,w.keyboard,w.prompt_service,
                      o.service,o.archived
               FROM outbox w JOIN orders o ON o.client=w.destination AND o.id=%s
               WHERE w.id=%s AND w.sent_id IS NOT NULL AND w.window_started_at IS NOT NULL
                 AND w.ticket IS NULL AND w.reply_assignment IS NULL AND w.topic IS NULL
                 AND NOT EXISTS (
                     SELECT 1 FROM outbox n WHERE n.destination=w.destination
                       AND n.cover IS NOT NULL AND n.sent_id IS NULL
                       AND n.failed IS NULL AND n.retired_sent_id IS NULL
                 )""",
            change["order_id"],
            change["entry"],
        )
        if not card:
            return True
        uid = card["destination"]
        event = Event(0, uid, "", uid, True, edit_of=card["id"])
        try:
            actions = {
                action
                for _, action in json.loads(card["keyboard"])
                if isinstance(action, str)
            }
        except (ValueError, TypeError, RecursionError):
            return True
        payment_keys = ("prequest", "ontime", "payinfo", "promise", "pday", "psave")
        prefixes = tuple(f"{k}:{change['bill_id']}:" for k in payment_keys)
        if card["order_id"] or f"receipt:{change['order_id']}" in actions:
            if card["archived"] and (card["order_id"] or card["prompt_service"]):
                await shop.catalog(db, cfg, event, card["service"])
            else:
                await order_history.show(db, cfg, event)
        elif {"menu:chatgpt", "menu:claude", "menu:vpn"} <= actions:
            await home(db, cfg, event)
        elif any(action.startswith(prefixes) for action in actions):
            await payment_promises.show(db, cfg, event)
        elif not card["archived"] and any(
            action.startswith("receipt:") for action in actions
        ):
            await order_history.show(db, cfg, event)
        return True
