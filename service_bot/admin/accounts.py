"""Local account management. Requires migration credentials, never exposed via HTTP."""

import argparse
import getpass
import os
import re
import sys

import psycopg
from argon2 import PasswordHasher
from argon2.low_level import Type

HASHER = PasswordHasher(time_cost=3, memory_cost=65536, parallelism=1, type=Type.ID)


def manage(conn, command, username, password=None):
    if not re.fullmatch(r"[a-z0-9._-]{3,48}", username):
        raise ValueError(
            "Логин должен содержать 3–48 знаков a-z, 0-9, точку, дефис или подчёркивание"
        )
    if command != "disable":
        if not password or not 16 <= len(password) <= 256:
            raise ValueError("Пароль должен содержать от 16 до 256 символов")
        encoded = HASHER.hash(password)
    with conn.transaction():
        if command != "create":
            conn.execute(
                "SELECT pg_advisory_xact_lock(9876,id::integer) FROM admins WHERE username=%s",
                (username,),
            )
        if command == "create":
            result = conn.execute(
                """INSERT INTO admins(username,password_hash) VALUES(%s,%s)
                ON CONFLICT DO NOTHING RETURNING id""",
                (username, encoded),
            )
        elif command == "reset":
            result = conn.execute(
                "UPDATE admins SET password_hash=%s,enabled=true WHERE username=%s RETURNING id",
                (encoded, username),
            )
        elif command == "disable":
            result = conn.execute(
                "UPDATE admins SET enabled=false WHERE username=%s RETURNING id",
                (username,),
            )
        else:
            raise ValueError("Неизвестная команда")
        account = result.fetchone()
        if not account:
            raise ValueError("Проверьте логин и выбранную операцию")
        conn.execute("DELETE FROM admin_sessions WHERE admin_id=%s", (account[0],))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=["create", "reset", "disable"])
    parser.add_argument("username")
    args = parser.parse_args()
    password = None
    if args.command != "disable":
        if not sys.stdin.isatty():
            raise SystemExit("Требуется интерактивный терминал")
        password = getpass.getpass("Новый пароль (16–256 символов): ")
        if password != getpass.getpass("Повторите пароль: "):
            raise SystemExit("Пароли не совпадают")
    try:
        with psycopg.connect(os.environ["MIGRATION_DATABASE_URL"]) as db:
            manage(db, args.command, args.username.lower(), password)
    except ValueError as exc:
        raise SystemExit(str(exc)) from None
    print("Учётная запись обновлена. Предыдущие сеансы завершены.")


if __name__ == "__main__":
    main()
