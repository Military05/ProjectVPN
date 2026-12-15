#!/usr/bin/env python3
"""Disposable physical restore with a synthetic paid order, refund, open invoice and agent journal."""
from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import os
import secrets
import socket
import subprocess as sp
import sys
import tempfile
import time
from pathlib import Path
from typing import Iterator
from uuid import uuid4

from recovery import audit, counts, prepare
from vault import SLOT, Pg, Unsafe, Vault, require, save

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))


@contextlib.contextmanager
def process(cmd: list, env: dict[str, str], cwd: Path, label: str) -> Iterator[sp.Popen]:
    with (cwd / (label + ".log")).open("wb") as stream:
        child = sp.Popen(cmd, cwd=cwd, env=env, stdin=sp.DEVNULL, stdout=stream, stderr=sp.STDOUT)
        try:
            yield child
        finally:
            if child.poll() is None:
                child.terminate()
                try:
                    child.wait(timeout=10)
                except sp.TimeoutExpired:
                    child.kill()
                    child.wait()


def await_ready(child: sp.Popen, probe, label: str) -> None:
    deadline = time.monotonic() + 40
    while child.poll() is None and time.monotonic() < deadline:
        try:
            if probe():
                return
        except (OSError, Unsafe):
            pass
        time.sleep(.10)
    raise Unsafe(label + "_not_ready")


def empty_redis(path: Path) -> bool:
    with socket.socket(socket.AF_UNIX) as sock:
        sock.settimeout(2)
        sock.connect(str(path))
        sock.sendall(b"*1\r\n$6\r\nDBSIZE\r\n")
        return sock.recv(32) == b":0\r\n"


async def agent_snapshot(path: Path, client_id: str) -> None:
    from shop_bot.infrastructure.nodes.idempotency import NodeOperationJournal

    journal = NodeOperationJournal(str(path), lease_seconds=60)
    await journal.initialize()
    try:
        ticket = await journal.claim(
            idempotency_key="demo-operation", request_hash="fixture", operation="provision_client",
            client_uuid=client_id, inbound_id="1", vpn_generation=1,
        )
        require(ticket.owner_token, "agent_claim")
        require(await journal.complete(
            idempotency_key="demo-operation", owner_token=ticket.owner_token, response={"status": "provisioned"},
        ), "agent_commit")
    finally:
        await journal.close()


def seed(pg: Pg, client_id: str) -> None:
    pg.sql(f"""
        BEGIN;
        INSERT INTO tariffs(tariff_name) VALUES ('Fixture');
        INSERT INTO tariff_specs(tariff_id,price_minor,period_days) VALUES (1,1000,30);
        INSERT INTO servers(server_name,host) VALUES ('Fixture','example.invalid');
        INSERT INTO server_endpoints(server_id,protocol,port) VALUES (1,'vless',443);
        INSERT INTO users(name_or_nick) VALUES ('Fixture');
        INSERT INTO payment_orders(user_id,tariff_id,provider,status,amount_minor,currency,
                                   requested_period_days,idempotency_key,paid_at)
             VALUES (1,1,'dummy','paid',1000,'RUB',30,'first',now()),
                    (1,1,'dummy','pending',1000,'RUB',30,'open',NULL);
        INSERT INTO payment_attempts(payment_order_id,provider,provider_payment_id,status)
             VALUES (1,'dummy','one','paid'),(2,'dummy','two','pending');
        INSERT INTO provider_transactions(payment_order_id,payment_attempt_id,provider,transaction_type,
                     provider_transaction_key,transaction_status,amount_minor,currency)
             VALUES (1,1,'dummy','payment_paid','charge','succeeded',1000,'RUB'),
                    (1,1,'dummy','refund_succeeded','refund','succeeded',100,'RUB');
        INSERT INTO payment_effects(provider,kind,operation_id,provider_transaction_id)
             VALUES ('dummy','payment_paid','one',1),('dummy','refund_succeeded','part',2);
        INSERT INTO subscriptions(user_id,tariff_id,status) VALUES (1,1,'active');
        INSERT INTO subscription_periods(subscription_id,starts_at,expires_at,is_paid,payment_order_id)
             VALUES (1,now(),now()+interval '30 days',true,1);
        INSERT INTO vpn_configurations(subscription_id,server_endpoint_id,client_uuid,display_name,status)
             VALUES (1,1,'{client_id}','Fixture','active');
        INSERT INTO panel_provision_tasks(vpn_configuration_id,subscription_id,status,idempotency_key,payload,attempts)
             VALUES (1,1,'in_progress','uncertain','{{}}',1);
        COMMIT;
    """)


def drill(pg_bin: Path, redis: Path, tmp: Path) -> dict:
    require(not (ROOT / ".env").exists() and os.geteuid() != 0, "use_clean_nonroot_checkout")
    if (ROOT / ".git").exists():
        revision = sp.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip()
    else:
        revision = json.loads((ROOT.parent / "state.json").read_text())["tip"]
    with socket.socket() as test:
        test.bind(("127.0.0.1", 0))
        port = str(test.getsockname()[1])
    password = secrets.token_hex(18)
    (tmp / "pass").write_text(password + "\n")
    env = dict(PATH=os.environ["PATH"], HOME=str(tmp), TMPDIR=str(tmp), TZ="UTC", LC_ALL="C",
               PGUSER="drill", PGHOST="127.0.0.1", PGPORT=port, PGDATABASE="postgres", PGPASSWORD=password,
               PYTHONDONTWRITEBYTECODE="1", PYTHONPATH=str(ROOT / "src"), APP_ENV="dev", PANEL_MODE="stub",
               NODE_AGENT_RUNTIME_MODE="stub", PAYMENT_DEFAULT_PROVIDER="dummy")
    pg = Pg(pg_bin, env)
    pg.call("initdb", "-D", str(tmp / "source"), "--no-locale", "-E", "UTF8", "--wal-segsize=1",
            "-U", "drill", "--auth=scram-sha-256", "--pwfile", str(tmp / "pass"))
    root = tmp / "vault"
    vault = Vault(root, pg)
    client_id = str(uuid4())
    agent = tmp / "agent.sqlite3"
    with contextlib.ExitStack() as live:
        server = live.enter_context(process(
            [pg_bin / "postgres", "-D", tmp / "source", "-h", "127.0.0.1", "-p", port,
             "-c", "unix_socket_directories=", "-c", "wal_level=replica"], pg.env, tmp, "source",
        ))
        await_ready(server, lambda: pg.sql("SELECT 1") == "1", "postgres")
        pg.sql("CREATE DATABASE shopbot_restore")
        pg.env.update(PGDATABASE="shopbot_restore",
                      DATABASE_URL=f"postgresql+asyncpg://drill:{password}@127.0.0.1:{port}/shopbot_restore")
        with (tmp / "migration.log").open("wb") as out:
            sp.run([sys.executable, "-m", "alembic", "upgrade", "head"], cwd=ROOT, env=pg.env,
                   stdout=out, stderr=sp.STDOUT, check=True, timeout=90)
        vault.init()
        pg.sql(f"SELECT pg_create_physical_replication_slot('{SLOT}',true)")
        receiver = live.enter_context(process(
            [sys.executable, Path(__file__).with_name("vault.py").resolve(), "receive", "--root", root,
             "--pg-bin", pg_bin], pg.env, tmp, "receiver",
        ))
        await_ready(receiver, lambda: pg.sql(
            f"SELECT active FROM pg_replication_slots WHERE slot_name='{SLOT}'") == "t", "receiver")
        base = vault.base()
        require(counts(pg)["orders"] == 0, "base_not_empty")
        seed(pg, client_id)
        asyncio.run(agent_snapshot(agent, client_id))
        expected = counts(pg)
        expiry = int(pg.sql("SELECT floor(extract(epoch FROM expires_at))::bigint FROM subscription_periods"))
        logical = vault.dump()
        point = vault.point(revision, {"demo": agent})
        health = vault.inspect(deep=True)
        try:
            vault.inspect(now=point["target"] + 901)
        except Unsafe as exc:
            require(str(exc) == "restore_point_overdue", "wrong_delay_alert")
        else:
            raise Unsafe("missing_delay_alert")
        # Simulate one missing segment only in this throwaway directory.
        wal = root / "wal" / point["wal"]
        hidden = tmp / "missing.fixture"
        wal.rename(hidden)
        try:
            vault.inspect()
        except Unsafe as exc:
            require(str(exc) == "wal_gap", "wrong_gap_alert")
        else:
            raise Unsafe("missing_gap_alert")
        finally:
            hidden.rename(wal)
        pg.sql("""INSERT INTO payment_orders(user_id,tariff_id,provider,status,amount_minor,currency,
                requested_period_days,idempotency_key,paid_at) VALUES (1,1,'dummy','paid',1000,'RUB',30,'late',now())""")
        require(counts(pg)["orders"] == 3, "missing_post_target_order")
        incident = time.time()
    # Original server and receiver are stopped before reading the restored database.
    started = time.monotonic()
    dest = tmp / "isolated"
    metadata = prepare(vault, point["id"], dest, revision)
    restored = Pg(pg_bin, {k: v for k, v in pg.env.items() if k != "DATABASE_URL"})
    restored.env.update(PGHOST=str(dest / "socket"), PGPORT="5432")
    with contextlib.ExitStack() as recovered:
        server = recovered.enter_context(process(
            [pg_bin / "postgres", "-D", dest / "data"], restored.env, tmp, "recovery",
        ))
        await_ready(server, lambda: restored.sql(
            "SELECT pg_is_in_recovery() AND pg_is_wal_replay_paused()") == "t", "recovery")
        queue = tmp / "queue.socket"
        cache = recovered.enter_context(process(
            [redis, "--port", "0", "--unixsocket", queue, "--unixsocketperm", "700",
             "--save", "", "--appendonly", "no", "--dir", tmp], env, tmp, "redis",
        ))
        await_ready(cache, lambda: empty_redis(queue), "empty_queue")
        charge = dict(provider="dummy", order_id=1, user_id=1, payment_id="one", operation_id="one",
                      currency="RUB", amount_minor=1000, kind="payment_paid")
        report = audit(restored, metadata, [
            charge, {**charge, "operation_id": "part", "kind": "refund_succeeded", "amount_minor": 100},
            {**charge, "order_id": 3, "operation_id": "late", "payment_id": "late"},
        ], [{"client_uuid": client_id, "server_endpoint_id": 1, "expires": expiry}])
        require(report["database"] == expected, "recovered_totals_changed")
        require(not report["eligible_for_review"] and not report["holds"]["missing_statement_effects"],
                "incomplete_recovery_checks")
        missing = audit(restored, metadata, [charge], [])
        require(missing["holds"]["missing_statement_effects"] == 1 and missing["panel"]["missing"] == 1,
                "incomplete_exports_not_detected")
        require(report["holds"]["remote_tasks_to_reconcile"] == 1, "ambiguous_work_was_not_flagged")
        require(not any(report["panel"].values()) and empty_redis(queue), "panel_or_queue_mismatch")
        require(report["manual_review"] == [{"row": 3, "reason": "missing_order", "action": "manual_review"}],
                "lost_window_requires_review")
        require(metadata["journal_rows"] == 1, "agent_data_missing")
    return {"scenario": "synthetic_local_only", "base_orders": 0, "source_orders_before_shutdown": 3,
            "marker": metadata, "source_stopped": True, "empty_redis": True, "overdue_detected": True, "wal_gap_detected": True,
            "verified_segments": health["segments"], "base_bytes": base["bytes"], "dump_bytes": logical["bytes"],
            "point_age_at_incident_seconds": round(incident - point["target"], 3),
            "seconds_to_readonly_audit": round(time.monotonic() - started, 3), "audit": report}


if __name__ == "__main__":
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--pg-bin", type=Path, required=True)
    parser.add_argument("--redis", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    require(not args.out.exists() and not args.out.is_symlink() and args.out.parent.is_dir(), "choose_new_output")
    with tempfile.TemporaryDirectory(prefix="pv-drill-", dir="/tmp") as directory:
        result = drill(args.pg_bin.resolve(strict=True), args.redis.resolve(strict=True), Path(directory).resolve())
    save(args.out, result)
    print(json.dumps(result, indent=2))
