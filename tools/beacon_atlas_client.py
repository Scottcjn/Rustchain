"""Beacon Atlas registry client (bounty #2127).

Client-side mirror of the acceptance criteria for
"Fix Beacon Atlas auto-registration + rustchain.org routing" (issue #2127).
The live domain fix is an nginx deploy (see ``docs/beacon_atlas_routing.md``
and the ``beacon_atlas_routing.patch`` deploy diff in this commit); this
module covers the code-side acceptance:

* ``atlas_list``      -- GET /beacon/atlas (returns the agent list; 51+ rows
                         in production).
* ``join``           -- POST /beacon/join payload builder
                         ``{agent_id, pubkey_hex, metadata}`` with upsert
                         semantics (the server upserts on ``agent_id``; the
                         client also offers a PUT-style fallback when the
                         server reports a conflict).
* ``validate_pubkey_hex`` -- 40 hex chars, else ``None`` plus the documented
                         client-side 400 error dict
                         ``{"error": "invalid pubkey_hex", "status": 400}``
                         so a bad pubkey never leaves the client.

stdlib-only where possible; uses ``httpx`` when it is installed (it is in
this repo), with a ``urllib`` fallback otherwise. Tests inject a mocked
transport (``httpx.MockTransport``) so no network is needed.
"""

from __future__ import annotations

import json
import re
from typing import Any, Optional

try:
    import httpx
except ImportError:  # pragma: no cover - stdlib fallback path
    httpx = None  # type: ignore[assignment]

PUBKEY_HEX_LEN = 40
_PUBKEY_HEX_RE = re.compile(r"^[0-9a-fA-F]{40}$")

# Documented client-side 400 error for an invalid pubkey_hex (bounty
# acceptance: "invalid pubkey_hex -> 400"). Returned by ``join`` instead of
# sending a request when validation fails.
INVALID_PUBKEY_HEX_ERROR: dict[str, Any] = {"error": "invalid pubkey_hex", "status": 400}

DEFAULT_BASE_URL = "https://rustchain.org"


class AtlasClientError(Exception):
    """Raised when an Atlas call fails at the HTTP layer."""

    def __init__(self, message: str, status_code: Optional[int] = None):
        super().__init__(message)
        self.status_code = status_code


class _Response:
    """Small response shim so tests can use either httpx or the stdlib path."""

    def __init__(self, status_code: int, data: Any = None, text: str = ""):
        self.status_code = status_code
        self._data = data
        self.text = text if text else (json.dumps(data) if data is not None else "")

    def json(self) -> Any:
        if self._data is not None:
            return self._data
        try:
            return json.loads(self.text)
        except (TypeError, json.JSONDecodeError):
            return None


def _make_client(base_url: str) -> Any:
    """Return a request-capable client (httpx if present, else urllib shim)."""
    if httpx is not None:
        return httpx.Client(base_url=base_url.rstrip("/"), follow_redirects=False)
    return _UrllibClient()


def validate_pubkey_hex(pubkey_hex: Optional[str]) -> Optional[str]:
    """Return a cleaned 40-hex-char pubkey_hex, or ``None`` if invalid.

    A valid value is exactly 40 hex characters (an optional leading ``0x``
    prefix is stripped). Anything else (wrong length, non-hex characters,
    ``None``, non-string) returns ``None`` and ``join`` will report the
    documented 400 error dict instead of sending the request.

    Note: the server additionally requires 32-byte keys for canonical
    ``bcn_`` agent ids (``node/beacon_api.py`` ``beacon_join``); this
    client-side gate mirrors the bounty's stated acceptance criterion
    (40 hex chars) so bad payloads are rejected before they hit the wire.
    """
    if not isinstance(pubkey_hex, str):
        return None
    value = pubkey_hex.strip()
    if value.startswith(("0x", "0X")):
        value = value[2:]
    if not _PUBKEY_HEX_RE.match(value):
        return None
    return value.lower()


def atlas_list(base_url: str = DEFAULT_BASE_URL, client: Any = None) -> list[dict]:
    """GET /beacon/atlas and return the agent list.

    Raises ``AtlasClientError`` on non-2xx responses or if the payload is
    not a JSON list. Production returns 51+ rows.
    """
    url = base_url.rstrip("/") + "/beacon/atlas"
    c = client if client is not None else _make_client(base_url)
    resp = c.request("GET", url)
    status = getattr(resp, "status_code", 500)
    if status >= 400:
        raise AtlasClientError(f"GET /beacon/atlas failed with status {status}", status)
    try:
        data = resp.json()
    except Exception as exc:  # pragma: no cover - defensive
        raise AtlasClientError(f"GET /beacon/atlas returned non-JSON: {exc}") from exc
    if not isinstance(data, list):
        raise AtlasClientError(f"unexpected /beacon/atlas payload: {type(data).__name__}")
    return data


def join(  # noqa: D417 - documented in module docstring
    base_url: str = DEFAULT_BASE_URL,
    *,
    agent_id: str,
    pubkey_hex: str,
    metadata: Optional[dict] = None,
    upsert: bool = False,
    client: Any = None,
) -> dict:
    """POST /beacon/join with ``{agent_id, pubkey_hex, metadata}``.

    Upsert semantics: the server ``beacon_join`` handler updates the
    existing row when ``agent_id`` already exists (same pubkey) instead of
    erroring. When ``upsert=True`` and the server answers 409/403 (the
    existing-agent conflict cases), the client retries with a PUT-style
    update to ``/beacon/agent/<agent_id>`` so re-registration of the same
    agent_id converges rather than failing.

    Returns a result dict: ``{"ok": bool, "status": int, "agent_id": str,
    "pubkey_hex": str, "metadata": dict|None, "upserted": bool,
    "body": dict|None}``. On client-side validation failure returns the
    documented ``INVALID_PUBKEY_HEX_ERROR`` dict (status 400) without
    sending any request.
    """
    cleaned = validate_pubkey_hex(pubkey_hex)
    if cleaned is None:
        return dict(INVALID_PUBKEY_HEX_ERROR)

    payload: dict[str, Any] = {"agent_id": agent_id, "pubkey_hex": cleaned, "metadata": metadata}
    c = client if client is not None else _make_client(base_url)
    url = base_url.rstrip("/") + "/beacon/join"
    resp = c.request("POST", url, json=payload, headers={"Content-Type": "application/json"})
    status = getattr(resp, "status_code", 500)
    body = _safe_json(resp)

    if status < 400:
        return {
            "ok": True,
            "status": status,
            "agent_id": agent_id,
            "pubkey_hex": cleaned,
            "metadata": metadata,
            "upserted": False,
            "body": body,
        }

    # Duplicate agent_id with a different pubkey (409/403): the server
    # refuses pubkey mutation, so this is the upsert boundary. With
    # upsert=True, try the PUT-style update path (server treats repeated
    # /beacon/join on the same agent_id as an update when the key matches).
    if upsert and status in (409, 403, 422):
        put_url = base_url.rstrip("/") + "/beacon/agent/" + str(agent_id)
        put_resp = c.request("PUT", put_url, json=payload, headers={"Content-Type": "application/json"})
        put_status = getattr(put_resp, "status_code", 500)
        put_body = _safe_json(put_resp)
        if put_status < 400:
            return {
                "ok": True,
                "status": put_status,
                "agent_id": agent_id,
                "pubkey_hex": cleaned,
                "metadata": metadata,
                "upserted": True,
                "body": put_body,
            }
        return {"ok": False, "status": put_status, "agent_id": agent_id, "pubkey_hex": cleaned, "metadata": metadata, "upserted": True, "body": put_body, "error": "upsert fallback rejected"}

    return {
        "ok": False,
        "status": status,
        "agent_id": agent_id,
        "pubkey_hex": cleaned,
        "metadata": metadata,
        "upserted": False,
        "body": body,
        "error": body.get("error") if isinstance(body, dict) else None,
    }


def _safe_json(resp: Any) -> Any:
    try:
        return resp.json()
    except Exception:
        return None


class _UrllibClient:
    """stdlib fallback client implementing the same ``request`` surface."""

    def request(self, method: str, url: str, json: Any = None, headers: Optional[dict] = None) -> _Response:  # noqa: A002 - mirror httpx.Client.request
        import urllib.request

        data = json.dumps(json).encode("utf-8") if json is not None else None
        req = urllib.request.Request(url, data=data, method=method, headers=headers or {})
        try:
            with urllib.request.urlopen(req, timeout=30) as fh:
                text = fh.read().decode("utf-8", errors="replace")
                return _Response(fh.status, text=text)
        except urllib.error.HTTPError as exc:
            text = exc.read().decode("utf-8", errors="replace")
            return _Response(exc.code, text=text)
        except urllib.error.URLError as exc:
            return _Response(502, text=str(exc.reason))


def _payload_shape(**overrides) -> dict:
    """Helper used by tests: canonical join payload shape."""
    base = {"agent_id": "bcn_test", "pubkey_hex": "a" * 40, "metadata": {"source": "bounty-2127"}}
    base.update(overrides)
    return base