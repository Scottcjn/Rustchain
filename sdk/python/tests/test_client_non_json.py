# SPDX-License-Identifier: MIT
"""Regression tests: a non-JSON 2xx response is an API error, never success.

Bug (bug-bounty #71): ``RustChainClient._get``/``_post`` caught JSON decode
failures and returned ``{"raw_response": response.text}``. Downstream, the
CLI reported success (exit 0) for a gateway splash page / captive portal /
wrong-service 200 -- worst on the wallet-send path, which printed
"Transfer submitted!" for a transfer that never reached a node.

These tests pin the fixed behaviour: ``APIError`` with the HTTP status code
and a truncated body excerpt, from every public method, while valid JSON,
JSON-shape guards, redirects and HTTP-error handling are unchanged.

HTTP is mocked with ``httpx.MockTransport`` behind the real client; no live
network is touched. Tests use ``asyncio.run`` so they need no async pytest
plugin.
"""

import asyncio

import httpx
import pytest

from rustchain_sdk.client import RustChainClient
from rustchain_sdk.exceptions import (
    APIError,
    ConnectionError as SDKConnectionError,
    NonJSONResponseError,
    ResponseLostError,
    TransferResultUnknownError,
)

NODE = "https://node.fixture.test"
FROM_ADDR = "RTC" + "a" * 40
TO_ADDR = "RTC" + "b" * 40
PUBKEY_HEX = "ab" * 32


def make_client(routes, calls=None):
    """Real RustChainClient wired to a MockTransport route table.

    ``routes`` maps (method, path) -> httpx.Response.
    """
    def handler(request):
        if calls is not None:
            calls.append((request.method, request.url.path))
        route = routes.get((request.method, request.url.path))
        if isinstance(route, Exception):
            raise route
        if route is None:
            return httpx.Response(
                404, json={"error": f"no fixture route for {request.url.path}"}
            )
        return route

    client = RustChainClient(base_url=NODE)
    client._client = httpx.AsyncClient(
        base_url=NODE, transport=httpx.MockTransport(handler)
    )
    return client


def run(coro):
    return asyncio.run(coro)


# ---------------------------------------------------------------------------
# Non-JSON 2xx raises APIError from object endpoints
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "method_name, route_key, args",
    [
        ("health", ("GET", "/health"), ()),
        ("network_info", ("GET", "/network/info"), ()),
        ("get_epoch", ("GET", "/epoch"), ()),
        ("get_headers_tip", ("GET", "/headers/tip"), ()),
        ("get_balance", ("GET", "/wallet/balance"), (FROM_ADDR,)),
        ("get_attestation_status", ("GET", "/attestation/status"), (PUBKEY_HEX,)),
        ("attest_challenge", ("POST", "/attestation/challenge"), (PUBKEY_HEX,)),
        ("attest_submit", ("POST", "/attestation/submit"),
         (PUBKEY_HEX, "challenge", "02" * 64)),
        ("transfer_signed", ("POST", "/wallet/transfer/signed"),
         (FROM_ADDR, TO_ADDR, 1.0, 0.0, "02" * 64, 123, PUBKEY_HEX)),
        ("beacon_submit", ("POST", "/beacon/submit"), ({"x": 1},)),
    ],
)
def test_non_json_200_raises_api_error(method_name, route_key, args):
    client = make_client({route_key: httpx.Response(200, text="<html>portal</html>")})
    with pytest.raises(APIError) as excinfo:
        run(getattr(client, method_name)(*args))
    assert excinfo.value.status_code == 200
    assert "non-JSON" in str(excinfo.value)


def test_non_json_200_empty_body_raises():
    client = make_client({("GET", "/health"): httpx.Response(200, text="")})
    with pytest.raises(APIError) as excinfo:
        run(client.health())
    assert excinfo.value.status_code == 200


def test_non_json_error_excerpt_is_truncated():
    client = make_client({("GET", "/health"): httpx.Response(200, text="x" * 5000)})
    with pytest.raises(APIError) as excinfo:
        run(client.health())
    message = str(excinfo.value)
    # Excerpt is capped at 200 chars; the unbounded body is never echoed.
    assert "x" * 201 not in message
    assert len(message) < 400


# ---------------------------------------------------------------------------
# Non-JSON 2xx raises from list endpoints too (previously returned [])
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "method_name, route_key",
    [
        ("get_miners", ("GET", "/miners")),
        ("list_governance_proposals", ("GET", "/governance/proposals")),
        ("explorer_blocks", ("GET", "/explorer/blocks")),
        ("explorer_transactions", ("GET", "/explorer/transactions")),
    ],
)
def test_non_json_200_list_endpoint_raises_not_empty(method_name, route_key):
    client = make_client({route_key: httpx.Response(200, text="not json")})
    with pytest.raises(APIError) as excinfo:
        run(getattr(client, method_name)())
    assert excinfo.value.status_code == 200


# ---------------------------------------------------------------------------
# Wallet transfer path: non-JSON 200 must not look like a submitted transfer
# ---------------------------------------------------------------------------
class _FakeWallet:
    public_key_hex = PUBKEY_HEX

    def sign_transfer(self, to_address, amount, fee=0, memo="", chain_id=None,
                      nonce=None):
        return {
            "from_address": FROM_ADDR,
            "to_address": to_address,
            "amount_rtc": float(amount),
            "fee_rtc": float(fee),
            "signature": "02" * 64,
            "nonce": 1_700_000_000_000,
            "public_key": PUBKEY_HEX,
            "memo": memo,
            "chain_id": chain_id,
        }


def test_wallet_transfer_non_json_200_raises_without_chain_retry():
    calls = []
    client = make_client(
        {
            ("GET", "/network/info"): httpx.Response(
                200, json={"chain_id": "rustchain-fixture-1"}
            ),
            ("POST", "/wallet/transfer/signed"): httpx.Response(
                200, text="gateway splash page"
            ),
        },
        calls=calls,
    )
    with pytest.raises(TransferResultUnknownError) as excinfo:
        run(client.wallet_transfer_with_wallet(_FakeWallet(), TO_ADDR, "1", "0"))
    # Still an APIError for existing callers, with the HTTP status kept.
    assert isinstance(excinfo.value, APIError)
    assert excinfo.value.status_code == 200
    # Maintainer follow-up on #8796: say the result is unknown and to
    # check the balance before retrying (a retry could pay twice).
    message = str(excinfo.value)
    assert "Transfer result unknown" in message
    assert "Check the sender balance before trying again" in message
    assert "could pay twice" in message
    # A non-JSON 200 is not a chain_id mismatch: no refetch/re-sign retry.
    assert calls.count(("POST", "/wallet/transfer/signed")) == 1
    assert calls.count(("GET", "/network/info")) == 1


def test_transfer_signed_non_json_200_result_unknown():
    client = make_client(
        {
            ("POST", "/wallet/transfer/signed"): httpx.Response(
                200, text="gateway splash page"
            ),
        }
    )
    with pytest.raises(TransferResultUnknownError) as excinfo:
        run(
            client.transfer_signed(
                from_address=FROM_ADDR,
                to_address=TO_ADDR,
                amount="1",
                fee="0",
                signature="02" * 64,
                timestamp=1_700_000_000_000,
                public_key=PUBKEY_HEX,
            )
        )
    assert excinfo.value.status_code == 200
    assert "result unknown" in str(excinfo.value)


def test_non_json_read_endpoint_is_not_unknown_transfer():
    # A non-JSON reply on a read path is a plain typed API error; the
    # unknown-result warning is reserved for submitted transfers.
    client = make_client(
        {("GET", "/health"): httpx.Response(200, text="not json")}
    )
    with pytest.raises(NonJSONResponseError) as excinfo:
        run(client.health())
    assert not isinstance(excinfo.value, TransferResultUnknownError)
    assert "result unknown" not in str(excinfo.value)


# ---------------------------------------------------------------------------
# Unchanged behaviour: valid JSON, shape guards, redirects, HTTP errors
# ---------------------------------------------------------------------------
def test_valid_json_object_still_parses():
    client = make_client(
        {("GET", "/health"): httpx.Response(200, json={"status": "ok"})}
    )
    assert run(client.health()) == {"status": "ok"}


def test_valid_json_list_still_parses():
    miners = [{"miner_id": "miner-alpha"}]
    client = make_client({("GET", "/miners"): httpx.Response(200, json=miners)})
    assert run(client.get_miners()) == miners


def test_json_array_for_object_endpoint_still_raises_shape_guard():
    client = make_client({("GET", "/health"): httpx.Response(200, json=[1, 2])})
    with pytest.raises(APIError, match="Expected JSON object"):
        run(client.health())


def test_redirect_still_raises_api_error_with_status_code():
    client = make_client(
        {("GET", "/health"): httpx.Response(
            302, headers={"location": "https://elsewhere.fixture.test/"})}
    )
    with pytest.raises(APIError) as excinfo:
        run(client.health())
    assert excinfo.value.status_code == 302
    assert "redirected" in str(excinfo.value)


def test_http_error_json_body_unchanged():
    client = make_client(
        {("GET", "/health"): httpx.Response(500, json={"error": "boom"})}
    )
    with pytest.raises(APIError) as excinfo:
        run(client.health())
    assert excinfo.value.status_code == 500
    assert "API error 500" in str(excinfo.value)
    assert "boom" in str(excinfo.value)


def test_http_error_non_json_body_unchanged():
    client = make_client(
        {("GET", "/health"): httpx.Response(503, text="maintenance")}
    )
    with pytest.raises(APIError) as excinfo:
        run(client.health())
    assert excinfo.value.status_code == 503
    assert "API error 503" in str(excinfo.value)


# ---------------------------------------------------------------------------
# Lost reply after submission: same unknown outcome as a non-JSON 200
# ---------------------------------------------------------------------------
LOST_REPLY_EXCEPTIONS = [
    httpx.ReadTimeout("read timed out"),
    httpx.ReadError("connection dropped"),
    httpx.RemoteProtocolError("peer closed connection"),
]


@pytest.mark.parametrize(
    "lost", LOST_REPLY_EXCEPTIONS,
    ids=["read_timeout", "read_error", "remote_protocol_error"],
)
def test_transfer_signed_lost_reply_result_unknown(lost):
    calls = []
    client = make_client(
        {("POST", "/wallet/transfer/signed"): lost}, calls=calls
    )
    with pytest.raises(TransferResultUnknownError) as excinfo:
        run(
            client.transfer_signed(
                from_address=FROM_ADDR,
                to_address=TO_ADDR,
                amount="1",
                fee="0",
                signature="02" * 64,
                timestamp=1_700_000_000_000,
                public_key=PUBKEY_HEX,
            )
        )
    assert isinstance(excinfo.value, APIError)
    assert excinfo.value.status_code is None
    message = str(excinfo.value)
    assert "Transfer result unknown" in message
    assert "Check the sender balance before trying again" in message
    assert "could pay twice" in message
    assert calls.count(("POST", "/wallet/transfer/signed")) == 1


def test_wallet_transfer_read_timeout_result_unknown_no_retry():
    calls = []
    client = make_client(
        {
            ("GET", "/network/info"): httpx.Response(
                200, json={"chain_id": "rustchain-fixture-1"}
            ),
            ("POST", "/wallet/transfer/signed"): httpx.ReadTimeout(
                "read timed out"
            ),
        },
        calls=calls,
    )
    with pytest.raises(TransferResultUnknownError) as excinfo:
        run(client.wallet_transfer_with_wallet(_FakeWallet(), TO_ADDR, "1", "0"))
    assert "could pay twice" in str(excinfo.value)
    # No chain_id refetch / re-sign retry after an unknown outcome.
    assert calls.count(("POST", "/wallet/transfer/signed")) == 1
    assert calls.count(("GET", "/network/info")) == 1


def test_transfer_signed_connect_error_is_plain():
    # Never reached the node: nothing was submitted, safe to retry,
    # so no unknown-result warning.
    client = make_client(
        {("POST", "/wallet/transfer/signed"): httpx.ConnectError("refused")}
    )
    with pytest.raises(SDKConnectionError) as excinfo:
        run(
            client.transfer_signed(
                from_address=FROM_ADDR,
                to_address=TO_ADDR,
                amount="1",
                fee="0",
                signature="02" * 64,
                timestamp=1_700_000_000_000,
                public_key=PUBKEY_HEX,
            )
        )
    assert not isinstance(excinfo.value, TransferResultUnknownError)
    assert "result unknown" not in str(excinfo.value)
    assert "could pay twice" not in str(excinfo.value)


def test_transfer_signed_400_rejection_is_plain():
    # The node answered and rejected it: a plain APIError, no
    # unknown-result wording.
    client = make_client(
        {
            ("POST", "/wallet/transfer/signed"): httpx.Response(
                400, json={"error": "invalid signature"}
            )
        }
    )
    with pytest.raises(APIError) as excinfo:
        run(
            client.transfer_signed(
                from_address=FROM_ADDR,
                to_address=TO_ADDR,
                amount="1",
                fee="0",
                signature="02" * 64,
                timestamp=1_700_000_000_000,
                public_key=PUBKEY_HEX,
            )
        )
    assert not isinstance(excinfo.value, TransferResultUnknownError)
    assert excinfo.value.status_code == 400
    assert "result unknown" not in str(excinfo.value)
    assert "could pay twice" not in str(excinfo.value)


def test_lost_reply_on_non_transfer_post_is_not_unknown_transfer():
    # The unknown-transfer warning is scoped to the submission point;
    # other POSTs get the plain lost-reply error.
    client = make_client(
        {("POST", "/beacon/submit"): httpx.ReadTimeout("read timed out")}
    )
    with pytest.raises(ResponseLostError) as excinfo:
        run(client.beacon_submit({"x": 1}))
    assert not isinstance(excinfo.value, TransferResultUnknownError)
    assert "could pay twice" not in str(excinfo.value)


@pytest.mark.parametrize("status", [500, 502, 504])
def test_transfer_signed_5xx_result_unknown(status):
    client = make_client(
        {
            ("POST", "/wallet/transfer/signed"): httpx.Response(
                status, json={"error": "upstream unavailable"}
            ),
        }
    )
    with pytest.raises(TransferResultUnknownError) as excinfo:
        run(
            client.transfer_signed(
                from_address=FROM_ADDR,
                to_address=TO_ADDR,
                amount="1",
                fee="0",
                signature="02" * 64,
                timestamp=1_700_000_000_000,
                public_key=PUBKEY_HEX,
            )
        )
    assert excinfo.value.status_code == status
    assert "result unknown" in str(excinfo.value)
    assert "could pay twice" in str(excinfo.value)


def test_transfer_signed_4xx_stays_plain_rejection():
    client = make_client(
        {
            ("POST", "/wallet/transfer/signed"): httpx.Response(
                400, json={"error": "invalid signature"}
            ),
        }
    )
    with pytest.raises(APIError) as excinfo:
        run(
            client.transfer_signed(
                from_address=FROM_ADDR,
                to_address=TO_ADDR,
                amount="1",
                fee="0",
                signature="02" * 64,
                timestamp=1_700_000_000_000,
                public_key=PUBKEY_HEX,
            )
        )
    assert not isinstance(excinfo.value, TransferResultUnknownError)
    assert excinfo.value.status_code == 400
