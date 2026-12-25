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
    """HTTP 503: the service gateway asked the caller to retry."""

    def __init__(self, message: str, endpoint: Optional[str] = None):
        super().__init__(message, status_code=503, endpoint=endpoint)
