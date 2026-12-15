"""Operator binding tests. No Telegram requests and no project credentials."""

import os
from dataclasses import asdict, replace
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import psycopg
import pytest
import pytest_asyncio
from psycopg import sql
from psycopg.rows import dict_row

from channel_access import Channel, ChannelError
from setup_bot import EXPECTED
from setup_channel import bind_channel, setup

pytestmark = pytest.mark.asyncio
STAFF = -1001
CHANNEL = Channel(55, EXPECTED, -1002, "Новости", "channel", -1003, "Обсуждение", True)


@pytest_asyncio.fixture
async def db():
    url = os.getenv("TEST_DATABASE_URL")
    if not url:
        pytest.skip("Set TEST_DATABASE_URL to use a disposable PostgreSQL schema")
    schema = sql.Identifier("binding_" + uuid4().hex)
    async with await psycopg.AsyncConnection.connect(url, autocommit=True) as conn:
        await conn.execute(sql.SQL("CREATE SCHEMA {}").format(schema))
        try:
            await conn.execute(sql.SQL("SET search_path TO {}").format(schema))
            for path in sorted(Path(__file__).with_name("migrations").glob("*.sql")):
                await conn.execute(path.read_text(encoding="utf-8"))
            await conn.execute("INSERT INTO installation VALUES(1,55,-1001)")
            yield conn
        finally:
            await conn.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(schema))


async def settings(db):
    async with db.cursor(row_factory=dict_row) as cur:
        await cur.execute("""SELECT version,connection,bot_id,bot_username,channel_id,
            channel_title,channel_username,discussion_id,discussion_title,
            reactions_enabled,issue FROM news_settings WHERE id=1""")
        return await cur.fetchone()


async def test_refresh_and_private_group(db):
    version = (await settings(db))["version"]
    await bind_channel(db, CHANNEL, STAFF)
    assert await settings(db) == dict(
        asdict(CHANNEL), connection="manual", version=version + 1
    )
    changed = replace(
        CHANNEL, channel_username=None, discussion_title=None, reactions_enabled=False
    )
    await bind_channel(db, changed, STAFF)
    assert await settings(db) == dict(
        asdict(changed), connection="manual", version=version + 2
    )


@pytest.mark.parametrize(
    ("automatic", "connection"),
    [(True, "waiting_for_channel"), (False, "waiting_for_group")],
)
async def test_permissions_and_linked_group_are_independent(db, automatic, connection):
    await bind_channel(db, CHANNEL, STAFF)
    version = (await settings(db))["version"]
    target = replace(
        CHANNEL,
        channel_id=-2002,
        discussion_id=None,
        discussion_title=None,
        reactions_enabled=None,
        issue="Ожидание",
    )
    await bind_channel(db, target, STAFF, automatic=automatic)
    assert await settings(db) == dict(
        asdict(target), connection=connection, version=version + 1
    )


@pytest.mark.parametrize("state", ["queued", "sending"])
async def test_active_post_blocks_rebinding(db, state):
    await bind_channel(db, CHANNEL, STAFF)
    before = await settings(db)
    await db.execute(
        "INSERT INTO admins(username,password_hash) VALUES ('operator','unused')"
    )
    await db.execute(
        """INSERT INTO news_posts(request_id,author_id,title,body,state,publisher_id,channel_id,bot_id)
        VALUES (%s,1,'Тема','Текст',%s,1,-1002,55)""",
        (uuid4(), state),
    )
    with pytest.raises(ChannelError, match="очереди"):
        await bind_channel(db, replace(CHANNEL, channel_id=-2002), STAFF)
    assert await settings(db) == before


async def test_missing_settings(db):
    await db.execute("DELETE FROM news_settings")
    with pytest.raises(ChannelError, match="миграции"):
        await bind_channel(db, CHANNEL, STAFF)


async def test_wrong_installation(db):
    before = await settings(db)
    for target, staff in [(replace(CHANNEL, bot_id=111), STAFF), (CHANNEL, -99)]:
        with pytest.raises(ChannelError, match="привязкой"):
            await bind_channel(db, target, staff)
    await db.execute("DELETE FROM installation")
    with pytest.raises(ChannelError, match="запустите"):
        await bind_channel(db, CHANNEL, STAFF)
    assert await settings(db) == before


@pytest.mark.parametrize(
    "target",
    [
        replace(CHANNEL, channel_id=STAFF),
        replace(CHANNEL, discussion_id=STAFF),
        replace(CHANNEL, discussion_id=CHANNEL.channel_id),
        replace(CHANNEL, bot_username="other_bot"),
        replace(CHANNEL, discussion_id=None),
    ],
)
async def test_invalid_identity_and_collisions(target):
    with pytest.raises(ChannelError):
        await bind_channel(None, target, STAFF)


@pytest.mark.parametrize("confirm", [False, True])
async def test_cli_explicit_confirmation(confirm, monkeypatch, capsys):
    monkeypatch.setenv("MIGRATION_DATABASE_URL", "synthetic")
    fake_env = {"BOT_TOKEN": "synthetic", "STAFF_GROUP_ID": str(STAFF)}
    session = MagicMock()
    session.__aenter__.return_value = AsyncMock()
    prompts = iter(["@channel", "да" if confirm else "нет"])
    with (
        patch("setup_channel.dotenv_values", return_value=fake_env) as load,
        patch("setup_channel.sys.stdin.isatty", return_value=True),
        patch("setup_channel.sys.stdout.isatty", return_value=True),
        patch("builtins.input", side_effect=prompts),
        patch("setup_channel.Bot"),
        patch("setup_channel.inspect_channel", new=AsyncMock(return_value=CHANNEL)),
        patch(
            "setup_channel.psycopg.AsyncConnection.connect",
            new=AsyncMock(return_value=session),
        ) as connect,
        patch("setup_channel.bind_channel", new=AsyncMock()) as bind,
    ):
        await setup(None)
        assert not load.call_args.kwargs["interpolate"]
        assert connect.await_count == bind.await_count == int(confirm)
    output = capsys.readouterr().out
    assert "synthetic" not in output
    assert "Реакции включены." in output
