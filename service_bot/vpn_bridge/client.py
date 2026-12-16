"""Internal API over loopback on a Mac or the isolated Family Unix socket on Linux."""

import asyncio
import json
import os
import re
import struct
from dataclasses import dataclass, field
from pathlib import Path

import aiohttp

SOCKET = "/opt/family/vpn-api/api.sock"
PILOT_SOCKET = "/opt/family/vpn-checkout/api.sock"
BUYERS = tuple(range(8_000_000_000_001_001, 8_000_000_000_001_005))


class Unavailable(Exception):
    """Details of upstream exceptions must never reach chats or HTTP responses."""


class Rejected(Exception):
    def __init__(self, code):
        self.code = code
        super().__init__(code)


def owner_only(path, info):
    """Recognize systemd's named-user ACL. A 0440 mode alone is never sufficient."""
    if info.st_uid not in (0, os.geteuid()):
        return False
    if not info.st_mode & 0o077:
        return True
    if (
        info.st_uid != 0
        or info.st_mode & 0o777 != 0o440
        or not str(path).startswith("/run/credentials/")
    ):
        return False
    try:
        acl = os.getxattr(path, "system.posix_acl_access", follow_symlinks=False)
        return acl[:4] == struct.pack("<I", 2) and list(struct.iter_unpack("<HHI", acl[4:])) == [
            (1, 4, 0xFFFFFFFF),  # root, read
            (2, 4, os.geteuid()),  # only this service
            (4, 0, 0xFFFFFFFF),  # group, none
            (16, 4, 0xFFFFFFFF),  # mask, read
            (32, 0, 0xFFFFFFFF),  # other, none
        ]
    except (AttributeError, OSError, struct.error):
        return False


def credential(directory, name, minimum, maximum):
    path = directory / name
    if not directory.is_absolute() or path.is_symlink() or not path.is_file():
        raise ValueError("VPN credential unavailable")
    info = path.stat()
    if not owner_only(path, info) or not minimum <= info.st_size <= maximum:
        raise ValueError("Check VPN credential permissions and size")
    return path.read_text(encoding="ascii").rstrip("\r\n")


@dataclass(frozen=True)
class Endpoint:
    base: str
    key: str = field(repr=False)
    admin: bool = False
    unix: bool = False
    notices: dict = field(default_factory=dict, repr=False, compare=False)
    members: tuple[int, ...] = field(default=BUYERS, repr=False)
    mode: str = "training"

    @property
    def training(self):
        return self.mode == "training"

    def allows(self, uid):
        return type(uid) is int and uid in self.members

    def label(self, uid):
        if not self.allows(uid):
            raise Rejected("forbidden")
        return f"Участник {self.members.index(uid) + 1:02}"

    def __post_init__(self):
        if self.training:
            if self.members != BUYERS:
                raise ValueError("Training is restricted to the simulator")
        elif self.mode not in {"private", "pilot"} or not self.unix:
            raise ValueError("Family service requires a local Unix socket")
        elif (
            not self.members
            or any(type(uid) is not int or not 0 < uid < 2**52 for uid in self.members)
            or len(set(self.members)) != len(self.members)
        ):
            raise ValueError("Invalid Family membership")
        match = re.fullmatch(r"http://127\.0\.0\.1:([1-9][0-9]{0,4})", self.base)
        if self.unix:
            if self.base != "http://localhost":
                raise ValueError("Unexpected socket authority")
        elif not match or not 1024 <= int(match[1]) <= 65535:
            raise ValueError("VPN beta requires a loopback port")
        if not re.fullmatch(r"[a-f0-9]{64}", self.key):
            raise ValueError("VPN beta requires a temporary key")

    @classmethod
    def load(cls, env, *, admin=False):
        if env.get("FAMILY_VPN_BETA", "").lower() != "true":
            return None
        if any(
            env.get(k, "").lower() != "false"
            for k in ("CUSTOMER_MESSAGES_ENABLED", "CAPACITY_NOTIFICATIONS_ENABLED")
        ):
            raise ValueError("External delivery must be disabled")
        mode = env.get("FAMILY_VPN_MODE", "training")
        transport = env.get("FAMILY_VPN_TRANSPORT", "loopback")
        if transport == "unix":
            if any(
                env.get(k)
                for k in ("FAMILY_VPN_URL", "FAMILY_VPN_ADMIN_KEY", "FAMILY_VPN_INTERNAL_KEY")
            ):
                raise ValueError("Socket mode requires a systemd credential only")
            if mode not in {"training", "private"}:
                raise ValueError("Unknown VPN socket mode")
            directory = Path(env.get("CREDENTIALS_DIRECTORY", ""))
            key = credential(directory, "vpn.admin" if admin else "vpn.internal", 64, 66)
            members = BUYERS if mode == "training" else membership(directory, "vpn.members")
            return cls("http://localhost", key, admin=admin, unix=True, members=members, mode=mode)
        if transport != "loopback" or mode != "training":
            raise ValueError("Unknown VPN transport")
        name = "FAMILY_VPN_ADMIN_KEY" if admin else "FAMILY_VPN_INTERNAL_KEY"
        return cls(env["FAMILY_VPN_URL"], env[name], admin)


    @classmethod
    def load_pilot(cls, env):
        if env.get("FAMILY_VPN_CHECKOUT", "").lower() != "true":
            return None
        if any(
            env.get(k, "").lower() != "false"
            for k in ("CUSTOMER_MESSAGES_ENABLED", "CAPACITY_NOTIFICATIONS_ENABLED")
        ):
            raise ValueError("External delivery must be disabled")
        directory = Path(env.get("CREDENTIALS_DIRECTORY", ""))
        return cls("http://localhost", credential(directory, "vpn.checkout", 64, 66),
                   unix=True, members=membership(directory, "vpn.buyers"), mode="pilot")


def membership(directory, name):
    roster = json.loads(credential(directory, name, 3, 65536))
    if not isinstance(roster, list):
        raise ValueError("Expected an ordered membership list")
    return tuple(roster)


def checkout_endpoint(cfg):
    pilot = getattr(cfg, "vpn_checkout", None)
    base = getattr(cfg, "vpn", None)
    return pilot or (base if base and base.training else None)


def endpoint_for(cfg, uid):
    base = getattr(cfg, "vpn", None)
    if base and not base.admin and base.allows(uid) and (
        base.training or uid in getattr(cfg, "agents", ())
    ):
        return base
    pilot = getattr(cfg, "vpn_checkout", None)
    if pilot and pilot.allows(uid):
        return pilot
    return None


def enabled(cfg, uid):
    return endpoint_for(cfg, uid) is not None


class Client:
    def __init__(self, endpoint, uid=None):
        if (
            endpoint is None
            or (endpoint.admin and uid is not None)
            or (not endpoint.admin and not endpoint.allows(uid))
        ):
            raise Rejected("forbidden")
        self.endpoint = endpoint
        self.uid = uid

    async def __aenter__(self):
        header = "X-Admin-Token" if self.endpoint.admin else "X-Internal-Api-Key"
        path = PILOT_SOCKET if self.endpoint.mode == "pilot" else SOCKET
        connector = aiohttp.UnixConnector(path=path) if self.endpoint.unix else None
        self.session = aiohttp.ClientSession(
            connector=connector,
            headers={header: self.endpoint.key},
            trust_env=False,
            timeout=aiohttp.ClientTimeout(total=2.5, connect=0.8),
            cookie_jar=aiohttp.DummyCookieJar(),
        )
        return self

    async def __aexit__(self, *_):
        await self.session.close()

    async def request(self, method, path, **kwargs):
        # Never follow payment URLs, redirects or a URL supplied by a message.
        if not re.fullmatch(r"[a-z0-9-]+(?:/[a-z0-9-]+)*", path):
            raise Rejected("invalid_path")
        prefix = "/admin/" if self.endpoint.admin else "/bot/"
        try:
            async with self.session.request(
                method, self.endpoint.base + prefix + path, allow_redirects=False, **kwargs
            ) as response:
                if response.status >= 500 or response.status in (408, 429):
                    raise Unavailable()
                if response.status == 404:
                    raise Rejected("not_found")
                if response.status == 409:
                    payload = await response.json()
                    code = payload.get("code") if isinstance(payload, dict) else None
                    if code in ("offer_changed", "sales_paused", "capacity_unavailable"):
                        raise Rejected(code)
                    raise Rejected("conflict")
                if response.status != 200:
                    raise Unavailable()
                data = await response.json()
                if not isinstance(data, (dict, list)):
                    raise Unavailable()
                return data
        except (TimeoutError, aiohttp.ClientError, OSError, ValueError):
            raise Unavailable() from None

    async def get(self, path, **params):
        if not self.endpoint.admin and path != "tariffs":
            params["telegram_id"] = self.uid
        return await self.request("GET", path, params=params)

    async def post(self, path, **payload):
        if self.endpoint.admin:
            raise Rejected("read_only")
        if self.endpoint.mode != "pilot" and path in {"family/checkout-link", "family/paid-profile"}:
            raise Rejected("forbidden")
        if self.endpoint.mode == "private" and path not in {"register", "family/profile"}:
            raise Rejected("sales_paused")
        return await self.request("POST", path, json={**payload, "telegram_id": self.uid})

    async def dashboard(self):
        dashboard = await self.get("dashboard")
        if dashboard.get("user") is None:
            await self.post("register", name_or_nick=self.endpoint.label(self.uid))
            dashboard = await self.get("dashboard")
        return dashboard

    async def account(self):
        dashboard = await self.dashboard()
        orders, periods = await asyncio.gather(self.get("orders"), self.get("periods"))
        return dashboard, orders, periods
