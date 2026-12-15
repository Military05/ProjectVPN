"""Contract of the optional, direct TLS listener for the closed staging group."""
from __future__ import annotations

import re
from urllib.parse import urlsplit

from shop_bot.core.config import Settings

RETURN_PATH = "/payment/return"
WEBHOOK_PATH = "/webhooks/yookassa"


def gateway_issues(settings: Settings, origin: str, webhook: str, username: str) -> list[str]:
    issues = []
    if not (settings.app_env == "staging" and settings.closed_beta_enabled and settings.beta_telegram_ids
            and settings.payment_default_provider == "yookassa" and settings.panel_mode == "xui"
            and settings.node_agent_runtime_mode == "xui"):
        issues.append("closed_staging_adapters_required")
    if settings.auto_seed_demo_data or settings.demo_node_auto_register or settings.debug:
        issues.append("disable_demo_and_debug")
    if settings.trusted_proxy_cidrs:
        issues.append("gateway_expects_direct_tls")
    if not re.fullmatch(r"[a-zA-Z][a-zA-Z0-9_]{4,31}", username) or settings.bot_public_username != username:
        issues.append("BOT_PUBLIC_USERNAME")
    base = origin.removesuffix("/")
    try:
        host = urlsplit(base).hostname or ""
    except ValueError:
        host = ""
    if (base != "https://" + host or len(host) > 253
            or not re.fullmatch(r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}", host)
            or host.endswith((".invalid", ".example", ".local", ".localhost", ".test"))):
        issues.append("PUBLIC_API_BASE_URL")
    if webhook != base + WEBHOOK_PATH:
        issues.append("PUBLIC_PAYMENT_WEBHOOK_URL")
    if str(settings.yookassa_return_url) != base + RETURN_PATH or str(settings.payment_return_url) != base + RETURN_PATH:
        issues.append("gateway_return_origin_or_path")
    return issues
