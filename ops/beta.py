#!/usr/bin/env python3
"""Start a local closed ProjectVPN beta. Never loads the operator's DB, Redis or payment settings."""
from __future__ import annotations

import argparse
import contextlib
import fcntl
import json
import os
import re
import secrets
import signal
import socket
import subprocess as sp
import sys
import time
import webbrowser
from pathlib import Path
from typing import Iterator

import httpx
import redis
from arq.constants import health_check_key_suffix
from dotenv import dotenv_values

from vault import Pg, Unsafe, atomic, require

ROOT = Path(__file__).resolve().parents[1]
LOCAL = "127.0.0.1"
BROWSER_ID = 8_000_000_000_001_001
sys.path.insert(0, str(ROOT / "src"))


def free_port() -> str:
    with socket.socket() as sock:
        sock.bind((LOCAL, 0))
        return str(sock.getsockname()[1])


def private(directory: Path) -> None:
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    require(not directory.is_symlink() and directory.stat().st_uid == os.getuid()
            and directory.stat().st_mode & 0o077 == 0, "private_directory_required")


def telegram(path: Path) -> dict[str, str]:
    require(path.is_file() and not path.is_symlink() and path.stat().st_uid == os.getuid()
            and path.stat().st_mode & 0o777 == 0o600, "private_telegram_profile_0600_required")
    values = {k: v or "" for k, v in dotenv_values(path, interpolate=False).items()}
    require(values.keys() <= {"BOT_TOKEN", "BOT_SUPPORT_USERNAME", "BETA_TELEGRAM_IDS"},
            "unexpected_telegram_profile_field")
    require(re.fullmatch(r"[1-9]\d{4,13}:[a-zA-Z0-9_-]{30,}", values.get("BOT_TOKEN", "")),
            "separate_test_bot_required")
    ids = json.loads(values.get("BETA_TELEGRAM_IDS", "[]"))
    require(isinstance(ids, list) and ids and all(type(i) is int and 0 < i < 2**52 for i in ids)
            and len(set(ids)) == len(ids), "invalid_telegram_participants")
    return values


def wait_for(child: sp.Popen, probe, label: str, timeout: int = 45) -> None:
    deadline = time.monotonic() + timeout
    while child.poll() is None and time.monotonic() < deadline:
        try:
            if probe():
                return
        except (Unsafe, OSError, redis.RedisError, httpx.HTTPError):
            pass
        time.sleep(.15)
    raise Unsafe(label + "_not_ready")


@contextlib.contextmanager
def process(folder: Path, label: str, command: list, env: dict, grace: int = 20) -> Iterator[sp.Popen]:
    with (folder / f"{label}.log").open("wb") as stream:
        child = sp.Popen(command, cwd=folder, env=env, stdin=sp.DEVNULL, stdout=stream, stderr=sp.STDOUT,
                         start_new_session=True)
        try:
            yield child
        finally:
            if child.poll() is None:
                # Fast PostgreSQL shutdown waits for its own checkpoint.
                child.send_signal(signal.SIGINT if label == "postgres" else signal.SIGTERM)
                try:
                    child.wait(timeout=grace)
                except sp.TimeoutExpired:
                    child.kill()
                    child.wait()
                    raise Unsafe(label + "_forced_stop")


def revision() -> str:
    if (ROOT / ".git").exists():
        result = sp.run(["git", "-C", ROOT, "rev-parse", "--short=12", "HEAD"], capture_output=True, text=True)
        if result.returncode == 0:
            return result.stdout.strip()
    return "local"


def migrate(folder: Path, env: dict, target: str = "head", root: Path = ROOT) -> None:
    # Run outside the checkout so Settings never reads the local .env.
    script = ("from alembic import command; from alembic.config import Config; import sys; "
              "c=Config(sys.argv[1]); c.set_main_option('script_location',sys.argv[2]); "
              "command.upgrade(c,sys.argv[3])")
    with (folder / "migrate.log").open("wb") as log:
        proc = sp.run([sys.executable, "-c", script, root / "alembic.ini", root / "alembic", target],
                      env=dict(env, PYTHONPATH=str(root / "src")), cwd=folder, stdout=log, stderr=log, timeout=180)
        require(proc.returncode == 0, "migration_failed")


def seed(pg: Pg) -> None:
    if pg.sql("SELECT count(*) FROM tariffs") != "0":
        return
    pg.sql("""
        BEGIN;
        INSERT INTO tariffs(tariff_name) VALUES ('Бета · 30 дней');
        INSERT INTO tariff_specs(tariff_id,price_minor,period_days,description)
            SELECT tariff_id,9900,30,'Учебный тариф, без списаний' FROM tariffs;
        INSERT INTO servers(server_name,host) VALUES ('Лаборатория','beta.invalid');
        INSERT INTO server_endpoints(server_id,protocol,port)
            SELECT server_id,'vless',443 FROM servers;
        COMMIT;
    """)


class Lab:
    """An isolated password-protected PG cluster and cache on ephemeral loopback ports."""
    def __init__(self, folder: Path, pg_bin: Path, redis_server: Path, participants: list[int]):
        self.folder = folder
        self.pg_bin = pg_bin.resolve(strict=True)
        self.redis_bin = redis_server.resolve(strict=True)
        self.base = dict(PATH=os.environ["PATH"], HOME=str(folder), TMPDIR=str(folder), TZ="UTC",
                         LC_ALL="C", PYTHONUTF8="1", PYTHONDONTWRITEBYTECODE="1")
        self.children: dict[str, sp.Popen] = {}
        self.participants = participants

    @contextlib.contextmanager
    def storage(self):
        private(self.folder)
        require(not (self.folder / ".env").exists(), "unexpected_env_in_lab")
        with contextlib.ExitStack() as stack:
            lock = stack.enter_context((self.folder / "run.lock").open("a"))
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise Unsafe("beta_already_running") from exc
            data = self.folder / "postgres"
            key = self.folder / "postgres.key"
            if not key.exists():
                require(not data.exists(), "unknown_cluster")
                atomic(key, secrets.token_hex(24) + "\n")
            require(key.is_file() and not key.is_symlink() and not data.is_symlink(), "invalid_cluster")
            password = key.read_text().strip()
            require(re.fullmatch("[0-9a-f]{48}", password), "invalid_cluster_key")
            pp = free_port()
            pg = self.pg = Pg(self.pg_bin, dict(self.base, PGHOST=LOCAL, PGPORT=pp, PGUSER="pvbeta",
                                              PGDATABASE="postgres", PGPASSWORD=password))
            if not data.exists():
                pg.call("initdb", "-D", str(data), "--no-locale", "-E", "UTF8", "-U", "pvbeta",
                        "--auth=scram-sha-256", "--pwfile", str(key))
            postgres = stack.enter_context(process(self.folder, "postgres", [
                self.pg_bin / "postgres", "-D", data, "-h", LOCAL, "-p", pp, "-c", "unix_socket_directories=",
            ], self.base, 60))
            self.children["postgres"] = postgres
            wait_for(postgres, lambda: pg.sql("SELECT 1") == "1", "postgres")
            rp, secret = free_port(), secrets.token_hex(24)
            config = self.folder / "redis.conf"
            atomic(config, f'bind {LOCAL}\nport {rp}\nrequirepass {secret}\nsave ""\nappendonly no\n')
            cache = stack.enter_context(process(self.folder, "redis", [self.redis_bin, config], self.base))
            self.children["redis"] = cache
            self.redis = redis.Redis(host=LOCAL, port=int(rp), password=secret, socket_timeout=2)
            stack.callback(self.redis.close)
            wait_for(cache, self.redis.ping, "redis")
            ap = free_port()
            self.url = f"http://{LOCAL}:{ap}"
            self.env = dict(
                self.base, PYTHONPATH=str(ROOT / "src"), APP_ENV="staging", DEBUG="false", HOST=LOCAL, PORT=ap,
                OPS_REVISION=revision(), CLOSED_BETA_ENABLED="true", BETA_TELEGRAM_IDS=json.dumps(self.participants),
                DATABASE_URL=f"postgresql+asyncpg://pvbeta:{password}@{LOCAL}:{pp}/postgres",
                REDIS_URL=f"redis://:{secret}@{LOCAL}:{rp}/0", WORKER_QUEUE_NAME="pvbeta",
                ADMIN_API_TOKEN=secrets.token_hex(32), INTERNAL_API_KEY=secrets.token_hex(32),
                NODE_AGENT_SHARED_SECRET=secrets.token_hex(32), NODE_AGENT_RUNTIME_MODE="stub",
                NODE_AGENT_IDEMPOTENCY_DB_PATH=str(self.folder / "agent.sqlite3"), PANEL_MODE="stub",
                PAYMENT_DEFAULT_PROVIDER="dummy", DUMMY_PAYMENT_BASE_URL=self.url, BACKEND_BASE_URL=self.url,
                CAPACITY_RESERVATIONS_ENABLED="true", CAPACITY_DIRECT_QUOTA=str(max(3, len(self.participants))),
                AUTO_SEED_DEMO_DATA="false", DEMO_NODE_AUTO_REGISTER="false", CUSTOMER_MESSAGES_ENABLED="false",
                CAPACITY_NOTIFICATIONS_ENABLED="false", LOG_LEVEL="WARNING",
                BOT_TOKEN="123456:" + secrets.token_hex(20),
            )
            self.internal = {"X-Internal-Api-Key": self.env["INTERNAL_API_KEY"]}
            self.admin = {"X-Admin-Token": self.env["ADMIN_API_TOKEN"]}
            self.http = stack.enter_context(httpx.Client(base_url=self.url, trust_env=False, timeout=6))
            yield self

    @contextlib.contextmanager
    def service(self, mode: str, *, root: Path = ROOT, label: str | None = None,
                command: list | None = None, wait_for_api: bool = True, **overrides):
        label = label or mode
        env = dict(self.env, SERVICE_MODE=mode, PYTHONPATH=str(root / "src"))
        env.update(overrides)
        command = command or [sys.executable, "-m", "shop_bot"]
        with process(self.folder, label, command, env, 90) as proc:
            self.children[label] = proc
            try:
                if mode == "api" and wait_for_api:
                    wait_for(proc, lambda: self.http.get("/health/ready").is_success, "api")
                if mode == "worker":
                    wait_for(proc, lambda: self.redis.exists(env["WORKER_QUEUE_NAME"] + health_check_key_suffix),
                             "worker")
                yield proc
            finally:
                self.children.pop(label, None)

    def alive(self) -> None:
        for name, child in self.children.items():
            require(child.poll() is None, name + "_stopped")


def run(args) -> None:
    from beta_web import Browser, serve
    profile = telegram(args.telegram_profile) if args.telegram_profile else None
    ids = json.loads(profile["BETA_TELEGRAM_IDS"]) if profile else [BROWSER_ID]
    name = "telegram-" + profile["BOT_TOKEN"].split(":")[0] if profile else "browser"
    state = args.state.expanduser().absolute() / name
    lab = Lab(state, args.pg_bin, args.redis_server, ids)
    print("Запускаю отдельную базу и очередь ProjectVPN…", flush=True)
    with lab.storage():
        migrate(state, lab.env)
        seed(lab.pg)
        if profile and profile.get("BOT_SUPPORT_USERNAME"):
            lab.env["BOT_SUPPORT_USERNAME"] = profile["BOT_SUPPORT_USERNAME"]
        with lab.service("api"), lab.service("worker"):
            runtime = lab.http.get("/admin/runtime", headers=lab.admin).raise_for_status().json()
            require(runtime["closed_beta"] and runtime["simulated_payments"]
                    and runtime["participants"] == len(ids), "not_an_isolated_beta")
            atomic(state / "admin.key", lab.env["ADMIN_API_TOKEN"] + "\n")
            print(f"Управление  {lab.url}/admin-ui/\nКлюч администратора  {state / 'admin.key'}", flush=True)
            print("Ctrl+C остановит только эту бету. Заказы останутся в отдельной базе.", flush=True)
            if profile:
                with lab.service("bot", BOT_TOKEN=profile["BOT_TOKEN"]):
                    print(f"Запускаю тестового Telegram-бота. В списке {len(ids)} участников.", flush=True)
                    while True:
                        lab.alive()
                        time.sleep(1)
            else:
                with serve(Browser(lab, BROWSER_ID)) as (server, address):
                    print(f"Личный кабинет  {address}", flush=True)
                    if not args.no_browser:
                        webbrowser.open(address)
                    while True:
                        lab.alive()
                        server.handle_request()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--pg-bin", required=True, type=Path)
    parser.add_argument("--redis-server", required=True, type=Path)
    parser.add_argument("--state", default=Path.home() / ".projectvpn-beta", type=Path)
    parser.add_argument("--no-browser", action="store_true")
    parser.add_argument("--telegram-profile", type=Path, help="Start polling a separate test bot instead of browser")
    args = parser.parse_args()
    os.umask(0o077)

    def interrupt(*_):
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, interrupt)
    signal.signal(signal.SIGHUP, interrupt)
    try:
        run(args)
    except KeyboardInterrupt:
        print("Бета остановлена.")
    except Exception as exc:
        code = str(exc) if isinstance(exc, Unsafe) else type(exc).__name__
        print(f"Запуск прерван ({code}). Проверьте локальные журналы в {args.state}.", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
