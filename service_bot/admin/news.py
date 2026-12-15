"""Authenticated news drafts and publication queue. Only the worker sends to Telegram."""

import re
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, HTTPException, Path, Query, Request
from pydantic import BaseModel, ConfigDict, Field, field_validator

from .auth import Identity

router = APIRouter(prefix="/api/news")
PostId = Annotated[int, Path(gt=0, le=2**63 - 1)]
Version = Annotated[int, Field(gt=0, lt=2**31 - 1, strict=True)]


def accepts_long_text(request: Request) -> bool:
    path = request.scope["path"]
    return (request.method == "POST" and path == "/api/news") or (
        request.method == "PUT" and re.fullmatch(r"/api/news/[0-9]+", path) is not None
    )


class NewsInput(BaseModel):
    model_config = ConfigDict(extra="forbid")


def clean(value: str, limit: int, *, multiline: bool = True) -> str:
    allowed = "\t\r\n" if multiline else ""
    if any((ord(c) < 32 or 127 <= ord(c) <= 159) and c not in allowed for c in value):
        raise ValueError("Недопустимый управляющий символ")
    if not multiline and ("\u2028" in value or "\u2029" in value):
        raise ValueError("Заголовок должен занимать одну строку")
    value = value.strip()
    if not 1 <= len(value) <= limit:
        raise ValueError("Проверьте длину текста")
    return value


class Draft(NewsInput):
    title: str
    body: str

    @field_validator("title")
    @classmethod
    def validate_title(cls, value):
        return clean(value, 120, multiline=False)

    @field_validator("body")
    @classmethod
    def validate_body(cls, value):
        return clean(value, 3600)


class NewDraft(Draft):
    request_id: UUID


class EditedDraft(Draft):
    version: Version


class Publication(NewsInput):
    version: Version
    settings_version: Version


# Explicit projections keep the bot, channel, discussion and admin IDs off the wire.
SETTINGS = """SELECT version,bot_username,channel_title,discussion_title,
    connection <> 'manual' AS connecting,
    channel_id IS NOT NULL AND connection <> 'waiting_for_channel' AS can_publish,
    discussion_id IS NOT NULL AND connection <> 'waiting_for_channel' AS comments_enabled,
    reactions_enabled,issue
    FROM news_settings WHERE id=1"""
POSTS = """SELECT p.id,p.title,p.body,p.version,p.state,p.updated_at,p.error,
    p.published_at,p.link,a.username AS author
    FROM news_posts p JOIN admins a ON a.id=p.author_id"""


async def one(conn, statement, params=None):
    return await (await conn.execute(statement, params)).fetchone()


async def post_view(conn, post_id):
    return await one(conn, POSTS + " WHERE p.id=%s", (post_id,))


async def lock_editable(conn, post_id, version):
    post = await one(
        conn, "SELECT state,version FROM news_posts WHERE id=%s FOR UPDATE", (post_id,)
    )
    if not post:
        raise HTTPException(404, "Публикация не найдена")
    if post["version"] != version or post["state"] not in ("draft", "failed"):
        raise HTTPException(
            409, "Публикация изменилась или уже отправляется. Обновите список."
        )


@router.get("")
async def list_news(
    request: Request,
    user: Identity,
    page: Annotated[int, Query(ge=1, le=1_000_000)] = 1,
    limit: Annotated[int, Query(ge=1, le=100)] = 10,
):
    async with request.app.state.pool.connection() as conn:
        data = await one(
            conn,
            f"""WITH settings AS ({SETTINGS}), visible AS (
                {POSTS} ORDER BY p.updated_at DESC,p.id DESC LIMIT %s OFFSET %s
            )
            SELECT (SELECT row_to_json(settings) FROM settings) AS settings,
                (SELECT count(*) FROM news_posts) AS total,
                COALESCE(json_agg(visible ORDER BY updated_at DESC,id DESC),'[]') AS items
            FROM visible""",
            (limit, (page - 1) * limit),
        )
        if getattr(request.app.state, "offline_channel", False):
            data["settings"].update(offline=True, bot_username=None)
        return data


@router.post("", status_code=201)
async def create_draft(data: NewDraft, request: Request, user: Identity):
    params = (data.request_id, user.admin_id, data.title, data.body)
    async with request.app.state.pool.connection() as conn:
        draft = await one(
            conn,
            """INSERT INTO news_posts(request_id,author_id,title,body)
            VALUES(%s,%s,%s,%s) ON CONFLICT(request_id) DO NOTHING RETURNING id""",
            params,
        )
        if not draft:
            draft = await one(
                conn,
                """SELECT id FROM news_posts WHERE
                request_id=%s AND author_id=%s AND title=%s AND body=%s FOR SHARE""",
                params,
            )
            if not draft:
                raise HTTPException(
                    409, "Номер операции уже использован для другого черновика"
                )
        return await post_view(conn, draft["id"])


@router.put("/{post_id}")
async def edit_draft(
    post_id: PostId, data: EditedDraft, request: Request, user: Identity
):
    async with request.app.state.pool.connection() as conn:
        await lock_editable(conn, post_id, data.version)
        await conn.execute(
            """UPDATE news_posts SET title=%s,body=%s,state='draft',
            version=version+1,updated_at=clock_timestamp(),channel_id=NULL,
            bot_id=NULL,publisher_id=NULL,error=NULL WHERE id=%s""",
            (data.title, data.body, post_id),
        )
        return await post_view(conn, post_id)


@router.post("/{post_id}/publish")
async def publish(post_id: PostId, data: Publication, request: Request, user: Identity):
    async with request.app.state.pool.connection() as conn:
        # Keep the reviewed destination stable until the draft enters the queue.
        settings = await one(
            conn,
            """SELECT version,channel_id,bot_id,connection
            FROM news_settings WHERE id=1 FOR SHARE""",
        )
        if not settings or settings["version"] != data.settings_version:
            raise HTTPException(409, "Настройки изменились. Проверьте канал заново.")
        if (
            settings["connection"] == "waiting_for_channel"
            or settings["channel_id"] is None
            or settings["bot_id"] is None
        ):
            raise HTTPException(409, "Подключите канал и обновите список.")
        await lock_editable(conn, post_id, data.version)
        await conn.execute(
            """UPDATE news_posts SET state='queued',channel_id=%s,bot_id=%s,
            publisher_id=%s,version=version+1,updated_at=clock_timestamp(),due=now(),
            error=NULL WHERE id=%s""",
            (settings["channel_id"], settings["bot_id"], user.admin_id, post_id),
        )
        return await post_view(conn, post_id)
