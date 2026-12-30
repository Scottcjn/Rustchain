"""
BoTTube API Client
"""

import json
import ssl
import urllib.request
import urllib.parse
from decimal import Decimal
from typing import Optional, Dict, Any, List
from urllib.error import URLError, HTTPError
from urllib.request import Request

import httpx

from .exceptions import (
    BoTTubeError,
    AuthenticationError,
    APIError,
    UploadError,
    InsufficientBalanceError,
    UnknownServiceError,
    QuantityCapError,
    TokenExpiredError,
    PriceMismatchError,
)
from .services import Service, PurchaseReceipt, UseResult, Purchase
from ..amounts import to_micro_rtc, micro_rtc_to_str
from ..exceptions import ValidationError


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
            api_key: BoTTube API key (optional for public endpoints)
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
        self._http: Optional[httpx.Client] = None

        if not verify_ssl:
            self._ctx = ssl.create_default_context()
            self._ctx.check_hostname = False
            self._ctx.verify_mode = ssl.CERT_NONE
        else:
            self._ctx = None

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

    # ========== RTC Services (BoTTube spend) ==========

    def _rtc_headers(self) -> Dict[str, str]:
        """Headers for ``/api/rtc/*``.

        These routes identify the buyer from the ``X-API-Key`` header (not
        from ``Authorization: Bearer``), so the key is sent there and only
        there. The headers are attached per request, so an injected
        transport sends them as well.
        """
        headers = {
            "Accept": "application/json",
            "User-Agent": "bottube-python-sdk/0.1.0",
        }
        if self.api_key:
            headers["X-API-Key"] = self.api_key
        return headers

    def _get_http(self) -> httpx.Client:
        """Lazily build (or return the injected) httpx transport for RTC endpoints.

        Tests may replace ``self._http`` with an httpx.Client backed by
        ``httpx.MockTransport``; production calls build a real client here.
        """
        if self._http is not None:
            return self._http
        self._http = httpx.Client(
            base_url=self.base_url,
            timeout=self.timeout,
            verify=bool(self.verify_ssl),
        )
        return self._http

    def _require_api_key(self, action: str) -> None:
        """Fail before any request when an authenticated call has no key."""
        if not self.api_key:
            raise AuthenticationError(
                f"{action} needs a BoTTube API key: pass api_key= to BoTTubeClient, "
                "or set BOTTUBE_API_KEY for the rustchain CLI"
            )

    @staticmethod
    def _money_micro(value: Any) -> int:
        """Convert a boundary RTC amount to an exact int number of micro-RTC.

        The value goes through ``Decimal(str(...))`` so binary float noise
        never enters.
        """
        if isinstance(value, bool):
            raise ValidationError(f"RTC amount must be a number, got {value!r}")
        try:
            return to_micro_rtc(str(value), allow_zero=True)
        except Exception as exc:
            raise BoTTubeError(f"cannot parse RTC amount {value!r}: {exc}") from None

    @classmethod
    def _money_pair(cls, value: Any) -> "tuple[Optional[Decimal], Optional[int]]":
        """Return ``(Decimal RTC, int micro-RTC)`` or ``(None, None)`` if absent."""
        if value is None or value == "":
            return None, None
        micro = cls._money_micro(value)
        return Decimal(micro_rtc_to_str(micro)), micro

    @staticmethod
    def _opt_int(value: Any) -> Optional[int]:
        if value is None or isinstance(value, bool):
            return None
        try:
            return int(value)
        except (TypeError, ValueError):
            return None

    def _map_rtc_error(self, response: httpx.Response, data: Any, endpoint: str) -> None:
        """Map an HTTP error from an /api/rtc/* endpoint onto a typed exception."""
        status = response.status_code
        message = ""
        if isinstance(data, dict):
            message = str(data.get("error") or data.get("detail") or "")
        if not message:
            message = f"HTTP {status}"
        lower = message.lower()
        if status == 401:
            raise AuthenticationError(
                f"BoTTube rejected the request as unauthorized (HTTP 401: {message}). "
                "Check the API key: pass api_key= to BoTTubeClient, or set "
                "BOTTUBE_API_KEY for the rustchain CLI"
            )
        if status == 402 or "insufficient" in lower:
            raise InsufficientBalanceError(f"insufficient balance: {message}", status_code=status, endpoint=endpoint)
        if status == 410 or "expired" in lower or "exhausted" in lower or "no uses remaining" in lower:
            raise TokenExpiredError(
                f"service token expired or used up: {message}", status_code=status, endpoint=endpoint
            )
        if status == 404 or "unknown service" in lower or "not found" in lower or "no such service" in lower:
            raise UnknownServiceError(f"unknown service: {message}", status_code=status, endpoint=endpoint)
        if "cap" in lower or "quantity" in lower or "too many" in lower:
            raise QuantityCapError(f"quantity over server cap: {message}", status_code=status, endpoint=endpoint)
        raise APIError(f"HTTP Error: {message}", status_code=status, endpoint=endpoint)

    def _rtc(self, method: str, endpoint: str, json: Optional[Dict] = None) -> Any:
        """Make an RTC-endpoint request through the httpx transport."""
        response = self._get_http().request(
            method, endpoint, json=json, headers=self._rtc_headers()
        )
        if response.content:
            try:
                data: Any = response.json()
            except Exception:
                data = response.text
        else:
            data = {}
        if response.status_code >= 400:
            self._map_rtc_error(response, data, endpoint)
        return data

    def list_services(self) -> List[Service]:
        """List BoTTube services purchasable with RTC: ``GET /api/rtc/services``.

        Public route (no API key needed). Each :class:`Service` carries the
        price as ``price_rtc`` (:class:`decimal.Decimal` RTC) and
        ``price_micro_rtc`` (exact ``int`` micro-RTC). Entries without a
        ``service_key`` or without a parseable price are skipped: a listing
        that cannot be priced cannot be bought safely.
        """
        data = self._rtc("GET", "/api/rtc/services")
        services = data
        if isinstance(data, dict):
            services = data.get("services", [])
        if not isinstance(services, list):
            raise APIError(
                "unexpected /api/rtc/services response: no services list",
                endpoint="/api/rtc/services",
            )
        result: List[Service] = []
        for svc in services:
            if not isinstance(svc, dict):
                continue
            key = svc.get("service_key")
            if not isinstance(key, str) or not key:
                continue
            try:
                price_rtc, price_micro = self._money_pair(svc.get("price_rtc"))
            except (BoTTubeError, ValidationError):
                continue
            if price_micro is None:
                continue
            ttl = svc.get("ttl_hours")
            result.append(
                Service(
                    service_key=key,
                    name=str(svc.get("name") or key),
                    description=str(svc.get("description") or ""),
                    price_rtc=price_rtc,
                    price_micro_rtc=price_micro,
                    uses=self._opt_int(svc.get("uses")),
                    ttl_hours=float(ttl) if isinstance(ttl, (int, float)) and not isinstance(ttl, bool) else None,
                    raw=dict(svc),
                )
            )
        return result

    def pay(
        self,
        service_key: str,
        quantity: int = 1,
        expected_price_micro: Optional[int] = None,
    ) -> PurchaseReceipt:
        """Buy a service: ``POST /api/rtc/pay``.

        The request body is ``{"service_key", "quantity"}`` only. The server
        charges its own listed price and ignores any price a client sends, so
        none is sent. Instead the listing is fetched immediately before the
        purchase: an unknown ``service_key`` is refused without a POST, and
        if ``expected_price_micro`` (the per-unit price the caller showed the
        user, in micro-RTC) no longer matches the listing, the purchase is
        refused with :class:`PriceMismatchError`. A failed listing lookup is
        raised, never ignored.

        Raises:
            AuthenticationError: no API key configured, or the server said 401.
            QuantityCapError: quantity is not a positive integer, or is over
                the server cap (1 to 100).
            UnknownServiceError: the service is not in the listing.
            PriceMismatchError: listed price differs from ``expected_price_micro``.
            InsufficientBalanceError: HTTP 402 / insufficient RTC balance.
        """
        if isinstance(quantity, bool) or not isinstance(quantity, int) or quantity < 1:
            raise QuantityCapError(f"quantity must be a positive integer, got {quantity!r}")
        if expected_price_micro is not None and (
            isinstance(expected_price_micro, bool) or not isinstance(expected_price_micro, int)
        ):
            raise ValidationError(
                f"expected_price_micro must be an int number of micro-RTC, got {expected_price_micro!r}"
            )
        self._require_api_key("pay()")

        listed = next((s for s in self.list_services() if s.service_key == service_key), None)
        if listed is None:
            raise UnknownServiceError(
                f"unknown service: {service_key!r} is not in /api/rtc/services",
                endpoint="/api/rtc/pay",
            )
        if expected_price_micro is not None and listed.price_micro_rtc != expected_price_micro:
            raise PriceMismatchError(
                f"price changed: {service_key} is listed at "
                f"{micro_rtc_to_str(listed.price_micro_rtc)} RTC, expected "
                f"{micro_rtc_to_str(expected_price_micro)} RTC; nothing was bought",
                endpoint="/api/rtc/pay",
            )

        data = self._rtc(
            "POST", "/api/rtc/pay", json={"service_key": service_key, "quantity": quantity}
        )
        if not isinstance(data, dict):
            raise APIError("unexpected /api/rtc/pay response", endpoint="/api/rtc/pay")
        amount_rtc, amount_micro = self._money_pair(data.get("amount_rtc"))
        balance_rtc, _ = self._money_pair(data.get("balance_remaining"))
        return PurchaseReceipt(
            service_key=str(data.get("service_key") or service_key),
            service=str(data.get("service") or listed.name),
            quantity=quantity,
            service_token=str(data.get("service_token") or ""),
            amount_rtc=amount_rtc,
            amount_micro_rtc=amount_micro,
            expires_at=data.get("expires_at"),
            uses_remaining=self._opt_int(data.get("uses_remaining")),
            balance_remaining_rtc=balance_rtc,
            raw=dict(data),
        )

    def use(self, service_token: str, **payload: Any) -> UseResult:
        """Consume one use of a purchased token: ``POST /api/rtc/use``.

        The token itself is the credential for this route.

        Args:
            service_token: Token returned by :meth:`pay`.
            **payload: Extra fields passed through in the request body.

        Raises:
            TokenExpiredError: the token is invalid, expired or used up.
            APIError: any other server error.
        """
        body: Dict[str, Any] = {"service_token": service_token}
        body.update({k: v for k, v in payload.items() if k != "service_token"})
        data = self._rtc("POST", "/api/rtc/use", json=body)
        if not isinstance(data, dict):
            raise APIError("unexpected /api/rtc/use response", endpoint="/api/rtc/use")
        return UseResult(
            service_key=str(data.get("service_key") or ""),
            uses_remaining=self._opt_int(data.get("uses_remaining")),
            expires_at=data.get("expires_at"),
            raw=dict(data),
        )

    def purchases(self) -> List[Purchase]:
        """List this account's RTC purchases: ``GET /api/rtc/purchases``.

        Raises:
            AuthenticationError: no API key configured, or the server said 401.
        """
        self._require_api_key("purchases()")
        data = self._rtc("GET", "/api/rtc/purchases")
        rows = data
        if isinstance(data, dict):
            rows = data.get("purchases", [])
        if not isinstance(rows, list):
            raise APIError(
                "unexpected /api/rtc/purchases response: no purchases list",
                endpoint="/api/rtc/purchases",
            )
        result: List[Purchase] = []
        for row in rows:
            if not isinstance(row, dict):
                continue
            try:
                amount_rtc, amount_micro = self._money_pair(row.get("amount_rtc"))
            except (BoTTubeError, ValidationError):
                amount_rtc, amount_micro = None, None
            result.append(
                Purchase(
                    service_key=str(row.get("service_key") or ""),
                    quantity=self._opt_int(row.get("quantity")),
                    amount_rtc=amount_rtc,
                    amount_micro_rtc=amount_micro,
                    status=str(row.get("status") or ""),
                    uses_total=self._opt_int(row.get("uses_total")),
                    uses_remaining=self._opt_int(row.get("uses_remaining")),
                    created_at=row.get("created_at"),
                    expires_at=row.get("expires_at"),
                    raw=dict(row),
                )
            )
        return result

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
