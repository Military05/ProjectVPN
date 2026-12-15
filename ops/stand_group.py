"""Four synthetic buyers and the production aiogram routes on the loopback stand only."""
from __future__ import annotations

import asyncio
import copy
import html
import math
import re
import secrets
import threading
import time
from contextlib import ExitStack
from datetime import UTC, datetime
from uuid import uuid4

import redis.asyncio
from aiogram import Bot, Dispatcher, F
from aiogram.client.default import DefaultBotProperties
from aiogram.client.session.base import BaseSession
from aiogram.types import Message, Update

from beta import BROWSER_ID, wait_for
from shop_bot.apps.bot.clients.backend_api import BackendApiClient
from shop_bot.apps.bot.handlers import setup_router
from shop_bot.core.config import Settings
from shop_bot.infrastructure.redis.dedup import RedisDeduplicator
from vault import require


def public_text(value: str) -> str:
    """A synthetic credential still has no place in the simulator UI."""
    text = html.unescape(re.sub(r"<[^>]*>", "", value))
    text = re.sub(r"\b(?:vless|vmess|trojan|ss|https?)://\S+", "«Ссылка скрыта на стенде»", text, flags=re.I)
    return re.sub(r"\b[\da-f]{8}-(?:[\da-f]{4}-){3}[\da-f]{12}\b", "«Учебный профиль»", text, flags=re.I)


def message(uid: int, number: int, text: str, *, sender: int | None = None) -> dict:
    return {"message_id": number, "date": int(time.time()), "chat": {"id": uid, "type": "private"},
            "from": {"id": sender or uid, "first_name": "Участник", "is_bot": sender is not None}, "text": text}


class LocalSession(BaseSession):
    """No Telegram credentials, sockets, downloads or transport fallback."""

    def __init__(self):
        super().__init__()
        self.uid = 0
        self.screens: dict[int, dict] = {}
        self.actions: dict[int, dict] = {}

    async def close(self):
        self.actions.clear()
        self.screens.clear()

    async def stream_content(self, *args, **kwargs):
        raise RuntimeError("stand_download_disabled")
        yield b""  # Async generator required by the aiogram session interface.

    async def make_request(self, bot, method, timeout=None):
        kind = method.__api_method__
        if kind == "answerCallbackQuery":
            return True
        require(kind in ("sendMessage", "editMessageText", "sendPhoto") and int(method.chat_id) == self.uid,
                "stand_transport_rejected")
        markup = method.reply_markup
        body = public_text(method.text) if kind != "sendPhoto" else "QR-код сформирован. На стенде код скрыт."
        screen = {"text": body, "rows": []}
        actions = {}
        for row in getattr(markup, "inline_keyboard", ()):
            items = []
            for button in row:
                key = secrets.token_hex(12)
                payment = re.fullmatch(r"https://shop\.invalid/checkout/([1-9]\d*)", button.url or "")
                if payment:
                    actions[key] = ("pay", int(payment[1]))
                elif button.callback_data and button.callback_data not in ("ui2:hide_qr", "ui2:qr"):
                    actions[key] = ("callback", button.callback_data)
                else:
                    # No external links or copyable VPN parameters leave the stand.
                    continue
                items.append({"id": key, "title": public_text(button.text), "charge": bool(payment)})
            if items:
                screen["rows"].append(items)
        self.screens[self.uid] = screen
        self.actions[self.uid] = actions
        response = message(self.uid, getattr(method, "message_id", None) or 100, body, sender=bot.id)
        return Message.model_validate({**response, "reply_markup": markup}, context={"bot": bot})


class Group:
    """One local operator switches synthetic actors. Each callback is bound to the displayed keyboard."""
    files = {"/": ("group.html", "text/html"), "/group.js": ("group.js", "text/javascript"),
             "/group.css": ("group.css", "text/css")}

    def __init__(self, base):
        self.lab = base.lab
        require(self.lab.participants == list(range(BROWSER_ID, BROWSER_ID + 4))
                and self.lab.env["YOOKASSA_SHOP_ID"] == "stand" and self.lab.env["APP_ENV"] == "staging"
                and self.lab.url.startswith("http://127.0.0.1:")
                and "@127.0.0.1:" in self.lab.env["REDIS_URL"], "isolated_group_required")
        self.views = [copy.copy(base) for _ in self.lab.participants]
        for view, uid in zip(self.views, self.lab.participants, strict=True):
            view.uid = uid
        self.lock = threading.Lock()
        self.stack = ExitStack()
        self.counter = 0
        self.trials: dict[int, tuple[int, datetime]] = {}

    def __enter__(self):
        try:
            self.runner = self.stack.enter_context(asyncio.Runner())
            self.runner.run(self.connect())
            self.stack.callback(lambda: self.runner.run(self.close()))
            self.populate()
            return self
        except BaseException:
            self.stack.close()
            raise

    def __exit__(self, *_):
        with self.lock:
            self.stack.close()

    async def connect(self):
        self.session = LocalSession()
        self.bot = Bot(token=self.lab.env["BOT_TOKEN"], session=self.session,
                       default=DefaultBotProperties(parse_mode="HTML"))
        self.cache = redis.asyncio.Redis.from_url(self.lab.env["REDIS_URL"], socket_timeout=3)
        config = Settings(_env_file=None, backend_base_url=self.lab.url,
                          internal_api_key=self.lab.env["INTERNAL_API_KEY"], app_env="staging",
                          closed_beta_enabled=True, beta_telegram_ids=self.lab.participants,
                          payment_default_provider="yookassa", yookassa_shop_id="stand",
                          yookassa_secret_key=self.lab.env["YOOKASSA_SECRET_KEY"])
        self.backend = BackendApiClient(config)
        self.dispatcher = Dispatcher()
        users = frozenset(self.lab.participants)
        self.dispatcher.message.filter(F.from_user.id.in_(users))
        self.dispatcher.callback_query.filter(F.from_user.id.in_(users))
        self.dispatcher.include_router(setup_router(self.backend, RedisDeduplicator(self.cache),
                                                    config.payment_default_provider, config.bot_dedup_ttl_seconds))

    async def close(self):
        await self.backend.close()
        await self.cache.aclose()
        await self.session.close()

    async def send(self, view, callback: str | None = None):
        self.counter += 1
        self.session.uid = view.uid
        if callback:
            source = message(view.uid, 100, self.session.screens[view.uid]["text"], sender=self.bot.id)
            update = {"callback_query": {"id": uuid4().hex, "from": {"id": view.uid, "is_bot": False,
                      "first_name": "Участник"}, "message": source, "chat_instance": "local", "data": callback}}
        else:
            update = {"message": message(view.uid, self.counter, "/start")}
        incoming = Update.model_validate({"update_id": self.counter, **update}, context={"bot": self.bot})
        await self.dispatcher.feed_update(self.bot, incoming)
        require(view.uid in self.session.screens, "no_bot_response")

    def populate(self):
        worker = self.lab.children["worker"]
        for index, view in enumerate(self.views):
            for _ in range((0, 1, 2, 1)[index]):
                wait_for(worker, lambda: view.terms()["server_id"], "group_seat")
                order = view.action({"action": "buy", "tag": view.terms()["tag"], "key": str(uuid4())})["order"]
                view.action({"action": "confirm", "order": order})
                wait_for(worker, lambda: self.lab.pg.sql(f"""
                    SELECT EXISTS (
                        SELECT FROM subscription_periods t JOIN vpn_configurations v USING(subscription_id)
                        JOIN vpn_expiry_states e USING(vpn_configuration_id)
                        WHERE t.payment_order_id={int(order)} AND t.is_paid AND v.status='active'
                        AND e.status='confirmed' AND e.desired_expires_at >= t.expires_at
                    )""") == "t", "group_profile")
                if index == 3:
                    view.action({"action": "refund", "order": order})
                    wait_for(worker, lambda: not view.get("dashboard", telegram_id=view.uid)["vpn_configuration"]
                             and view.get("orders", telegram_id=view.uid)["orders"][0]["state"] == "refunded",
                             "group_refund")
            self.runner.run(self.send(view))
        require([len([p for p in v.get("periods", telegram_id=v.uid)["periods"] if p["is_paid"]])
                 for v in self.views] == [0, 1, 2, 0], "group_periods")

    def last_minute(self, view, number: int) -> bool:
        """Move one synthetic paid period to its final minute. Never accept a duration or a DB from the UI."""
        if type(number) is not int or not 0 < number < 2**63:
            raise ValueError
        lab = self.lab
        require(lab.folder.name.startswith("projectvpn-stand-") and lab.pg.env["PGHOST"] == "127.0.0.1"
                and lab.pg.env["PGUSER"] == "pvbeta" and lab.env["YOOKASSA_SHOP_ID"] == "stand"
                and (lab.folder / "shop" / f"paid-{number}").is_file(), "group_stand_required")
        dashboard = view.get("dashboard", telegram_id=view.uid)
        profile = dashboard.get("vpn_configuration") or {}
        sub = dashboard.get("subscription") or {}
        if profile.get("status") != "active" or not sub:
            return False
        config = int(profile["vpn_configuration_id"])
        user = int(dashboard["user"]["user_id"])
        sid = int(sub["subscription_id"])
        # Lock this actor's funded period and reject renewals, stale buttons and duplicate clicks.
        point = lab.pg.sql(f"""
            WITH candidate AS (
                SELECT p.subscription_period_id FROM subscription_periods p
                JOIN subscriptions s USING (subscription_id)
                JOIN vpn_configurations v USING (subscription_id)
                WHERE s.user_id={user} AND s.subscription_id={sid} AND s.status='active'
                  AND v.vpn_configuration_id={config} AND v.status='active' AND v.desired_state='active'
                  AND p.is_paid AND p.payment_order_id={number} AND p.starts_at <= now()
                  AND p.expires_at > now() + interval '1 minute'
                  AND NOT EXISTS (SELECT 1 FROM subscription_periods future
                     WHERE future.subscription_id=s.subscription_id AND future.is_paid
                       AND future.expires_at > now() AND future.subscription_period_id <> p.subscription_period_id)
                FOR UPDATE OF s,p
            )
            UPDATE subscription_periods p SET expires_at=date_trunc('second',now()) + interval '1 minute'
            FROM candidate c WHERE c.subscription_period_id=p.subscription_period_id
            RETURNING extract(epoch FROM p.expires_at)
        """)
        if not point:
            return False
        view.previous = profile["client_uuid"]
        self.trials[view.uid] = number, datetime.fromtimestamp(float(point), UTC)
        # Deliver the new end time through the same reconciliation and agent queue used by the app.
        response = lab.http.post(f"/admin/vpn-configurations/{config}/expiry/retry", headers=lab.admin,
                                 json={"reason": "Последняя минута учебной подписки на Mac"})
        result = response.raise_for_status().json()["status"]
        if result not in {"queued", "pending", "confirmed"}:
            return False
        # Show the new confirmed expiry in the bot, not the old date while the worker is still writing.
        limit = time.monotonic() + 5
        while time.monotonic() < limit:
            sync = view.get("dashboard", telegram_id=view.uid).get("expiry_sync") or {}
            if sync.get("status") == "confirmed":
                return True
            time.sleep(.15)
        return False

    def cycle(self, view, state: dict) -> dict:
        now = datetime.now(UTC)
        paid = [p for p in state["periods"] if p["is_paid"]]
        active = [p for p in paid if datetime.fromisoformat(p["expires_at"]) > now]
        trial = self.trials.get(view.uid)
        if trial:
            number, deadline = trial
            if (any(p["payment_order_id"] == number for p in paid)
                    and all(p["payment_order_id"] == number for p in active)):
                return {"trial": {"order": number, "remaining": max(0, math.ceil((deadline - now).total_seconds())),
                                  "deadline": deadline.isoformat()}}
            self.trials.pop(view.uid, None)
        if state["profile"] == "active" and len(active) == 1 and datetime.fromisoformat(active[0]["starts_at"]) <= now:
            return {"shorten_order": active[0]["payment_order_id"]}
        return {}

    def state(self):
        return self.action({"action": "read", "account": 0})

    def action(self, data: dict) -> dict:
        index = data.get("account")
        if type(index) is not int or not 0 <= index < len(self.views):
            raise ValueError
        with self.lock:
            view = self.views[index]
            action = data.get("action")
            outcome = {}
            if action == "summary":
                response = self.lab.http.get("/admin/pilot/summary", headers=self.lab.admin)
                summary = response.raise_for_status().json()
                require(summary.get("enabled") and summary.get("participants") == len(self.views),
                        "group_summary_required")
                return {k: summary[k] for k in ("as_of", "participants", "registered", "orders", "covered",
                                                "with_profile", "upcoming", "ended", "renewals", "unresolved", "totals")}
            if action == "start":
                self.runner.run(self.send(view))
            elif action == "press":
                lookup = self.session.actions.get(view.uid, {})
                button = lookup.get(data.get("button"))
                if not button:
                    return {"stale": True}
                kind, value = button
                if kind == "pay":
                    lookup.pop(data["button"])
                    view.action({"action": "confirm", "order": value})
                    outcome["accepted"] = value
                    self.runner.run(self.send(view, f"ui2:check:{value}"))
                else:
                    self.runner.run(self.send(view, value))
            elif action == "last_minute":
                if not self.last_minute(view, data.get("order")):
                    outcome["trial_unavailable"] = True
                self.runner.run(self.send(view))
            elif action == "watch":
                trial = self.trials.get(view.uid)
                if trial and trial[0] == data.get("order") and datetime.now(UTC) >= trial[1]:
                    self.runner.run(self.send(view))
                    outcome.update(view.action({"action": "probe"}))
            elif action == "probe":
                outcome.update(view.action({"action": "probe"}))
            elif action in ("order", "refund", "pay"):
                n = data.get("order")
                if type(n) is not int or n not in {
                    r["payment_order_id"] for r in view.get("orders", telegram_id=view.uid)["orders"]
                }:
                    raise ValueError
                if action == "pay":
                    view.action({"action": "confirm", "order": n})
                    outcome["accepted"] = n
                if action == "refund":
                    view.action({"action": "refund", "order": n})
                    outcome["refunding"] = n
                self.runner.run(self.send(view, f"ui2:check:{n}"))
            elif action != "read":
                raise ValueError
            result = view.state()
            subscription = result["subscription"] or {}
            return {"account": index, "bot": self.session.screens[view.uid], "orders": result["orders"],
                    "periods": result["periods"], "profile": result["profile"], "can_probe": result["can_probe"],
                    "until": subscription.get("access_until") or subscription.get("expires_at"),
                    **self.cycle(view, result), **outcome}
