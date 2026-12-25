"""
RustChain SDK Exceptions
Typed exceptions for all error conditions in the RustChain SDK.
"""

from typing import Optional, Any, Dict


class RustChainError(Exception):
    """Base exception for all RustChain SDK errors."""

    def __init__(self, message: str, details: Optional[Dict[str, Any]] = None):
        super().__init__(message)
        self.message = message
        self.details = details or {}

    def __repr__(self) -> str:
        return f"{self.__class__.__name__}({self.message!r})"


class ConnectionError(RustChainError):
    """Raised when connection to the RustChain node fails."""

    def __init__(self, message: str, details: Optional[Dict[str, Any]] = None):
        super().__init__(message, details)


class APIError(RustChainError):
    """Raised when an API request fails (non-2xx response)."""

    def __init__(
        self,
        message: str,
        status_code: Optional[int] = None,
        response_body: Optional[Dict[str, Any]] = None,
    ):
        super().__init__(message)
        self.status_code = status_code
        self.response_body = response_body or {}

    def __repr__(self) -> str:
        return f"APIError({self.message!r}, status_code={self.status_code})"


class ResponseLostError(ConnectionError):
    """Raised when a request was sent but no usable reply arrived.

    A read timeout, a dropped connection, or a protocol error after
    submission: unlike a plain connection failure (the request never
    reached the node) and unlike an APIError (the node answered and
    rejected it), the outcome here is genuinely unknown -- the node
    may have processed the request before the reply was lost. On the
    transfer path that difference decides whether a retry is safe.
    """

    pass


class NonJSONResponseError(APIError):
    """Raised when a 2xx response body is not JSON.

    Distinct from a plain APIError so callers can tell "the endpoint
    answered, but not as a RustChain node" apart from a node-reported
    error -- on the transfer path that difference decides whether the
    outcome is merely failed or genuinely unknown.
    """

    pass


class TransferResultUnknownError(APIError):
    """Raised when a signed transfer was submitted but its result is unknown.

    The node (or something in front of it) answered the submission with
    a non-JSON body or an HTTP 5xx, or no usable reply arrived at all
    (read timeout, dropped connection, protocol error), so there is no
    confirmation
    either way: the transfer may or may not have been accepted.
    Callers must check the sender balance before retrying -- a retry signs a brand-new
    transfer and could pay twice.
    """

    pass


class AuthenticationError(RustChainError):
    """Raised when authentication or authorization fails."""

    pass


class ValidationError(RustChainError):
    """Raised when input validation fails (bad address, amount, etc.)."""

    pass


class WalletError(RustChainError):
    """Raised for wallet-related errors (creation, signing, import/export)."""

    pass


class AttestationError(RustChainError):
    """Raised for attestation-related errors."""

    pass


class GovernanceError(RustChainError):
    """Raised for governance-related errors (proposals, votes)."""

    pass


class HealthError(RustChainError):
    """Raised when the node health check fails."""

    pass


class EpochError(RustChainError):
    """Raised when epoch operations fail."""

    pass


class TransferError(RustChainError):
    """Raised when a transfer fails."""

    pass


class RPCError(RustChainError):
    """Raised when a generic RPC call fails."""

    def __init__(
        self,
        method: str,
        message: Optional[str] = None,
        details: Optional[Dict[str, Any]] = None,
    ):
        if message is None:
            message = method
            method = "rpc"
        super().__init__(message, details)
        self.method = method
