"""Beacon Atlas registry client (bounty #2127).

Small client for the two public Beacon Atlas routes served by
``node/beacon_api.py``:

* ``atlas_list``          -- GET /beacon/atlas, returns the agent list.
* ``join``                -- POST /beacon/join with ``agent_id``,
                             ``pubkey_hex`` and optional ``name`` /
                             ``coinbase_address``. Reports what the server
                             answered; there is no client-side retry or
                             "upsert" path. Re-posting the same ``agent_id``
                             with the same key is handled by the server.
* ``validate_pubkey_hex`` -- 64 hex characters (a 32-byte key, the length
                             the server requires), else ``None`` so a
                             malformed key never leaves the client.

The domain routing fix itself is an nginx change (see
``docs/beacon_atlas_routing.md``).

Uses ``httpx`` when it is installed, with a ``urllib`` fallback otherwise.
Tests inject a mocked transport (``httpx.MockTransport``) so no network is
needed.
"""

from __future__ import annotations

import json
import re
from typing import Any, Optional

try:
    import httpx
except ImportError:  # pragma: no cover - stdlib fallback path
    httpx = None  # type: ignore[assignment]

# node/beacon_api.py beacon_join: "Invalid pubkey_hex: must be 32 bytes".
PUBKEY_HEX_LEN = 64
_PUBKEY_HEX_RE = re.compile(r"^[0-9a-fA-F]{64}$")

# Returned by ``join`` instead of sending a request when the key is malformed
# (the server would answer 400 for it).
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
    """Return a cleaned 64-hex-char pubkey_hex, or ``None`` if invalid.

    The server (``beacon_join`` in ``node/beacon_api.py``) accepts only a
    32-byte key, i.e. exactly 64 hex characters, with an optional ``0x``
    prefix. Anything else returns ``None`` here and ``join`` reports the
    400 error dict without sending a request.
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

    Accepts either a bare JSON list or an object with an ``agents`` list.
    Raises ``AtlasClientError`` on non-2xx responses or any other payload.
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
    # node/beacon_api.py answers {"agents": [...], "total": n, "timestamp": t};
    # the service behind rustchain.org answered a bare list when this was
    # written (2026-12-30). Accept both.
    if isinstance(data, dict) and isinstance(data.get("agents"), list):
        return data["agents"]
    if not isinstance(data, list):
        raise AtlasClientError(f"unexpected /beacon/atlas payload: {type(data).__name__}")
    return data


def join(
    base_url: str = DEFAULT_BASE_URL,
    *,
    agent_id: str,
    pubkey_hex: str,
    name: Optional[str] = None,
    coinbase_address: Optional[str] = None,
    client: Any = None,
) -> dict:
    """POST /beacon/join and report the server's answer.

    The body carries ``agent_id`` and ``pubkey_hex``, plus ``name`` and
    ``coinbase_address`` when given (the fields ``beacon_join`` reads).

    The server decides what a repeat registration means: the same
    ``agent_id`` with a different key is refused with 403 (the public key is
    immutable), and changes to an existing agent need a signed Beacon
    request. This client does not retry or work around those answers.

    Returns ``{"ok": bool, "status": int, "agent_id": str, "pubkey_hex": str,
    "body": dict|None}``, with ``"error"`` added when the server refused.
    On a malformed key returns ``INVALID_PUBKEY_HEX_ERROR`` (status 400)
    without sending any request.
    """
    cleaned = validate_pubkey_hex(pubkey_hex)
    if cleaned is None:
        return dict(INVALID_PUBKEY_HEX_ERROR)

    payload: dict[str, Any] = {"agent_id": agent_id, "pubkey_hex": cleaned}
    if name is not None:
        payload["name"] = name
    if coinbase_address is not None:
        payload["coinbase_address"] = coinbase_address
    c = client if client is not None else _make_client(base_url)
    url = base_url.rstrip("/") + "/beacon/join"
    resp = c.request("POST", url, json=payload, headers={"Content-Type": "application/json"})
    status = getattr(resp, "status_code", 500)
    body = _safe_json(resp)

    result: dict[str, Any] = {
        "ok": status < 400,
        "status": status,
        "agent_id": agent_id,
        "pubkey_hex": cleaned,
        "body": body,
    }
    if status >= 400:
        result["error"] = body.get("error") if isinstance(body, dict) else None
    return result


def _safe_json(resp: Any) -> Any:
    try:
        return resp.json()
    except Exception:
        return None


class _UrllibClient:
    """stdlib fallback client implementing the same ``request`` surface."""

    def request(self, method: str, url: str, json: Any = None, headers: Optional[dict] = None) -> _Response:  # noqa: A002 - mirror httpx.Client.request
        import json as json_module
        import urllib.error
        import urllib.request

        # ``json`` is the request body here (same keyword as httpx), so the
        # module is imported under another name.
        data = json_module.dumps(json).encode("utf-8") if json is not None else None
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
