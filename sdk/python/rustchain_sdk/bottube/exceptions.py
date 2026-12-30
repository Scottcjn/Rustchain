"""
BoTTube SDK Exceptions
"""

from typing import Optional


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


class RtcServiceError(BoTTubeError):
    """Base class for BoTTube RTC service spending errors."""

    def __init__(self, message: str, status_code: Optional[int] = None, endpoint: Optional[str] = None):
        super().__init__(message)
        self.status_code = status_code
        self.endpoint = endpoint


class InsufficientBalanceError(RtcServiceError):
    """HTTP 402 / insufficient RTC balance for the requested purchase."""


class UnknownServiceError(RtcServiceError):
    """The requested service_key does not exist on the node."""


class QuantityCapError(RtcServiceError):
    """Requested quantity exceeds the server-side per-purchase cap."""


class TokenExpiredError(RtcServiceError):
    """The service_token has expired (or was already spent)."""


class PriceMismatchError(RtcServiceError):
    """The listed price no longer matches the price the caller expected.

    Raised by ``pay()`` before any purchase request is sent.
    """
