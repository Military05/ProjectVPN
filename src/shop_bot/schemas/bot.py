from __future__ import annotations

from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, Field


class NotificationSettings(BaseModel):
    language: Literal["ru", "en"]
    timezone: str = Field(min_length=1, max_length=64)
    quiet_from: int = Field(ge=0, le=23)
    quiet_to: int = Field(ge=0, le=23)
    reminders: bool
    news: bool


class NotificationUpdate(BaseModel, extra="forbid"):
    telegram_id: int = Field(gt=0, lt=2**63)
    language: Literal["ru", "en"] | None = None
    timezone: str | None = Field(default=None, min_length=1, max_length=64, pattern=r"^[A-Za-z0-9._+/-]+$")
    quiet_from: int | None = Field(default=None, ge=0, le=23)
    quiet_to: int | None = Field(default=None, ge=0, le=23)
    reminders: bool | None = None
    news: bool | None = None


class BotRegisterRequest(BaseModel):
    telegram_id: int
    username: str | None = None
    name_or_nick: str


class BotUserResponse(BaseModel):
    user_id: int
    name_or_nick: str


class TariffResponse(BaseModel):
    tariff_id: int
    tariff_name: str
    price_minor: int
    currency: str
    period_days: int
    description: str | None = None
    is_enabled: bool


class BotTransitionQuote(BaseModel):
    telegram_id: int = Field(gt=0, lt=2**63)
    tariff_id: int = Field(gt=0, lt=2**63)
    server_id: int = Field(gt=0, lt=2**63)


class BotTransitionDecision(BaseModel):
    telegram_id: int = Field(gt=0, lt=2**63)
    revision: int = Field(gt=0, lt=2**31)
    action: Literal["agree", "refund"]


class BotCreateOrderRequest(BaseModel):
    transition_id: UUID | None = None
    server_id: int | None = Field(default=None, gt=0, lt=2**63)
    telegram_id: int
    tariff_id: int
    provider: str | None = None
    idempotency_key: str | None = None
    username: str | None = None
    name_or_nick: str | None = None


class BotCreateOrderResponse(BaseModel):
    switch_at: datetime | None = None
    purchase_kind: str | None = None
    reserved_until: datetime | None = None
    payment_order_id: int
    provider: str
    status: str
    amount_minor: int
    currency: str
    payment_url: str | None = None
    provider_payment_id: str | None = None
    tariff_name: str


class DashboardSubscriptionResponse(BaseModel):
    subscription_id: int
    tariff_id: int
    tariff_name: str
    status: str
    starts_at: datetime
    expires_at: datetime
    access_until: datetime | None = None


class DashboardVpnConfigurationResponse(BaseModel):
    vpn_configuration_id: int
    status: str
    display_name: str
    client_uuid: str
    server_name: str
    host: str
    port: int
    uri: str | None = None


class DashboardExpirySync(BaseModel):
    status: Literal["pending", "confirmed", "needs_review"]
    server_until: datetime | None = None
    checked_at: datetime | None = None
    support_username: str | None = Field(default=None, pattern=r"^[A-Za-z][A-Za-z0-9_]{4,31}$")


class BotDashboardResponse(BaseModel):
    expiry_sync: DashboardExpirySync | None = None
    user: BotUserResponse | None = None
    subscription: DashboardSubscriptionResponse | None = None
    vpn_configuration: DashboardVpnConfigurationResponse | None = None
    next_starts_at: datetime | None = None


class BotDeliveryChoice(BaseModel):
    telegram_id: int = Field(gt=0, lt=2**63)
    choice: Literal["wait", "refund"]


class BotSeatNotice(BaseModel):
    telegram_id: int = Field(gt=0, lt=2**63)
    tariff_id: int = Field(gt=0, lt=2**63)
    server_id: int | None = Field(default=None, gt=0, lt=2**63)


class BotCheckOrderRequest(BaseModel):
    telegram_id: int = Field(gt=0, lt=2**63)
    request_id: str = Field(min_length=1, max_length=128, pattern=r"^[a-zA-Z0-9._:-]+$")


class BotOrderStatus(BaseModel):
    payment_order_id: int
    created_at: datetime
    amount_minor: int
    currency: str
    refunded_minor: int
    state: Literal["pending", "checking", "paid", "cancelled", "unavailable", "disputed", "refunded"]
    issuance: Literal["scheduled", "preparing", "ready", "ended", "paid_waiting", "refund_requested", "plan_review"] | None = None
    plan_revision: int | None = None
    plan_name: str | None = None
    plan_reuse: bool | None = None
    proposed_at: datetime | None = None
    can_confirm_plan: bool = False
    waiting_since: datetime | None = None
    offer_choice: bool = False
    wait_confirmed: bool = False
    starts_at: datetime | None = None
    last_checked_at: datetime | None = None
    requested_at: datetime | None = None
    support_username: str | None = Field(default=None, pattern=r"^[A-Za-z][A-Za-z0-9_]{4,31}$")


class BotOrderHistory(BaseModel):
    orders: list[BotOrderStatus]
    next_before: int | None = None
