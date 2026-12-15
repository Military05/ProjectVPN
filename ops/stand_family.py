"""Translate the local four-buyer launcher into one Family Telegram ingress."""

from __future__ import annotations

import json
import re
import secrets
import socket
from pathlib import Path
from types import SimpleNamespace

import httpx
from beta import ROOT, process, wait_for
from stand_group import Group, public_text
from stand_notices import StandNotices
from vault import require

FAMILY = ROOT / "service_bot"
POLICY = (
    "(version 1) (allow default) (deny network-outbound) "
    '(allow network-outbound (remote ip "localhost:*") (remote unix-socket (subpath "/private/tmp")))'
)


def family_files():
    return {
        f"/family/{p.name}": (p, "image/jpeg")
        for folder in ("mascots", "cards")
        for p in (FAMILY / "assets" / folder).glob("*.jpg")
        if p.is_file() and not p.is_symlink()
    }


def launch(lab, pg_bin: Path, stack, *, check=False):
    executable = FAMILY / ".venv/bin/python"
    require(executable.is_file() and (pg_bin / "postgres").is_file(), "missing_family_runtime")
    env = dict(
        lab.base,
        PYTHONPATH=str(FAMILY),
        FAMILY_PG_BIN=str(pg_bin.resolve()),
        FAMILY_VPN_URL=lab.url,
        FAMILY_VPN_BETA="true",
        CUSTOMER_MESSAGES_ENABLED="false",
        CAPACITY_NOTIFICATIONS_ENABLED="false",
        FAMILY_VPN_INTERNAL_KEY=lab.env["INTERNAL_API_KEY"],
        FAMILY_VPN_ADMIN_KEY=lab.env["ADMIN_API_TOKEN"],
    )
    entrypoint = "offline.acceptance" if check else "offline.server"
    command = ["/usr/bin/sandbox-exec", "-p", POLICY, executable, "-P", "-m", entrypoint]
    lab.children["family"] = stack.enter_context(
        process(lab.folder, "family", command, env, grace=45)
    )


class FamilyGroup(Group):
    """Reuse the original Xray, fake shop and checks, without installing a second bot router."""

    def call(self, uid, op, **args):
        path = self.lab.folder / "family.sock"
        with socket.socket(socket.AF_UNIX) as conn:
            conn.settimeout(13)
            conn.connect(str(path))
            conn.sendall(json.dumps({"op": op, "uid": uid, **args}).encode() + b"\n")
            with conn.makefile("rb") as stream:
                result = json.loads(stream.readline(65536))
        require("error" not in result, "family_action_failed")
        return result

    async def connect(self):
        wait_for(self.lab.children["family"], (self.lab.folder / "family.sock").is_socket, "family")
        login = json.loads((self.lab.folder / "family-login.json").read_text())
        self.panel = login["origin"] + "/#vpn"
        self.session = SimpleNamespace(screens={}, actions={})
        for i, view in enumerate(self.views):
            view.post("register", name_or_nick=f"Участник {i + 1:02}")
        self.notices = StandNotices(self.lab, self.call)
        self.api_restarted = False

    def maintain_api(self, command):
        """Keep Family up after a local API exit. Bound restarts to avoid a crash loop."""
        child = self.lab.children.get("api")
        if child is None or child.poll() is None:
            return
        self.lab.children.pop("api")
        if not self.api_restarted:
            self.api_restarted = True
            try:
                self.stack.enter_context(
                    self.lab.service("api", command=command, wait_for_api=False)
                )
            except OSError:
                pass
            else:
                print("Перезапускаю локальный VPN API. Family продолжает работать.", flush=True)
                return
        print("VPN API остановлен. Меню и поддержка Family доступны.", flush=True)

    async def close(self):
        await self.notices.close()
        self.session.actions.clear()
        self.session.screens.clear()

    def capture(self, view, card):
        screen = {"text": public_text(card["text"]), "rows": [], "cover": card.get("cover")}
        screen["case"] = card.get("case")
        if card.get("note"):
            screen["note"] = public_text(card["note"])
        actions = {}
        for row in card["rows"]:
            choices = []
            for label, callback in row:
                key = secrets.token_hex(12)
                pay = re.fullmatch(r"ui2:standpay:([1-9][0-9]{0,18})", callback)
                actions[key] = ("pay", int(pay[1])) if pay else ("callback", callback)
                choices.append({"id": key, "title": public_text(label), "charge": bool(pay)})
            screen["rows"].append(choices)
        self.session.screens[view.uid] = screen
        self.session.actions[view.uid] = actions

    async def send(self, view, callback=None):
        # Real button presses always pass through Family's source and ownership checks.
        card = (
            self.call(view.uid, "callback", value=callback)
            if callback
            else self.call(view.uid, "start")
        )
        self.capture(view, card)

    async def refresh_order(self, view, number):
        self.capture(view, self.call(view.uid, "order", value=number))

    def action(self, data):
        index = data.get("account")
        if type(index) is not int or not 0 <= index < len(self.views):
            raise ValueError
        view = self.views[index]
        if data.get("action") == "inbox":
            with self.lock:
                self.runner.run(self.notices.pump())
                return self.call(view.uid, "inbox")
        if data.get("action") == "notice":
            with self.lock:
                current = self.call(view.uid, "inbox")["notice"]
                if not current or current["id"] != data.get("id"):
                    return {"stale": True}
                self.capture(view, self.call(view.uid, "notice", value=data["id"]))
            data = {"action": "read", "account": index}
        if data.get("action") == "reply":
            with self.lock:
                card = self.call(view.uid, "reply", revision=data.get("revision"))
                self.capture(view, card)
            data = {"action": "read", "account": index}
        if data.get("action") == "message":
            with self.lock:
                card = self.call(
                    view.uid, "message", value=data.get("text"), photo=data.get("photo") is True
                )
                self.capture(view, card)
            data = {"action": "read", "account": index}
        try:
            result = super().action(data)
        except httpx.HTTPError:
            if data.get("action") not in {"read", "start", "press"}:
                raise
            # The Family window and support must not depend on the VPN summary.
            result = {
                "account": index,
                "bot": self.session.screens[view.uid],
                "orders": [],
                "periods": [],
                "profile": None,
                "can_probe": False,
                "until": None,
                "unavailable": True,
            }
        result["family"] = True
        result["panel"] = self.panel
        return result
