"""Restore a trusted Family snapshot into disposable PostgreSQL 17, never a configured DB.

The caller supplies a private encrypted workspace and decrypted input over a pipe.
Only aggregate verification flags leave the process. No Telegram or application workers.
"""

import argparse
import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path

import psycopg
from deploy.yandex.audit import check_migrations, manifest
from deploy.yandex.extra import extra
from migrate import ROOT, migrate

from .cluster import temporary_cluster


class Refused(Exception):
    pass


def require(condition, label):
    if not condition:
        raise Refused(label)


def validate(db):
    result = db.execute("""
        SELECT current_user = 'svc_migrate' AND current_database() = 'postgres'
        AND current_setting('listen_addresses') = ''
        AND EXISTS (SELECT FROM installation)
        AND NOT EXISTS (SELECT FROM pg_constraint WHERE connamespace='public'::regnamespace
                        AND NOT convalidated)
        AND NOT EXISTS (SELECT FROM pg_index i JOIN pg_class c ON c.oid=i.indexrelid
                        WHERE c.relnamespace='public'::regnamespace AND NOT i.indisvalid)
        AND NOT EXISTS (SELECT FROM orders o LEFT JOIN bills b ON o.id=b.order_id WHERE b.id IS NULL)
        AND (SELECT count(*) FROM bills) = (SELECT count(*) FROM bill_ledger)
        AND NOT EXISTS (SELECT FROM bill_versions GROUP BY bill_id HAVING count(*)<>max(version))
        AND NOT EXISTS (SELECT FROM bill_ledger WHERE payments<refunds OR
                   remaining_minor IS DISTINCT FROM expected_minor-payments+refunds)
        AND NOT EXISTS (SELECT FROM installment_requests i WHERE i.decision='approved'
                   AND (SELECT count(*) FROM installment_parts p WHERE p.bill_id=i.bill_id)<2)
        AND has_table_privilege('svc_bot','outbox','INSERT')
        AND has_table_privilege('svc_panel','bill_ledger','SELECT')
        AND NOT has_table_privilege('svc_bot','finance_entries','INSERT')
        AND NOT has_table_privilege('svc_panel','outbox','SELECT')
    """).fetchone()
    require(result == (True,), "ledger_or_grants")


def rehearse(args, archive, expected):
    work = args.workspace.resolve(strict=True)
    require(
        work.is_dir() and work.stat().st_uid == os.getuid() and not work.stat().st_mode & 0o077,
        "private_workspace_required",
    )
    require(
        work.parent.is_mount() and work.stat().st_dev != Path("/").stat().st_dev,
        "separate_volume_required",
    )
    require(archive.startswith(b"PGDMP") and len(archive) <= 128 * 1024**2, "wrong_dump")
    require(expected.get("sha256") == hashlib.sha256(archive).hexdigest(), "wrong_digest")
    complete = "tables" in expected
    require(complete == ("extra" in expected), "partial_manifest")
    binary = args.pg_restore.resolve(strict=True)
    version = subprocess.run([binary, "--version"], capture_output=True, check=True, timeout=5)
    require(b" 17." in version.stdout, "pg_restore_version")
    with temporary_cluster(args.pg_bin, workspace=work, apply_migrations=False) as pg:
        try:
            subprocess.run(
                [
                    binary,
                    "-w",
                    "--exit-on-error",
                    "--single-transaction",
                    "--no-owner",
                    "--dbname",
                    pg.dsn("svc_migrate"),
                ],
                cwd=pg.home,
                env={"PATH": "/usr/bin:/bin", "LC_ALL": "C", "HOME": str(pg.home)},
                input=archive,
                capture_output=True,
                check=True,
                timeout=180,
            )
        except subprocess.CalledProcessError:
            raise Refused("pg_restore") from None
        with psycopg.connect(pg.dsn("svc_migrate"), autocommit=True) as db:
            db.execute("SET search_path TO public, pg_temp")
            with db.transaction():
                db.execute("SET TRANSACTION READ ONLY")
                original = manifest(db)
                info = extra(db)
                validate(db)
                if complete:
                    require(original == expected["tables"], "source_rows")
                    for key in ("finance", "sequences", "acl"):
                        require(info[key] == expected["extra"][key], "source_" + key)
                applied = db.execute("SELECT count(*) FROM schema_versions").fetchone()[0]
                bridge = {"vpn_intents", "vpn_ticket_orders"}
                present = {28: set(), 29: {"vpn_intents"}, 30: bridge}
                require(
                    applied in present
                    and len(original) == 44 + len(present[applied])
                    and original.keys() & bridge == present[applied],
                    "unexpected_source_revision",
                )

            # Only the temporary copy can reach the upgrade path.
            require(
                pg.home.parent == work and (pg.data / "postmaster.pid").exists(),
                "temporary_cluster",
            )
            # A current archive must pass on its own merits. Re-applying grants
            # here could mask a broken backup of the live role permissions.
            if applied < 30:
                migrate(db, grants=True)
            with db.transaction():
                db.execute("SET TRANSACTION READ ONLY")
                check_migrations(db, ROOT)
                validate(db)
                current = manifest(db)
                info_after = extra(db)
                require(
                    all(current.get(k) == v for k, v in original.items() if k != "schema_versions"),
                    "legacy_rows_changed",
                )
                require(
                    current.keys() - original.keys() == bridge - present[applied],
                    "unexpected_tables",
                )
                require(
                    all(current[t][0] == 0 for t in bridge - present[applied]),
                    "unexpected_legacy_vpn_link",
                )
                if applied == 30:
                    require(
                        current == original and info_after["acl"] == info["acl"],
                        "current_copy_changed",
                    )
                require(
                    info_after["sequences"] == info["sequences"]
                    and info_after["finance"] == info["finance"],
                    "finance_or_sequence_changed",
                )
                require(
                    db.execute("""SELECT
                  has_table_privilege('svc_panel','vpn_cases','SELECT')
                  AND NOT has_table_privilege('svc_panel','vpn_intents','SELECT')
                  AND has_column_privilege('svc_bot','vpn_intents','state','UPDATE')
                  AND NOT has_column_privilege('svc_bot','vpn_intents','client','UPDATE')
                """).fetchone()
                    == (True,),
                    "bridge_permissions",
                )
                final = db.execute("SELECT count(*) FROM schema_versions").fetchone()[0]
                require(final == 30, "unexpected_target_revision")
    require(not pg.home.exists(), "temporary_cleanup")
    return {
        "source_tables": len(original),
        "source_migrations": applied,
        "destination_migrations": final,
        "applied_during_rehearsal": final - applied,
        "existing_vpn_tables_preserved": bool(present[applied]),
        "compared_to_live_snapshot": complete,
        "ledger": True,
        "sequences": len(info["sequences"]),
        "previous_data_preserved": True,
        "grants": True,
        "temporary_cluster_removed": True,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("pg-bin", "pg-restore", "workspace"):
        parser.add_argument("--" + name, type=Path, required=True)
    args = parser.parse_args()
    os.umask(0o077)
    try:
        # Metadata and archive are authenticated and decrypted by the Mac wrapper, in memory.
        header = sys.stdin.buffer.readline(1024 * 1024)
        require(header.endswith(b"\n"), "metadata")
        payload = sys.stdin.buffer.read(128 * 1024**2 + 1)
        print(json.dumps(rehearse(args, payload, json.loads(header))))
    except Refused as exc:
        sys.exit("Restore refused: " + str(exc))
    except Exception as exc:  # noqa: BLE001 - never emit DSNs, statements or row data
        sys.exit("Restore failed: " + type(exc).__name__)


if __name__ == "__main__":
    main()
