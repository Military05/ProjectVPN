from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Callable

from shop_bot.application.ports import UnitOfWorkFactory
from shop_bot.application.use_cases.sync_vpn_expiry import ExpiryPolicy
from shop_bot.domain.entities.vpn_expiry import ExpiryStatus, VpnExpiryState
from shop_bot.domain.vpn.builder import VlessBuildInput, VlessUriBuilder


@dataclass(slots=True)
class BotQueryService:
    uow_factory: UnitOfWorkFactory
    builder: VlessUriBuilder
    clock: Callable[[], datetime]
    expiry_policy: ExpiryPolicy = ExpiryPolicy()
    support_username: str | None = None

    async def list_tariffs(self) -> list[dict[str, Any]]:
        async with self.uow_factory() as uow:
            return [dict(row) for row in await uow.admin.list_tariffs(include_disabled=False)]

    async def periods(self, *, telegram_id: int, before: int | None = None) -> dict[str, Any]:
        async with self.uow_factory() as uow:
            owner = await uow.users.get_user_by_contact("telegram_id", str(telegram_id))
            rows = await uow.subscriptions.period_history(owner["user_id"], before, 6) if owner else []
        return {"periods": [dict(row) for row in rows[:5]],
                "next_before": rows[4]["subscription_period_id"] if len(rows) > 5 else None}

    async def get_dashboard(self, *, telegram_id: int) -> dict[str, Any]:
        now = self.clock()
        async with self.uow_factory() as uow:
            user = await uow.users.get_user_by_contact("telegram_id", str(telegram_id))
            if user is None:
                return {"user": None, "subscription": None, "vpn_configuration": None}
            user_id = int(user["user_id"])
            details = await uow.subscriptions.account_state(user_id)
            coverage = await uow.subscriptions.get_current_access_for_user(
                user_id, now, include_scheduled=True
            )
            # Keep subscription and the key absent in a gap for older clients.
            subscription = coverage if coverage and coverage.get("expires_at") else None
            vpn = None
            sync = None
            if subscription:
                candidate = await uow.vpn.get_active_configuration_for_user(user_id, now)
                if candidate and candidate["subscription_id"] == subscription["subscription_id"]:
                    vpn = candidate
                    if self.expiry_policy.includes(candidate["node_id"]):
                        state = await uow.expiry.get_state(int(candidate["vpn_configuration_id"]))
                        paid_until = subscription.get("access_until") or subscription["expires_at"]
                        sync = self._expiry_payload(state, paid_until)
        until = (subscription.get("access_until") or subscription["expires_at"]) if subscription else None
        profile = self._vpn_payload(vpn)
        return {
            "account": {
                **details, "as_of": now, "remaining_seconds": max(0, int((until - now).total_seconds())) if until else None,
                "location": vpn["server_name"] if vpn else details.get("pending_location"),
                "profile_state": "ready" if profile else "preparing" if subscription else "absent",
                "last_verified_at": sync.get("checked_at") if sync else None,
            },
            "user": {"user_id": user_id, "name_or_nick": str(user["name_or_nick"])},
            "subscription": self._subscription_payload(subscription),
            "next_starts_at": coverage.get("next_starts_at") if coverage else None,
            "vpn_configuration": profile,
            "expiry_sync": sync,
        }

    def _expiry_payload(
        self, state: VpnExpiryState | None, paid_until: datetime,
    ) -> dict[str, Any]:
        status = "pending"
        if state and state.desired_expires_at == paid_until:
            if state.status == ExpiryStatus.CONFIRMED and not state.last_error:
                status = "confirmed"
            elif state.status != ExpiryStatus.PENDING and state.last_error:
                status = "needs_review"
        return {
            "status": status, "support_username": self.support_username,
            "server_until": state.observed_expires_at if state else None,
            "checked_at": state.observed_at if state else None,
        }

    @staticmethod
    def _subscription_payload(subscription: Mapping[str, Any] | None) -> dict[str, Any] | None:
        if not subscription:
            return None
        return {
            "subscription_id": int(subscription["subscription_id"]),
            "tariff_id": int(subscription["tariff_id"]),
            "tariff_name": str(subscription["tariff_name"]),
            "status": str(subscription["status"]),
            "starts_at": subscription["starts_at"],
            "expires_at": subscription["expires_at"],
            "access_until": subscription.get("access_until") or subscription["expires_at"],
        }

    def _vpn_payload(self, vpn: Mapping[str, Any] | None) -> dict[str, Any] | None:
        if not vpn:
            return None
        if str(vpn.get("protocol") or "").strip().lower() != "vless":
            return None
        uri = self.builder.build(
            VlessBuildInput(
                client_uuid=str(vpn["client_uuid"]),
                host=str(vpn["host"]),
                port=int(vpn["port"]),
                display_name=str(vpn["display_name"]),
                security=vpn.get("security"),
                sni=vpn.get("sni"),
                fingerprint=vpn.get("fingerprint"),
                public_key=vpn.get("public_key"),
                short_id=vpn.get("short_id"),
                transport_type=vpn.get("transport_type"),
                flow=vpn.get("flow"),
                encryption=vpn.get("encryption"),
            )
        ).uri
        return {
            "vpn_configuration_id": int(vpn["vpn_configuration_id"]),
            "status": str(vpn["status"]),
            "display_name": str(vpn["display_name"]),
            "client_uuid": str(vpn["client_uuid"]),
            "server_name": str(vpn["server_name"]),
            "host": str(vpn["host"]),
            "port": int(vpn["port"]),
            "uri": uri,
        }


@dataclass(slots=True)
class NodeQueryService:
    uow_factory: UnitOfWorkFactory

    async def list_nodes(self, *, limit: int = 100, offset: int = 0) -> list[dict[str, Any]]:
        async with self.uow_factory() as uow:
            return [dict(row) for row in await uow.nodes.list_nodes(limit=limit, offset=offset)]

    async def list_tasks(self, *, limit: int = 100, offset: int = 0) -> list[dict[str, Any]]:
        async with self.uow_factory() as uow:
            return [dict(row) for row in await uow.nodes.list_tasks(limit=limit, offset=offset)]
