#!/usr/bin/env python3
"""Read one explicit deployment profile without starting services or disclosing values."""
from __future__ import annotations

import argparse
import asyncio
import ipaddress
import json
import os
import re
import sys
from pathlib import Path
from urllib.parse import unquote, urlsplit

import httpx
from dotenv import dotenv_values
from pydantic import ValidationError

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from shop_bot.core.config import Settings
from shop_bot.infrastructure.persistence.sqlalchemy.schema import _heads


def public_https(value: str) -> bool:
    try:
        url = urlsplit(value)
        host = url.hostname
        if not host or url.scheme != "https" or url.username is not None or url.password is not None or url.fragment:
            return False
        if host.endswith((".invalid", ".example", ".local", ".localhost", ".test")) or "." not in host:
            return False
        try:
            ipaddress.ip_address(host)
        except ValueError:
            return bool(re.fullmatch(r"[a-z0-9.-]+", host) and url.port in (None, 443))
        return False
    except ValueError:
        return False


def inspect_profile(
    source: Path, expected: str, initial: bool, *, pilot: bool = False, network: bool = False,
    gateway: bool = False, compare_with: Path | None = None,
) -> list[str]:
    if (not source.is_file() or source.is_symlink() or source.stat().st_uid != os.getuid()
            or (source.stat().st_mode & 0o777) != 0o600):
        return ["use_private_regular_file_0600"]
    values = {k: v or "" for k, v in dotenv_values(source, interpolate=False).items()}
    bad = []
    pilot = pilot or gateway
    if compare_with or gateway:
        from pilot_profile import overlaps, tls_issues
        if compare_with:
            bad.extend(overlaps(values, compare_with))
        if gateway:
            bad.extend(tls_issues(values))
            if not values.get("BETA_TELEGRAM_IDS") or values["BETA_TELEGRAM_IDS"].strip() == "[]":
                bad.append("BETA_TELEGRAM_IDS")
    external = expected == "production" or pilot or values.get("PAYMENT_DEFAULT_PROVIDER") == "yookassa"
    if values.get("APP_ENV") != expected:
        bad.append("APP_ENV")
    required = ["DATABASE_URL", "REDIS_URL", "BOT_TOKEN", "INTERNAL_API_KEY", "ADMIN_API_TOKEN",
                "NODE_AGENT_SHARED_SECRET", "NODE_AGENT_NODE_KEY", "NODE_AGENT_KEY_ID", "WORKER_QUEUE_NAME"]
    if initial:
        required += ["POSTGRES_USER", "POSTGRES_PASSWORD", "POSTGRES_DB"]
    if external:
        required += ["BOT_SUPPORT_USERNAME", "YOOKASSA_SHOP_ID", "YOOKASSA_SECRET_KEY", "XUI_USERNAME",
                     "XUI_PASSWORD", "NODE_AGENT_PUBLIC_HOST", "NODE_AGENT_SNI", "NODE_AGENT_PUBLIC_KEY",
                     "NODE_AGENT_SHORT_ID"]
    bad.extend(key for key in required if not values.get(key, "").strip()
               or values[key].startswith(("change-me", "replace-me", "123456:replace-me")))
    secrets = [values.get(key, "") for key in ("INTERNAL_API_KEY", "ADMIN_API_TOKEN", "NODE_AGENT_SHARED_SECRET")]
    if len(set(secrets)) != len(secrets) or min(len(key.encode("utf-8")) for key in secrets) < 32:
        bad.append("distinct_private_keys_minimum_32_bytes")
    if not re.fullmatch(r"[a-f0-9]{7,40}", values.get("OPS_REVISION", "")):
        bad.append("OPS_REVISION")
    try:
        db = urlsplit(values.get("DATABASE_URL", ""))
        if db.scheme != "postgresql+asyncpg" or not db.hostname or not db.path.strip("/") or db.port == 0:
            bad.append("DATABASE_URL")
        if initial and (db.hostname != "postgres" or db.port not in (None, 5432)
                        or unquote(db.username or "") != values.get("POSTGRES_USER")
                        or unquote(db.password or "") != values.get("POSTGRES_PASSWORD")
                        or unquote(db.path[1:]) != values.get("POSTGRES_DB")):
            bad.append("new_postgres_profile_mismatch")
    except ValueError:
        bad.append("DATABASE_URL")
    try:
        redis = urlsplit(values.get("REDIS_URL", ""))
        if redis.scheme not in ("redis", "rediss") or not redis.hostname or redis.port == 0:
            bad.append("REDIS_URL")
    except ValueError:
        bad.append("REDIS_URL")
    if external:
        for key in ("PUBLIC_API_BASE_URL", "PUBLIC_PAYMENT_WEBHOOK_URL", "YOOKASSA_RETURN_URL",
                    "PAYMENT_RETURN_URL"):
            if not public_https(values.get(key, "")):
                bad.append(key)
        # A panel may be private and use its own TLS port. Never require public DNS for it.
        try:
            panel = urlsplit(values.get("XUI_BASE_URL", ""))
            if (panel.scheme != "https" or not panel.hostname or panel.username is not None
                    or panel.password is not None or panel.fragment or panel.query or panel.port == 0):
                bad.append("XUI_BASE_URL")
        except ValueError:
            bad.append("XUI_BASE_URL")
        try:
            base = urlsplit(values.get("PUBLIC_API_BASE_URL", ""))
            webhook = urlsplit(values.get("PUBLIC_PAYMENT_WEBHOOK_URL", ""))
            if (webhook.hostname != base.hostname or webhook.path not in ("/webhooks/yookassa", "/yookassa/webhook")
                    or webhook.query or base.query or base.path not in ("", "/")):
                bad.append("payment_callback_origin_or_route")
        except ValueError:
            bad.append("payment_callback_origin_or_route")
    # Settings also reads the process environment. Isolate this check from any developer shell overrides.
    original = dict(os.environ)
    try:
        os.environ.clear()
        os.environ.update({k: v for k, v in values.items() if k.lower() in Settings.model_fields})
        settings = Settings(_env_file=None)
    except ValidationError as exc:
        for error in exc.errors(include_input=False, include_context=False, include_url=False):
            bad.append(".".join(map(str, error["loc"])) or "application_safety_rules")
        return sorted(set(bad))
    finally:
        os.environ.clear()
        os.environ.update(original)
    if settings.auto_seed_demo_data or settings.demo_node_auto_register or settings.debug:
        bad.append("disable_demo_and_debug")
    if gateway:
        from shop_bot.core.pilot import gateway_issues
        if settings.capacity_managed_node_ids and settings.node_agent_status_max_clients <= 0:
            bad.append("NODE_AGENT_STATUS_MAX_CLIENTS")
        bad.extend(gateway_issues(settings, values.get("PUBLIC_API_BASE_URL", ""),
                                  values.get("PUBLIC_PAYMENT_WEBHOOK_URL", ""), values.get("BOT_PUBLIC_USERNAME", "")))
    if pilot:
        if not settings.closed_beta_enabled:
            bad.append("closed_beta_participants_required")
        if not settings.capacity_direct_quota and not settings.capacity_managed_node_ids:
            bad.append("pilot_needs_a_route")
        if not settings.bot_support_username:
            bad.append("pilot_needs_a_support_contact")
    if (pilot or not settings.new_sales_paused) and settings.payment_default_provider == "yookassa":
        if not settings.capacity_reservations_enabled or not settings.payment_reconciliation_enabled:
            bad.append("sales_need_capacity_and_payment_checks")
        if settings.vpn_expiry_mode != "repair":
            bad.append("sales_need_expiry_delivery")
        if settings.capacity_direct_quota and not settings.vpn_expiry_direct:
            bad.append("direct_route_missing_from_expiry_delivery")
        if set(settings.capacity_managed_node_ids) - set(settings.vpn_expiry_node_ids):
            bad.append("managed_nodes_missing_from_expiry_delivery")
    if external:
        if settings.payment_default_provider != "yookassa" or settings.panel_mode != "xui" or settings.node_agent_runtime_mode != "xui":
            bad.append("production_adapters")
        if not settings.node_http_verify_tls:
            bad.append("node_tls_verification")
        if expected == "production" and settings.worker_queue_name in ("shopbot", "shopbot-staging"):
            bad.append("separate_production_queue")
        if expected == "staging" and (not settings.closed_beta_enabled or settings.worker_queue_name in ("shopbot", "shopbot-production")):
            bad.append("isolate_staging_sales_and_queue")
    elif settings.payment_default_provider == "dummy" and (
        settings.panel_mode != "stub" or settings.node_agent_runtime_mode != "stub"
    ):
        bad.append("isolate_dummy_payments_from_live_panels")
    if network and not bad:
        if not external:
            bad.append("external_profile_required")
        else:
            bad.extend(asyncio.run(check_endpoints(values, settings, gateway=gateway)))
    return sorted(set(bad))


async def check_endpoints(values: dict[str, str], settings: Settings, *, gateway: bool = False) -> list[str]:
    """Read-only checks, strict TLS and no payment creation. Called only by explicit opt-in."""
    from shop_bot.infrastructure.payments.yookassa import YooKassaAdapter

    async def probe(label: str, url: str) -> str | None:
        try:
            async with httpx.AsyncClient(follow_redirects=False, trust_env=False, timeout=6) as client:
                async with client.stream("GET", url) as response:
                    if label == "webhook":
                        allowed = {method.strip() for method in response.headers.get("allow", "").split(",")}
                        ok = response.status_code == 405 and "POST" in allowed
                    elif label == "readiness":
                        body = bytearray()
                        async for part in response.aiter_bytes():
                            if len(part) + len(body) > 1024:
                                return "readiness_unexpected_response"
                            body.extend(part)
                        ok = response.status_code == 200 and json.loads(body) == {"status": "ready"}
                    else:
                        ok = 200 <= response.status_code < 300
                        if gateway:
                            ok = ok and response.headers.get("x-projectvpn-return") == "v1"
                    return None if ok else label + "_unexpected_response"
        except (ValueError, httpx.HTTPError):
            return label + "_dns_tls_or_http"

    async def shop() -> str | None:
        try:
            async with asyncio.timeout(8):
                await YooKassaAdapter(settings).verify_merchant()
        except Exception:
            return "shop_identity_status_or_mode"
        return None

    async def bot_identity() -> str | None:
        # Never poll, send, delete a webhook or log a token here.
        try:
            from aiogram import Bot

            async with asyncio.timeout(8), Bot(token=settings.bot_token) as bot:
                me = await bot.get_me()
                if not me.is_bot or me.id != bot.id or (me.username or "").lower() != settings.bot_public_username.lower():
                    return "bot_identity_mismatch"
                if (await bot.get_webhook_info()).url:
                    return "bot_has_existing_webhook"
        except Exception:
            return "bot_identity_unavailable"
        return None

    endpoints = [
        ("readiness", values["PUBLIC_API_BASE_URL"].rstrip("/") + "/health/ready"),
        ("webhook", values["PUBLIC_PAYMENT_WEBHOOK_URL"]),
        ("return", values["PAYMENT_RETURN_URL"]),
    ]
    if values["YOOKASSA_RETURN_URL"] != values["PAYMENT_RETURN_URL"]:
        endpoints.append(("provider_return", values["YOOKASSA_RETURN_URL"]))
    checks = [shop(), *(probe(*item) for item in endpoints)]
    if gateway:
        checks.append(bot_identity())
    return [error for error in await asyncio.gather(*checks) if error]


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--profile", required=True, type=Path)
    parser.add_argument("--environment", choices=("staging", "production"), required=True)
    parser.add_argument("--initialize-postgres", action="store_true")
    parser.add_argument("--pilot", action="store_true", help="Require a closed group and sales-ready external adapters")
    parser.add_argument("--gateway", action="store_true", help="Require a closed staging gateway, local binds and certificate pair")
    parser.add_argument("--compare-with", type=Path, help="Detect overlaps with another private profile without contacting it")
    parser.add_argument("--network", action="store_true", help="Check TLS routes and merchant. With --gateway also read Telegram bot identity and webhook status.")
    args = parser.parse_args()
    network_attempted = False
    try:
        options = dict(pilot=args.pilot or args.gateway, gateway=args.gateway, compare_with=args.compare_with)
        issues = inspect_profile(args.profile, args.environment, args.initialize_postgres, **options)
        heads = sorted(_heads())
        if len(heads) != 1:
            issues.append("multiple_schema_heads")
        if not issues and args.network:
            if args.environment != "production" and not options["pilot"]:
                issues.append("network_requires_external_pilot")
            else:
                network_attempted = True
                issues = inspect_profile(args.profile, args.environment, args.initialize_postgres,
                                         network=True, **options)
    except Exception as exc:
        issues = [type(exc).__name__]
        heads = []
    print(json.dumps({"environment": args.environment, "configuration_ok": not issues, "issues": issues,
                      "expected_schema": heads, "network_checked": network_attempted}, indent=2))
    sys.exit(1 if issues else 0)
