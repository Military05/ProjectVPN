#!/usr/bin/env bash
# GitHub-hosted runner only. Nothing here publishes images or opens a Telegram session.
set -euo pipefail
umask 077
test "$GITHUB_ACTIONS" = true
test "$GITHUB_REF" = refs/heads/codex/qa-01-upgrades
test "$(git rev-parse HEAD)" = "$GITHUB_SHA"
work="$(mktemp -d "$RUNNER_TEMP/projectvpn.XXXXXXXX")"
export SHOPBOT_ENV_FILE="$work/pilot.env"
project="pv-beta-$GITHUB_RUN_ID-$GITHUB_RUN_ATTEMPT"
compose_pilot() {
  docker compose --env-file "$SHOPBOT_ENV_FILE" -p "$project" -f docker-compose.yml \
    -f docker-compose.pilot.yml -f "$work/isolated.json" "$@"
}
openssl req -x509 -newkey rsa:2048 -nodes -days 1 -sha256 \
  -subj '/CN=entry.ci.example.org' -addext 'subjectAltName=DNS:entry.ci.example.org' \
  -keyout "$work/key.pem" -out "$work/cert.pem" 2>/dev/null
python3 - <<'PY'
import json
import os
from pathlib import Path
import secrets

profile = Path(os.environ["SHOPBOT_ENV_FILE"])
revision = os.environ["GITHUB_SHA"]
origin = "https://entry.ci.example.org"
password = secrets.token_hex(18)
values = dict(line.split("=", 1) for line in Path("ops/environments/pilot.env.example").read_text().splitlines()
              if line and not line.startswith("#"))
values.update(
    OPS_REVISION=revision, POSTGRES_PASSWORD=password,
    DATABASE_URL=f"postgresql+asyncpg://projectvpn_pilot:{password}@postgres:5432/projectvpn_pilot",
    ADMIN_API_TOKEN=secrets.token_hex(32), INTERNAL_API_KEY=secrets.token_hex(32),
    NODE_AGENT_SHARED_SECRET=secrets.token_hex(32), NODE_AGENT_STATUS_MAX_CLIENTS="2",
    NODE_AGENT_PUBLIC_HOST="node.ci.invalid", NODE_AGENT_PUBLIC_KEY=secrets.token_urlsafe(32),
    NODE_AGENT_SHORT_ID=secrets.token_hex(4), NODE_AGENT_SNI="node.ci.invalid",
    BOT_TOKEN="123456:" + secrets.token_hex(20), BOT_PUBLIC_USERNAME="projectvpn_ci_bot",
    BOT_SUPPORT_USERNAME="pilot_fixture", BETA_TELEGRAM_IDS="[701]",
    YOOKASSA_SHOP_ID="fixture", YOOKASSA_SECRET_KEY=secrets.token_hex(24),
    PUBLIC_API_BASE_URL=origin, PUBLIC_PAYMENT_WEBHOOK_URL=origin + "/webhooks/yookassa",
    PAYMENT_RETURN_URL=origin + "/payment/return", YOOKASSA_RETURN_URL=origin + "/payment/return",
    XUI_BASE_URL="https://panel.ci.invalid", XUI_USERNAME="fixture", XUI_PASSWORD=secrets.token_hex(24),
    VPN_EXPIRY_MODE="repair", VPN_EXPIRY_DIRECT="true", CAPACITY_DIRECT_QUOTA="2",
    PILOT_TLS_CERT_FILE=str(profile.parent / "cert.pem"), PILOT_TLS_KEY_FILE=str(profile.parent / "key.pem"),
)
profile.write_text("".join(f"{key}={value}\n" for key, value in values.items()))
services = {name: {"image": "projectvpn-beta:" + revision, "pull_policy": "never"}
            for name in ("api", "migrate", "worker", "node-agent", "payment-gateway", "bot")}
(profile.parent / "isolated.json").write_text(json.dumps({
    "services": services, "networks": {"default": {"internal": True}}
}))
PY
cleanup_pilot() {
  code=$?
  if [ "$code" -ne 0 ]; then
    compose_pilot ps --all || true
    compose_pilot logs --tail=80 --no-color 2>&1 |
      grep -E 'Error:|Error$|failed to start|application startup failed' |
      sed -E 's#(https?|redis|postgresql[^:]*)://[^ ]+#<redacted>#g' || true
  fi
  compose_pilot down --volumes --remove-orphans --timeout 20
  rm -f -- "$SHOPBOT_ENV_FILE" "$work/cert.pem" "$work/key.pem" "$work/isolated.json"
  rmdir "$work"
}
trap cleanup_pilot EXIT
compose_pilot config --quiet
compose_pilot up -d --no-build --wait --wait-timeout 180 postgres redis node-agent api worker payment-gateway
test "$(compose_pilot exec -T postgres psql -U projectvpn_pilot -d projectvpn_pilot -Atc \
  'select version_num from alembic_version')" = "20261215_0023"
test "$(compose_pilot exec -T redis redis-cli ping)" = PONG
if compose_pilot ps --services --status running | grep -qx bot; then
  echo "Unexpected polling bot" >&2
  exit 1
fi
compose_pilot exec -T api python - <<'PY'
import os
import time
import httpx
import redis
from arq.constants import health_check_key_suffix

cache = redis.Redis.from_url(os.environ["REDIS_URL"])
for attempt in range(60):
    if cache.exists(os.environ["WORKER_QUEUE_NAME"] + health_check_key_suffix):
        break
    time.sleep(1)
else:
    raise RuntimeError("No worker heartbeat")
with httpx.Client(base_url="http://127.0.0.1:8080", trust_env=False) as api:
    assert api.get("/health/ready").json() == {"status": "ready"}
    r = api.get("/admin/runtime", headers={"X-Admin-Token": os.environ["ADMIN_API_TOKEN"]}).raise_for_status().json()
    assert r["closed_beta"] and r["new_sales_paused"] and r["participants"] == 1
    assert not r["customer_messages_enabled"] and r["version"] == os.environ["OPS_REVISION"]
    assert api.get("/admin/pilot/summary").status_code in (401, 403)
    summary = api.get("/admin/pilot/summary", headers={"X-Admin-Token": os.environ["ADMIN_API_TOKEN"]}).raise_for_status().json()
    assert summary["enabled"] and summary["participants"] == 1 and not summary["totals"]
    assert summary["orders"] == summary["with_profile"] == summary["registered"] == 0
    assert api.get("http://node-agent:8090/agent/health").status_code == 401
print("Schema, API, worker heartbeat, agent authentication, sales pause and protected group summary OK")
PY
compose_pilot exec -T payment-gateway sh -ec '
  curl --noproxy "*" --resolve entry.ci.example.org:8443:127.0.0.1 --cacert /run/secrets/pilot_cert \
    -fsS --retry 8 --retry-connrefused --retry-delay 2 https://entry.ci.example.org:8443/health/ready
  curl --noproxy "*" --resolve entry.ci.example.org:8443:127.0.0.1 --cacert /run/secrets/pilot_cert \
    -fsS https://entry.ci.example.org:8443/payment/return | grep -q "projectvpn_ci_bot"
  test "$(curl --noproxy "*" --resolve entry.ci.example.org:8443:127.0.0.1 --cacert /run/secrets/pilot_cert \
    -sS -o /dev/null -w "%{http_code}" https://entry.ci.example.org:8443/admin/runtime)" = 404
'
echo "TLS gateway ready. No bot polling or external callbacks."
