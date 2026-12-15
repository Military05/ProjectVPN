"""Access checks use a synthetic Telegram client with no outbound methods."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, call

import pytest
from aiogram.exceptions import (
    TelegramBadRequest,
    TelegramForbiddenError,
    TelegramNetworkError,
    TelegramRetryAfter,
    TelegramUnauthorizedError,
)
from aiogram.methods import GetMe

from channel_access import (
    Channel,
    ChannelError,
    ChannelRateLimit,
    inspect_channel,
    normalize_channel,
    pending_channel,
)
from setup_bot import EXPECTED

STAFF = -1001234567890
PUBLIC = -1001234567891
DISCUSSION = -1001234567892


@pytest.fixture
def api():
    me = SimpleNamespace(id=12, username=EXPECTED, is_bot=True)
    public = SimpleNamespace(
        id=PUBLIC,
        type="channel",
        title="Новости",
        username="Demo_news",
        linked_chat_id=DISCUSSION,
    )
    group = SimpleNamespace(id=DISCUSSION, type="supergroup", title="Чат")
    author = SimpleNamespace(status="administrator", can_post_messages=True, user=me)
    bot = SimpleNamespace(
        id=me.id,
        get_me=AsyncMock(return_value=me),
        get_chat=AsyncMock(side_effect=[public, group]),
        get_chat_member=AsyncMock(side_effect=[author]),
    )
    return SimpleNamespace(bot=bot, public=public, group=group, author=author, me=me)


@pytest.mark.parametrize(
    "target", [PUBLIC, str(PUBLIC), "@Demo_news", " https://t.me/Demo_news/ "]
)
@pytest.mark.asyncio
async def test_public_and_private_channels(api, target):
    info = await inspect_channel(api.bot, target, STAFF)
    assert info == Channel(
        12, EXPECTED, PUBLIC, "Новости", "Demo_news", DISCUSSION, "Чат", True, None
    )
    assert api.bot.get_chat.await_args_list == [
        call(chat_id=normalize_channel(target)),
        call(chat_id=DISCUSSION),
    ]
    api.bot.get_chat_member.assert_awaited_once_with(chat_id=PUBLIC, user_id=12)


@pytest.mark.parametrize(
    ("reactions", "enabled"), [(None, True), ([], False), (["👍"], True)]
)
@pytest.mark.asyncio
async def test_native_reactions(api, reactions, enabled):
    api.public.available_reactions = reactions
    info = await inspect_channel(api.bot, PUBLIC, STAFF)
    assert info.reactions_enabled is enabled
    assert info.discussion_id == DISCUSSION and info.issue is None


@pytest.mark.asyncio
async def test_pending_binding_only_resolves_the_target(api):
    info = await pending_channel(api.bot, "@Demo_news", STAFF)
    assert info.channel_id == PUBLIC and info.issue
    assert info.discussion_id is None
    api.bot.get_chat.assert_awaited_once_with(chat_id="@Demo_news")
    api.bot.get_chat_member.assert_not_awaited()


@pytest.mark.parametrize(
    "target",
    [
        True,
        0,
        1,
        -(2**52),
        "-0",
        "+88",
        "-00123",
        "Demo_news",
        "https://t.me/+InviteCode",
        "https://t.me/Demo_news/14",
        "https://t.me/Demo_news?start=1",
        "https://t.me.evil.org/name",
    ],
)
def test_normalization_rejects_non_channel_targets(target):
    with pytest.raises(ChannelError):
        normalize_channel(target)


@pytest.mark.parametrize("source", ["input", "public", "linked", "discussion"])
@pytest.mark.asyncio
async def test_reject_staff_chat_even_from_alias(api, source):
    if source == "public":
        api.public.id = STAFF
    if source == "linked":
        api.public.linked_chat_id = STAFF
    if source == "discussion":
        api.group.id = STAFF
    with pytest.raises(ChannelError, match="сотрудников"):
        await inspect_channel(
            api.bot, STAFF if source == "input" else "@Demo_news", STAFF
        )


@pytest.mark.parametrize(
    ("field", "value"),
    [("is_bot", False), ("id", 123), ("username", "other_bot"), ("username", None)],
)
@pytest.mark.asyncio
async def test_identity_before_lookup(api, field, value):
    setattr(api.me, field, value)
    with pytest.raises(ChannelError, match="бота"):
        await inspect_channel(api.bot, PUBLIC, STAFF)
    api.bot.get_chat.assert_not_awaited()


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("type", "supergroup"),
        ("can_post_messages", False),
        ("status", "member"),
        ("user", SimpleNamespace(id=987)),
    ],
)
@pytest.mark.asyncio
async def test_reject_missing_post_authority(api, field, value):
    setattr(api.public if field == "type" else api.author, field, value)
    with pytest.raises(ChannelError):
        await inspect_channel(api.bot, PUBLIC, STAFF)
    assert api.bot.get_chat.await_count == 1


@pytest.mark.asyncio
async def test_channel_without_linked_group(api):
    api.public.linked_chat_id = None
    api.public.username = None
    info = await inspect_channel(api.bot, PUBLIC, STAFF)
    assert info.discussion_id is None and info.channel_username is None
    assert info.reactions_enabled and info.issue
    assert api.bot.get_chat.await_count == 1
    api.bot.get_chat_member.assert_awaited_once_with(chat_id=PUBLIC, user_id=12)


@pytest.mark.parametrize("linked", [STAFF, PUBLIC, 4, 0, -(2**52)])
@pytest.mark.parametrize("resolve", [inspect_channel, pending_channel])
@pytest.mark.asyncio
async def test_reject_invalid_group_before_any_group_request(api, linked, resolve):
    api.public.linked_chat_id = linked
    with pytest.raises(ChannelError):
        await resolve(api.bot, PUBLIC, STAFF)
    api.bot.get_chat.assert_awaited_once_with(chat_id=PUBLIC)
    api.bot.get_chat_member.assert_not_awaited()


@pytest.mark.parametrize(("field", "value"), [("type", "channel"), ("id", -77)])
@pytest.mark.asyncio
async def test_skip_unverified_discussion_title(api, field, value):
    setattr(api.group, field, value)
    info = await inspect_channel(api.bot, PUBLIC, STAFF)
    assert info.discussion_id == DISCUSSION and info.discussion_title is None
    assert info.issue is None


@pytest.mark.asyncio
async def test_request_limit_preserved_for_channel_access(api):
    api.bot.get_chat_member.side_effect = TelegramRetryAfter(
        method=GetMe(), message="private data", retry_after=12
    )
    with pytest.raises(ChannelRateLimit) as failure:
        await inspect_channel(api.bot, PUBLIC, STAFF)
    assert failure.value.retry_after == 12
    assert "private data" not in str(failure.value)


@pytest.mark.parametrize(
    ("exception", "description"),
    [
        (TelegramForbiddenError, "недоступ"),
        (TelegramNetworkError, "временно"),
        (TelegramUnauthorizedError, "токен"),
    ],
)
@pytest.mark.asyncio
async def test_error_redaction(api, exception, description):
    api.bot.get_chat.side_effect = exception(method=GetMe(), message="private data")
    with pytest.raises(ChannelError, match=description) as failure:
        await inspect_channel(api.bot, PUBLIC, STAFF)
    assert "private data" not in str(failure.value)


@pytest.mark.parametrize(
    "exception",
    [TelegramBadRequest, TelegramForbiddenError, TelegramNetworkError],
)
@pytest.mark.asyncio
async def test_discussion_access_does_not_change_publication_rights(api, exception):
    api.bot.get_chat.side_effect = [
        api.public,
        exception(method=GetMe(), message="private data"),
    ]
    info = await inspect_channel(api.bot, PUBLIC, STAFF)
    assert info.channel_id == PUBLIC and info.discussion_id == DISCUSSION
    assert info.discussion_title is None and info.issue is None
    api.bot.get_chat_member.assert_awaited_once_with(chat_id=PUBLIC, user_id=12)
