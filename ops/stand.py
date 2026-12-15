#!/usr/bin/env python3
"""Disposable macOS beta with a real local 3x-ui, Xray, node agent and a simulated shop."""
from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import os
import secrets
import signal
import sqlite3
import subprocess as sp
import sys
import tempfile
import threading
import time
import webbrowser
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from uuid import UUID, uuid4

import httpx

from beta import BROWSER_ID, LOCAL, Lab, free_port, migrate, process, seed, wait_for
from beta_web import Browser, serve
from shop_bot.core.config import Settings
from shop_bot.infrastructure.xui import XuiClient
from vault import Unsafe, atomic, require

XRAY = "xray-darwin-amd64"
SANDBOX = ["/usr/bin/sandbox-exec", "-p",
           '(version 1) (allow default) (deny network-outbound) (allow network-outbound (remote ip "localhost:*"))']

SERVICE = [*SANDBOX, sys.executable, Path(__file__).with_name("stand_service.py").resolve()]


class Echo(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        if self.path != "/check":
            self.send_error(404)
            return
        self.send_response(200)
        self.send_header("Content-Length", str(len(self.server.challenge)))
        self.end_headers()
        self.wfile.write(self.server.challenge)


class Tunnel(Browser):
    def __init__(self, lab: Lab, target: ThreadingHTTPServer, port: int, control: str):
        super().__init__(lab, BROWSER_ID)
        self.target, self.port, self.control = target, port, control
        self.previous: str | None = None
        self.lock = threading.Lock()

    def state(self) -> dict:
        state = super().state()
        state.update(loopback=True, can_probe=bool(self.previous or state["profile"] == "active"))
        return state

    def _probe(self, uid: str) -> bool:
        lab = self.lab
        port = free_port()
        config = {
            "log": {"loglevel": "warning", "access": "none"},
            "inbounds": [{"listen": LOCAL, "port": int(port), "protocol": "http", "settings": {}}],
            "outbounds": [{"protocol": "vless", "tag": "probe", "settings": {"vnext": [{
                "address": LOCAL, "port": self.port, "users": [{"id": str(UUID(uid)), "encryption": "none"}],
            }]}}, {"protocol": "blackhole", "tag": "blocked"}],
            "routing": {"rules": [
                {"type": "field", "ip": [LOCAL + "/32"], "port": str(self.target.server_port), "outboundTag": "probe"},
                {"type": "field", "network": "tcp,udp", "outboundTag": "blocked"},
            ]},
        }
        cfg = lab.folder / "client.json"
        atomic(cfg, json.dumps(config))
        try:
            with process(lab.folder, "client", [*SANDBOX, lab.folder / XRAY, "run", "-c", cfg], lab.base) as child:
                with httpx.Client(proxy=f"http://{LOCAL}:{port}", timeout=.8, trust_env=False) as http:
                    deadline = time.monotonic() + 2.5
                    while time.monotonic() < deadline:
                        require(child.poll() is None, "client_stopped")
                        try:
                            reply = http.get(f"http://{LOCAL}:{self.target.server_port}/check")
                            if reply.status_code == 200 and reply.content == self.target.challenge:
                                return True
                        except httpx.HTTPError:
                            pass
                        time.sleep(.15)
            return False
        finally:
            cfg.unlink(missing_ok=True)

    def action(self, data: dict) -> dict:
        with self.lock:
            action = data.get("action")
            if action not in ("probe", "confirm", "refund"):
                return super().action(data)
            profile = self.get("dashboard", telegram_id=self.uid)["vpn_configuration"]
            if profile and profile["status"] == "active":
                self.previous = profile["client_uuid"]
            if action == "probe":
                if self.previous is None:
                    return {"probe": "absent"}
                if self._probe(self.previous):
                    return {"probe": "connected"}
                return {"probe": "denied" if self._probe(self.control) else "unavailable"}
            number = data.get("order")
            if type(number) is not int or not 0 < number < 2**63:
                raise ValueError
            # Verify ownership before touching the local shop. Never credit an arbitrary order.
            order = self.post(f"orders/{number}/check", request_id=f"stand-{number}")
            refund = action == "refund"
            if (refund and order["state"] == "refunded") or (not refund and order["state"] == "paid"):
                return {"refunding" if refund else "accepted": True}
            permitted = ("paid",) if refund else ("pending", "unavailable", "checking")
            if order["state"] not in permitted:
                raise ValueError
            catalog = self.lab.folder / "shop"
            if not (catalog / f"invoice-{number}").is_file():
                raise ValueError
            (catalog / f"{'refund' if refund else 'paid'}-{number}").touch()
            event = {"event": "refund.succeeded" if refund else "payment.succeeded",
                     "object": {"id": f"{'r' if refund else 'p'}-{number}"}}
            self.lab.http.post("/webhooks/yookassa", json=event).raise_for_status()
            return {"refunding" if refund else "accepted": True}


async def inbound(settings: Settings, port: int, control: str) -> None:
    panel = XuiClient(settings)
    async with httpx.AsyncClient(base_url=panel.base_url, trust_env=False, timeout=5) as session:
        await panel._login(session)
        response = await session.post("/panel/api/inbounds/add", json={
            "enable": True, "listen": LOCAL, "port": port, "remark": "local-check", "protocol": "vless",
            "settings": json.dumps({"clients": [], "decryption": "none", "fallbacks": []}),
            "streamSettings": json.dumps({"network": "tcp", "security": "none",
                                         "tcpSettings": {"header": {"type": "none"}}}),
            "sniffing": json.dumps({"enabled": False}),
        })
        response.raise_for_status()
        panel._validated_body(response)
    row = await panel.get_inbound(inbound_id=1)
    require(row.get("listen") == LOCAL and row.get("port") == port, "invalid_inbound")
    # Keep one control client for proving that denial is specific to the refunded account.
    await panel.add_client(inbound_id=1, client_uuid=control, email="stand-control", flow=None,
                           expires_at=datetime.now(UTC) + timedelta(days=1))


def provision_panel(
    lab: Lab, assets: Path, stack: contextlib.ExitStack, *, services: contextlib.ExitStack | None = None,
    parallel_start: bool = False,
) -> Tunnel:
    # During a restore drill the panel stays up while both the writers and storage are replaced.
    services = services if services is not None else stack
    directory = lab.folder
    (directory / XRAY).symlink_to(assets / XRAY)
    user, password, control = "local" + secrets.token_hex(4), secrets.token_hex(24), str(uuid4())
    ports = set()
    while len(ports) < 4:
        ports.add(int(free_port()))
    web, vpn, api, metrics = ports
    target = stack.enter_context(ThreadingHTTPServer((LOCAL, 0), Echo))
    target.challenge = secrets.token_bytes(128)
    threading.Thread(target=target.serve_forever, daemon=True).start()
    stack.callback(target.shutdown)
    command = [*SANDBOX, assets / "panel2"]
    env = dict(lab.base, XUI_DB_FOLDER=str(directory), XUI_BIN_FOLDER=str(directory),
               XUI_LOG_FOLDER=str(directory), XUI_LOG_LEVEL="warning", GOMAXPROCS="2")
    init = sp.run([*command, "setting", "-listenIP", LOCAL, "-port", str(web), "-webBasePath", "/",
                   "-username", user, "-password", password], cwd=directory, env=env, capture_output=True, timeout=15)
    require(init.returncode == 0, "panel_setup")
    template = json.loads((assets / "panel-v2/web/service/config.json").read_text())
    template["inbounds"][0].update(listen=LOCAL, port=api)
    template["metrics"]["listen"] = f"{LOCAL}:{metrics}"
    template["routing"]["rules"] = [template["routing"]["rules"][0],
        {"type": "field", "ip": [LOCAL + "/32"], "port": str(target.server_port), "outboundTag": "direct"},
        {"type": "field", "network": "tcp,udp", "outboundTag": "blocked"}]
    with contextlib.closing(sqlite3.connect(directory / "x-ui.db")) as db, db:
        for key, value in dict(subEnable="false", subListen=LOCAL, webListen=LOCAL, tgBotEnable="false",
                               xrayTemplateConfig=json.dumps(template)).items():
            db.execute("DELETE FROM settings WHERE key=?", (key,))
            db.execute("INSERT INTO settings(key,value) VALUES(?,?)", (key, value))
    child = stack.enter_context(process(directory, "panel", command, env))
    lab.children["panel"] = child
    base = f"http://{LOCAL}:{web}"
    wait_for(child, lambda: lab.http.get(base + "/").status_code == 200, "panel")
    time.sleep(.6)
    asyncio.run(inbound(Settings(_env_file=None, xui_base_url=base, xui_username=user, xui_password=password),
                        vpn, control))
    agent = free_port()
    lab.env.update(PANEL_MODE="xui", XUI_BASE_URL=base, XUI_USERNAME=user, XUI_PASSWORD=password, XUI_INBOUND_ID="1",
                   NODE_AGENT_RUNTIME_MODE="xui", NODE_AGENT_NODE_KEY="stand", NODE_AGENT_KEY_ID="local",
                   NODE_AGENT_PUBLIC_HOST="stand.invalid", NODE_AGENT_PUBLIC_PORT=str(vpn),
                   NODE_AGENT_INBOUND_ID="1", NODE_AGENT_SECURITY="none", NODE_AGENT_FLOW="",
                   NODE_STATUS_SYNC_INTERVAL_SECONDS="5", CAPACITY_REOPEN_SECONDS="3",
                   NODE_AGENT_STATUS_MAX_CLIENTS=str(max(4, len(lab.participants) + 1)), CAPACITY_DIRECT_QUOTA="0", CAPACITY_MANAGED_NODE_IDS="[1]",
                   VPN_EXPIRY_MODE="repair", VPN_EXPIRY_NODE_IDS="[1]", PAYMENT_DEFAULT_PROVIDER="yookassa",
                   YOOKASSA_SHOP_ID="stand", YOOKASSA_SECRET_KEY=secrets.token_hex(32),
                   YOOKASSA_WEBHOOK_ALLOWED_NETWORKS='["127.0.0.1/32"]')
    lab.pg.sql(f"""
        INSERT INTO nodes(node_key,display_name,api_base_url) VALUES('stand','Local Xray','http://{LOCAL}:{agent}');
        INSERT INTO node_status(node_id) VALUES(1);
        INSERT INTO node_credentials(node_id,key_id,shared_secret) VALUES(1,'local','{lab.env["NODE_AGENT_SHARED_SECRET"]}');
        UPDATE server_endpoints SET node_id=1, local_inbound_id='1',security='none', flow=NULL, port={vpn};
    """)
    node = services.enter_context(lab.service("node_agent", command=SERVICE, PORT=agent))

    def check_agent() -> None:
        wait_for(node, lambda: lab.http.get(f"http://{LOCAL}:{agent}/agent/health").status_code == 401, "agent")

    if not parallel_start:
        check_agent()
    api_process = services.enter_context(lab.service("api", command=SERVICE, wait_for_api=not parallel_start))
    worker = services.enter_context(lab.service("worker", command=SERVICE))
    if parallel_start:
        # All three processes are independent until the first purchase. Check each before seeding buyers.
        check_agent()
        wait_for(api_process, lambda: lab.http.get("/health/ready").is_success, "api")
    browser = Tunnel(lab, target, vpn, control)
    wait_for(worker, lambda: browser.terms()["server_id"], "capacity")
    require(browser._probe(control), "stand_probe_failed")
    return browser


class GroupStartup:
    """Serve the browser on the same origin and token throughout bootstrap."""
    files = {"/": ("group.html", "text/html"), "/group.js": ("group.js", "text/javascript"),
             "/group.css": ("group.css", "text/css")}

    def __init__(self):
        self.stage = 0
        self.group = None

    def state(self) -> dict:
        return self.action({"action": "read", "account": 0})

    def action(self, data: dict) -> dict:
        group = self.group
        if group is None:
            return {"startup": self.stage}
        return group.action(data)

    def serve_during_startup(self, server) -> None:
        self.thread = threading.Thread(target=server.serve_forever, args=(.12,), daemon=True)
        self.thread.start()

    def stop_startup(self, server) -> None:
        if self.thread.is_alive():
            server.shutdown()
            self.thread.join()


def open_window(address: str, no_browser: bool) -> None:
    print(f"Личный кабинет  {address}", flush=True)
    if not no_browser:
        webbrowser.open(address)


def run(args) -> None:
    require(sys.platform == "darwin" and os.geteuid() != 0, "non_root_macos_required")
    family_pg = getattr(args, "family_pg_bin", None)
    check = getattr(args, "family_check", False)
    require(not check or family_pg, "family_check_requires_family_pg")
    if family_pg:
        args.group = True
    assets = args.assets.resolve(strict=True)
    for name in (XRAY, "panel2", "panel-v2/web/service/config.json"):
        require((assets / name).is_file(), "missing_stand_binaries")
    with tempfile.TemporaryDirectory(prefix="projectvpn-stand-", dir="/tmp") as work:
        users = [BROWSER_ID, BROWSER_ID + 1] if args.recovery_report else [BROWSER_ID]
        if args.group:
            users = list(range(BROWSER_ID, BROWSER_ID + 4))
        lab = Lab(Path(work).resolve(), args.pg_bin, args.redis_server, users)
        if args.recovery_report:
            from stand_restore import rehearse

            rehearse(lab, assets, provision_panel, SERVICE, args.recovery_report)
            return
        print("Запускаю тестовую панель, агент и Xray. Деньги не списываются.", flush=True)
        with contextlib.ExitStack() as stack:
            startup = GroupStartup() if args.group and not check else None
            if startup:
                if family_pg:
                    from stand_family import family_files

                    startup.files = {**startup.files, **family_files()}
                server, address = stack.enter_context(serve(startup))
                startup.serve_during_startup(server)
                stack.callback(startup.stop_startup, server)
                open_window(address, args.no_browser)
            stack.enter_context(lab.storage())
            if startup:
                startup.stage = 1
            (lab.folder / "shop").mkdir()
            migrate(lab.folder, lab.env)
            seed(lab.pg)
            if family_pg:
                from stand_family import launch

                launch(lab, family_pg, stack, check=check)
            if args.group:
                lab.env.update(BACKGROUND_SYNC_INTERVAL_SECONDS="5", VPN_EXPIRY_REPAIRS_PER_MINUTE="12",
                               VPN_EXPIRY_READS_PER_MINUTE="36")
            print("Готовлю профиль и проверяю соединение с агентом…", flush=True)
            if startup:
                startup.stage = 2
            view = provision_panel(lab, assets, stack, parallel_start=bool(startup) or check)
            if check:
                from stand_family import FamilyGroup
                from stand_family_check import acceptance

                with FamilyGroup(view) as group:
                    acceptance(group, SERVICE)
                return
            if startup:
                startup.stage = 3
                from stand_group import Group

                print("Готовлю четыре учебных аккаунта и локальный диалог с ботом…", flush=True)
                if family_pg:
                    from stand_family import FamilyGroup

                    group = stack.enter_context(FamilyGroup(view))
                else:
                    group = stack.enter_context(Group(view))
                startup.stop_startup(server)
                startup.group = group
                stack.callback(setattr, startup, "group", None)
                print("Группа готова. Можно начинать.", flush=True)
            else:
                server, address = stack.enter_context(serve(view))
            if family_pg:
                login = json.loads((lab.folder / "family-login.json").read_text())
                print(f"Панель Family  {group.panel}\nЛогин  {login['username']}\nВременный пароль  {login['password']}")
            else:
                atomic(lab.folder / "admin.key", lab.env["ADMIN_API_TOKEN"] + "\n")
                print(f"Управление  {lab.url}/admin-ui/\nКлюч  {lab.folder / 'admin.key'}")
            print("Ctrl+C остановит стенд и удалит его временные заказы.", flush=True)
            if not startup:
                open_window(address, args.no_browser)
            while True:
                if family_pg:
                    group.maintain_api(SERVICE)
                lab.alive()
                server.handle_request()


if __name__ == "__main__":
    os.umask(0o077)
    # The launcher must not inherit deployment settings or proxy its local panel login.
    for name in tuple(os.environ):
        if name.lower() in Settings.model_fields or name.lower().endswith("_proxy"):
            del os.environ[name]
    parser = argparse.ArgumentParser(description=__doc__)
    for flag in ("pg-bin", "redis-server", "assets"):
        parser.add_argument("--" + flag, type=Path, required=True)
    parser.add_argument("--no-browser", action="store_true")
    parser.add_argument("--family-check", action="store_true",
                        help="Verify four temporary Family buyers, including an API outage, then exit")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--family-pg-bin", type=Path, help="Four Family buyers, separate temporary PostgreSQL 17")
    mode.add_argument("--group", action="store_true", help="Four local buyer scenarios with an offline bot session")
    mode.add_argument("--recovery-report", type=Path,
                      help="Run a disposable restore drill instead of opening the browser. Write a new JSON file.")

    def interrupt(*_):
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, interrupt)
    signal.signal(signal.SIGHUP, interrupt)
    try:
        run(parser.parse_args())
    except KeyboardInterrupt:
        print("Стенд остановлен.")
    except Exception as exc:
        code = str(exc) if isinstance(exc, Unsafe) else type(exc).__name__
        print(f"Стенд не запущен ({code}).", file=sys.stderr)
        sys.exit(1)
