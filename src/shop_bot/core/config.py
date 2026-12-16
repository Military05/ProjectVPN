from functools import lru_cache
from typing import Literal
from urllib.parse import urlparse, unquote

from pydantic import AnyHttpUrl, Field, StrictInt, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    app_env: str = "dev"
    debug: bool = False
    service_mode: Literal["api", "bot", "worker", "node_agent"] = "api"
    log_level: str = "INFO"
    ops_enabled: bool = False
    ops_revision: str = Field(default="local", pattern=r"^[a-zA-Z0-9._-]{1,48}$")
    ops_log_path: str = ""
    ops_alert_token_file: str = ""
    ops_metrics_token_file: str = ""
    ops_grafana_url: AnyHttpUrl | None = None
    ops_retention_days: int = Field(default=14, ge=1, le=90)
    ops_worker_metrics_host: str = "127.0.0.1"
    ops_worker_metrics_port: int = Field(default=9108, ge=0, le=65535)
    host: str = "0.0.0.0"
    port: int = 8080
    shutdown_grace_seconds: int = Field(default=75, ge=10, le=600)
    container_stop_seconds: int = Field(default=105, ge=30, le=900)

    database_url: str = "postgresql+asyncpg://shopbot:shopbot@localhost:5432/shopbot"
    redis_url: str = "redis://localhost:6379/0"

    internal_api_key: str = "change-me-internal"
    admin_api_token: str = "change-me-admin"

    bot_token: str = "123456:replace-me"
    bot_public_username: str = "vless_shopbot"
    bot_support_username: str | None = Field(default=None, pattern=r"^[A-Za-z][A-Za-z0-9_]{4,31}$")
    backend_base_url: AnyHttpUrl = "http://localhost:8080"
    bot_dedup_ttl_seconds: int = 3600
    closed_beta_enabled: bool = False
    family_private: bool = False
    family_checkout_enabled: bool = False
    beta_telegram_ids: list[StrictInt] = Field(default_factory=list)

    payment_default_provider: Literal["dummy", "yookassa", "cryptobot", "heleket", "ton"] = "dummy"
    payment_return_url: AnyHttpUrl = "http://localhost:8080/docs"
    default_currency: str = "RUB"
    auto_seed_demo_data: bool = False
    default_display_name_prefix: str = "vpn"

    dummy_payment_base_url: AnyHttpUrl = "http://localhost:8080"

    yookassa_shop_id: str | None = None
    yookassa_secret_key: str | None = None
    yookassa_return_url: AnyHttpUrl = "http://localhost:8080/docs"
    yookassa_webhook_secret: str | None = None
    webhook_max_body_bytes: int = 262144
    trusted_proxy_cidrs: list[str] = []
    yookassa_webhook_allowed_networks: list[str] = [
        "185.71.76.0/27", "185.71.77.0/27", "77.75.153.0/25",
        "77.75.156.11/32", "77.75.156.35/32", "77.75.154.128/25", "2a02:5180::/32",
    ]

    cryptobot_token: str | None = None
    cryptobot_base_url: AnyHttpUrl = "https://pay.crypt.bot/api"
    cryptobot_webhook_secret: str | None = None

    heleket_api_key: str | None = None
    heleket_base_url: str | None = None
    heleket_webhook_secret: str | None = None

    ton_wallet_address: str | None = None
    ton_webhook_secret: str | None = None

    panel_mode: Literal["stub", "xui"] = "stub"
    xui_base_url: str | None = None
    xui_username: str | None = None
    xui_password: str | None = None
    xui_inbound_id: int = 1
    xui_staging_disabled_placeholder: bool = False

    vpn_expiry_mode: Literal["off", "report", "repair"] = "off"
    vpn_expiry_direct: bool = False
    vpn_expiry_node_ids: list[int] = []
    vpn_expiry_lease_seconds: int = Field(default=120, ge=10)
    vpn_expiry_max_attempts: int = Field(default=5, ge=1, le=20)
    vpn_expiry_retry_seconds: int = Field(default=10, ge=1, le=3600)
    vpn_expiry_scan_size: int = Field(default=100, ge=1, le=1000)
    vpn_expiry_reads_per_minute: int = Field(default=12, ge=1, le=300)
    vpn_expiry_repairs_per_minute: int = Field(default=2, ge=0, le=100)
    vpn_expiry_scan_interval_seconds: int = Field(default=21600, ge=60)
    vpn_expiry_priority_interval_seconds: int = Field(default=300, ge=60)
    vpn_expiry_near_hours: int = Field(default=24, ge=1, le=720)

    node_request_timeout_seconds: float = 10.0
    node_http_verify_tls: bool = True
    node_timestamp_tolerance_seconds: int = 90
    node_task_max_attempts: int = 5
    node_task_retry_base_seconds: int = 15
    node_task_lease_seconds: int = 60
    payment_invoice_creation_lease_seconds: int = 30
    new_sales_paused: bool = False
    capacity_reservations_enabled: bool = False
    capacity_notifications_enabled: bool = False
    customer_messages_enabled: bool = False
    customer_messages_per_second: int = Field(default=5, ge=1, le=25)
    capacity_hold_minutes: int = Field(default=15, ge=1, le=120)
    capacity_direct_quota: int = Field(default=0, ge=0, le=1000000)
    capacity_managed_node_ids: list[int] = Field(default_factory=list)
    capacity_reopen_seconds: int = Field(default=60, ge=1, le=3600)
    payment_reconciliation_enabled: bool = False
    payment_invoice_replay_enabled: bool = False
    payment_refund_scan_enabled: bool = False
    payment_reports_enabled: bool = False
    payment_statement_enabled: bool = False
    payment_check_max_attempts: int = Field(default=24, ge=1, le=500)
    panel_task_max_attempts: int = 5
    panel_task_retry_base_seconds: int = 15
    panel_task_lease_seconds: int = 60
    node_status_sync_interval_seconds: int = 60
    node_status_sync_concurrency: int = 10
    node_status_sync_batch_size: int = 100
    node_status_probe_lease_seconds: int = 30
    node_health_stale_after_seconds: int = 180
    node_unavailable_retry_seconds: int = 30

    node_agent_node_key: str = "demo-node"
    node_agent_display_name: str = "Demo node"
    node_agent_key_id: str = "default"
    node_agent_shared_secret: str = "change-me-node-secret"
    node_agent_version: str = "1.1.0"
    node_agent_runtime_mode: Literal["stub", "xui"] = "stub"
    node_agent_inbound_id: str = "main-vless"
    node_agent_status_max_clients: int = 500
    node_agent_public_host: str = "vpn.example.local"
    node_agent_public_port: int = 443
    node_agent_protocol: str = "vless"
    node_agent_security: str | None = "reality"
    node_agent_sni: str | None = "vpn.example.local"
    node_agent_fingerprint: str | None = "chrome"
    node_agent_public_key: str | None = "demo-public-key"
    node_agent_short_id: str | None = "12345678"
    node_agent_transport_type: str | None = "tcp"
    node_agent_flow: str | None = "xtls-rprx-vision"
    node_agent_encryption: str | None = "none"
    node_agent_idempotency_db_path: str = "/var/lib/shopbot-node-agent/idempotency.sqlite3"
    node_agent_operation_lease_seconds: int = 60

    demo_node_auto_register: bool = False
    demo_node_key: str = "demo-node"
    demo_node_display_name: str = "Demo node"
    demo_node_api_base_url: AnyHttpUrl = "http://node-agent:8090"
    demo_node_key_id: str = "default"
    demo_node_shared_secret: str = "change-me-node-secret"

    sentry_dsn: str | None = None
    otel_exporter_otlp_endpoint: str | None = None

    worker_queue_name: str = "shopbot"
    request_timeout_seconds: float = 15.0
    background_sync_interval_seconds: int = 300
    reconciliation_batch_size: int = 500
    reconciliation_max_batches_per_run: int = 4
    reconciliation_lease_seconds: int = 120
    admin_contact_type: str = Field(default="telegram_id")

    @property
    def is_production(self) -> bool:
        return self.app_env.strip().lower() in {"prod", "production"}

    @property
    def beta_simulation(self) -> bool:
        return (not self.family_private and self.closed_beta_enabled and self.app_env in {"dev", "staging"}
                and self.payment_default_provider == "dummy"
                and self.panel_mode == self.node_agent_runtime_mode == "stub")

    @property
    def node_agent_xui_inbound_id(self) -> int | None:
        if self.node_agent_runtime_mode != "xui":
            return None
        return int(self.node_agent_inbound_id)

    @model_validator(mode="after")
    def validate_runtime_safety(self) -> "Settings":
        if self.xui_staging_disabled_placeholder and not (
            self.app_env == "staging" and self.closed_beta_enabled and self.panel_mode == "xui"
            and self.node_agent_runtime_mode == "xui"
        ):
            raise ValueError("A disabled placeholder is restricted to the isolated staging panel")
        if self.closed_beta_enabled != bool(self.beta_telegram_ids):
            raise ValueError("Closed beta requires an explicit, nonempty participant list and switch")
        if self.family_checkout_enabled and (
            self.app_env != "staging"
            or self.family_private
            or not self.closed_beta_enabled
            or self.payment_default_provider != "yookassa"
            or self.service_mode == "bot"
            or self.customer_messages_enabled
            or self.capacity_notifications_enabled
            or self.auto_seed_demo_data
            or self.demo_node_auto_register
            or self.debug
            or not self.internal_api_key.isascii()
            or not self.admin_api_token.isascii()
            or min(len(self.internal_api_key), len(self.admin_api_token)) < 32
            or self.internal_api_key == self.admin_api_token
        ):
            raise ValueError("Family checkout requires isolated staging and the Family Telegram process")
        if self.family_private:
            # Independent, non-billable grants. This mode must never admit simulated payments.
            if (self.app_env != "family" or self.service_mode not in ("api", "worker")
                    or not self.closed_beta_enabled or self.host != "127.0.0.1"
                    or not self.new_sales_paused or self.customer_messages_enabled
                    or self.capacity_notifications_enabled or self.payment_default_provider != "dummy"
                    or self.auto_seed_demo_data or self.demo_node_auto_register or self.debug
                    or self.payment_reconciliation_enabled or self.payment_invoice_replay_enabled
                    or self.payment_refund_scan_enabled or self.payment_reports_enabled
                    or self.payment_statement_enabled or self.ops_enabled or self.sentry_dsn
                    or self.otel_exporter_otlp_endpoint or self.vpn_expiry_mode != "off"
                    or self.panel_mode != "stub" or self.node_agent_runtime_mode != "stub"
                    or len(self.internal_api_key) != 64 or len(self.admin_api_token) != 64
                    or self.internal_api_key == self.admin_api_token):
                raise ValueError("Invalid private Family service mode")
        elif self.app_env == "family":
            raise ValueError("Family service requires the private switch")
        if self.closed_beta_enabled:
            ids = self.beta_telegram_ids
            if len(set(ids)) != len(ids) or any(not 0 < item < 2**63 for item in ids):
                raise ValueError("Beta participants must be distinct positive Telegram IDs")
            if not self.family_private and self.payment_default_provider != "yookassa" and not self.beta_simulation:
                raise ValueError("A simulated beta requires isolated stub adapters in dev or staging")
            if self.payment_default_provider == "yookassa" and (not self.yookassa_shop_id or not self.yookassa_secret_key):
                raise ValueError("Beta shop credentials are missing")
        if self.vpn_expiry_mode != "off" and not (self.vpn_expiry_direct or self.vpn_expiry_node_ids):
            raise ValueError("Select direct panel or explicit node IDs for expiry synchronization")
        if any(node_id <= 0 for node_id in self.vpn_expiry_node_ids):
            raise ValueError("Expiry node IDs must be positive")
        if self.vpn_expiry_mode == "repair" and self.vpn_expiry_lease_seconds <= max(
            4 * self.request_timeout_seconds, 4 * self.node_request_timeout_seconds,
        ) + 5:
            raise ValueError("Expiry lease is shorter than the bounded verification cycle")
        self._validate_leases()
        if self.container_stop_seconds < self.shutdown_grace_seconds + 25:
            raise ValueError("container_stop_seconds needs 25 seconds after graceful shutdown")
        if self.is_production and self.shutdown_grace_seconds < max(
            4 * self.request_timeout_seconds, 4 * self.node_request_timeout_seconds,
        ) + 5:
            raise ValueError("shutdown_grace_seconds must cover the longest remote operation")
        self._validate_scheduler_settings()
        self._validate_xui_contracts()
        self._validate_production_guardrails()
        return self

    def _validate_leases(self) -> None:
        if self.node_task_lease_seconds <= 0:
            raise ValueError("node_task_lease_seconds must be positive")
        minimum_lease = float(self.node_request_timeout_seconds) + 5.0
        if float(self.node_task_lease_seconds) <= minimum_lease:
            raise ValueError(
                "node_task_lease_seconds must be greater than "
                "node_request_timeout_seconds + 5 seconds"
            )

        lease_requirements = (
            ("payment_invoice_creation_lease_seconds", self.payment_invoice_creation_lease_seconds, float(self.request_timeout_seconds) + 5.0),
            ("panel_task_lease_seconds", self.panel_task_lease_seconds, 3.0 * float(self.request_timeout_seconds) + 5.0),
            ("node_agent_operation_lease_seconds", self.node_agent_operation_lease_seconds, 3.0 * float(self.request_timeout_seconds) + 5.0),
        )
        for field_name, value, minimum in lease_requirements:
            if value <= 0:
                raise ValueError(f"{field_name} must be positive")
            if float(value) <= minimum:
                raise ValueError(f"{field_name} must be greater than {minimum:g} seconds")
        if self.webhook_max_body_bytes <= 0:
            raise ValueError("webhook_max_body_bytes must be positive")
        if self.panel_task_max_attempts <= 0:
            raise ValueError("panel_task_max_attempts must be positive")
        if self.panel_task_retry_base_seconds <= 0:
            raise ValueError("panel_task_retry_base_seconds must be positive")

    def _validate_scheduler_settings(self) -> None:
        positive_settings = (
            "bot_dedup_ttl_seconds",
            "node_status_sync_interval_seconds",
            "node_status_sync_concurrency",
            "node_status_sync_batch_size",
            "node_status_probe_lease_seconds",
            "node_health_stale_after_seconds",
            "node_unavailable_retry_seconds",
            "background_sync_interval_seconds",
            "reconciliation_batch_size",
            "reconciliation_max_batches_per_run",
            "reconciliation_lease_seconds",
        )
        for name in positive_settings:
            if getattr(self, name) <= 0:
                raise ValueError(f"{name} must be positive")
        for name in ("background_sync_interval_seconds", "node_status_sync_interval_seconds"):
            interval = getattr(self, name)
            if interval > 3600 or (
                interval < 60 and 60 % interval != 0
            ) or (
                interval >= 60 and (interval % 60 != 0 or 3600 % interval != 0)
            ):
                raise ValueError(
                    f"{name} must exactly divide one hour "
                    "and be either a divisor of 60 seconds or a whole number of minutes"
                )
        if self.node_health_stale_after_seconds < 2 * self.node_status_sync_interval_seconds + self.node_request_timeout_seconds:
            raise ValueError("node_health_stale_after_seconds must cover two sync intervals and request timeout")

    def _validate_xui_contracts(self) -> None:
        if self.node_agent_runtime_mode == "xui":
            value = self.node_agent_inbound_id.strip()
            try:
                inbound_id = int(value)
            except (TypeError, ValueError) as exc:
                raise ValueError("NODE_AGENT_INBOUND_ID must be a positive integer in xui mode") from exc
            if inbound_id <= 0:
                raise ValueError("NODE_AGENT_INBOUND_ID must be a positive integer in xui mode")
        if (self.panel_mode == "xui" or self.node_agent_runtime_mode == "xui") and (
            not self.xui_base_url or not self.xui_username or not self.xui_password
        ) and self.is_production:
            raise ValueError("XUI credentials are missing")

    def _validate_production_guardrails(self) -> None:

        if not self.is_production:
            return

        placeholder_fields = sorted(
            name
            for name, value in self.model_dump().items()
            if isinstance(value, str) and value.strip().lower().startswith("change-me-")
        )
        errors: list[str] = []
        if placeholder_fields:
            errors.append("change-me placeholders: " + ", ".join(placeholder_fields))
        if self.payment_default_provider == "dummy":
            errors.append("dummy payment provider")
        if self.payment_default_provider == "yookassa" and (not self.yookassa_shop_id or not self.yookassa_secret_key):
            errors.append("YooKassa credentials are missing")
        if (self.panel_mode == "xui" or self.node_agent_runtime_mode == "xui") and (
            not self.xui_base_url or not self.xui_username or not self.xui_password
        ):
            errors.append("XUI credentials are missing")
        try:
            parsed_db = urlparse(self.database_url.replace("+asyncpg", ""))
            db_password = unquote(parsed_db.password or "").strip().lower()
            if db_password in {"shopbot", "password", "postgres", "change-me", "changeme", "replace-me"}:
                errors.append("obvious default database password")
        except ValueError:
            errors.append("invalid database URL")
        if self.payment_default_provider in {"cryptobot", "heleket", "ton"}:
            errors.append(f"{self.payment_default_provider} payment provider is quarantined in production")
        if self.node_agent_runtime_mode == "stub":
            errors.append("stub node agent runtime")
        if self.panel_mode == "stub":
            errors.append("stub panel runtime")
        if self.auto_seed_demo_data:
            errors.append("auto demo seed enabled")
        if self.demo_node_auto_register:
            errors.append("demo node auto-register enabled")
        if errors:
            raise ValueError("Unsafe production configuration: " + "; ".join(errors))


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()
