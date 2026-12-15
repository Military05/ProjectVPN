"""Public delivery with real PostgreSQL and a synthetic Telegram boundary."""

import asyncio
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
import pytest_asyncio
from aiogram.exceptions import TelegramForbiddenError, TelegramRetryAfter
from aiogram.methods import SendMessage

import broadcast
from application import bind_installation
from channel_access import Channel, ChannelError
from setup_bot import EXPECTED
from setup_channel import bind_channel
from storage import database, row
from test_bot import bot_test_database, cfg, value

pytestmark = pytest.mark.asyncio
CHANNEL = Channel(55, EXPECTED, -10098765, "Новости", "channel", -10012345, "Чат", True)
METHOD = SendMessage(chat_id=CHANNEL.channel_id, text="text")


@pytest_asyncio.fixture
async def site(monkeypatch):
    async with bot_test_database() as dsn, database(dsn) as store:
        db = store.db
        await bind_installation(store, cfg, CHANNEL.bot_id)
        await bind_channel(db, CHANNEL, cfg.group)
        await db.execute(
            "INSERT INTO admins(username,password_hash) VALUES ('operator','unused')"
        )
        inspect = AsyncMock(return_value=CHANNEL)
        monkeypatch.setattr(broadcast, "inspect_channel", inspect)
        result = SimpleNamespace(
            message_id=7, chat=SimpleNamespace(id=CHANNEL.channel_id)
        )
        bot = SimpleNamespace(
            id=CHANNEL.bot_id, send_message=AsyncMock(return_value=result)
        )
        yield SimpleNamespace(store=store, db=db, bot=bot, inspect=inspect)


async def approve(db, channel_id=CHANNEL.channel_id):
    await db.execute(
        """INSERT INTO news_posts(request_id,author_id,title,body,state,publisher_id,channel_id,bot_id)
        VALUES(%s,1,'<тест>','A & B','queued',1,%s,%s)""",
        (uuid4(), channel_id, CHANNEL.bot_id),
    )


async def pump(site):
    await broadcast.deliver_next(site.store, site.bot, cfg)


@pytest.mark.parametrize("private", [False, True])
async def test_single_publication(site, private):
    await approve(site.db)
    if private:
        site.inspect.return_value = replace(CHANNEL, channel_username=None)
    await asyncio.gather(pump(site), pump(site))
    site.bot.send_message.assert_awaited_once()
    options = site.bot.send_message.await_args.kwargs
    assert "reply_markup" not in options
    assert (
        options["parse_mode"] == "HTML" and options["link_preview_options"].is_disabled
    )
    assert options["chat_id"] == CHANNEL.channel_id
    assert options["text"] == "<b>&lt;тест&gt;</b>\n\nA &amp; B"
    post = await row(site.db, "SELECT * FROM news_posts")
    assert (
        post["state"] == "published" and post["published_at"] and post["sent_id"] == 7
    )
    link = "c/98765" if private else "channel"
    assert post["link"] == f"https://t.me/{link}/7"
    assert await value(site.db, "SELECT count(*) FROM outbox") == 0


@pytest.mark.parametrize(
    "failure,state",
    [
        (TimeoutError("secret"), "uncertain"),
        (TelegramForbiddenError(method=METHOD, message="secret"), "failed"),
        (TelegramRetryAfter(method=METHOD, message="secret", retry_after=60), "queued"),
    ],
)
async def test_delivery_result(site, failure, state):
    await approve(site.db)
    site.bot.send_message.side_effect = failure
    await pump(site)
    await pump(site)
    site.bot.send_message.assert_awaited_once()
    post = await row(site.db, "SELECT state,error,due>now() AS delayed FROM news_posts")
    assert post["state"] == state and "secret" not in str(post["error"])
    if state == "queued":
        assert post["delayed"]


@pytest.mark.parametrize("case", ["changed", "staff", "denied", "crash"])
async def test_fail_closed(site, case):
    await approve(site.db, cfg.group if case == "staff" else CHANNEL.channel_id)
    if case == "changed":
        await site.db.execute("UPDATE news_settings SET channel_id=-100998")
    elif case == "staff":
        await site.db.execute("UPDATE news_settings SET channel_id=%s", (cfg.group,))
    elif case == "denied":
        site.inspect.side_effect = ChannelError("Нет доступа")
    else:
        await broadcast.take_post(site.db)
        await broadcast.recover(site.store)
    await pump(site)
    site.bot.send_message.assert_not_awaited()
    assert await value(site.db, "SELECT state FROM news_posts") == (
        "uncertain" if case == "crash" else "failed"
    )


async def test_live_metadata_follows_link_unlink_and_renames(site):
    async def refresh():
        await broadcast.check_pending(site.store, site.bot, cfg)
        return await row(site.db, "SELECT * FROM news_settings")

    previous = await refresh()
    assert await refresh() == previous
    site.inspect.return_value = replace(
        CHANNEL,
        discussion_id=None,
        discussion_title=None,
        channel_title="Family",
        channel_username="New_name",
        reactions_enabled=False,
    )
    unlinked = await refresh()
    assert unlinked["version"] == previous["version"] + 1
    assert unlinked["connection"] == "waiting_for_group"
    assert (
        unlinked["channel_username"] == "New_name"
        and unlinked["channel_title"] == "Family"
    )
    assert unlinked["discussion_id"] is None and not unlinked["reactions_enabled"]
    await approve(site.db)
    await pump(site)
    site.bot.send_message.assert_awaited_once()
    assert (
        await value(site.db, "SELECT link FROM news_posts") == "https://t.me/New_name/7"
    )
    site.inspect.return_value = CHANNEL
    linked = await refresh()
    assert (
        linked["connection"] == "manual"
        and linked["discussion_id"] == CHANNEL.discussion_id
    )
    assert linked["reactions_enabled"] is True
    assert all(
        call.args[1] == CHANNEL.channel_id for call in site.inspect.await_args_list
    )


async def test_lost_rights_hide_stale_link_and_recover(site):
    site.inspect.side_effect = ChannelError("Нет доступа")
    await broadcast.check_pending(site.store, site.bot, cfg)
    info = await row(
        site.db, "SELECT connection,channel_username,issue FROM news_settings"
    )
    assert info == {
        "connection": "waiting_for_channel",
        "channel_username": None,
        "issue": "Нет доступа",
    }
    site.inspect.side_effect = None
    await broadcast.check_pending(site.store, site.bot, cfg)
    assert await value(site.db, "SELECT connection FROM news_settings") == "manual"


async def test_late_check_does_not_replace_new_binding(site):
    async def delayed(*_):
        await bind_channel(
            site.db,
            replace(CHANNEL, channel_id=-400, channel_username="other"),
            cfg.group,
        )
        return replace(CHANNEL, channel_username="stale")

    site.inspect.side_effect = delayed
    await broadcast.check_pending(site.store, site.bot, cfg)
    assert await value(site.db, "SELECT channel_username FROM news_settings") == "other"


async def test_approved_body_and_uncertain_state_are_immutable(site):
    from psycopg.errors import CheckViolation

    await approve(site.db)
    with pytest.raises(CheckViolation):
        await site.db.execute("UPDATE news_posts SET body='другой текст'")
    await broadcast.take_post(site.db)
    await broadcast.recover(site.store)
    with pytest.raises(CheckViolation):
        await site.db.execute("UPDATE news_posts SET state='queued'")
