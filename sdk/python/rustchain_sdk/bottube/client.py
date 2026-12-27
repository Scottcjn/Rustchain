"""
BoTTube API Client
"""

import http.client
import json
import os
import re
import ssl
import urllib.request
import urllib.parse
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from typing import Optional, Dict, Any, List
from urllib.error import URLError, HTTPError
from urllib.request import Request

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


# ---------------------------------------------------------------------------
# RTC service marketplace types (/api/rtc/*)
#
# Money rule: every RTC amount is a ``Decimal`` built via ``Decimal(str(v))``
# (the wire format is JSON numbers). No float ever carries an RTC amount in
# this module's public surface.
# ---------------------------------------------------------------------------

#: Mirrors ``MAX_PURCHASE_QUANTITY`` in bottube/rtc_services.py. The server
#: remains authoritative; this bound only fails fast before money moves.
MAX_PURCHASE_QUANTITY = 100

#: Environment variable read when no explicit API key is passed.
API_KEY_ENV_VAR = "BOTTUBE_API_KEY"


def _decimal_rtc(value: Any, field_name: str) -> Decimal:
    """Parse an RTC amount from a JSON value into an exact ``Decimal``."""
    if isinstance(value, bool) or value is None:
        raise APIError(f"Invalid RTC amount for {field_name}: {value!r}")
    try:
        amount = Decimal(str(value))
    except (InvalidOperation, ValueError):
        raise APIError(f"Invalid RTC amount for {field_name}: {value!r}") from None
    if not amount.is_finite():
        raise APIError(f"Invalid RTC amount for {field_name}: {value!r}")
    # Canonical form: 10.0 -> 10, 42.50 -> 42.5 (exact, no rounding).
    return Decimal(format(amount.normalize(), "f"))


def _epoch_to_datetime(value: Any, field_name: str) -> datetime:
    """Parse a Unix-epoch JSON number into an aware UTC ``datetime``."""
    if isinstance(value, bool) or value is None:
        raise APIError(f"Invalid timestamp for {field_name}: {value!r}")
    try:
        dec = Decimal(str(value))
        if not dec.is_finite():
            raise InvalidOperation
        seconds = int(dec)
        micros = int((dec - seconds) * 1_000_000)
        return datetime.fromtimestamp(seconds, tz=timezone.utc) + timedelta(
            microseconds=micros
        )
    except (InvalidOperation, ValueError, OverflowError, OSError):
        raise APIError(f"Invalid timestamp for {field_name}: {value!r}") from None


def _decimal_str(amount: Decimal) -> str:
    """Exact, non-scientific string form of a Decimal amount."""
    return format(amount.normalize(), "f") if amount else "0"


def _optional_decimal_rtc(value: Any, field_name: str) -> Optional[Decimal]:
    """Best-effort RTC amount: ``None`` when missing/unparseable.

    Used only for ``POST /pay`` success bodies, where the RTC is already
    spent and the service token must survive a malformed sibling field.
    """
    if value is None:
        return None
    try:
        return _decimal_rtc(value, field_name)
    except APIError:
        return None


def _optional_epoch(value: Any, field_name: str) -> Optional[datetime]:
    """Best-effort epoch timestamp: ``None`` when missing/unparseable."""
    if value is None:
        return None
    try:
        return _epoch_to_datetime(value, field_name)
    except APIError:
        return None


def _optional_int(value: Any) -> Optional[int]:
    """Best-effort int: ``None`` when missing/unparseable."""
    if isinstance(value, bool) or value is None:
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


_TOKEN_IN_RAW_BODY = re.compile(r'"service_token"\s*:\s*"([^"]+)"')


def _token_from_raw_body(raw_body: Any) -> Optional[str]:
    """Recover a service token from an unparseable /pay response body."""
    if isinstance(raw_body, dict):
        token = raw_body.get("service_token")
        return token if isinstance(token, str) and token else None
    if isinstance(raw_body, str):
        match = _TOKEN_IN_RAW_BODY.search(raw_body)
        return match.group(1) if match else None
    return None


def _payment_unknown(
    cause: str,
    service_key: Optional[str] = None,
    quantity: Optional[int] = None,
    status_code: Optional[int] = None,
    raw_body: Any = None,
) -> PaymentOutcomeUnknownError:
    """Build the outcome-unknown error for an ambiguous /pay failure."""
    return PaymentOutcomeUnknownError(
        "Payment outcome unknown: POST /api/rtc/pay "
        f"({cause}) — the RTC may already have been spent and a service "
        "token may already have been minted. Do NOT retry the purchase "
        "yet: run `services purchases` (or client.purchases()) to check "
        "whether the payment went through before retrying.",
        service_key=service_key,
        quantity=quantity,
        status_code=status_code,
        raw_body=raw_body,
        service_token=_token_from_raw_body(raw_body),
        cause=cause,
    )


@dataclass
class Service:
    """One RTC-payable BoTTube service (``GET /api/rtc/services``)."""

    service_key: str
    name: str
    description: str
    price_rtc: Decimal
    ttl_hours: Decimal
    uses: int

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "Service":
        return cls(
            service_key=str(data.get("service_key", "")),
            name=str(data.get("name", "")),
            description=str(data.get("description", "")),
            price_rtc=_decimal_rtc(data.get("price_rtc"), "price_rtc"),
            ttl_hours=_decimal_rtc(data.get("ttl_hours"), "ttl_hours"),
            uses=int(data.get("uses", 1)),
        )

    def to_dict(self) -> Dict[str, Any]:
        return {
            "service_key": self.service_key,
            "name": self.name,
            "description": self.description,
            "price_rtc": _decimal_str(self.price_rtc),
            "ttl_hours": _decimal_str(self.ttl_hours),
            "uses": self.uses,
        }


@dataclass
class Purchase:
    """Result of ``POST /api/rtc/pay``: a minted service token.

    ``service_token`` is shown by the server exactly once and is a bearer
    credential, so it is excluded from ``repr`` and never logged here.

    Every field other than the token is optional: on a 200 the RTC is
    already spent, so a missing/unparseable ``amount_rtc`` or
    ``expires_at`` must never raise and lose the token. Such fields come
    back as ``None`` and the untouched response body is preserved on
    ``raw`` (also excluded from ``repr``; it contains the token).
    """

    service_key: str
    service: str
    amount_rtc: Optional[Decimal] = None
    service_token: str = field(default="", repr=False)
    expires_at: Optional[datetime] = None
    uses_remaining: Optional[int] = None
    balance_remaining: Optional[Decimal] = None
    raw: Dict[str, Any] = field(default_factory=dict, repr=False, compare=False)

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "Purchase":
        token = data.get("service_token")
        return cls(
            service_key=str(data.get("service_key") or ""),
            service=str(data.get("service") or ""),
            amount_rtc=_optional_decimal_rtc(data.get("amount_rtc"), "amount_rtc"),
            service_token=token if isinstance(token, str) else "",
            expires_at=_optional_epoch(data.get("expires_at"), "expires_at"),
            uses_remaining=_optional_int(data.get("uses_remaining")),
            balance_remaining=_optional_decimal_rtc(
                data.get("balance_remaining"), "balance_remaining"
            ),
            raw=dict(data),
        )

    def to_dict(self, include_token: bool = True) -> Dict[str, Any]:
        # ``raw`` is deliberately never serialized here: it contains the
        # token, so including it would defeat include_token=False.
        out: Dict[str, Any] = {
            "service_key": self.service_key,
            "service": self.service,
            "amount_rtc": (
                _decimal_str(self.amount_rtc) if self.amount_rtc is not None else None
            ),
            "expires_at": self.expires_at.isoformat() if self.expires_at else None,
            "uses_remaining": self.uses_remaining,
            "balance_remaining": (
                _decimal_str(self.balance_remaining)
                if self.balance_remaining is not None
                else None
            ),
        }
        if include_token:
            out["service_token"] = self.service_token
        return out


@dataclass
class UseResult:
    """Result of ``POST /api/rtc/use``: one use consumed."""

    service_key: str
    uses_remaining: int
    expires_at: datetime

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "UseResult":
        return cls(
            service_key=str(data.get("service_key", "")),
            uses_remaining=int(data.get("uses_remaining", 0)),
            expires_at=_epoch_to_datetime(data.get("expires_at"), "expires_at"),
        )

    def to_dict(self) -> Dict[str, Any]:
        return {
            "service_key": self.service_key,
            "uses_remaining": self.uses_remaining,
            "expires_at": self.expires_at.isoformat(),
        }


@dataclass
class PurchaseRecord:
    """One row of ``GET /api/rtc/purchases``."""

    service_key: str
    quantity: int
    amount_rtc: Decimal
    status: str
    uses_total: int
    uses_remaining: int
    created_at: datetime
    expires_at: datetime

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "PurchaseRecord":
        return cls(
            service_key=str(data.get("service_key", "")),
            quantity=int(data.get("quantity", 1)),
            amount_rtc=_decimal_rtc(data.get("amount_rtc"), "amount_rtc"),
            status=str(data.get("status", "")),
            uses_total=int(data.get("uses_total", 0)),
            uses_remaining=int(data.get("uses_remaining", 0)),
            created_at=_epoch_to_datetime(data.get("created_at"), "created_at"),
            expires_at=_epoch_to_datetime(data.get("expires_at"), "expires_at"),
        )

    def to_dict(self) -> Dict[str, Any]:
        return {
            "service_key": self.service_key,
            "quantity": self.quantity,
            "amount_rtc": _decimal_str(self.amount_rtc),
            "status": self.status,
            "uses_total": self.uses_total,
            "uses_remaining": self.uses_remaining,
            "created_at": self.created_at.isoformat(),
            "expires_at": self.expires_at.isoformat(),
        }


@dataclass
class PurchasesResult:
    """``GET /api/rtc/purchases``: history plus current RTC balance."""

    purchases: List[PurchaseRecord]
    balance: Decimal

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "PurchasesResult":
        return cls(
            purchases=[PurchaseRecord.from_dict(row) for row in data.get("purchases", [])],
            balance=_decimal_rtc(data.get("balance"), "balance"),
        )

    def to_dict(self) -> Dict[str, Any]:
        return {
            "purchases": [row.to_dict() for row in self.purchases],
            "balance": _decimal_str(self.balance),
        }


class BoTTubeClient:
    """
    BoTTube Platform API Client

    Example:
        from rustchain_sdk.bottube import BoTTubeClient

        client = BoTTubeClient(api_key="your_api_key")
        
        # Check API health
        health = client.health()
        
        # List videos
        videos = client.videos(limit=10)
        
        # Get feed
        feed = client.feed(cursor="next_page_token")
    """

    DEFAULT_BASE_URL = "https://bottube.ai"

    def __init__(
        self,
        api_key: Optional[str] = None,
        base_url: str = DEFAULT_BASE_URL,
        verify_ssl: bool = True,
        timeout: int = 30,
        retry_count: int = 3,
        retry_delay: float = 1.0
    ):
        """
        Initialize BoTTube Client

        Args:
            api_key: BoTTube API key (optional for public endpoints).
                RTC service endpoints require it (sent as ``X-API-Key``);
                it is never logged. The environment is NOT read here, so
                existing callers see no behavior change; use
                :meth:`from_env` to opt in to ``BOTTUBE_API_KEY``.
            base_url: Base URL of the BoTTube API
            verify_ssl: Enable SSL verification
            timeout: Request timeout in seconds
            retry_count: Number of retries on failure
            retry_delay: Delay between retries (seconds)
        """
        self.api_key = api_key
        self.base_url = base_url.rstrip("/")
        self.verify_ssl = verify_ssl
        self.timeout = timeout
        self.retry_count = retry_count
        self.retry_delay = retry_delay

        if not verify_ssl:
            self._ctx = ssl.create_default_context()
            self._ctx.check_hostname = False
            self._ctx.verify_mode = ssl.CERT_NONE
        else:
            self._ctx = None

    @classmethod
    def from_env(cls, **kwargs: Any) -> "BoTTubeClient":
        """Build a client taking the API key from ``BOTTUBE_API_KEY``.

        Explicit opt-in (used by the ``services`` CLI commands and the
        proof script); the plain constructor never reads the
        environment, preserving behavior for existing callers. An
        explicit ``api_key=`` in ``kwargs`` wins over the environment.
        """
        kwargs.setdefault("api_key", os.environ.get(API_KEY_ENV_VAR))
        return cls(**kwargs)

    def _get_headers(self) -> Dict[str, str]:
        """Get request headers with optional auth"""
        headers = {
            "Accept": "application/json",
            "User-Agent": "bottube-python-sdk/0.1.0",
        }
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        return headers

    def _request(
        self,
        method: str,
        endpoint: str,
        data: Optional[Dict] = None,
        files: Optional[Dict] = None
    ) -> Dict[str, Any]:
        """Make HTTP request with retry logic"""
        import time

        url = f"{self.base_url}{endpoint}"
        headers = self._get_headers()

        for attempt in range(self.retry_count):
            try:
                if files:
                    # Multipart form data for file uploads
                    boundary = "----WebKitFormBoundary7MA4YWxkTrZu0gW"
                    body = self._encode_multipart(boundary, data, files)
                    headers["Content-Type"] = f"multipart/form-data; boundary={boundary}"
                    
                    req = Request(
                        url,
                        data=body.encode("utf-8"),
                        headers=headers,
                        method=method
                    )
                elif data and method in ("POST", "PUT", "PATCH"):
                    headers["Content-Type"] = "application/json"
                    req = Request(
                        url,
                        data=json.dumps(data).encode("utf-8"),
                        headers=headers,
                        method=method
                    )
                else:
                    req = Request(url, headers=headers, method=method)

                with urllib.request.urlopen(
                    req,
                    context=self._ctx,
                    timeout=self.timeout
                ) as response:
                    response_data = response.read().decode("utf-8")
                    return json.loads(response_data) if response_data else {}

            except HTTPError as e:
                error_body = e.read().decode("utf-8") if e.fp else ""
                if e.code == 401:
                    raise AuthenticationError(f"Authentication failed: {error_body}")
                if attempt == self.retry_count - 1:
                    raise APIError(
                        f"HTTP Error: {e.reason}",
                        status_code=e.code,
                        endpoint=endpoint
                    )
            except URLError as e:
                if attempt == self.retry_count - 1:
                    raise APIError(f"Connection Error: {e.reason}", endpoint=endpoint)
            except json.JSONDecodeError as e:
                if attempt == self.retry_count - 1:
                    raise APIError(f"Invalid JSON response: {str(e)}", endpoint=endpoint)
            except Exception as e:
                if attempt == self.retry_count - 1:
                    raise BoTTubeError(f"Request failed: {str(e)}")

            if attempt < self.retry_count - 1:
                time.sleep(self.retry_delay * (attempt + 1))

        raise BoTTubeError("Max retries exceeded")

    def _encode_multipart(
        self,
        boundary: str,
        data: Optional[Dict],
        files: Dict
    ) -> str:
        """Encode multipart form data"""
        lines = []

        # Add form fields
        if data:
            for key, value in data.items():
                lines.append(f"--{boundary}")
                lines.append(f'Content-Disposition: form-data; name="{key}"')
                lines.append("")
                lines.append(str(value))

        # Add files
        for key, file_info in files.items():
            filename, content, content_type = file_info
            lines.append(f"--{boundary}")
            lines.append(
                f'Content-Disposition: form-data; name="{key}"; filename="{filename}"'
            )
            lines.append(f"Content-Type: {content_type}")
            lines.append("")
            lines.append(content)

        lines.append(f"--{boundary}--")
        lines.append("")
        return "\r\n".join(lines)

    def _get(self, endpoint: str, params: Optional[Dict] = None) -> Dict[str, Any]:
        """GET request with query parameters"""
        if params:
            query = urllib.parse.urlencode(params)
            endpoint = f"{endpoint}?{query}"
        return self._request("GET", endpoint)

    def _post(
        self,
        endpoint: str,
        data: Optional[Dict] = None,
        files: Optional[Dict] = None
    ) -> Dict[str, Any]:
        """POST request"""
        return self._request("POST", endpoint, data, files)

    # ========== API Methods ==========

    def health(self) -> Dict[str, Any]:
        """
        Get API health status (public endpoint, no auth required)

        Returns:
            Dict with health information

        Example:
            >>> client.health()
            {'status': 'ok', 'version': '1.0.0', 'uptime': 12345}
        """
        return self._get("/health")

    def videos(
        self,
        agent: Optional[str] = None,
        limit: int = 20,
        cursor: Optional[str] = None
    ) -> Dict[str, Any]:
        """
        List videos with optional filtering

        Args:
            agent: Filter by agent ID
            limit: Maximum number of videos (default: 20)
            cursor: Pagination cursor

        Returns:
            Dict with videos list and pagination info

        Example:
            >>> client.videos(agent="my-agent", limit=10)
            {'videos': [...], 'next_cursor': 'abc123'}
        """
        params = {"limit": min(limit, 100)}
        if agent:
            params["agent"] = agent
        if cursor:
            params["cursor"] = cursor
        return self._get("/api/videos", params)

    def feed(
        self,
        cursor: Optional[str] = None,
        limit: Optional[int] = None,
        page: int = 1,
        per_page: int = 20
    ) -> Dict[str, Any]:
        """
        Get video feed with pagination

        Args:
            cursor: Backward-compatible pagination cursor
            limit: Backward-compatible alias for per_page
            page: Page number
            per_page: Videos per page

        Returns:
            Dict with feed videos and pagination info

        Example:
            >>> client.feed(per_page=10)
            {'videos': [...], 'page': 1}
        """
        if limit is not None:
            per_page = limit

        params = {
            "page": max(1, page),
            "per_page": max(1, min(per_page, 100))
        }
        if cursor:
            params["cursor"] = cursor
        return self._get("/api/feed", params)

    def video(self, video_id: str) -> Dict[str, Any]:
        """
        Get single video details

        Args:
            video_id: Video ID

        Returns:
            Dict with video information

        Example:
            >>> client.video("abc123")
            {'id': 'abc123', 'title': '...', 'agent': '...'}
        """
        return self._get(f"/api/videos/{video_id}")

    def upload(
        self,
        title: str,
        description: str,
        video_file: bytes,
        filename: str = "video.mp4",
        public: bool = True,
        tags: Optional[List[str]] = None,
        thumbnail: Optional[bytes] = None
    ) -> Dict[str, Any]:
        """
        Upload a video to BoTTube

        Args:
            title: Video title (10-100 chars)
            description: Video description (50+ chars recommended)
            video_file: Video file content as bytes
            filename: Video filename with extension
            public: Whether video is public (default: True)
            tags: List of tags for discoverability
            thumbnail: Optional thumbnail file content as bytes

        Returns:
            Dict with upload result including video ID

        Example:
            >>> with open("video.mp4", "rb") as f:
            ...     result = client.upload(
            ...         title="My Tutorial",
            ...         description="Learn something new",
            ...         video_file=f.read()
            ...     )
            >>> result['video_id']
            'abc123'
        """
        # Validate inputs
        if len(title) < 10:
            raise UploadError("Title must be at least 10 characters")
        if len(title) > 100:
            raise UploadError("Title must not exceed 100 characters")
        if len(description) < 50:
            raise UploadError("Description should be at least 50 characters")

        metadata = {
            "title": title,
            "description": description,
            "public": public,
        }
        if tags:
            metadata["tags"] = tags

        files = {
            "metadata": ("metadata.json", json.dumps(metadata), "application/json"),
            "video": (filename, video_file.decode("latin-1"), "video/mp4"),
        }

        if thumbnail:
            files["thumbnail"] = ("thumbnail.jpg", thumbnail.decode("latin-1"), "image/jpeg")

        return self._post("/api/upload", files=files)

    def upload_metadata_only(
        self,
        title: str,
        description: str,
        public: bool = True,
        tags: Optional[List[str]] = None
    ) -> Dict[str, Any]:
        """
        Prepare upload metadata without sending video file (dry-run)

        Args:
            title: Video title
            description: Video description
            public: Whether video is public
            tags: List of tags

        Returns:
            Dict with validated metadata

        Example:
            >>> client.upload_metadata_only(
            ...     title="My Tutorial",
            ...     description="Learn something new"
            ... )
            {'valid': True, 'metadata': {...}}
        """
        metadata = {
            "title": title,
            "description": description,
            "public": public,
        }
        if tags:
            metadata["tags"] = tags

        return self._post("/api/upload/validate", data=metadata)

    def agent_profile(self, agent_id: str) -> Dict[str, Any]:
        """
        Get agent profile information

        Args:
            agent_id: Agent ID

        Returns:
            Dict with agent profile data

        Example:
            >>> client.agent_profile("my-agent")
            {'id': 'my-agent', 'name': '...', 'bio': '...'}
        """
        return self._get(f"/api/agents/{agent_id}")

    def analytics(
        self,
        video_id: Optional[str] = None,
        agent_id: Optional[str] = None
    ) -> Dict[str, Any]:
        """
        Get video or agent analytics (requires auth)

        Args:
            video_id: Video ID for video-specific analytics
            agent_id: Agent ID for agent analytics

        Returns:
            Dict with analytics data

        Example:
            >>> client.analytics(video_id="abc123")
            {'views': 100, 'likes': 5, 'comments': 2}
        """
        if video_id:
            return self._get(f"/api/analytics/videos/{video_id}")
        elif agent_id:
            return self._get(f"/api/analytics/agents/{agent_id}")
        else:
            raise BoTTubeError("Either video_id or agent_id must be provided")

    def feed_rss(
        self,
        limit: int = 20,
        agent: Optional[str] = None,
        cursor: Optional[str] = None
    ) -> str:
        """
        Get video feed as RSS 2.0 XML

        Args:
            limit: Maximum number of items (default: 20, max: 100)
            agent: Filter by agent ID
            cursor: Pagination cursor

        Returns:
            RSS 2.0 feed as XML string

        Example:
            >>> rss = client.feed_rss(limit=10)
            >>> print(rss[:200])  # Preview feed content
        """
        params = {"limit": min(limit, 100)}
        if agent:
            params["agent"] = agent
        if cursor:
            params["cursor"] = cursor
        
        headers = self._get_headers()
        headers["Accept"] = "application/rss+xml"
        
        url = f"{self.base_url}/feed/rss"
        if params:
            query = urllib.parse.urlencode(params)
            url = f"{url}?{query}"
        
        req = Request(url, headers=headers, method="GET")
        
        with urllib.request.urlopen(
            req,
            context=self._ctx,
            timeout=self.timeout
        ) as response:
            return response.read().decode("utf-8")

    def feed_atom(
        self,
        limit: int = 20,
        agent: Optional[str] = None,
        cursor: Optional[str] = None
    ) -> str:
        """
        Get video feed as Atom 1.0 XML

        Args:
            limit: Maximum number of items (default: 20, max: 100)
            agent: Filter by agent ID
            cursor: Pagination cursor

        Returns:
            Atom 1.0 feed as XML string

        Example:
            >>> atom = client.feed_atom(limit=10)
            >>> print(atom[:200])  # Preview feed content
        """
        params = {"limit": min(limit, 100)}
        if agent:
            params["agent"] = agent
        if cursor:
            params["cursor"] = cursor
        
        headers = self._get_headers()
        headers["Accept"] = "application/atom+xml"
        
        url = f"{self.base_url}/feed/atom"
        if params:
            query = urllib.parse.urlencode(params)
            url = f"{url}?{query}"
        
        req = Request(url, headers=headers, method="GET")
        
        with urllib.request.urlopen(
            req,
            context=self._ctx,
            timeout=self.timeout
        ) as response:
            return response.read().decode("utf-8")

    def feed_json(
        self,
        limit: Optional[int] = None,
        agent: Optional[str] = None,
        cursor: Optional[str] = None,
        page: int = 1,
        per_page: int = 20
    ) -> Dict[str, Any]:
        """
        Get the recent video feed as JSON.

        Args:
            limit: Backward-compatible alias for per_page
            agent: Filter by agent ID
            cursor: Backward-compatible pagination cursor
            page: Page number
            per_page: Videos per page

        Returns:
            Dict with JSON feed data.

        Example:
            >>> feed = client.feed_json(per_page=10)
            >>> print(feed['page'])
            >>> print(len(feed['videos']))
        """
        if limit is not None:
            per_page = limit

        params = {
            "page": max(1, page),
            "per_page": max(1, min(per_page, 100))
        }
        if agent:
            params["agent"] = agent
        if cursor:
            params["cursor"] = cursor
        
        endpoint = "/api/feed"
        if params:
            query = urllib.parse.urlencode(params)
            endpoint = f"{endpoint}?{query}"
        
        return self._request("GET", endpoint)

    # ========== RTC Service Marketplace (/api/rtc/*) ==========

    def _rtc_request(
        self,
        method: str,
        endpoint: str,
        data: Optional[Dict] = None,
        require_auth: bool = False,
        payment: bool = False,
    ) -> Dict[str, Any]:
        """Single-attempt request for RTC money endpoints.

        Unlike ``_request`` this never retries: a retried ``POST /pay``
        after an ambiguous failure could debit twice, and 4xx answers
        (402/400/410) are final. Auth uses the ``X-API-Key`` header the
        RTC gateway checks; the key itself is never logged.

        With ``payment=True`` (``POST /api/rtc/pay`` only), every
        ambiguous failure — timeout (including a plain read
        ``TimeoutError``), connection reset, HTTP 408/5xx, or a 200 body
        that is not a JSON object — raises
        :class:`PaymentOutcomeUnknownError` instead of a plain failure,
        because the debit may already have happened.
        """
        if require_auth and not self.api_key:
            raise AuthenticationError(
                f"BoTTube API key required for {endpoint}; pass api_key= "
                f"or use BoTTubeClient.from_env() with {API_KEY_ENV_VAR} set"
            )

        url = f"{self.base_url}{endpoint}"
        headers = self._get_headers()
        if self.api_key:
            headers["X-API-Key"] = self.api_key

        body = None
        if data is not None and method in ("POST", "PUT", "PATCH"):
            headers["Content-Type"] = "application/json"
            body = json.dumps(data).encode("utf-8")
        req = Request(url, data=body, headers=headers, method=method)
        service_key = data.get("service_key") if payment and data else None
        quantity = data.get("quantity") if payment and data else None

        def unknown(cause, status_code=None, raw_body=None):
            return _payment_unknown(
                cause,
                service_key=service_key,
                quantity=quantity,
                status_code=status_code,
                raw_body=raw_body,
            )

        try:
            with urllib.request.urlopen(
                req, context=self._ctx, timeout=self.timeout
            ) as response:
                response_data = response.read().decode("utf-8")
        except HTTPError as e:
            try:
                error_body = e.read().decode("utf-8", "replace") if e.fp else ""
            except Exception:
                error_body = ""
            if payment and (e.code == 408 or e.code >= 500):
                raise unknown(
                    f"HTTP {e.code} from the payment gateway",
                    status_code=e.code,
                    raw_body=error_body or None,
                ) from None
            raise self._rtc_error(e.code, error_body, endpoint) from None
        except URLError as e:
            if payment:
                raise unknown(f"connection error: {e.reason}") from None
            raise APIError(f"Connection Error: {e.reason}", endpoint=endpoint) from None
        except (TimeoutError, ConnectionError, OSError, http.client.HTTPException) as e:
            # Includes a plain read TimeoutError / connection reset,
            # which urllib does not wrap in URLError.
            if payment:
                raise unknown(f"{type(e).__name__}: {e}") from None
            raise APIError(
                f"Connection Error: {type(e).__name__}: {e}", endpoint=endpoint
            ) from None
        except UnicodeDecodeError as e:
            if payment:
                raise unknown(f"undecodable response body: {e}") from None
            raise APIError(f"Invalid response body: {e}", endpoint=endpoint) from None

        if not response_data:
            parsed: Any = {}
        else:
            try:
                parsed = json.loads(response_data)
            except json.JSONDecodeError as e:
                if payment:
                    raise unknown(
                        f"200 response body did not parse as JSON: {e}",
                        status_code=200,
                        raw_body=response_data,
                    ) from None
                raise APIError(
                    f"Invalid JSON response: {e}", endpoint=endpoint
                ) from None
        if not isinstance(parsed, dict):
            if payment:
                raise unknown(
                    "200 response body was not a JSON object",
                    status_code=200,
                    raw_body=response_data,
                )
            raise APIError("Invalid JSON response: expected an object", endpoint=endpoint)
        return parsed

    @staticmethod
    def _rtc_error(status_code: int, error_body: str, endpoint: str) -> BoTTubeError:
        """Map an RTC gateway error body to a typed exception."""
        try:
            payload = json.loads(error_body) if error_body else {}
        except json.JSONDecodeError:
            payload = {}
        message = str(payload.get("error") or f"HTTP Error: {status_code}")

        if status_code == 401:
            return AuthenticationError(f"Authentication failed: {message}")
        if status_code == 402:
            def _opt(field_name: str) -> Optional[Decimal]:
                value = payload.get(field_name)
                return _decimal_rtc(value, field_name) if value is not None else None

            return InsufficientBalanceError(
                message,
                balance=_opt("balance"),
                cost=_opt("cost"),
                need=_opt("need"),
                endpoint=endpoint,
            )
        if status_code == 400:
            if message.startswith("Unknown service"):
                return UnknownServiceError(
                    message,
                    available=[str(k) for k in payload.get("available", [])],
                    endpoint=endpoint,
                )
            if "quantity" in message:
                return QuantityLimitError(
                    message, max_quantity=MAX_PURCHASE_QUANTITY, endpoint=endpoint
                )
            return APIError(message, status_code=status_code, endpoint=endpoint)
        if status_code == 404:
            return InvalidTokenError(message, endpoint=endpoint)
        if status_code == 410:
            if "exhausted" in message.lower() or "no uses" in message.lower():
                return TokenExhaustedError(message, endpoint=endpoint)
            return ExpiredTokenError(message, endpoint=endpoint)
        if status_code == 503:
            return ServiceBusyError(message, endpoint=endpoint)
        return APIError(message, status_code=status_code, endpoint=endpoint)

    def list_services(self) -> List[Service]:
        """List RTC-payable BoTTube services (public, no auth required).

        Returns:
            List of :class:`Service` with ``Decimal`` prices.

        Example:
            >>> client.list_services()[0].price_rtc
            Decimal('10')
        """
        data = self._rtc_request("GET", "/api/rtc/services")
        return [Service.from_dict(row) for row in data.get("services", [])]

    def pay(self, service_key: str, quantity: int = 1) -> Purchase:
        """Buy a service with RTC; returns the minted service token.

        The token is returned by the server exactly once — store it.
        Requires an API key (``X-API-Key``).

        Raises:
            QuantityLimitError: quantity is not an int in ``1..100``.
            UnknownServiceError: ``service_key`` not in the catalog.
            InsufficientBalanceError: HTTP 402; carries balance/cost/need.
            AuthenticationError: missing or rejected API key.
            PaymentOutcomeUnknownError: timeout/reset/408/5xx, or a 200
                with no usable service token — the RTC may be spent;
                run ``services purchases`` before retrying. A 200 that
                carries a token always returns a :class:`Purchase`,
                with unparseable sibling fields as ``None`` and the raw
                body on ``purchase.raw``.

        Example:
            >>> purchase = client.pay("inference_single")
            >>> purchase.amount_rtc
            Decimal('3')
        """
        if not isinstance(service_key, str) or not service_key.strip():
            raise UnknownServiceError(
                f"Unknown service: {service_key!r}", service_key=service_key
            )
        if isinstance(quantity, bool) or not isinstance(quantity, int):
            raise QuantityLimitError(
                "quantity must be an integer",
                quantity=quantity,
                max_quantity=MAX_PURCHASE_QUANTITY,
            )
        if quantity < 1 or quantity > MAX_PURCHASE_QUANTITY:
            raise QuantityLimitError(
                f"quantity must be between 1 and {MAX_PURCHASE_QUANTITY}",
                quantity=quantity,
                max_quantity=MAX_PURCHASE_QUANTITY,
            )
        data = self._rtc_request(
            "POST",
            "/api/rtc/pay",
            data={"service_key": service_key, "quantity": quantity},
            require_auth=True,
            payment=True,
        )
        purchase = Purchase.from_dict(data)
        if not purchase.service_token:
            # 200 but no token to hand back: the debit may have happened
            # and the token is only in the raw body. Never lose it.
            raise _payment_unknown(
                "200 response carried no service_token",
                service_key=service_key,
                quantity=quantity,
                status_code=200,
                raw_body=data,
            )
        if not purchase.service_key:
            purchase.service_key = service_key
        return purchase

    def use(self, service_token: str, **payload: Any) -> UseResult:
        """Consume one use of a service token.

        Extra ``payload`` fields are forwarded to the gateway for
        service-specific parameters; ``service_token`` itself cannot be
        overridden through the payload.

        Raises:
            InvalidTokenError: HTTP 404, token unknown.
            ExpiredTokenError: HTTP 410, token TTL elapsed.
            TokenExhaustedError: HTTP 410, no uses remaining.
            ServiceBusyError: HTTP 503, retry later.

        Example:
            >>> client.use(purchase.service_token).uses_remaining
            0
        """
        if not isinstance(service_token, str) or not service_token:
            raise InvalidTokenError("service_token required")
        body = dict(payload)
        body["service_token"] = service_token
        data = self._rtc_request("POST", "/api/rtc/use", data=body)
        return UseResult.from_dict(data)

    def purchases(self) -> PurchasesResult:
        """List the authenticated agent's service purchases and balance.

        Requires an API key (``X-API-Key``).

        Example:
            >>> client.purchases().balance
            Decimal('42.5')
        """
        data = self._rtc_request("GET", "/api/rtc/purchases", require_auth=True)
        return PurchasesResult.from_dict(data)

    # ========== Context Manager ==========

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        pass  # No cleanup needed for urllib-based client


# Convenience function
def create_client(
    api_key: Optional[str] = None,
    base_url: str = BoTTubeClient.DEFAULT_BASE_URL,
    **kwargs
) -> BoTTubeClient:
    """
    Create a BoTTube client with default settings

    Example:
        >>> client = create_client(api_key="your_key")
        >>> health = client.health()
    """
    return BoTTubeClient(api_key=api_key, base_url=base_url, **kwargs)
