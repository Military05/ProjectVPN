from __future__ import annotations

from typing import Literal
from uuid import UUID

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator

from shop_bot.domain.errors import DomainValidationError
from shop_bot.domain.vpn.validation import validate_vless_endpoint


class CapacityAction(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    operator: str = Field(min_length=1, max_length=80)
    reason: str = Field(min_length=3, max_length=500)


class PilotReply(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    action: Literal["answer", "close"]
    revision: int = Field(strict=True, gt=0, lt=2**63)
    operator: str = Field(min_length=1, max_length=80)
    answer: Literal["review", "profile", "refund", "contact"] | None = None


class PilotAction(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    action: Literal["stop", "acknowledge", "resume"]
    revision: int = Field(strict=True, ge=0, lt=2**63)
    operator: str = Field(min_length=1, max_length=80)
    cause: Literal["duplicate", "mismatch", "revocation", "recovery", "other"] | None = None
    reference: str | None = Field(default=None, min_length=3, max_length=120)


class CapacitySales(CapacityAction):
    enabled: bool = Field(strict=True)


class CapacityCompensation(CapacityAction):
    incident_id: UUID
    payment_order_id: int = Field(gt=0, lt=2**63)
    lost_from: AwareDatetime
    lost_until: AwareDatetime


class PaymentCaseAction(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    request_id: UUID | None = None
    action: Literal["take", "retry", "transfer", "close"]
    operator: str = Field(min_length=1, max_length=80)
    assignee: str | None = Field(default=None, min_length=1, max_length=80)
    reason: str | None = Field(default=None, min_length=3, max_length=500)


class RefundLookupRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    operator: str = Field(min_length=1, max_length=80)
    provider_refund_id: str | None = Field(default=None, pattern=r"^[a-zA-Z0-9_-]{1,128}$")


class RecordRefundRequest(RefundLookupRequest):
    request_id: UUID
    amount_minor: int = Field(gt=0, lt=2**63, strict=True)
    reason: str = Field(min_length=3, max_length=300)


class ExpiryActionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    reason: str = Field(min_length=3, max_length=300)


class CreateTariffRequest(BaseModel):
    tariff_name: str = Field(min_length=1)
    price_minor: int = Field(gt=0)
    currency: str = Field(default="RUB", min_length=1)
    period_days: int = Field(gt=0)
    description: str | None = None
    is_enabled: bool = True


class CreateServerRequest(BaseModel):
    server_name: str = Field(min_length=1)
    host: str = Field(min_length=1)
    is_enabled: bool = True


class CreateServerEndpointRequest(BaseModel):
    server_id: int
    protocol: str = Field(min_length=1)
    port: int = Field(ge=1, le=65535)
    node_id: int | None = None
    local_inbound_id: str | None = None
    security: str | None = None
    sni: str | None = None
    fingerprint: str | None = None
    public_key: str | None = None
    short_id: str | None = None
    transport_type: str | None = None
    flow: str | None = None
    encryption: str | None = None
    is_enabled: bool = True

    @model_validator(mode="after")
    def validate_endpoint(self) -> "CreateServerEndpointRequest":
        self.protocol = self.protocol.strip().lower()
        self.security = self.security.strip().lower() if self.security else self.security
        self.flow = self.flow.strip().lower() if self.flow else self.flow
        try:
            validate_vless_endpoint(
                protocol=self.protocol,
                security=self.security,
                sni=self.sni,
                fingerprint=self.fingerprint,
                public_key=self.public_key,
                short_id=self.short_id,
                flow=self.flow,
            )
        except DomainValidationError as exc:
            raise ValueError(str(exc)) from exc
        return self
