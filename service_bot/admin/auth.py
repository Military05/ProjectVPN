import asyncio
import hashlib
import secrets
from dataclasses import dataclass
from typing import Annotated

from argon2.exceptions import VerificationError
from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field, SecretStr

from .accounts import HASHER

router = APIRouter(prefix="/api")
LIFETIME = 8 * 3600


class Login(BaseModel):
    model_config = ConfigDict(extra="forbid")
    username: str = Field(min_length=1, max_length=100)
    password: SecretStr = Field(min_length=1, max_length=256)


@dataclass(frozen=True)
class Principal:
    admin_id: int
    username: str
    csrf: str


def digest(value):
    return hashlib.sha256(value.encode()).digest()


def csrf_for(token):
    return digest("csrf:" + token).hex()


async def authenticate(request: Request):
    state = request.app.state
    token = request.cookies.get(state.settings.cookie, "")
    if len(token) != 43:
        raise HTTPException(401, "Войдите в панель")
    csrf = csrf_for(token)
    if request.method not in ("GET", "HEAD") and not secrets.compare_digest(
        request.headers.get("x-csrf-token", "").encode(), csrf.encode()
    ):
        raise HTTPException(403, "Обновите страницу и повторите действие")
    async with state.pool.connection() as conn:
        record = await (
            await conn.execute(
                """UPDATE admin_sessions s SET last_seen=now()
            FROM admins a WHERE s.admin_id=a.id AND a.enabled AND s.token_hash=%s
            AND s.expires_at>now() AND s.last_seen>now()-interval '30 minutes'
            RETURNING a.id,a.username""",
                (digest(token),),
            )
        ).fetchone()
    if not record:
        raise HTTPException(401, "Сеанс завершён")
    return Principal(record["id"], record["username"], csrf)


Identity = Annotated[Principal, Depends(authenticate)]


async def limit_login(request, username):
    # Count before verifying. Commit even on failed authentication, across workers.
    address = request.client.host if request.client else "local"
    async with request.app.state.pool.connection() as conn:
        await conn.execute(
            "DELETE FROM login_windows WHERE started_at<now()-interval '10 minutes'"
        )
        for key, limit in [(f"ip:{address}", 30), (f"account:{username}", 8)]:
            row = await (
                await conn.execute(
                    """INSERT INTO login_windows VALUES(%s,now(),1)
                ON CONFLICT(bucket) DO UPDATE SET attempts=login_windows.attempts+1
                RETURNING attempts""",
                    (digest(key),),
                )
            ).fetchone()
            if row["attempts"] > limit:
                return False
    return True


def verify(encoded, password):
    try:
        return HASHER.verify(encoded, password)
    except VerificationError:
        return False


@router.post("/login")
async def login(data: Login, request: Request, response: Response):
    state = request.app.state
    username = data.username.strip().lower()
    if "\x00" in username or not await limit_login(request, username):
        raise HTTPException(429, "Слишком много попыток. Повторите через 10 минут.")
    async with state.pool.connection() as conn:
        record = await (
            await conn.execute(
                "SELECT id,password_hash FROM admins WHERE username=%s AND enabled",
                (username,),
            )
        ).fetchone()
    encoded = record["password_hash"] if record else state.dummy
    async with state.hash_slots:
        valid = await asyncio.to_thread(
            verify, encoded, data.password.get_secret_value()
        )
    if not valid or not record:
        raise HTTPException(401, "Неверный логин или пароль")
    token = secrets.token_urlsafe(32)
    cfg = state.settings
    async with state.pool.connection() as conn:
        await conn.execute(
            """DELETE FROM admin_sessions WHERE expires_at<=now() OR
            last_seen<=now()-interval '30 minutes' OR token_hash=%s""",
            (digest(request.cookies.get(cfg.cookie, "")),),
        )
        # Verify the credential is still current after hashing, serialize with resets.
        await conn.execute("SELECT pg_advisory_xact_lock(%s,%s)", (9876, record["id"]))
        result = await conn.execute(
            """INSERT INTO admin_sessions(token_hash,admin_id,expires_at)
            SELECT %s,id,now()+interval '8 hours' FROM admins
            WHERE id=%s AND enabled AND password_hash=%s""",
            (digest(token), record["id"], encoded),
        )
        if not result.rowcount:
            raise HTTPException(401, "Повторите вход")
        await conn.execute(
            "DELETE FROM login_windows WHERE bucket=%s",
            (digest(f"account:{username}"),),
        )
    response.set_cookie(
        cfg.cookie,
        token,
        httponly=True,
        secure=cfg.secure,
        samesite="strict",
        path="/",
        max_age=LIFETIME,
    )
    return session_data(cfg, username, csrf_for(token))


def session_data(cfg, username, csrf):
    result = {"username": username, "csrf": csrf}
    if cfg.may_view_vpn(username):
        result["vpn"] = True
    return result


@router.get("/session")
async def session(request: Request, user: Identity):
    return session_data(request.app.state.settings, user.username, user.csrf)


@router.post("/logout", status_code=204)
async def logout(request: Request, response: Response, user: Identity):
    cfg = request.app.state.settings
    async with request.app.state.pool.connection() as conn:
        await conn.execute(
            "DELETE FROM admin_sessions WHERE token_hash=%s",
            (digest(request.cookies[cfg.cookie]),),
        )
    response.delete_cookie(
        cfg.cookie, path="/", httponly=True, secure=cfg.secure, samesite="strict"
    )
