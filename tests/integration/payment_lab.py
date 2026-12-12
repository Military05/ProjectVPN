"""Isolated payment scenarios. Every provider request is served in memory."""
from __future__ import annotations

import json
from functools import partial
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
from sqlalchemy import text

from shop_bot.application.use_cases.record_payment import record_payment
from shop_bot.bootstrap import container as bootstrap
from shop_bot.core.config import Settings
from shop_bot.infrastructure.panel.adapter import StubPanelAdapter
from shop_bot.infrastructure.payments import yookassa
from shop_bot.infrastructure.persistence.sqlalchemy.uow import SqlAlchemyUnitOfWork

FIXTURES = Path(__file__).parents[1] / "fixtures/payments/yookassa"
EXTERNAL = "test-payment-1000"
TELEGRAM = 12345


class PaymentLab:
    def __init__(self, engine, clock, monkeypatch, **options):
        self.engine, self.clock = engine, clock
        self.settings = Settings(_env_file=None, yookassa_shop_id="test", yookassa_secret_key="fixture", **options)
        self.gateway = yookassa.YooKassaAdapter(self.settings)
        self.queue = AsyncMock()
        self.requests = []
        self.payment = json.loads((FIXTURES / "authoritative_succeeded.json").read_text())
        self.payment.update(id=EXTERNAL, amount={"value": "10.00", "currency": "RUB"}, description="omit me")
        self.refunds = json.loads((FIXTURES / "refunds.json").read_text())
        self.handler = self.serve

        async def route(request):
            self.requests.append(request)
            return await self.handler(request)

        factory = partial(httpx.AsyncClient, transport=httpx.MockTransport(route), trust_env=False)
        monkeypatch.setattr(yookassa, "httpx", SimpleNamespace(
            AsyncClient=factory, HTTPError=httpx.HTTPError, HTTPStatusError=httpx.HTTPStatusError,
        ))
        monkeypatch.setattr(bootstrap, "utcnow", clock)
        self.registry = SimpleNamespace(get=lambda provider: self.gateway)
        self.apps, self.queries = bootstrap._build_application_services(
            settings=self.settings, engine=engine, payment_registry=self.registry,
            job_queue=self.queue, panel_adapter=StubPanelAdapter(),
        )

    async def serve(self, request):
        assert request.method == "GET"
        if request.url.path == "/v3/refunds":
            return httpx.Response(200, json=self.refunds)
        assert request.url.path == "/v3/payments/" + self.payment["id"]
        return httpx.Response(200, json=self.payment)

    def uow(self):
        return SqlAlchemyUnitOfWork(self.engine)

    async def seed(self, *, linked=True):
        async with self.uow() as uow:
            self.user = await uow.users.create_user("test")
            assert await uow.users.claim_telegram_id_contact(self.user, TELEGRAM)
            tariff = await uow.admin.create_tariff("month", 1000, "RUB", 30, None)
            self.tariff = tariff["tariff_id"]
            order = await uow.payments.create_order(
                user_id=self.user, tariff_id=self.tariff, provider="yookassa", status="pending",
                amount_minor=1000, currency="RUB", requested_period_days=30, idempotency_key=uuid4().hex, metadata={},
            )
            self.order = order["payment_order_id"]
            self.payment["metadata"]["payment_order_id"] = self.order
        self.attempt = await self.add_attempt(EXTERNAL if linked else None)
        return self

    async def add_attempt(self, payment_id):
        async with self.uow() as uow:
            row = await uow.payments.create_attempt(
                payment_order_id=self.order, provider="yookassa", provider_payment_id=payment_id,
                status="pending", payment_url=None, payload={},
            )
            await uow.checks.schedule(self.order, row["payment_attempt_id"], now=self.clock(), due=self.clock())
            return row["payment_attempt_id"]

    async def rows(self, query, **params):
        async with self.engine.begin() as conn:
            return (await conn.execute(text(query), params)).mappings().all()

    async def scalar(self, query, **params):
        async with self.engine.begin() as conn:
            return await conn.scalar(text(query), params)

    async def notify(self):
        return await self.apps.ingest_webhook.execute(
            provider="yookassa", headers={"private": "omit me"},
            raw_body=json.dumps({"event": "payment.succeeded", "object": {"id": EXTERNAL}}).encode(),
        )

    async def save(self, observation):
        async with self.uow() as uow:
            return await record_payment(
                uow, observation, provider="yookassa", now=self.clock(),
                source="refund_scan" if observation.provider_refund_id else "lookup",
            )

    async def process(self, event_id):
        return await self.apps.process_payment.execute(payment_event_id=event_id)

    async def apply(self, observation):
        return await self.process(await self.save(observation))

    async def pay(self):
        return await self.apply(await self.gateway.read_payment(EXTERNAL))
