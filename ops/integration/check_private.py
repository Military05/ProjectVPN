"""Critical post-install check. No Telegram requests, no keys, customer IDs or payment data in output."""

import base64
import hashlib
import http.client
import json
import socket
from pathlib import Path
from urllib.parse import urlsplit

CONF = Path("/etc/projectvpn")


class Local(http.client.HTTPConnection):
    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(8)
        self.sock.connect("/run/family-vpn-api/api.sock")


def require(ok, label):
    if not ok:
        print("stopped:", label, flush=True)
        raise RuntimeError(label)


def request(route, *, method="GET", role="bot", payload=None, expected=200):
    headers = {"Content-Type": "application/json", "Connection": "close"}
    if role == "bot":
        headers["X-Internal-Api-Key"] = (CONF / "vpn.internal").read_text().strip()
    if role == "admin":
        headers["X-Admin-Token"] = (CONF / "vpn.admin").read_text().strip()
    conn = Local("localhost")
    try:
        conn.request(
            method,
            route,
            body=json.dumps(payload).encode() if payload is not None else None,
            headers=headers,
        )
        r = conn.getresponse()
        data = r.read(300000)
        require(r.status == expected, route.split("?")[0] + " status " + str(r.status))
        if expected != 200:
            return None
        if route == "/bot/family/profile":
            require("no-store" in r.getheader("Cache-Control", ""), "credential response cache")
        return json.loads(data)
    finally:
        conn.close()


def check(register=False):
    ids = json.loads((CONF / "vpn.members").read_bytes())
    grants = json.loads((CONF / "family.profiles").read_bytes())["grants"]
    require(len(ids) == 2 and len(set(ids)) == 2, "roster")
    require(request("/health/ready", role=None)["status"] == "ready", "readiness")
    flags = request("/admin/runtime", role="admin")
    require(
        flags["closed_beta"]
        and flags["new_sales_paused"]
        and flags["deployment_pause"]
        and not flags["customer_messages_enabled"]
        and not flags["notifications_enabled"]
        and not flags["simulated_payments"]
        and flags["participants"] == 2,
        "switches",
    )
    print("loopback socket, schema and sales guard verified", flush=True)
    require(set(grants) == set(map(str, ids)), "binding")
    invalid = next(n for n in range(1, 4) if n not in ids)
    request(f"/bot/family?telegram_id={invalid}", expected=403)
    request(f"/bot/family?telegram_id={ids[0]}&telegram_id={ids[1]}", expected=403)
    request(
        "/bot/family/profile",
        method="POST",
        payload={"telegram_id": invalid, "kind": "key"},
        expected=403,
    )
    request(
        "/bot/family/profile",
        method="POST",
        role="admin",
        payload={"telegram_id": ids[0], "kind": "key"},
        expected=401,
    )
    request("/admin/family", role="bot", expected=401)
    request("/bot/orders", method="POST", payload={"telegram_id": ids[0]}, expected=404)
    request("/bot/orders/1/simulate", method="POST", payload={"telegram_id": ids[0]}, expected=404)
    request("/webhooks/yookassa", method="POST", role=None, payload={}, expected=404)
    print("denied other identities, crossing roles, orders, simulation and payments", flush=True)
    seen = set()
    for i, uid in enumerate(ids, 1):
        info = request(f"/bot/family?telegram_id={uid}")
        require(info["active"] and info["slot"] == i and info["online"] is True, "member status")
        require(
            set(info) == {"slot", "active", "location", "online", "sent", "received", "updated"},
            "member fields",
        )
        dashboard = request(f"/bot/dashboard?telegram_id={uid}")
        if dashboard["user"] is None and register:
            request(
                "/bot/register",
                method="POST",
                payload={"telegram_id": uid, "name_or_nick": f"Участник {i:02}"},
            )
            dashboard = request(f"/bot/dashboard?telegram_id={uid}")
        require(
            dashboard["user"] is not None and not dashboard.get("vpn_configuration"), "registered"
        )
        require(not request(f"/bot/orders?telegram_id={uid}")["orders"], "no orders")
        for kind in ("key", "qr"):
            response = request(
                "/bot/family/profile", method="POST", payload={"telegram_id": uid, "kind": kind}
            )
            value = response["value"]
            require(response["kind"] == kind, "type")
            if kind == "qr":
                require(
                    base64.b64decode(value, validate=True).startswith(b"\x89PNG\r\n\x1a\n"),
                    "QR format",
                )
            else:
                uri = urlsplit(value)
                require(
                    uri.scheme == "vless"
                    and uri.username == grants[str(uid)]["uuid"]
                    and uri.port == 24444
                    and len(value) <= 256,
                    "key binding or Telegram copy length",
                )
                seen.add(hashlib.sha256(value.encode()).digest())
    require(len(seen) == 2, "profiles distinct")
    report = request("/admin/family", role="admin")
    require(report["online"] and report["profiles"] == 2 and report["enabled"], "node report")
    require(
        set(report) == {"enabled", "profiles", "location", "online", "sent", "received", "updated"},
        "safe staff fields",
    )
    summary = request("/admin/pilot/summary", role="admin")
    roster = request("/admin/pilot/buyers", role="admin")
    require(
        summary["participants"] == summary["registered"] == 2
        and not summary["orders"]
        and not summary["totals"]
        and [b["telegram_id"] for b in roster] == list(map(str, ids)),
        "no billing",
    )
    print("two distinct keys and QR codes, current counters, no orders or financial events")


if __name__ == "__main__":
    check()
