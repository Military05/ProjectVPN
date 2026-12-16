"""Write a bounded, encrypted Family recovery archive. Never log file contents."""

import base64
import hashlib
import io
import os
import re
import shutil
import stat
import sys
import tarfile
import tempfile
from contextlib import contextmanager
from pathlib import Path

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import x25519
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

MAGIC = b"FAMOFF01"
LIMIT = 128 * 1024 * 1024
DUMP = re.compile(r"service-[0-9]{8}T[0-9]{6}Z\.dump")
UNIT = re.compile(
    r"family-[a-zA-Z0-9@_.-]+\.(?:service|socket|timer)|family\.slice|srv-family-root\.mount"
)
MODULES = {
    "application",
    "broadcast",
    "channel_access",
    "config",
    "cycle_admin",
    "cycle_model",
    "delivery",
    "dialog_view",
    "family_api",
    "group_replies",
    "installments",
    "lifecycle",
    "main",
    "maintenance",
    "menu_cards",
    "migrate",
    "monthly_statements",
    "order_history",
    "order_window",
    "orders",
    "payment_promises",
    "payment_reminders",
    "payment_requests",
    "payment_shifts",
    "payment_views",
    "people",
    "private_window",
    "setup_bot",
    "setup_channel",
    "shift_admin",
    "shop",
    "shop_views",
    "staff_card_edits",
    "staff_cleanup",
    "staff_controls",
    "staff_deferral",
    "staff_history",
    "staff_reminders",
    "storage",
    "support",
    "telegram_input",
    "views",
}
VPN_BRIDGE = {"__init__", "cases", "checkout", "client", "private", "routes", "views"}
FAMILY_RENDER = frozenset({
    "shop_bot/__init__.py",
    "shop_bot/apps/bot/__init__.py",
    "shop_bot/apps/bot/account_views.py",
    "shop_bot/apps/bot/keyboards.py",
    "shop_bot/apps/bot/notification_views.py",
    "shop_bot/apps/bot/payment_views.py",
    "shop_bot/domain/services/offer.py",
    "shop_bot/schemas/bot.py",
})
ADMIN = {
    "__init__",
    "__main__",
    "accounts",
    "app",
    "auth",
    "billing",
    "cycles",
    "finance",
    "news",
    "reports",
    "settings",
    "shifts",
    "soter",
    "tariffs",
    "vpn",
}
EXTRAS = (
    "notify.py",
    "monitor/monitor.py",
    "backup/verify.py",
    "offsite/seal.py",
    "offsite/send.py",
)
BLOCKED = re.compile(
    rb"-----BEGIN (?:[A-Z0-9]+ )*PRIVATE KEY-----|[0-9]{7,}:[A-Za-z0-9_-]{28,}"
    rb"|(?:https?|postgres(?:ql)?|socks5)://[^/\s:@]+:[^/\s@]+@"
    rb"|(?im:^\s*SetCredential(?:Encrypted)?\s*=)"
    rb"|(?im:(?:^\s*Environment\s*=.*?\b|^\s*)(?:BOT_TOKEN|TELEGRAM_TOKEN|PGPASSWORD|"
    rb"SECRET_KEY|ACCESS_TOKEN|SSH_PRIVATE_KEY|API_KEY|FAMILY_VPN_(?:INTERNAL|ADMIN)_KEY|PASSWORD)\s*=\s*['\"])"
    rb"|(?m:^\s*(?:Environment\s*=.*?\b)?(?:BOT_TOKEN|TELEGRAM_TOKEN|PGPASSWORD|"
    rb"SECRET_KEY|ACCESS_TOKEN|SSH_PRIVATE_KEY|API_KEY|FAMILY_VPN_(?:INTERNAL|ADMIN)_KEY|PASSWORD)\s*=)"
)


def check(cond):
    if not cond:
        raise ValueError("Refusing incomplete or unsafe input")


@contextmanager
def regular(path, maximum, trusted=True):
    check(path.resolve(strict=True) == path)
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as f:
        s = os.fstat(fd)
        check(
            stat.S_ISREG(s.st_mode)
            and (s.st_size > 0 or path.name == "__init__.py")
            and s.st_size <= maximum
            and not s.st_mode & 0o022
        )
        if trusted:
            check(s.st_uid == os.geteuid())
        yield f, s
        end = os.fstat(fd)
        check(
            (end.st_size, end.st_mtime_ns, end.st_ino)
            == (s.st_size, s.st_mtime_ns, s.st_ino)
        )


def read(path, maximum=2 * 1024 * 1024):
    with regular(path, maximum) as (f, s):
        data = f.read(s.st_size + 1)
        check(len(data) == s.st_size)
        return data


def selected(root):
    app = root / "srv/family/root/opt/family/app"
    for rel in (
        "main.py",
        "family_api.py",
        "lifecycle.py",
        "admin/app.py",
        "requirements.txt",
        "grants.sql",
        "deploy/yandex/linux.lock.txt",
        "web/dist/index.html",
    ):
        check((app / rel).is_file())
    for file in sorted(app.glob("*.py")):
        if file.stem in MODULES:
            yield file
    for file in sorted((app / "admin").glob("*.py")):
        if file.stem in ADMIN:
            yield file
    ui = app / "admin/soter_ui"
    if (app / "admin/soter.py").exists() or ui.exists():
        check((app / "admin/soter.py").is_file())
        for part in ("index.html", "assets/app.js", "assets/family.js", "assets/styles.css"):
            check((ui / part).is_file())
            yield ui / part
    # The former Family release has no bridge. Never accept a partially installed new one.
    if (app / "migrations/029_vpn_intents.sql").is_file() or (app / "vpn_bridge").exists():
        check((app / "admin/vpn.py").is_file())
        for module in sorted(VPN_BRIDGE):
            source = app / "vpn_bridge" / f"{module}.py"
            check(source.is_file())
            yield source
        # Legacy private releases had only one guide in private.py.
        devices = app / "vpn_bridge/devices.py"
        catalog = app / "vpn_bridge/connection_guide.json"
        if devices.exists() or catalog.exists():
            check(devices.is_file() and catalog.is_file())
            yield devices
            yield catalog
    interface = app / "vpn_bridge/interface.py"
    if interface.exists() or interface.is_symlink():
        check(interface.is_file())
        yield interface
    render = app / "shop_bot"
    if render.exists() or render.is_symlink() or interface.exists():
        for name in sorted(FAMILY_RENDER):
            source = app / name
            check(source.is_file())
            yield source
    for name in ["requirements.txt", "grants.sql"]:
        yield app / name
    migrations = sorted((app / "migrations").glob("*.sql"))
    check(len(migrations) >= 28)
    for file in migrations:
        check(re.fullmatch(r"[0-9]{3}_[a-z0-9_]+\.sql", file.name))
        yield file
    for name in (
        "linux.lock.txt",
        "audit.py",
        "backup.sh",
        "check_telegram.py",
        "extra.py",
        "launch.py",
        "verify_all.py",
    ):
        yield app / "deploy/yandex" / name
    for pattern in (
        "assets/cards/*.jpg",
        "assets/mascots/*.jpg",
        "web/dist/index.html",
        "web/dist/assets/*",
    ):
        files = sorted(app.glob(pattern))
        check(files)
        for file in files:
            if re.fullmatch(
                r"[a-zA-Z0-9_+-]+\.(?:css|js|woff2|svg|jpg|png|html)", file.name
            ):
                yield file
    units = root / "etc/systemd/system"
    for required in (
        "family-db.service",
        "family-panel.service",
        "family-bot.service",
        "family-api.socket",
        "family-api@.service",
        "family.slice",
        "family-backup.service",
        "family-backup.timer",
        "srv-family-root.mount",
    ):
        check((units / required).is_file())
    for file in sorted(units.iterdir()):
        if UNIT.fullmatch(file.name):
            yield file
        if file.name.endswith(".d") and UNIT.fullmatch(file.name[:-2]):
            for name in ("50-family-reliability.conf", "60-projectvpn.conf"):
                override = file / name
                if override.exists():
                    yield override
    for name in EXTRAS:
        part = root / "srv/family/reliability" / name
        if part.exists():
            yield part
    script = root / "srv/family/stage/enter"
    if script.exists():
        yield script


def settings(root):
    zone = b"BILLING_TIMEZONE=Europe/Amsterdam"
    for name in ["staff.env", "timezone.env"]:
        f = root / "etc/family" / name
        data = read(f, 4096)
        check(not f.stat().st_mode & 0o077)
        lines = data.splitlines()
        if name == "timezone.env":
            check(lines == [zone])
        else:
            check(len(lines) == 7 and zone in lines)
            for key in [
                "STAFF_IDS",
                "BILLING_STAFF_IDS",
                "STAFF_GROUP_ID",
                "CHATGPT_TOPIC",
                "CLAUDE_TOPIC",
                "VPN_TOPIC",
            ]:
                numeric = (
                    rb"[0-9]+(?:,[0-9]+)*" if key.endswith("_IDS") else rb"-?[0-9]+"
                )
                check(
                    sum(
                        bool(re.fullmatch(key.encode() + b"=" + numeric, x))
                        for x in lines
                    )
                    == 1
                )
        yield f, data


class DigestReader:
    def __init__(self, source):
        self.source = source
        self.hash = hashlib.sha256()

    def read(self, n):
        data = self.source.read(n)
        self.hash.update(data)
        return data


def pack(root, tar):
    manifest = []
    remaining = LIMIT - 1024 * 1024

    def add(name, f, size, mode=0o600):
        nonlocal remaining
        remaining -= size + 1024
        check(remaining >= 0 and re.fullmatch(r"[a-zA-Z0-9_@/+.\-]+", name))
        info = tarfile.TarInfo(name)
        info.mode = mode
        info.size = size
        reader = DigestReader(f)
        tar.addfile(info, reader)
        manifest.append(f"{reader.hash.hexdigest()}  {name}\n")

    backup_dir = root / "srv/family/root/var/backups/family"
    newest = max(path for path in backup_dir.iterdir() if DUMP.fullmatch(path.name))
    with regular(newest, remaining, False) as (f, s):
        check(not s.st_mode & 0o077 and f.read(5) == b"PGDMP")
        f.seek(0)
        add("var/backups/family/" + newest.name, f, s.st_size)
    for path, data in settings(root):
        add(str(path.relative_to(root)), io.BytesIO(data), len(data))
    for path in selected(root):
        data = read(path)
        check(not BLOCKED.search(data))
        rel = str(path.relative_to(root))
        rel = rel.removeprefix("srv/family/root/")
        add(
            rel,
            io.BytesIO(data),
            len(data),
            0o700 if path.stat().st_mode & 0o100 else 0o600,
        )
    data = "".join(manifest).encode()
    add("SHA256SUMS", io.BytesIO(data), len(data))


class EncryptedOutput:
    def __init__(self, sink, recipient):
        self.sink = sink
        private = x25519.X25519PrivateKey.generate()
        public = private.public_key().public_bytes(
            serialization.Encoding.Raw, serialization.PublicFormat.Raw
        )
        secret = private.exchange(x25519.X25519PublicKey.from_public_bytes(recipient))
        salt = os.urandom(32)
        key = HKDF(
            algorithm=hashes.SHA256(),
            length=32,
            salt=salt,
            info=MAGIC + recipient + public,
        ).derive(secret)
        nonce = os.urandom(12)
        header = MAGIC + public + salt + nonce
        self.cipher = Cipher(algorithms.AES(key), modes.GCM(nonce)).encryptor()
        self.cipher.authenticate_additional_data(header)
        self.sink.write(header)

    def write(self, data):
        check(self.sink.tell() + len(data) + 16 <= LIMIT)
        self.sink.write(self.cipher.update(data))
        return len(data)

    def finish(self):
        self.sink.write(self.cipher.finalize())
        self.sink.write(self.cipher.tag)
        check(self.sink.tell() <= LIMIT)


def seal(root, output):
    recipient = base64.b64decode(
        read(root / "etc/family/offsite.pub", 128).strip(), validate=True
    )
    check(len(recipient) == 32)
    with tempfile.SpooledTemporaryFile(max_size=1024 * 1024) as encrypted:
        stream = EncryptedOutput(encrypted, recipient)
        with tarfile.open(fileobj=stream, mode="w|gz", bufsize=65536) as tar:
            pack(root, tar)
        stream.finish()
        encrypted.seek(0)
        shutil.copyfileobj(encrypted, output, length=65536)


if __name__ == "__main__":
    os.umask(0o077)
    try:
        check(os.geteuid() == 0 and len(sys.argv) == 1 and not sys.stdout.isatty())
        seal(Path("/"), sys.stdout.buffer)
    except Exception as exc:  # noqa: BLE001 - never log customer input
        sys.exit("Family archive not produced: " + type(exc).__name__)
