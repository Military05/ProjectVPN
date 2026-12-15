"""Physical recovery rehearsal limited to a newly created, local Xray stand.

This module accepts no external database, archive, journal, payment or panel settings.
Only the private, disposable cluster made here may ever leave recovery mode.
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import os
import subprocess
import sys
import time
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import urlsplit
from uuid import uuid4

import httpx
import redis

from beta import BROWSER_ID, LOCAL, ROOT, Lab, free_port, migrate, process, seed, wait_for
from recovery import audit, prepare
from shop_bot.core.config import Settings
from shop_bot.infrastructure.xui import XuiClient
from vault import SLOT, Pg, Vault, atomic, require


def version() -> str:
    if (ROOT / ".git").exists():
        return subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip()
    return json.loads((ROOT.parent / "state.json").read_text())["tip"]


async def panel_export(view) -> list[dict]:
    env = view.lab.env
    require(urlsplit(env["XUI_BASE_URL"]).hostname == LOCAL, "local_panel_required")
    panel = XuiClient(Settings(_env_file=None, xui_base_url=env["XUI_BASE_URL"],
                               xui_username=env["XUI_USERNAME"], xui_password=env["XUI_PASSWORD"]))
    inbound = await panel.get_inbound(inbound_id=1)
    clients = json.loads(inbound["settings"])["clients"]
    return [
        {"client_uuid": row["id"], "expires": row["expiryTime"] // 1000, "server_endpoint_id": 1}
        for row in clients if row.get("enable") and row["id"] != view.control
    ]


def buy(view) -> int:
    offer = view.terms()
    require(bool(offer["server_id"]), "route_not_available")
    result = view.action({"action": "buy", "key": str(uuid4()), "tag": offer["tag"]})
    # Sequence values may skip after WAL replay or a rejected purchase. Always use the actual invoice.
    order = result.get("order")
    require(type(order) is int and 0 < order < 2**63, "unexpected_order")
    require(view.action({"action": "confirm", "order": order}).get("accepted"), "shop_unavailable")
    sql = view.lab.pg.sql
    wait_for(view.lab.children["worker"], lambda: sql(f"""
        SELECT EXISTS (
            SELECT FROM subscription_periods t JOIN vpn_configurations v USING(subscription_id)
            JOIN vpn_expiry_states e USING(vpn_configuration_id)
            WHERE t.payment_order_id={order} AND t.is_paid AND v.status='active'
              AND e.status='confirmed' AND e.desired_expires_at >= t.expires_at
        )""") == "t", "confirmed_access")
    require(view.action({"action": "probe"})["probe"] == "connected", "xray_unavailable")
    return order


def stopped_source(lab: Lab, vault: Vault, view, services, revision: str) -> tuple[dict, list, str]:
    pg = lab.pg
    vault.init()
    pg.sql(f"SELECT pg_create_physical_replication_slot('{SLOT}',true)")
    with process(lab.folder, "receiver", [sys.executable, ROOT / "ops/vault.py", "receive", "--root",
                                         vault.root, "--pg-bin", lab.pg_bin], pg.env) as receiver:
        wait_for(receiver, lambda: pg.sql(f"SELECT active FROM pg_replication_slots WHERE slot_name='{SLOT}'") == "t",
                 "receiver")
        vault.base()
        require(pg.sql("SELECT count(*) FROM payment_orders") == "0", "unexpected_fixture")
        order = buy(view)
        services.close()
        # The independent fixture shop has accepted exactly one operation for our first synthetic account.
        fixture = lab.folder / "shop"
        invoice = json.loads((fixture / f"invoice-{order}").read_text())
        require((fixture / f"paid-{order}").exists() and invoice["amount"] == {"value": "99.00", "currency": "RUB"}
                and invoice["id"] == f"p-{order}", "fixture_statement_mismatch")
        statement = [dict(provider="yookassa", order_id=order, user_id=1, payment_id=invoice["id"],
                          operation_id=invoice["id"], amount_minor=9900, currency="RUB", kind="payment_paid")]
        url = urlsplit(pg.sql("SELECT api_base_url FROM nodes WHERE node_id=1"))
        require(url.hostname == LOCAL and url.port, "local_agent_required")
        vault.dump()
        point = vault.point(revision, {"stand": lab.folder / "agent.sqlite3"})
        vault.inspect(deep=True)
        require(point["journals"]["stand"]["rows"] > 0, "missing_journal")
        return point, statement, str(url.port)


def resume_local_copy(lab: Lab, restored: Pg, dest: Path, expected: dict, panel: list, statement: list) -> dict:
    require(dest == lab.folder / "restored" and not (lab.folder / "postgres/postmaster.pid").exists(),
            "old_source_must_be_offline")
    require(restored.env["PGHOST"] == str(dest / "socket") and restored.env["PGUSER"] == "pvbeta",
            "local_socket_required")
    require(expected["journal_rows"] > 0 and expected["verified"], "unverified_agent_state")
    rejected = audit(restored, expected, [], [])
    require(rejected["holds"]["missing_statement_effects"] == rejected["panel"]["missing"] == 1,
            "incomplete_exports_not_detected")
    summary = audit(restored, expected, statement, panel)
    require(summary["eligible_for_review"] and not any(summary["holds"].values())
            and summary["database"]["paid"] == summary["database"]["orders"] == 1,
            "rehearsal_blocked")
    # No production promotion path. The destination is newly materialized under this run's TemporaryDirectory.
    sql = restored.sql
    sql("SELECT pg_wal_replay_resume()")
    server = lab.children["postgres"]
    wait_for(server, lambda: sql("SELECT pg_is_in_recovery()") == "f", "end_of_replay")
    atomic(dest / "data/pg_hba.conf", "local all all scram-sha-256\nhost postgres pvbeta 127.0.0.1/32 scram-sha-256\n")
    atomic(dest / "data/postgresql.auto.conf", "default_transaction_read_only = off\n")
    sql("SELECT pg_reload_conf()")
    wait_for(server, lambda: sql("SHOW transaction_read_only") == "off", "local_write_access")
    return summary


def reopen(
    lab: Lab, view, services, command: list, agent_port: str, original: dict, first: dict, started: float,
) -> dict:
    lab.http = services.enter_context(httpx.Client(base_url=lab.url, timeout=8, trust_env=False))
    node = services.enter_context(lab.service("node_agent", command=command, PORT=agent_port))
    wait_for(node, lambda: lab.http.get(f"http://{LOCAL}:{agent_port}/agent/health").status_code == 401, "agent")
    sql = lab.pg.sql
    with lab.service("api", command=command, NEW_SALES_PAUSED="true"):
        require(lab.http.get("/admin/runtime", headers=lab.admin).json()["new_sales_paused"], "pause_missing")
        account = view.get("dashboard", telegram_id=BROWSER_ID)["vpn_configuration"]
        require(account["client_uuid"] == original["client_uuid"]
                and view.action({"action": "probe"})["probe"] == "connected", "previous_profile_lost")
        connected = round(time.monotonic() - started, 3)
        print("Прежний профиль доступен. Проверяю очередь и продление.", flush=True)
        with lab.service("worker", command=command, NEW_SALES_PAUSED="true"):
            event = {"event": "payment.succeeded", "object": {"id": first["payment_id"]}}
            repeat = lab.http.post("/webhooks/yookassa", json=event)
            require(repeat.raise_for_status().json()["duplicate"], "duplicate_not_detected")
            blocked = lab.http.post("/bot/orders", headers=lab.internal,
                                    json={"telegram_id": BROWSER_ID + 1, "tariff_id": 1, "server_id": 1})
            require(blocked.status_code == 409 and blocked.json()["code"] == "sales_paused", "new_sales_not_blocked")
            renewal = buy(view)
            require(renewal != first["order_id"], "duplicate_invoice")
            records = asyncio.run(panel_export(view))
            require(records == [{**original, "expires": original["expires"] + 30 * 86400}], "incorrect_extension")
    worker = services.enter_context(lab.service("worker", command=command))
    services.enter_context(lab.service("api", command=command))
    view.uid = BROWSER_ID + 1
    view.previous = None
    wait_for(worker, lambda: view.terms()["server_id"], "capacity")
    require(buy(view) not in (first["order_id"], renewal), "duplicate_invoice")
    # Exercise the delivery ledger without enabling the external sender in any child.
    from stand_notices import StandNotices

    accepted = []

    def capture(recipient, action, **_):
        require(action == "notify" and recipient in lab.participants, "unexpected_test_recipient")
        accepted.append(True)
        return {"accepted": True}

    with asyncio.Runner() as runner:
        notices = StandNotices(lab, capture)
        try:
            def delivered():
                runner.run(notices.pump())
                return bool(accepted)

            wait_for(worker, delivered, "test_delivery")
        finally:
            runner.run(notices.close())
    sent = len(accepted)
    require(sent > 0 and sql("SELECT count(*) FROM notification_deliveries WHERE status='sent'") == str(sent),
            "message_ack_not_verified")
    require(sql("SELECT count(*) FROM payment_effects") == sql("SELECT count(*) FROM subscription_periods WHERE is_paid")
            == sql("SELECT count(*) FROM payment_orders") == "3", "orders_not_reconciled")
    paid = int(sql("SELECT sum(amount_minor) FROM provider_transactions WHERE transaction_type='payment_paid'"))
    require(paid == 29700 and len(asyncio.run(panel_export(view))) == 2, "financial_or_panel_mismatch")
    return dict(to_existing_customer_s=connected, full_service_s=round(time.monotonic() - started, 3),
                order_loss=0, paid_minor=paid, profiles=2, paid_periods=3, duplicate_rejected=True,
                old_profile_preserved=True, renewal_seconds=30 * 86400, deliveries_to_sink=sent)


def rehearse(lab: Lab, assets: Path, provision_panel, command: list, output: Path) -> None:
    folder = lab.folder
    require(folder.parent == Path("/tmp").resolve() and folder.name.startswith("projectvpn-stand-")
            and not any(folder.iterdir()) and folder.stat().st_uid == os.getuid(), "use_fresh_stand_only")
    require(output.parent.is_dir() and not output.exists() and not output.is_symlink(), "choose_new_output")
    revision = version()
    report = dict(scenario="local_stand_only", started=datetime.now(UTC).isoformat(), revision=revision)
    print("Учебное восстановление. Создаю отдельную БД, журнал агента и тестовый заказ.", flush=True)
    with contextlib.ExitStack() as panel:
        with lab.storage(), contextlib.ExitStack() as source:
            (folder / "shop").mkdir()
            migrate(folder, lab.env)
            seed(lab.pg)
            view = provision_panel(lab, assets, panel, services=source)
            vault = Vault(folder / "archive", lab.pg)
            point, statement, port = stopped_source(lab, vault, view, source, revision)
            report["point_age_s"] = round(time.time() - point["target"], 3)
            started = time.monotonic()

        require(all(p.poll() is not None for label, p in lab.children.items() if label != "panel"), "source_alive")
        print("Источник остановлен. Сверяю копию, выписку и данные 3x-ui.", flush=True)
        dest = folder / "restored"
        marker = prepare(vault, point["id"], dest, revision)
        pp = free_port()
        restored = Pg(lab.pg_bin, dict(lab.pg.env, PGHOST=str(dest / "socket"), PGPORT=pp))
        with contextlib.ExitStack() as recovery:
            server = recovery.enter_context(process(folder, "postgres", [
                lab.pg_bin / "postgres", "-D", dest / "data", "-h", LOCAL, "-p", pp], lab.base, 60))
            lab.children["postgres"] = server
            wait_for(server, lambda: restored.sql(
                "SELECT pg_is_in_recovery() AND pg_is_wal_replay_paused()") == "t", "recovery")
            clients = asyncio.run(panel_export(view))
            require(len(clients) == 1, "unexpected_customer_count")
            summary = resume_local_copy(lab, restored, dest, marker, clients, statement)
            report.update(holds=summary["holds"], source_stopped=True, journal_rows=marker["journal_rows"],
                          schema=marker["schema"], point=marker["point"], segments=marker["segments"],
                          missing_export_rejected=True, to_local_primary_s=round(time.monotonic() - started, 3))
            lab.env["NODE_AGENT_IDEMPOTENCY_DB_PATH"] = str(dest / "journals/stand.sqlite3")
            lab.env["DATABASE_URL"] = lab.env["DATABASE_URL"].replace(":" + lab.pg.env["PGPORT"] + "/", ":" + pp + "/")
            lab.pg = restored
            cache = recovery.enter_context(process(folder, "redis", [lab.redis_bin, folder / "redis.conf"], lab.base))
            lab.children["redis"] = cache
            lab.redis = redis.Redis.from_url(lab.env["REDIS_URL"], socket_timeout=2)
            recovery.callback(lab.redis.close)
            wait_for(cache, lab.redis.ping, "redis")
            require(lab.redis.dbsize() == 0, "queue_not_empty")
            report.update(empty_queue=True, **reopen(lab, view, recovery, command, port, clients[0], statement[0], started))
    report.update(finished=datetime.now(UTC).isoformat(), status="verified")
    with output.open("x", encoding="utf-8") as out:
        json.dump(report, out, indent=2, sort_keys=True)
        out.write("\n")
    print(f"Учебная копия проверена. Протокол сохранён в {output}.", flush=True)
