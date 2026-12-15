"""Export from the live project on this Mac, never from the extracted copy."""

import argparse
import hashlib
import json
import os
import subprocess
from pathlib import Path
from zoneinfo import ZoneInfo

import psycopg
from audit import check_migrations, manifest
from dotenv import dotenv_values


def run():
    parser = argparse.ArgumentParser()
    parser.add_argument("mode", choices=["rehearsal", "final"])
    parser.add_argument("destination", type=Path)
    args = parser.parse_args()
    source = Path.cwd()
    package = Path(__file__).resolve().parents[2]
    target = args.destination.expanduser().resolve()
    if target.exists() or source in target.parents or package in target.parents:
        raise SystemExit(
            "Нужна новая приватная папка вне проекта и распакованного архива."
        )
    env = dotenv_values(source / ".env", interpolate=False)
    admin = dotenv_values(source / ".env.admin", interpolate=False)
    dsn = dotenv_values(source / ".runtime/migrate.env", interpolate=False)[
        "MIGRATION_DATABASE_URL"
    ]
    zone = env.get("BILLING_TIMEZONE") or "Europe/Amsterdam"
    if (
        zone != admin["BILLING_TIMEZONE"]
        or not zone.isascii()
        or not all(c.isalnum() or c in "_/+.-" for c in zone)
    ):
        raise SystemExit("Проверьте часовой пояс панели и бота.")
    ZoneInfo(zone)
    # Copy only whitelisted numeric settings. Never transfer local passwords or bot tokens.
    settings = {"BILLING_TIMEZONE": zone}
    for key in [
        "STAFF_IDS",
        "BILLING_STAFF_IDS",
        "STAFF_GROUP_ID",
        "CLAUDE_TOPIC",
        "CHATGPT_TOPIC",
        "VPN_TOPIC",
    ]:
        numbers = [int(n) for n in env[key].split(",") if n.strip()]
        if not numbers or (not key.endswith("_IDS") and len(numbers) != 1):
            raise SystemExit("Проверьте настройку " + key)
        settings[key] = ",".join(map(str, numbers))
    with psycopg.connect(dsn) as db:
        db.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
        check_migrations(db, package)
        if db.info.server_version // 10000 != 17 or db.info.dbname != "service_bot":
            raise SystemExit("Ожидается исходная service_bot на PostgreSQL 17.")
        topics = dict(db.execute("SELECT service,topic FROM forum_topics"))
        if any(
            topics.get(s) != int(settings[s.upper() + "_TOPIC"])
            for s in ("claude", "chatgpt", "vpn")
        ):
            raise SystemExit("Темы не совпадают с настройками бота.")
        if db.execute("SELECT group_id FROM installation WHERE id=1").fetchone() != (
            int(settings["STAFF_GROUP_ID"]),
        ):
            raise SystemExit("Группа не совпадает с базой.")
        meta = {"mode": args.mode}
        if args.mode == "final":
            locked = db.execute("""SELECT pg_try_advisory_lock(
                hashtextextended('service_bot:poller:' || current_schema(),0))""").fetchone()[
                0
            ]
            other = db.execute("""SELECT count(*) FROM pg_stat_activity WHERE datname=current_database()
                    AND pid<>pg_backend_pid() AND usename IS NOT NULL""").fetchone()[0]
            if not locked or other:
                raise SystemExit(
                    "Закройте бота, панель и другие подключения к исходной базе."
                )
            meta["tables"] = manifest(db)
        target.mkdir(mode=0o700)
        subprocess.run(
            ["./local.sh", "maintenance", "backup", str(target / "service.dump")],
            check=True,
        )
        (target / "audit.json").write_text(json.dumps(meta))
        (target / "staff.env").write_text(
            "".join(f"{key}={value}\n" for key, value in settings.items())
        )
        with (target / "SHA256SUMS").open("x") as out:
            for name in ("service.dump", "audit.json", "staff.env"):
                with (target / name).open("rb") as f:
                    out.write(
                        hashlib.file_digest(f, "sha256").hexdigest()
                        + "  "
                        + name
                        + "\n"
                    )
    print("Приватный набор подготовлен. Храните отдельно от ZIP.", args.mode)


if __name__ == "__main__":
    os.umask(0o077)
    try:
        run()
    except (
        psycopg.Error,
        KeyError,
        OSError,
        ValueError,
        subprocess.CalledProcessError,
    ) as exc:
        raise SystemExit(
            "Экспорт остановлен ("
            + type(exc).__name__
            + "). Не используйте неполный набор."
        ) from None
