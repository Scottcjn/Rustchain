"""
BoTTube SDK Exceptions
"""

from decimal import Decimal
from typing import List, Optional


class BoTTubeError(Exception):
    """Base exception for BoTTube SDK"""
    pass


class AuthenticationError(BoTTubeError):
    """Authentication related errors"""
    pass


class APIError(BoTTubeError):
    """API request errors"""
    def __init__(self, message: str, status_code: Optional[int] = None, endpoint: Optional[str] = None):
        super().__init__(message)
        self.status_code = status_code
        self.endpoint = endpoint


class UploadError(BoTTubeError):
    """Video upload related errors"""
    def __init__(self, message: str, validation_errors: Optional[list] = None):
        super().__init__(message)
        self.validation_errors = validation_errors or []


# ---------------------------------------------------------------------------
# RTC service marketplace errors (/api/rtc/*)
# ---------------------------------------------------------------------------

class InsufficientBalanceError(APIError):
    """HTTP 402: the agent's RTC balance cannot cover the purchase.

    Amounts are exact ``Decimal`` RTC values parsed from the server's
    ``balance`` / ``cost`` / ``need`` fields.
    """

    def __init__(
        self,
        message: str,
        balance: Optional[Decimal] = None,
        cost: Optional[Decimal] = None,
        need: Optional[Decimal] = None,
        endpoint: Optional[str] = None,
    ):
        super().__init__(message, status_code=402, endpoint=endpoint)
        self.balance = balance
        self.cost = cost
        self.need = need


class UnknownServiceError(APIError):
    """The requested ``service_key`` is not in the BoTTube catalog."""

    def __init__(
        self,
        message: str,
        service_key: Optional[str] = None,
        available: Optional[List[str]] = None,
        endpoint: Optional[str] = None,
    ):
        super().__init__(message, status_code=400, endpoint=endpoint)
        self.service_key = service_key
        self.available = available or []


class QuantityLimitError(APIError):
    """Purchase quantity is not an integer in the server's accepted range."""

    def __init__(
        self,
        message: str,
        quantity: object = None,
        max_quantity: Optional[int] = None,
        endpoint: Optional[str] = None,
    ):
        super().__init__(message, status_code=400, endpoint=endpoint)
        self.quantity = quantity
        self.max_quantity = max_quantity


class InvalidTokenError(APIError):
    """HTTP 404: the service token is unknown (never existed or already gone)."""

    def __init__(self, message: str, endpoint: Optional[str] = None):
        super().__init__(message, status_code=404, endpoint=endpoint)


class ExpiredTokenError(APIError):
    """HTTP 410: the service token's TTL has elapsed."""

    def __init__(self, message: str, endpoint: Optional[str] = None):
        super().__init__(message, status_code=410, endpoint=endpoint)


class TokenExhaustedError(APIError):
    """HTTP 410: the service token has no uses remaining."""

    def __init__(self, message: str, endpoint: Optional[str] = None):
        super().__init__(message, status_code=410, endpoint=endpoint)


class ServiceBusyError(APIError):
    """HTTP 503: the service gateway asked the caller to retry.

    Never raised for ``POST /api/rtc/pay``: a 5xx there is ambiguous (the
    debit may already have happened), so ``pay()`` raises
    :class:`PaymentOutcomeUnknownError` instead.
    """

    def __init__(self, message: str, endpoint: Optional[str] = None):
        super().__init__(message, status_code=503, endpoint=endpoint)


class PaymentOutcomeUnknownError(APIError):
    """``POST /api/rtc/pay`` failed ambiguously: the RTC may be spent.

    Raised on a timeout, connection reset, HTTP 408/5xx, or a 200 whose
    body cannot yield a service token. The payment may have gone
    through, so retrying ``pay()`` blindly can debit twice. Check
    ``services purchases`` (``client.purchases()``) before retrying.

    Attributes:
        service_key: The service that was being bought.
        quantity: The quantity that was being bought.
        raw_body: The raw response body (``str``) or parsed body
            (``dict``) when one was received, else ``None``. May contain
            the service token; it is never included in ``str(error)``.
        service_token: The service token recovered from the response
            body when one could be extracted, else ``None``. Bearer
            credential: store it, never log it.
        cause: Short description of the underlying failure.
    """

    def __init__(
        self,
        message: str,
        service_key: Optional[str] = None,
        quantity: Optional[int] = None,
        status_code: Optional[int] = None,
        endpoint: Optional[str] = "/api/rtc/pay",
        raw_body: object = None,
        service_token: Optional[str] = None,
        cause: Optional[str] = None,
    ):
        super().__init__(message, status_code=status_code, endpoint=endpoint)
        self.service_key = service_key
        self.quantity = quantity
        self.raw_body = raw_body
        self.service_token = service_token
        self.cause = cause
