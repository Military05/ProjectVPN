import os
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

from dotenv import load_dotenv
from vpn_bridge.client import Endpoint

ROOT = Path(__file__).resolve().parents[1]


@dataclass(frozen=True)
class Settings:
    database_url: str
    origin: str
    timezone: ZoneInfo
    vpn: Endpoint | None = None
    vpn_admins: frozenset[str] = frozenset()

    def may_view_vpn(self, username):
        return bool(self.vpn and self.vpn.admin and username in self.vpn_admins)

    def __post_init__(self):
        parts = urlsplit(self.origin)
        if (
            not self.database_url
            or not parts.hostname
            or parts.username is not None
            or (self.origin != f"{parts.scheme}://{parts.netloc}")
            or not (
                parts.scheme == "https"
                or (
                    parts.scheme == "http"
                    and parts.hostname in ("127.0.0.1", "localhost")
                )
            )
        ):
            raise ValueError(
                "Укажите ADMIN_DATABASE_URL и точный HTTPS origin или loopback без пути"
            )
        if parts.port == 0:
            raise ValueError("Некорректный порт")

    @property
    def secure(self):
        return self.origin.startswith("https://")

    @property
    def cookie(self):
        if self.vpn and self.vpn.training and not self.secure:
            return f"family_beta_{urlsplit(self.origin).port}"
        return "__Host-service_admin" if self.secure else "local_service_admin"

    @classmethod
    def load(cls):
        load_dotenv(ROOT / ".env.admin", interpolate=False)
        return cls(
            os.environ["ADMIN_DATABASE_URL"],
            os.environ["ADMIN_ORIGIN"],
            ZoneInfo(os.environ["BILLING_TIMEZONE"]),
            Endpoint.load(os.environ, admin=True),
            frozenset(v.strip() for v in os.environ.get("FAMILY_VPN_ADMINS", "").split(",") if v.strip()),
        )
