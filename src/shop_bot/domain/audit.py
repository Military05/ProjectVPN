from enum import StrEnum


class AuditEventName(StrEnum):
    PILOT_SUPPORT = "pilot_support"
    PILOT_SALES = "pilot_sales"
    PLAN_CHANGED = "plan_changed"
    CAPACITY_SALES = "capacity_sales"
    CAPACITY_COMPENSATED = "capacity_compensated"
    DELIVERY_CHOICE = "delivery_choice"
    SUBSCRIPTION_ACTIVATED = "subscription_activated"
    SUBSCRIPTION_ENDED = "subscription_ended"
    PAYMENT_MANUALLY_SETTLED = "payment_manually_settled"
    REFUND_REQUEST_RECORDED = "refund_request_recorded"
    REFUND_REQUEST_CHECKED = "refund_request_checked"
    FINANCE_CASE_ACTION = "finance_case_action"
    FINANCE_DUTY_ALERT = "finance_duty_alert"
    PAYMENT_FAILED = "payment_failed"
    PAYMENT_EXPIRED = "payment_expired"
    PAYMENT_CANCELLED = "payment_cancelled"
    REFUND_ENTITLEMENT_RECONCILIATION_REQUIRED = (
        "refund_entitlement_reconciliation_required"
    )
    VPN_EXPIRY_CHECK_REQUESTED = "vpn_expiry_check_requested"
    VPN_EXPIRY_RETRY_REQUESTED = "vpn_expiry_retry_requested"
    VPN_EXPIRY_RECOVERY_STARTED = "vpn_expiry_recovery_started"
    VPN_CONFIGURATION_CREATED = "vpn_configuration_created"
    VPN_CONFIGURATION_ACTIVATED = "vpn_configuration_activated"
    VPN_CONFIGURATION_REVOKED = "vpn_configuration_revoked"


class AuditAggregateType(StrEnum):
    PILOT = "pilot"
    CAPACITY_POOL = "capacity_pool"
    SUBSCRIPTION = "subscription"
    PAYMENT_CASE = "payment_case"
    PAYMENT_ORDER = "payment_order"
    VPN_CONFIGURATION = "vpn_configuration"
