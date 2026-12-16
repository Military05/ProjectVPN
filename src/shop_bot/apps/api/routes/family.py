"""Non-billable Family access, bound to verified Telegram identities outside the payment ledger."""

from __future__ import annotations

import base64
import ipaddress
import json
import os
import re
import stat
import struct
import time
from dataclasses import dataclass, field
from io import BytesIO
from pathlib import Path
from typing import Literal
from uuid import UUID

import segno
from fastapi import Depends, FastAPI, HTTPException, Query, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, StrictInt

from shop_bot.core.config import Settings
from shop_bot.core.security import require_admin_token, require_internal_api_key
from shop_bot.domain.vpn.builder import VlessBuildInput, VlessUriBuilder

PRIVATE_HEADERS = {"Cache-Control": "no-store, private", "Pragma": "no-cache"}
STATUS = Path("/var/lib/projectvpn-status/current.json")
# Explicit allowlist prevents enabling payments by adding another route to a shared router.
READ = frozenset(
    {
        "/health/live",
        "/health/ready",
        "/admin/runtime",
        "/admin/family",
        "/bot/family",
        "/bot/dashboard",
        "/bot/orders",
        "/bot/periods",
        "/admin/pilot/summary",
        "/admin/pilot/buyers",
        "/admin/pilot/requests",
        "/admin/capacity",
        "/admin/notifications",
    }
)
WRITE = frozenset({"/bot/register", "/bot/family/profile"})


class PrivateGate:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] == "websocket":
            await send({"type": "websocket.close", "code": 1008})
            return
        if scope["type"] == "http":
            method, path = scope["method"], scope["path"]
            if not ((method == "GET" and path in READ) or (method == "POST" and path in WRITE)):
                await JSONResponse(status_code=404, content={"detail": "Unavailable"})(
                    scope, receive, send
                )
                return
        await self.app(scope, receive, send)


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


@dataclass(frozen=True, repr=False)
class Grants:
    profiles: dict[int, tuple[int, str]] = field(repr=False)

    @classmethod
    def load(cls, settings):
        root = Path(os.environ["CREDENTIALS_DIRECTORY"])
        path = root / "family.profiles"
        if not root.is_absolute() or path.is_symlink() or not path.is_file():
            raise ValueError("Missing Family credential")
        st = path.stat()
        if not owner_only(path, st) or not 1 <= st.st_size <= 8192:
            raise ValueError("Private Family credentials required")
        d = json.loads(path.read_bytes())
        members = settings.beta_telegram_ids
        if (
            d.get("version") != 1
            or not ipaddress.IPv4Address(d["host"]).is_global
            or type(d["port"]) is not int
            or not 1024 <= d["port"] <= 65535
            or not re.fullmatch(r"[a-zA-Z0-9._-]{3,253}", d["sni"])
            or not re.fullmatch(r"[A-Za-z0-9_-]{43}", d["public_key"])
            or len(members) != 2
            or {str(uid) for uid in members} != set(d["grants"])
        ):
            raise ValueError("Family credential mismatch")
        assignments = {}
        ids = set()
        builder = VlessUriBuilder()
        for index, uid in enumerate(members, 1):
            grant = d["grants"][str(uid)]
            ident = UUID(grant["uuid"])
            if (
                ident.version != 4
                or ident in ids
                or grant["slot"] != index
                or not re.fullmatch(r"[a-f0-9]{16}", grant["short_id"])
            ):
                raise ValueError("Family profile mismatch")
            ids.add(ident)
            uri = builder.build(
                VlessBuildInput(
                    client_uuid=str(ident),
                    host=d["host"],
                    port=d["port"],
                    display_name=f"Family NL {index:02}",
                    security="reality",
                    sni=d["sni"],
                    fingerprint="chrome",
                    public_key=d["public_key"],
                    short_id=grant["short_id"],
                    transport_type="tcp",
                    flow="xtls-rprx-vision",
                )
            ).uri
            assignments[uid] = (index - 1, uri)
        return cls(assignments)

    def owned(self, uid):
        if type(uid) is not int or uid not in self.profiles:
            raise HTTPException(404, "Access unavailable")
        return self.profiles[uid]


class AccessRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    telegram_id: StrictInt
    kind: Literal["key", "qr"]


def profile_response(kind: Literal["key", "qr"], uri: str) -> JSONResponse:
    value = uri
    if kind == "qr":
        with BytesIO() as buffer:
            segno.make_qr(uri, error="m").save(buffer, kind="png", scale=8, border=4)
            value = base64.b64encode(buffer.getvalue()).decode("ascii")
    return JSONResponse({"kind": kind, "value": value}, headers=PRIVATE_HEADERS)


def observed(slot: int | None):
    """The API reads the receipt locally, never calls a remote server in a menu request."""
    unknown = {"online": None, "updated": None, "sent": None, "received": None}
    try:
        with os.fdopen(os.open(STATUS, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as f:
            st = os.fstat(f.fileno())
            if not stat.S_ISREG(st.st_mode) or st.st_size > 512 or st.st_mode & 0o037:
                return unknown
            state = json.loads(f.read(513))
        stamp = state["at"]
        rows = state["traffic"]
        if (
            state["v"] != 1
            or type(stamp) is not int
            or not -15 <= time.time() - stamp <= 180
            or type(state["online"]) is not bool
            or not isinstance(rows, list)
            or len(rows) != 2
            or not all(
                isinstance(pair, list)
                and len(pair) == 2
                and all(type(n) is int and 0 <= n < 2**63 for n in pair)
                for pair in rows
            )
        ):
            return unknown
        tx, rx = (
            rows[slot] if slot is not None else (sum(r[0] for r in rows), sum(r[1] for r in rows))
        )
        return {"online": state["online"], "updated": stamp, "sent": tx, "received": rx}
    except (ValueError, TypeError, KeyError, OSError, IndexError):
        return unknown


def install_private_api(app: FastAPI, settings: Settings):
    grants = Grants.load(settings)
    app.add_middleware(PrivateGate)

    @app.get("/bot/family", dependencies=[Depends(require_internal_api_key)])
    async def info(telegram_id: int = Query(gt=0, lt=2**52)):
        slot, _ = grants.owned(telegram_id)
        return {"active": True, "location": "Нидерланды", "slot": slot + 1, **observed(slot)}

    @app.get("/admin/family", dependencies=[Depends(require_admin_token)])
    async def summary():
        return {
            "enabled": True,
            "profiles": len(grants.profiles),
            "location": "Нидерланды",
            **observed(None),
        }

    @app.post("/bot/family/profile", dependencies=[Depends(require_internal_api_key)])
    async def private_profile(data: AccessRequest, request: Request):
        # No keys in query parameters, ordinary dashboard payloads, redirects or staff output.
        if request.url.query:
            raise HTTPException(400, "Unexpected query")
        _, uri = grants.owned(data.telegram_id)
        return profile_response(data.kind, uri)
