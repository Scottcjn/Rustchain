"""Tests for tools/beacon_atlas_client.py (bounty #2127, deliverable B).

All transport is mocked with httpx.MockTransport — no network traffic.
"""

from __future__ import annotations

import json

import httpx
import pytest

from tools.beacon_atlas_client import (
    INVALID_PUBKEY_HEX_ERROR,
    atlas_list,
    join,
    validate_pubkey_hex,
)

VALID_PUBKEY = "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef"
VALID_PUBKEY_40 = VALID_PUBKEY[:40]


def _rows(n: int):
    """Fixture: n agent rows shaped like the production GET /beacon/atlas list."""
    return [
        {"agent_id": f"bcn_{i:03d}", "pubkey_hex": VALID_PUBKEY_40, "name": f"agent-{i}", "status": "active"}
        for i in range(n)
    ]


def _mock_client(responses, calls):
    """httpx.Client with a MockTransport that records every request."""

    def handler(request: httpx.Request):
        calls.append(request)
        resp = responses.pop(0) if isinstance(responses, list) else responses
        if callable(resp):
            status, payload = resp(request)
            return httpx.Response(status, content=json.dumps(payload).encode(), headers={"Content-Type": "application/json"})
        status, payload = resp
        return httpx.Response(status, content=json.dumps(payload).encode(), headers={"Content-Type": "application/json"})

    return httpx.Client(transport=httpx.MockTransport(handler))


def test_validate_pubkey_hex_accepts_40_hex():
    assert validate_pubkey_hex(VALID_PUBKEY_40) == VALID_PUBKEY_40
    assert validate_pubkey_hex("0x" + VALID_PUBKEY_40) == VALID_PUBKEY_40
    assert validate_pubkey_hex("A" * 40) == "a" * 40


@pytest.mark.parametrize(
    "bad",
    [
        "a" * 39,
        "a" * 41,
        "zz" * 20,
        "0x" + "a" * 39,
        "",
        None,
        123,
        "g" * 40,
    ],
)
def test_validate_pubkey_hex_rejects_invalid(bad):
    assert validate_pubkey_hex(bad) is None


def test_atlas_list_returns_51_plus_rows():
    calls = []
    client = _mock_client([(200, _rows(51))], calls)
    rows = atlas_list("https://rustchain.org", client=client)
    assert isinstance(rows, list)
    assert len(rows) >= 51
    assert rows[0]["agent_id"] == "bcn_000"
    assert len(calls) == 1
    assert calls[0].method == "GET"
    assert calls[0].url.path == "/beacon/atlas"


def test_atlas_list_raises_on_non_list_payload():
    calls = []
    client = _mock_client([(200, {"agent_id": "bcn_000"})], calls)
    with pytest.raises(Exception):
        atlas_list("https://rustchain.org", client=client)


def test_join_rejects_invalid_pubkey_client_side():
    calls = []
    client = _mock_client([(200, {"ok": True})], calls)
    result = join("https://rustchain.org", agent_id="bcn_test", pubkey_hex="not-a-key", client=client)
    assert result == INVALID_PUBKEY_HEX_ERROR
    assert result["status"] == 400
    assert result["error"] == "invalid pubkey_hex"
    # No request must be sent for an invalid pubkey_hex.
    assert len(calls) == 0


def test_join_payload_shape():
    def responder(request: httpx.Request):
        assert request.method == "POST"
        assert request.url.path == "/beacon/join"
        body = json.loads(request.content)
        assert body == {"agent_id": "bcn_test", "pubkey_hex": "a" * 40, "metadata": {"source": "bounty-2127"}}
        return 200, {"ok": True, "agent_id": "bcn_test", "status": "active"}

    calls = []
    client = _mock_client([responder], calls)
    result = join(
        "https://rustchain.org",
        agent_id="bcn_test",
        pubkey_hex="A" * 40,
        metadata={"source": "bounty-2127"},
        client=client,
    )
    assert result["ok"] is True
    assert result["status"] == 200
    assert result["agent_id"] == "bcn_test"
    assert result["pubkey_hex"] == "a" * 40
    assert result["metadata"] == {"source": "bounty-2127"}
    assert result["upserted"] is False
    assert len(calls) == 1


def test_join_upsert_fallback_put_on_conflict():
    responses = [
        (409, {"error": "Cannot change pubkey_hex for existing agent"}),
        (200, {"ok": True, "agent_id": "bcn_test", "updated": True}),
    ]
    calls = []
    client = _mock_client(responses, calls)
    result = join(
        "https://rustchain.org",
        agent_id="bcn_test",
        pubkey_hex=VALID_PUBKEY_40,
        metadata={"note": "upsert"},
        upsert=True,
        client=client,
    )
    assert result["ok"] is True
    assert result["upserted"] is True
    assert len(calls) == 2
    assert calls[0].method == "POST"
    assert calls[0].url.path == "/beacon/join"
    assert calls[1].method == "PUT"
    assert calls[1].url.path == "/beacon/agent/bcn_test"


def test_join_server_error_passthrough():
    calls = []
    client = _mock_client([(400, {"error": "Invalid pubkey_hex: must be valid hexadecimal string"})], calls)
    result = join("https://rustchain.org", agent_id="bcn_test", pubkey_hex=VALID_PUBKEY_40, client=client)
    assert result["ok"] is False
    assert result["status"] == 400
    assert result["error"] == "Invalid pubkey_hex: must be valid hexadecimal string"
    assert len(calls) == 1