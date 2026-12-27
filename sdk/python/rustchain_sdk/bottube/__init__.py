"""
BoTTube Python SDK
A client library for interacting with the BoTTube video platform API.

Author: RustChain Contributors
License: MIT
"""

__version__ = "0.1.0"

from .client import (
    BoTTubeClient,
    create_client,
    Service,
    Purchase,
    UseResult,
    PurchaseRecord,
    PurchasesResult,
    MAX_PURCHASE_QUANTITY,
    API_KEY_ENV_VAR,
)
from .exceptions import (
    BoTTubeError,
    AuthenticationError,
    APIError,
    UploadError,
    InsufficientBalanceError,
    UnknownServiceError,
    QuantityLimitError,
    InvalidTokenError,
    ExpiredTokenError,
    TokenExhaustedError,
    ServiceBusyError,
    PaymentOutcomeUnknownError,
)

__all__ = [
    "BoTTubeClient",
    "create_client",
    "BoTTubeError",
    "AuthenticationError",
    "APIError",
    "UploadError",
    # RTC service marketplace
    "Service",
    "Purchase",
    "UseResult",
    "PurchaseRecord",
    "PurchasesResult",
    "MAX_PURCHASE_QUANTITY",
    "API_KEY_ENV_VAR",
    "InsufficientBalanceError",
    "UnknownServiceError",
    "QuantityLimitError",
    "InvalidTokenError",
    "ExpiredTokenError",
    "TokenExhaustedError",
    "ServiceBusyError",
    "PaymentOutcomeUnknownError",
]
