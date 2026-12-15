import json

import pytest

from application import Event, save_profile
from shop_views import CHATGPT_GREETING
from storage import database, row
from telegram_input import handle
from test_bot import bot_test_database, cfg, event, prepare_checkout, value


async def last_view(db):
    return await row(
        db,
        """SELECT destination,payload,keyboard,prompt_service
        FROM outbox ORDER BY id DESC LIMIT 1""",
    )


async def assert_navigation_only(db, expected_menus):
    assert await value(db, "SELECT count(*) FROM outbox") == expected_menus
    for table in ("orders", "bills", "tickets", "messages"):
        assert await value(db, f"SELECT count(*) FROM {table}") == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("service", ["claude", "chatgpt", "vpn"])
async def test_start_payload_matches_section_button(service, full_catalog):
    async with bot_test_database() as dsn, database(dsn) as store:
        db = store.db
        start = event(1, text=f"/start {service}")
        await handle(store, cfg, start)
        await handle(store, cfg, start)
        assert await row(db, "SELECT service,mode FROM selection WHERE user_id=1") == {
            "service": service,
            "mode": "menu",
        }
        linked = await last_view(db)
        assert linked["destination"] == 1
        assert linked["prompt_service"] == service
        await handle(store, cfg, event(2, action=f"menu:{service}"))
        assert await last_view(db) == linked
        await assert_navigation_only(db, 2)


@pytest.mark.asyncio
@pytest.mark.parametrize("service", ["claude", "chatgpt", "vpn"])
async def test_help_link_opens_support_and_routes_next_message(service):
    async with bot_test_database() as dsn, database(dsn) as store:
        db = store.db
        await handle(store, cfg, event(1, text=f"/start help_{service}"))
        assert await row(db, "SELECT service,mode FROM selection WHERE user_id=1") == {
            "service": service,
            "mode": "support",
        }
        linked = await last_view(db)
        assert linked["prompt_service"] == service
        await assert_navigation_only(db, 1)

        await handle(store, cfg, event(2, text="Мой вопрос"))
        assert await value(db, "SELECT service FROM tickets WHERE client=1") == service
        assert await value(db, "SELECT body FROM messages") == "Мой вопрос"
        assert (
            await value(db, "SELECT topic FROM outbox WHERE destination=%s", cfg.group)
            == cfg.topics[service]
        )
        await handle(store, cfg, event(3, action=f"support:{service}"))
        active = await last_view(db)
        await handle(store, cfg, event(4, text=f"/start help_{service}"))
        assert await last_view(db) == active
        await handle(store, cfg, event(5, text="Уточнение"))
        assert await value(db, "SELECT count(*) FROM tickets") == 1
        assert await value(db, "SELECT count(*) FROM messages") == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("service", ["claude", "chatgpt", "vpn"])
async def test_buy_link_requires_explicit_confirmation(service, full_catalog):
    async with bot_test_database() as dsn, database(dsn) as store:
        db = store.db
        start = event(1, text=f"/start buy_{service}")
        await handle(store, cfg, start)
        await handle(store, cfg, start)
        card = await last_view(db)
        assert card["destination"] == 1
        assert card["prompt_service"] == service
        if service == "chatgpt":
            assert card["payload"] == CHATGPT_GREETING
        else:
            assert cfg.names[service] in card["payload"]
        actions = [key for _, key in json.loads(card["keyboard"])]
        assert any(key.startswith("plan:") for key in actions)
        assert not any(key.startswith(("checkout:", "order:")) for key in actions)
        assert f"support:{service}" in actions
        await assert_navigation_only(db, 1)
        # Old purchase buttons are also routed through today's catalog.
        await handle(store, cfg, event(2, action=f"order:{service}"))
        assert await last_view(db) == card
        await assert_navigation_only(db, 2)
        checkout = await prepare_checkout(store, service, 3)
        await assert_navigation_only(db, 5)
        await handle(store, cfg, event(6, **checkout))
        assert await row(db, "SELECT client,service,state FROM orders") == {
            "client": 1,
            "service": service,
            "state": "requested",
        }
        assert await row(db, "SELECT service,paid_on FROM current_bills") == {
            "service": service,
            "paid_on": None,
        }


@pytest.mark.asyncio
async def test_save_profile_upserts_without_starting_dialogue():
    async with (
        bot_test_database() as dsn,
        database(dsn) as store,
        store.transaction() as db,
    ):
        await save_profile(db, Event(1, 1, "Анна", 1, True, username="anna"))
        await save_profile(db, Event(2, 1, "Аня", 1, True, language_code="ru"))
        assert await row(
            db, "SELECT first_name,username,language_code FROM users WHERE id=1"
        ) == {"first_name": "Аня", "username": None, "language_code": "ru"}
        await assert_navigation_only(db, 0)


@pytest.mark.asyncio
async def test_unknown_payloads_reset_selection_and_open_home():
    async with bot_test_database() as dsn, database(dsn) as store:
        db = store.db
        await handle(store, cfg, event(1, text="/start"))
        home = await last_view(db)
        payloads = [
            "order:vpn",
            "close:1",
            "support:claude",
            "help_",
            "help_unknown",
            "buy_vpn_extra",
            "buy_chatgpt other",
            "order_vpn",
            "vpn other",
            "",
            "unknown",
        ]
        for i, payload in enumerate(payloads, start=1):
            await handle(store, cfg, event(i * 2, action="menu:chatgpt"))
            await handle(store, cfg, event(i * 2 + 1, text=f"/start {payload}"))
            assert await last_view(db) == home
            assert await row(db, "SELECT * FROM selection WHERE user_id=1") is None
        await assert_navigation_only(db, 1 + 2 * len(payloads))


@pytest.mark.asyncio
@pytest.mark.parametrize("service", ["claude", "vpn"])
async def test_shipped_preview_is_inert_and_clears_previous_selection(service):
    """The deployed storefront must neither sell nor route support from a preview."""
    async with bot_test_database() as dsn, database(dsn) as store:
        db = store.db
        await handle(store, cfg, event(1, text="/start help_chatgpt"))
        assert await value(db, "SELECT mode FROM selection") == "support"
        expected = None
        for i, request in enumerate(
            [
                {"text": f"/start {service}"},
                {"text": f"/start buy_{service}"},
                {"action": f"menu:{service}"},
                {"action": f"order:{service}"},
            ],
            start=2,
        ):
            update = event(i, **request)
            await handle(store, cfg, update)
            await handle(store, cfg, update)
            current = await last_view(db)
            assert current["destination"] == 1
            assert current["prompt_service"] is None
            assert not await value(db, "SELECT count(*) FROM selection")
            assert [key for _, key in json.loads(current["keyboard"])] == [
                f"noop:{service}",
                f"noop:{service}",
                "cart",
                "home",
            ]
            if expected is not None:
                assert current == expected
            expected = current
            await assert_navigation_only(db, i)
        assert await handle(store, cfg, event(6, action=f"noop:{service}")) is None
        assert not await value(db, "SELECT count(*) FROM cart_items")
        await assert_navigation_only(db, 5)
