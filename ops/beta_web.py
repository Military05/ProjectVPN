"""Loopback-only view of the synthetic account. Browser never receives admin or bot credentials."""
from __future__ import annotations

import contextlib
import json
import secrets
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from uuid import UUID

import httpx

from shop_bot.domain.services.offer import offer_tag

ASSETS = Path(__file__).parent / "beta_ui"
FILES = {"/": ("index.html", "text/html"), "/beta.js": ("beta.js", "text/javascript"),
         "/beta.css": ("beta.css", "text/css")}


class Browser:
    def __init__(self, lab, actor: int):
        self.lab = lab
        self.uid = actor

    def get(self, path: str, **params):
        return self.lab.http.get("/bot/" + path, params=params, headers=self.lab.internal).raise_for_status().json()

    def post(self, path: str, **params):
        return self.lab.http.post("/bot/" + path, json=dict(telegram_id=self.uid, **params),
                                  headers=self.lab.internal).raise_for_status().json()

    def terms(self) -> dict:
        item = self.get("tariffs")[0]
        offer = self.get(f"offers/{item['tariff_id']}", telegram_id=self.uid)
        location = next((loc for loc in offer["locations"] if not loc["transition"]), None)
        place = location["server_id"] if location else None
        return dict(tariff_id=item["tariff_id"], days=item["period_days"], amount=item["price_minor"],
                    currency=item["currency"], name=item["tariff_name"], server_id=place,
                    renewal=bool(location and location["renewal"]), paused=offer["paused"],
                    tag=offer_tag(self.uid, item["tariff_id"], place, item["tariff_name"],
                                  item["price_minor"], item["currency"], item["period_days"]))

    def state(self) -> dict:
        dashboard = self.get("dashboard", telegram_id=self.uid)
        history = self.get("orders", telegram_id=self.uid)["orders"]
        periods = self.get("periods", telegram_id=self.uid)["periods"]
        profile = dashboard["vpn_configuration"]
        ticket = None
        if history:
            number = history[0]["payment_order_id"]
            ticket = self.post(f"orders/{number}/check", request_id=f"view-{number}").get("ticket")
        return dict(plan=self.terms(), subscription=dashboard["subscription"], ticket=ticket,
                    profile=profile["status"] if profile else None,
                    orders=[{k: row[k] for k in ("payment_order_id", "state", "issuance", "amount_minor",
                                                 "currency", "created_at")} for row in history],
                    periods=[{k: row[k] for k in ("starts_at", "expires_at", "payment_order_id", "is_paid")}
                             for row in periods])

    def action(self, data: dict) -> dict:
        if data.get("action") == "buy":
            plan = self.terms()
            key = str(UUID(str(data["key"])))
            if plan["tag"] != data["tag"] or not plan["server_id"]:
                return {"changed": True}
            invoice = self.post("orders", tariff_id=plan["tariff_id"], server_id=plan["server_id"],
                                confirmed_offer=plan["tag"], idempotency_key="web-" + key,
                                name_or_nick="Участник беты")
            return {"order": invoice["payment_order_id"]}
        if data.get("action") in ("confirm", "support"):
            number = data["order"]
            if type(number) is not int or not 0 < number < 2**63:
                raise ValueError
            route = "simulate" if data["action"] == "confirm" else "support"
            return self.post(f"orders/{number}/{route}", request_id=f"beta-{number}")
        raise ValueError


@contextlib.contextmanager
def serve(view: Browser):
    token = secrets.token_urlsafe(32)
    files = getattr(view, "files", FILES)

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def respond(self, code, payload, kind="application/json"):
            data = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
            self.send_response(code)
            self.send_header("Content-Type", kind if kind.startswith("image/") else kind + "; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Content-Security-Policy", "default-src 'self'; base-uri 'none'; "
                             "object-src 'none'; frame-ancestors 'none'; form-action 'none'")
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(data)

        def dispatch(self):
            if self.headers.get("Host") != host or self.client_address[0] != "127.0.0.1":
                return self.respond(403, {})
            if self.command == "GET" and self.path in files:
                name, kind = files[self.path]
                return self.respond(200, (ASSETS / name).read_bytes(), kind)
            if not secrets.compare_digest(self.headers.get("Authorization", "").encode(), ("Bearer " + token).encode()):
                return self.respond(403, {})
            if self.command == "GET" and self.path == "/state":
                return self.respond(200, view.state())
            if self.command == "POST" and self.headers.get("Origin") != origin:
                return self.respond(403, {})
            if self.command == "POST" and self.path == "/action":
                size = int(self.headers["Content-Length"])
                if 1 <= size <= 1024 and self.headers.get_content_type() == "application/json":
                    body = json.loads(self.rfile.read(size))
                    if isinstance(body, dict):
                        return self.respond(200, view.action(body))
            return self.respond(404, {})

        def handle_request(self):
            self.connection.settimeout(8)
            try:
                self.dispatch()
            except httpx.HTTPStatusError as exc:
                self.respond(exc.response.status_code, {})
            except (TypeError, KeyError, ValueError):
                self.respond(400, {})
            except (httpx.HTTPError, IndexError, OSError, RuntimeError):
                self.respond(503, {})

        do_GET = do_POST = handle_request

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        server.timeout = 1
        host = f"127.0.0.1:{server.server_port}"
        origin = "http://" + host
        yield server, origin + "/#" + token
