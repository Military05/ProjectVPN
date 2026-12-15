#!/usr/bin/env python3
"""Prepare a private, paused profile for a new staging Compose project."""
from __future__ import annotations

import argparse
import ipaddress
import json
import os
import re
import secrets
import ssl
import subprocess
from pathlib import Path
from urllib.parse import unquote, urlsplit

from dotenv import dotenv_values

ROOT = Path(__file__).resolve().parents[1]
TEMPLATE = Path(__file__).resolve().parent / "environments/pilot.env.example"


def create(target: Path, origin: str | None = None) -> None:
    target = target.expanduser().absolute()
    if target.resolve().is_relative_to(ROOT) or target.exists() or target.is_symlink():
        raise ValueError("choose_a_new_file_outside_the_repository")
    if (ROOT / ".git").exists():
        revision = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip()
    else:
        revision = json.loads((ROOT.parent / "state.json").read_text())["tip"]
    if not re.fullmatch(r"[a-f0-9]{40}", revision):
        raise ValueError("release_revision_required")
    suffix = secrets.token_hex(4)
    replacements = {
        "COMPOSE_PROJECT_NAME": "projectvpn-pilot-" + suffix, "WORKER_QUEUE_NAME": "shopbot-pilot-" + suffix,
        "OPS_REVISION": revision, "POSTGRES_PASSWORD": secrets.token_hex(24),
        "INTERNAL_API_KEY": secrets.token_hex(32), "ADMIN_API_TOKEN": secrets.token_hex(32),
        "NODE_AGENT_SHARED_SECRET": secrets.token_hex(32),
    }
    replacements["DATABASE_URL"] = (
        "postgresql+asyncpg://projectvpn_pilot:" + replacements["POSTGRES_PASSWORD"] + "@postgres:5432/projectvpn_pilot"
    )
    if origin:
        from preflight import public_https
        base = origin.removesuffix("/")
        if not public_https(base) or base != "https://" + str(urlsplit(base).hostname):
            raise ValueError("use_https_origin_without_path")
        replacements.update(PUBLIC_API_BASE_URL=base, PUBLIC_PAYMENT_WEBHOOK_URL=base + "/webhooks/yookassa",
                            PAYMENT_RETURN_URL=base + "/payment/return", YOOKASSA_RETURN_URL=base + "/payment/return")
    lines = []
    for line in TEMPLATE.read_text(encoding="utf-8").splitlines():
        key = line.partition("=")[0]
        if key in replacements:
            line = f"{key}={replacements.pop(key)}"
        lines.append(line)
    if replacements:
        raise ValueError("incomplete_pilot_template")
    target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with os.fdopen(os.open(target, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "w", encoding="utf-8") as out:
        out.write("\n".join(lines) + "\n")


def certificate_matches(server: ssl.SSLContext, cert: Path, hostname: str) -> bool:
    """Check the leaf's DNS name and dates locally. Public trust is checked separately over HTTPS."""
    if not hostname:
        return False
    client = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    client.load_verify_locations(cafile=str(cert))
    client.verify_flags |= ssl.VERIFY_X509_PARTIAL_CHAIN
    client.hostname_checks_common_name = False
    to_client, to_server = ssl.MemoryBIO(), ssl.MemoryBIO()
    peer = client.wrap_bio(to_client, to_server, server_hostname=hostname)
    local = server.wrap_bio(to_server, to_client, server_side=True)
    for _ in range(8):
        try:
            peer.do_handshake()
            return True
        except ssl.SSLWantReadError:
            pass
        try:
            local.do_handshake()
        except ssl.SSLWantReadError:
            pass
    return False


def tls_issues(values: dict[str, str]) -> list[str]:
    cert = Path(values.get("PILOT_TLS_CERT_FILE", ""))
    key = Path(values.get("PILOT_TLS_KEY_FILE", ""))
    issues = []
    if not cert.is_absolute() or not cert.is_file():
        issues.append("PILOT_TLS_CERT_FILE")
    if not key.is_absolute() or not key.is_file() or key.stat().st_mode & 0o077:
        issues.append("PILOT_TLS_KEY_FILE")
    if not issues:
        try:
            server = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            server.load_cert_chain(cert, key, password=lambda: b"")
        except (ValueError, OSError):
            issues.append("unreadable_or_mismatched_certificate_key")
        else:
            try:
                host = urlsplit(values.get("PUBLIC_API_BASE_URL", "")).hostname
                matched = certificate_matches(server, cert, host or "")
            except (OSError, ValueError):
                matched = False
            if not matched:
                issues.append("PILOT_TLS_hostname_or_validity")
    for field in ("API_PUBLISH_HOST", "AGENT_PUBLISH_HOST"):
        if values.get(field) != "127.0.0.1":
            issues.append(field)
    try:
        if ipaddress.ip_address(values.get("PILOT_HTTPS_HOST", "")).version != 4:
            issues.append("PILOT_HTTPS_HOST")
    except ValueError:
        issues.append("PILOT_HTTPS_HOST")
    if not re.fullmatch(r"[a-z0-9][a-z0-9_-]+", values.get("COMPOSE_PROJECT_NAME", "")):
        issues.append("COMPOSE_PROJECT_NAME")
    if not re.fullmatch(r"[1-9]\d{4,13}:[a-zA-Z0-9_-]{30,}", values.get("BOT_TOKEN", "")):
        issues.append("BOT_TOKEN")
    return issues


def overlaps(current: dict[str, str], reference: Path) -> list[str]:
    """Never start services or contact the comparison profile."""
    if (not reference.is_file() or reference.is_symlink() or reference.stat().st_uid != os.getuid()
            or reference.stat().st_mode & 0o777 != 0o600):
        return ["comparison_requires_private_owned_file"]
    other = {k: v or "" for k, v in dotenv_values(reference, interpolate=False).items()}
    collisions = []
    if current.get("APP_ENV") == other.get("APP_ENV") or not other.get("APP_ENV"):
        collisions.append("comparison_requires_different_environments")
    fields = ("COMPOSE_PROJECT_NAME", "WORKER_QUEUE_NAME", "YOOKASSA_SHOP_ID",
              "YOOKASSA_SECRET_KEY", "BOT_PUBLIC_USERNAME", "NODE_AGENT_PUBLIC_KEY")
    for key in fields:
        left, right = current.get(key), other.get(key)
        if key == "BOT_PUBLIC_USERNAME":
            left, right = (left or "").lower(), (right or "").lower()
        if left and left == right:
            collisions.append("shared_" + key)
    if current.get("BOT_TOKEN") and current["BOT_TOKEN"].split(":")[0] == other.get("BOT_TOKEN", "").split(":")[0]:
        collisions.append("shared_bot_identity")
    private = ("INTERNAL_API_KEY", "ADMIN_API_TOKEN", "NODE_AGENT_SHARED_SECRET")
    if {current.get(k) for k in private if current.get(k)} & {other.get(k) for k in private}:
        collisions.append("shared_service_secret")
    isolated_compose = (current.get("COMPOSE_PROJECT_NAME") and other.get("COMPOSE_PROJECT_NAME")
                        and current["COMPOSE_PROJECT_NAME"] != other["COMPOSE_PROJECT_NAME"])
    for key, default_port in (("XUI_BASE_URL", 443), ("PUBLIC_API_BASE_URL", 443),
                              ("DATABASE_URL", 5432), ("REDIS_URL", 6379)):
        try:
            first, second = (urlsplit(values.get(key, "")) for values in (current, other))
            if not first.hostname or not second.hostname:
                collisions.append("cannot_compare_" + key)
                continue
            if (first.hostname, first.port or default_port) != (second.hostname, second.port or default_port):
                continue
            if (key, first.hostname) in {("DATABASE_URL", "postgres"), ("REDIS_URL", "redis")} and isolated_compose:
                continue
            if key == "DATABASE_URL" and unquote(first.path) != unquote(second.path):
                continue
            collisions.append("shared_" + key)
        except ValueError:
            collisions.append("invalid_" + key)
    return collisions


if __name__ == "__main__":
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--origin", help="Optional test HTTPS origin without a path")
    args = parser.parse_args()
    try:
        create(args.output, args.origin)
    except ValueError as exc:
        # Only the local, fixed diagnostics are suitable for display.
        print(str(exc) if re.fullmatch("[a-z_]+", str(exc)) else "invalid_profile")
        raise SystemExit(1)
    except Exception as exc:
        print("profile_not_created", type(exc).__name__)
        raise SystemExit(1)
    print("Private staging template created. Sales paused. External credentials still required.")
