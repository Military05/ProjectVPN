class ShopBotError(Exception):
    """Base application error."""


class NotFoundError(ShopBotError):
    """Requested entity was not found."""


class ConflictError(ShopBotError):
    """Requested state transition conflicts with existing data."""


class OfferChanged(ConflictError):
    """The confirmed price or duration no longer applies."""


class SalesPaused(ConflictError):
    """New purchases are temporarily suspended. Existing access is maintained."""


class CapacityUnavailable(ConflictError):
    """No slot can be reserved. No invoice request was sent."""


class ValidationError(ShopBotError):
    """Business validation error."""


class WebhookAuthenticationError(ShopBotError):
    """Incoming payment webhook authenticity could not be established."""


class WebhookPayloadError(ShopBotError):
    """Incoming payment webhook payload is malformed or unusable."""


class PaymentEventUnavailable(ShopBotError):
    """The previous schema still reserves this key for another provider."""
