"""A compact fingerprint of the terms actually shown to this customer."""
from __future__ import annotations

import base64
import hashlib
import json


def offer_tag(
    telegram_id: int, tariff_id: int, server_id: int | None, name: str, amount_minor: int,
    currency: str, period_days: int,
) -> str:
    fields = [telegram_id, tariff_id, server_id, name.strip(), amount_minor, currency.strip().upper(), period_days]
    encoded = json.dumps(fields, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return base64.urlsafe_b64encode(hashlib.sha256(encoded).digest()[:12]).decode("ascii")
