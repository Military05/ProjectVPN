from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, call
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
import pytest_asyncio

from payment_lab import EXTERNAL, TELEGRAM, PaymentLab
from shop_bot.application.job_names import JobName
from shop_bot.apps.api.main import create_app
from shop_bot.apps.bot.clients.backend_api import BackendApiClient
from shop_bot.apps.bot.handlers import TelegramBotController
from shop_bot.apps.bot.keyboards import home_active_ready_keyboard, home_inactive_keyboard, payment_ready_keyboard
from shop_bot.apps.bot.payment_views import history_view, order_view
from shop_bot.schemas.bot import BotOrderStatus

pytestmark = [pytest.mark.postgresql, pytest.mark.asyncio]


@pytest_asyncio.fixture
async def session(engine, test_clock, monkeypatch):
    lab = await PaymentLab(engine, test_clock, monkeypatch, payment_reconciliation_enabled=True,
                           bot_support_username="fixture_support").seed()
    app = create_app(lab.settings)
    app.state.container = SimpleNamespace(applications=lab.apps)
    client = BackendApiClient(lab.settings)
    await client.close()
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test",
        headers={"X-Internal-Api-Key": lab.settings.internal_api_key},
    ) as api:
        client._client = api
        yield lab, api, client


def actions(keyboard):
    return [b.callback_data or b.url for row in keyboard.inline_keyboard for b in row]


async def test_ten_rapid_presses_schedule_one_job_and_observe_real_result(session):
    lab, api, client = session
    async def press(i):
        return await client.check_order(telegram_id=TELEGRAM, order_id=lab.order, request_id=f"call-{i}")

    responses = await asyncio.gather(*(press(i) for i in range(10)))
    assert {r.state for r in responses} == {"checking"}
    assert lab.queue.enqueue.await_args_list == [call(JobName.RECONCILE_PAYMENTS, lab.order)]
    assert await lab.scalar("SELECT count(*) FROM payment_check_requests") == 1
    assert await lab.scalar("SELECT count(*) FROM payment_orders") == 1
    assert not lab.requests
    await asyncio.gather(lab.apps.reconcile_payments.execute(), lab.apps.reconcile_payments.execute(order_id=lab.order))
    assert len(lab.requests) == 1
    event_id = await lab.scalar("SELECT payment_event_id FROM payment_events")
    assert (await press(11)).state == "checking"
    await lab.process(event_id)
    status = await press(12)
    assert status.state == "paid" and status.issuance == "preparing"
    assert status.last_checked_at == lab.clock()
    assert await lab.scalar("SELECT count(*) FROM subscription_periods") == 1
    assert len(lab.requests) == 1
    message, markup = order_view(status)
    assert "Готовим доступ" in message and "ui2:v" in actions(markup)
    assert "ui2:t" not in actions(markup)
    assert "provider" not in status.model_dump_json() and EXTERNAL not in status.model_dump_json()


async def test_pending_order_rate_limit_idempotency_and_transient_errors(session):
    lab, api, client = session
    async def press(key):
        return await client.check_order(telegram_id=TELEGRAM, order_id=lab.order, request_id=key)

    lab.payment.update(paid=False, status="pending")
    await press("request-1")
    await lab.apps.reconcile_payments.execute()
    lab.queue.reset_mock()
    recent = await press("request-2")
    assert recent.state == "pending" and recent.last_checked_at == lab.clock()
    assert "Последняя проверка" in order_view(recent)[0]
    lab.clock.advance(seconds=31)
    assert (await press("request-1")).state == "pending"
    lab.queue.enqueue.assert_not_awaited()
    assert (await press("request-3")).state == "checking"
    lab.queue.enqueue.assert_awaited_once()

    async def fail(request):
        return httpx.Response(503, json={"private": "do not show"})

    lab.handler = fail
    await lab.apps.reconcile_payments.execute()
    failed = await press("request-4")
    assert failed.state == "unavailable"
    body, keys = order_view(failed)
    assert "do not show" not in body and f"№{lab.order}" in body
    url, = [urlsplit(action) for action in actions(keys) if action.startswith("https://t.me/")]
    assert url.path == "/fixture_support"
    assert parse_qs(url.query) == {"text": [f"Здравствуйте! Прошу проверить заказ №{lab.order}."]}
    path = f"/admin/payment-orders/{lab.order}"
    assert (await api.get(path)).status_code == 401
    headers = {"X-Admin-Token": lab.settings.admin_api_token}
    before = len(lab.requests)
    response = await api.get(path, headers=headers)
    assert response.status_code == 200 and response.json()["state"] == failed.state
    assert (await api.get(path + "9", headers=headers)).status_code == 404
    assert not set(response.json()) & {"metadata", "telegram_id", "user_id", "payment_url", "provider_payment_id"}
    assert len(lab.requests) == before
    assert await lab.scalar("SELECT status FROM payment_orders") == "pending"


async def test_order_and_history_require_owner_and_internal_backend(session):
    lab, api, client = session
    async with lab.uow() as uow:
        user = await uow.users.create_user("other")
        await uow.users.claim_telegram_id_contact(user, TELEGRAM + 1)
    url = f"/bot/orders/{lab.order}/check"
    wrong = {"telegram_id": TELEGRAM + 1, "request_id": "wrong"}
    assert (await api.post(url, json=wrong, headers={"X-Internal-Api-Key": ""})).status_code == 401
    assert (await api.post(url, json={"telegram_id": TELEGRAM})).status_code == 422
    assert (await api.post(url, json=wrong)).status_code == 404
    assert (await api.post(url, json={**wrong, "telegram_id": TELEGRAM + 2})).status_code == 404
    assert (await client.order_history(telegram_id=TELEGRAM + 1)).orders == []
    lab.queue.enqueue.assert_not_awaited()
    for i in range(6):
        async with lab.uow() as uow:
            await uow.payments.create_order(
                user_id=lab.user, tariff_id=lab.tariff, provider="yookassa", status="cancelled",
                amount_minor=1000, currency="RUB", requested_period_days=30, idempotency_key=str(i), metadata={},
            )
    first = await client.order_history(telegram_id=TELEGRAM)
    rest = await client.order_history(telegram_id=TELEGRAM, before=first.next_before)
    assert (len(first.orders), len(rest.orders), rest.next_before) == (5, 2, None)
    all_ids = [item.payment_order_id for item in first.orders + rest.orders]
    assert all_ids == sorted(set(all_ids), reverse=True) and all_ids[-1] == lab.order
    assert f"ui2:check:{lab.order}" in actions(history_view(rest)[1])
    assert "ui2:t" in actions(order_view(first.orders[0])[1])
    assert not lab.requests


async def test_controller_uses_callback_owner_and_never_opens_new_order(session):
    lab, api, client = session
    controller = TelegramBotController(
        backend=client, deduplicator=AsyncMock(), provider="yookassa", dedup_ttl_seconds=60, presenter=AsyncMock(),
    )
    controller.build_router()
    callback = SimpleNamespace(from_user=SimpleNamespace(id=TELEGRAM), answer=AsyncMock(),
                               data="ui2:orders", message=None, id="history")
    await controller.payment_callback(callback)
    callback.answer.assert_awaited_once()
    _, text, = controller._presenter.replace_message.await_args.args
    assert "История заказов" in text
    callback.data, callback.id = f"ui2:check:{lab.order}", "press-1"
    await controller.payment_callback(callback)
    assert "Проверяем оплату" in controller._presenter.replace_message.await_args.args[1]
    callback.id, callback.from_user.id = "press-2", TELEGRAM + 1
    await controller.payment_callback(callback)
    assert controller._presenter.replace_message.await_args.args[1] == "Заказ не найден."
    callback.data, callback.id = "ui2:check:-1", "press-3"
    await controller.payment_callback(callback)
    assert await lab.scalar("SELECT count(*) FROM payment_orders") == 1
    lab.queue.enqueue.assert_awaited_once()
    assert "ui2:orders" in actions(home_active_ready_keyboard()) and "ui2:orders" in actions(home_inactive_keyboard())
    assert f"ui2:check:{lab.order}" in actions(payment_ready_keyboard("https://test.invalid", 1000, "RUB", lab.order))


async def test_refund_dispute_scheduled_and_expired_states_are_distinct(session):
    lab, _, client = session
    await lab.pay()
    first, second = (await lab.gateway.list_refunds(provider_payment_id=EXTERNAL)).refunds
    await lab.apply(first)
    partial = (await client.order_history(telegram_id=TELEGRAM)).orders[0]
    assert partial.refunded_minor == 400 and partial.state == "paid"
    assert "Возвращено 4 RUB" in order_view(partial)[0]
    await lab.apply(second)
    refunded = (await client.order_history(telegram_id=TELEGRAM)).orders[0]
    assert refunded.state == "refunded"
    assert "Деньги возвращены" in order_view(refunded)[0]
    async with lab.uow() as uow:
        await uow.finance.report(key="conflict", kind="event_conflict", provider="yookassa",
                                 now=lab.clock(), details={}, order_id=lab.order)
    disputed = (await client.order_history(telegram_id=TELEGRAM)).orders[0]
    assert disputed.state == "disputed" and "fixture_support" in order_view(disputed)[0]
    for stage, message in [("scheduled", "начнётся"), ("ended", "завершён"), ("ready", "Доступ выдан")]:
        order = BotOrderStatus(**{**partial.model_dump(), "issuance": stage})
        assert message in order_view(order)[0]


async def test_account_pages_are_bounded_by_owner_even_for_equal_timestamps(session):
    from shop_bot.apps.bot.account_views import subscription_view
    from shop_bot.schemas.bot import BotDashboardResponse

    lab, _, client = session
    await lab.pay()
    dashboard = BotDashboardResponse.model_validate(await lab.queries.bot.get_dashboard(telegram_id=TELEGRAM))
    assert dashboard.account.remaining_seconds == 30 * 86400
    assert "данные обновляются" in subscription_view(dashboard)[0]
    async with lab.uow() as uow:
        await uow.connection.exec_driver_sql("""
            INSERT INTO payment_orders(user_id, tariff_id, provider, status, amount_minor, currency,
                                       requested_period_days, idempotency_key, created_at)
            SELECT 1,1,'dummy','cancelled',9900,'RUB',30,'tied-'||i,now() - (i%2)*interval '2 days'
            FROM generate_series(1,119) i
        """)
        await uow.connection.exec_driver_sql("""
            INSERT INTO subscription_periods(subscription_id, starts_at, expires_at, is_paid)
            SELECT 1,now() + interval '1 day',now() + interval '2 days',false FROM generate_series(1,119)
        """)
        other = await uow.users.create_user("other-account")
        await uow.users.claim_telegram_id_contact(other, TELEGRAM + 1)
    for is_order in (True, False):
        seen, cursor = [], None
        for _ in range(25):
            if is_order:
                page = await client.order_history(telegram_id=TELEGRAM, before=cursor)
                seen.extend(item.payment_order_id for item in page.orders)
                cursor = page.next_before
            else:
                page = await lab.queries.bot.periods(telegram_id=TELEGRAM, before=cursor)
                seen.extend(item["subscription_period_id"] for item in page["periods"])
                cursor = page["next_before"]
            if not cursor:
                break
        assert len(seen) == len(set(seen)) == 120
        if is_order:
            assert not (await client.order_history(telegram_id=TELEGRAM + 1, before=seen[0])).orders
        else:
            assert not (await lab.queries.bot.periods(telegram_id=TELEGRAM + 1, before=seen[0]))["periods"]
