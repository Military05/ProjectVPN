#!/usr/bin/env python3
"""Materialize a PostgreSQL recovery point in a new, isolated, read-only directory."""
from __future__ import annotations

import argparse
import contextlib
import json
import os
import re
import shutil
import sqlite3
import sys
import time
from pathlib import Path
from typing import Any

from vault import Pg, Unsafe, Vault, atomic, load, require, save, sha, summary


def prepare(vault: Vault, name: str, dest: Path, revision: str) -> dict[str, Any]:
    identity = vault.check_root(online=False)
    point = vault.record("points", name)
    require(point["revision"] == revision, "incompatible_release")
    source = vault.record("base", point["base"])
    data = vault.root / "base" / source["id"] / "data"
    require(sha(data / "backup_manifest") == source["manifest"], "manifest_changed")
    require(summary(data)["sha256"] == source["sha256"], "base_changed")
    vault.pg.call("pg_verifybackup", str(data))
    chain, _ = vault.chain(source, point, deep=True)
    require(dest.is_absolute() and not dest.resolve().is_relative_to(vault.root.resolve()), "invalid_destination")
    socket = dest / "socket"
    require(len(os.fsencode(socket)) < 87 and not any(c in str(socket) for c in "',\\\n\r"), "invalid_socket_path")
    dest.mkdir(mode=0o700, exist_ok=False)
    for folder in ("wal", "journals", "socket"):
        (dest / folder).mkdir(mode=0o700)
    target = dest / "data"
    shutil.copytree(data, target, symlinks=True)
    require(summary(target)["sha256"] == source["sha256"], "copy_mismatch")
    for filename in chain:
        copied = dest / "wal" / filename
        shutil.copyfile(vault.root / "wal" / filename, copied)
        require(sha(copied) == load(vault.root / "seals" / filename)["sha256"], "wal_copy_failed")
    for label, meta in point["journals"].items():
        require(re.fullmatch(r"[a-zA-Z0-9_-]{1,60}", label), "invalid_node_label")
        journal = dest / "journals" / (label + ".sqlite3")
        shutil.copyfile(vault.root / "points" / name / journal.name, journal)
        require(sha(journal) == meta["sha256"], "journal_copy_failed")
        with contextlib.closing(sqlite3.connect(journal.as_uri() + "?mode=ro", uri=True)) as db:
            require(db.execute("PRAGMA integrity_check").fetchall() == [("ok",)], "journal_corrupt")
            count = db.execute("SELECT COUNT(*) FROM node_operation_journal").fetchone()[0]
            require(count == meta["rows"], "journal_count_changed")
    require(not (target / "standby.signal").exists(), "unexpected_standby")
    # Never inherit primary connection strings, notification hooks, includes or preload commands.
    atomic(target / "postgresql.auto.conf", "")
    atomic(target / "pg_hba.conf", "local all all scram-sha-256\n")
    settings = vault.pg.call("pg_controldata", str(target))
    limits = []
    for key in ("max_connections", "max_worker_processes", "max_wal_senders",
                "max_prepared_transactions", "max_locks_per_transaction"):
        match = re.search(rf"^{key} setting:\s+([0-9]+)$", settings, re.M | re.I)
        if match:
            limits.append(f"{key} = {match[1]}")
    timeline = int(source["timeline"])
    atomic(target / "postgresql.conf", f"""
listen_addresses = ''
unix_socket_directories = '{socket}'
unix_socket_permissions = 0700
archive_mode = off
archive_command = ''
primary_conninfo = ''
shared_preload_libraries = ''
session_preload_libraries = ''
ssl = off
hot_standby = on
default_transaction_read_only = on
recovery_target_timeline = '{timeline}'
recovery_target_name = '{name}'
recovery_target_action = 'pause'
restore_command = 'cp ../wal/%f %p'
""" + "\n".join(limits) + "\n")
    atomic(target / "recovery.signal", "")
    record = {"point": name, "target": point["target"], "lsn": point["lsn"], "schema": point["schema"],
              "revision": revision, "segments": len(chain), "prepared": time.time(),
              "journal_rows": sum(row["rows"] for row in point["journals"].values()),
              "version": identity["version"], "verified": True}
    save(dest / "recovery.json", record)
    return record


def counts(pg: Pg) -> dict[str, Any]:
    stats = json.loads(pg.sql("""
        SELECT json_build_object(
            'schema', (SELECT version_num FROM alembic_version),
            'orders', (SELECT COUNT(*) FROM payment_orders),
            'paid', (SELECT COUNT(*) FROM payment_orders WHERE status='paid'),
            'periods', (SELECT COUNT(*) FROM subscription_periods),
            'refunds', (SELECT COUNT(*) FROM provider_transactions
                        WHERE transaction_type='refund_succeeded' AND transaction_status='succeeded'),
            'configurations', (SELECT COUNT(*) FROM vpn_configurations),
            'unvalidated_constraints', (SELECT COUNT(*) FROM pg_constraint c
                    JOIN pg_namespace n ON n.oid=c.connamespace WHERE n.nspname='public' AND NOT convalidated),
            'invalid_indexes', (SELECT COUNT(*) FROM pg_index i JOIN pg_class c ON c.oid=i.indrelid
                    JOIN pg_namespace n ON n.oid=c.relnamespace WHERE n.nspname='public' AND NOT indisvalid),
            'pending_payments', (SELECT COUNT(*) FROM payment_orders WHERE status='pending'),
            'pending_delivery', (SELECT COUNT(*) FROM access_fulfillments WHERE status IN ('paid_waiting','issuing')),
            'future_changes', (SELECT COUNT(*) FROM tariff_transitions WHERE status IN ('scheduled','review')),
            'unlinked_settlements', (SELECT COUNT(*) FROM provider_transactions t
                 WHERE t.transaction_status='succeeded' AND t.transaction_type IN ('payment_paid','refund_succeeded')
                    AND NOT EXISTS (SELECT FROM payment_effects e WHERE e.provider_transaction_id=t.provider_transaction_id)),
            'pending_events', (SELECT COUNT(*) FROM payment_events WHERE status IN ('received','processing','failed')),
            'ambiguous_notices', (SELECT COUNT(*) FROM capacity_notices WHERE status IN ('sending','uncertain')),
            'pending_tasks', (SELECT COUNT(*) FROM (
                SELECT status FROM panel_provision_tasks UNION ALL SELECT status FROM panel_revoke_tasks
                UNION ALL SELECT status FROM node_tasks UNION ALL SELECT status FROM vpn_expiry_tasks
            ) tasks WHERE status='pending'),
            'ambiguous_tasks', (SELECT COUNT(*) FROM (
                SELECT status FROM panel_provision_tasks UNION ALL SELECT status FROM panel_revoke_tasks
                UNION ALL SELECT status FROM node_tasks UNION ALL SELECT status FROM vpn_expiry_tasks
            ) tasks WHERE status='in_progress')
        )
    """))
    # Also accept pre-0023 backups. Adopted seat notices exist in both tables.
    if pg.sql("SELECT to_regclass('public.notification_deliveries') IS NOT NULL") == "t":
        stats["ambiguous_notices"] = int(pg.sql("""
            SELECT (SELECT count(*) FROM notification_deliveries
                       WHERE status IN ('sending','uncertain')) +
                   (SELECT count(*) FROM capacity_notices c
                      WHERE c.status IN ('sending','uncertain') AND NOT EXISTS (
                          SELECT 1 FROM notification_deliveries d WHERE d.object_type='capacity'
                            AND d.object_id=c.notice_id AND d.status IN ('sending','uncertain')))
        """))
        stats["pending_notices"] = int(pg.sql(
            "SELECT count(*) FROM notification_deliveries WHERE status='pending'"
        ))
    return stats


def audit(pg: Pg, prepared: dict[str, Any], payments: list[dict[str, Any]], panel: list[dict[str, Any]]) -> dict[str, Any]:
    """Compare external exports in memory. Emit only non-sensitive totals and row numbers."""
    require(pg.sql("SELECT pg_is_in_recovery() AND pg_is_wal_replay_paused() AND current_setting('transaction_read_only')='on'") == "t",
            "recovery_not_paused")
    require(re.fullmatch(r"[0-9A-F]+/[0-9A-F]+", prepared["lsn"]), "bad_lsn")
    require(pg.sql(f"SELECT pg_last_wal_replay_lsn() >= '{prepared['lsn']}'::pg_lsn") == "t", "target_not_reached")
    stats = counts(pg)
    require(stats["schema"] == prepared["schema"] and not stats["unvalidated_constraints"]
            and not stats["invalid_indexes"], "incompatible_schema")
    # Neither the provider export nor a customer identifier alone authorizes a replay.
    known = json.loads(pg.sql("""
        SELECT coalesce(json_agg(row_to_json(q)), '[]') FROM (
            SELECT o.payment_order_id AS order_id,o.user_id,o.provider,a.provider_payment_id AS payment_id,
                   o.currency,o.amount_minor,o.status, f.operation_id, f.kind, t.amount_minor AS applied_minor
            FROM payment_orders o LEFT JOIN payment_attempts a USING (payment_order_id)
            LEFT JOIN provider_transactions t ON t.payment_attempt_id=a.payment_attempt_id
            LEFT JOIN payment_effects f USING (provider_transaction_id)
        ) q
    """))
    by_order: dict[int, list[dict[str, Any]]] = {}
    for item in known:
        by_order.setdefault(item["order_id"], []).append(item)
    # A missing statement line is as important as an unmatched external row.
    # This comparison assumes a complete export for the database being restored.
    booked = {(r["provider"], r["kind"], r["operation_id"]) for r in known if r["operation_id"]}
    exceptions = []
    seen = set()
    matched = set()
    for line, payment in enumerate(payments, 1):
        key = tuple(payment.get(k) for k in ("provider", "kind", "operation_id"))
        order = by_order.get(payment.get("order_id"), [])
        candidate = [r for r in order if all(
            payment.get(k) is not None and r[k] == payment[k] for k in ("user_id", "provider", "payment_id", "currency")
        )]
        amount = payment.get("amount_minor")
        if not order:
            reason = "missing_order"
        elif not all(key) or not candidate or type(amount) is not int or amount <= 0:
            reason = "identity_unconfirmed"
        elif key in seen:
            reason = "duplicate_statement_row"
        elif not any(r["kind"] == key[1] and r["operation_id"] == key[2] and r["applied_minor"] == amount
                     and r["status"] == "paid" and ((key[1] == "payment_paid" and r["amount_minor"] == amount)
                     or (key[1] == "refund_succeeded" and amount <= r["amount_minor"])) for r in candidate):
            reason = "settlement_needs_review"
        else:
            reason = None
        if reason:
            exceptions.append({"row": line, "reason": reason, "action": "manual_review"})
        else:
            matched.add(key)
        seen.add(key)
    expected = json.loads(pg.sql("""
        WITH coverage AS (
            SELECT subscription_id,range_agg(tstzrange(starts_at,expires_at,'[)')) AS periods
            FROM subscription_periods WHERE is_paid GROUP BY subscription_id
        )
        SELECT coalesce(json_agg(row_to_json(q)), '[]') FROM (
            SELECT v.client_uuid::text AS client_uuid, v.server_endpoint_id,
                   floor(extract(epoch FROM upper(p.span)))::bigint AS expires
            FROM vpn_configurations v JOIN subscriptions s USING (subscription_id)
            JOIN coverage c USING (subscription_id) CROSS JOIN LATERAL unnest(c.periods) p(span)
            WHERE v.status='active' AND v.desired_state='active' AND s.status='active' AND p.span @> now()
        ) q
    """))
    local = {(r["client_uuid"], r["server_endpoint_id"]): r["expires"] for r in expected}
    remote = {(r["client_uuid"], r["server_endpoint_id"]): r["expires"] for r in panel}
    differences = {
        "missing": len(local.keys() - remote.keys()), "unexpected": len(remote.keys() - local.keys()),
        "duplicates": len(panel) - len(remote),
        "wrong_expiry": sum(local[k] != remote[k] for k in local.keys() & remote.keys()),
    }
    holds = {
        "provider_review": len(exceptions), "missing_statement_effects": len(booked - matched),
        "remote_tasks_to_reconcile": stats["ambiguous_tasks"], "pending_payment_events": stats["pending_events"],
        "unlinked_settlements": stats["unlinked_settlements"],
        "notices_to_reconcile": stats["ambiguous_notices"], "pending_payment_checks": stats["pending_payments"],
        "panel_differences": sum(differences.values()),
    }
    return {"database": stats, "provider_rows": len(payments), "manual_review": exceptions, "holds": holds,
            "panel": differences, "actions_sent": 0, "mode": "report_only", "cutover": "blocked",
            "eligible_for_review": not any(holds.values())}


def cli() -> int:
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--pg-bin", required=True, type=Path)
    sub = parser.add_subparsers(dest="action", required=True)
    restore = sub.add_parser("prepare")
    restore.add_argument("--root", required=True, type=Path)
    restore.add_argument("--point", required=True)
    restore.add_argument("--revision", required=True)
    restore.add_argument("--dest", required=True, type=Path)
    review = sub.add_parser("review")
    review.add_argument("--dest", required=True, type=Path)
    review.add_argument("--statement", required=True, type=Path)
    review.add_argument("--panel", required=True, type=Path)
    try:
        args = parser.parse_args()
        pg = Pg(args.pg_bin)
        if args.action == "prepare":
            result = prepare(Vault(args.root, pg), args.point, args.dest, args.revision)
        else:
            require(Path(pg.env.get("PGHOST","")).resolve() == (args.dest / "socket").resolve(), "wrong_socket")
            for key in ("PGHOSTADDR", "PGSERVICE", "PGSERVICEFILE", "PGOPTIONS"):
                pg.env.pop(key, None)
            require(re.fullmatch(r"[a-zA-Z0-9_-]+", pg.env.get("PGDATABASE", "")), "explicit_database_required")
            result = audit(pg, json.loads((args.dest / "recovery.json").read_text()),
                           json.loads(args.statement.read_text()), json.loads(args.panel.read_text()))
        print(json.dumps(result, indent=2))
    except Exception as exc:
        print(json.dumps({"error": str(exc) if isinstance(exc, Unsafe) else type(exc).__name__}))
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(cli())
