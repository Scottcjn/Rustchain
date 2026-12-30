"""
Tests for RustChainClient.
Uses respx for HTTP mocking.
"""

import httpx
import pytest
import respx
import json
from rustchain_sdk.client import DEFAULT_NODE_URL, RustChainClient
from rustchain_sdk.exceptions import ConnectionError, APIError
from rustchain_sdk.wallet import RustChainWallet


class TestRustChainClientInit:
    """Test client initialization."""

    def test_default_base_url(self):
        """Default base URL is set correctly."""
        client = RustChainClient()
        assert client._base_url == DEFAULT_NODE_URL

    def test_custom_base_url(self):
        """Custom base URL is set correctly."""
        client = RustChainClient(base_url="https://custom.node.com")
        assert client._base_url == "https://custom.node.com"

    def test_base_url_trailing_slash_stripped(self):
        """Trailing slash is stripped from base URL."""
        client = RustChainClient(base_url="https://node.com/")
        assert client._base_url == "https://node.com"

    def test_default_timeout(self):
        """Default timeout is 30 seconds."""
        client = RustChainClient()
        assert client._timeout == 30.0


class TestRustChainClientContextManager:
    """Test async context manager."""

    @pytest.mark.asyncio
    async def test_context_manager_closes_client(self):
        """Context manager closes the HTTP client on exit."""
        client = RustChainClient()
        async with client as c:
            assert c is client
        # Client should be closed after exiting
        assert client._client is None

    @pytest.mark.asyncio
    async def test_close_idempotent(self):
        """Calling close multiple times is safe."""
        client = RustChainClient()
        await client.close()
        await client.close()  # Should not raise


class TestRustChainClientHealth:
    """Test health endpoint."""

    @pytest.mark.asyncio
    @respx.mock
    async def test_health_returns_dict(self):
        """Health returns a dict."""
        respx.get(f"{DEFAULT_NODE_URL}/health").mock(
            return_value=httpx.Response(200, json={"status": "ok", "version": "1.0.0"})
        )
        async with RustChainClient() as client:
            result = await client.health()
        assert isinstance(result, dict)
        assert result["status"] == "ok"

    @pytest.mark.asyncio
    @respx.mock
    async def test_health_raises_on_connection_error(self):
        """Connection error raises RustChainError."""
        respx.get(f"{DEFAULT_NODE_URL}/health").mock(
            side_effect=httpx.ConnectError("Connection refused")
        )
        async with RustChainClient() as client:
            with pytest.raises(ConnectionError):
                await client.health()

    @pytest.mark.asyncio
    @respx.mock
    async def test_health_rejects_non_object_json(self):
        """Health rejects non-object JSON responses."""
        respx.get(f"{DEFAULT_NODE_URL}/health").mock(
            return_value=httpx.Response(200, json=["not", "an", "object"])
        )
        async with RustChainClient() as client:
            with pytest.raises(APIError, match="Expected JSON object response"):
                await client.health()

    @pytest.mark.asyncio
    @respx.mock
    async def test_health_http_error_preserves_error_field_and_response_body(self):
        """GET HTTP error preserves 'error' message and response_body."""
        payload = {"error": "fixture temporarily unavailable", "retry_after": 60}
        respx.get(f"{DEFAULT_NODE_URL}/health").mock(
            return_value=httpx.Response(503, json=payload)
        )
        async with RustChainClient() as client:
            with pytest.raises(APIError) as exc_info:
                await client.health()
        assert exc_info.value.status_code == 503
        assert "fixture temporarily unavailable" in exc_info.value.message
        assert exc_info.value.response_body == payload

    @pytest.mark.asyncio
    @respx.mock
    async def test_health_http_error_preserves_message_field_and_response_body(self):
        """GET HTTP error preserves 'message' field and response_body."""
        payload = {"message": "node under maintenance", "code": 5031}
        respx.get(f"{DEFAULT_NODE_URL}/health").mock(
            return_value=httpx.Response(503, json=payload)
        )
        async with RustChainClient() as client:
            with pytest.raises(APIError) as exc_info:
                await client.health()
        assert exc_info.value.status_code == 503
        assert "node under maintenance" in exc_info.value.message
        assert exc_info.value.response_body == payload


class TestRustChainClientEpoch:
    """Test epoch endpoint."""

    @pytest.mark.asyncio
    @respx.mock
    async def test_get_epoch_returns_dict(self):
        """get_epoch returns epoch info dict."""
        respx.get(f"{DEFAULT_NODE_URL}/epoch").mock(
            return_value=httpx.Response(200, json={
                "epoch_number": 42,
                "start_time": 1700000000,
                "end_time": 1700064000,
            })
        )
        async with RustChainClient() as client:
            result = await client.get_epoch()
        assert isinstance(result, dict)
        assert result["epoch_number"] == 42


class TestRustChainClientMiners:
    """Test miners endpoints."""

    @pytest.mark.asyncio
    @respx.mock
    async def test_get_miners_returns_list(self):
        """get_miners returns a list of miner dicts."""
        respx.get(f"{DEFAULT_NODE_URL}/miners").mock(
            return_value=httpx.Response(200, json=[
                {"public_key": "pk1", "score": 100},
                {"public_key": "pk2", "score": 90},
            ])
        )
        async with RustChainClient() as client:
            miners = await client.get_miners()
        assert isinstance(miners, list)
        assert len(miners) == 2

    @pytest.mark.asyncio
    @respx.mock
    async def test_get_miners_handles_dict_response(self):
        """get_miners handles miners nested in dict response."""
        respx.get(f"{DEFAULT_NODE_URL}/miners").mock(
            return_value=httpx.Response(200, json={
                "miners": [{"public_key": "pk1", "score": 100}]
            })
        )
        async with RustChainClient() as client:
            miners = await client.get_miners()
        assert isinstance(miners, list)
        assert len(miners) == 1

    @pytest.mark.asyncio
    @respx.mock
    async def test_get_miners_returns_empty_for_scalar_response(self):
        """get_miners ignores malformed scalar JSON responses."""
        respx.get(f"{DEFAULT_NODE_URL}/miners").mock(
            return_value=httpx.Response(200, json="not-a-list")
        )
        async with RustChainClient() as client:
            miners = await client.get_miners()
        assert miners == []

    @pytest.mark.asyncio
    @respx.mock
    async def test_get_miners_handles_data_envelope(self):
        """get_miners handles compatible data envelopes."""
        route = respx.get(f"{DEFAULT_NODE_URL}/miners").mock(
            return_value=httpx.Response(200, json={
                "data": [{"public_key": "pk1", "score": 100}],
                "pagination": {"total": 1},
            })
        )
        async with RustChainClient() as client:
            miners = await client.get_miners()
        assert miners == [{"public_key": "pk1", "score": 100}]
        assert route.called

    @pytest.mark.asyncio
    @respx.mock
    async def test_get_miners_handles_items_envelope(self):
        """get_miners handles compatible items envelopes."""
        route = respx.get(f"{DEFAULT_NODE_URL}/miners").mock(
            return_value=httpx.Response(200, json={
                "items": [{"public_key": "pk2", "score": 90}]
            })
        )
        async with RustChainClient() as client:
            miners = await client.get_miners()
        assert miners == [{"public_key": "pk2", "score": 90}]
        assert route.called


class TestRustChainClientBalance:
    """Test balance endpoints."""

    @pytest.mark.asyncio
    @respx.mock
    async def test_get_balance_returns_dict(self):
        """get_balance returns balance info dict."""
        respx.get(f"{DEFAULT_NODE_URL}/wallet/balance").mock(
            return_value=httpx.Response(200, json={
                "address": "RTCabc123",
                "balance": 1000,
                "nonce": 5,
            })
        )
        async with RustChainClient() as client:
            result = await client.get_balance("RTCabc123")
        assert result["balance"] == 1000
        assert result["nonce"] == 5


class TestRustChainClientTransfer:
    """Test transfer endpoint."""

    @pytest.mark.asyncio
    @respx.mock
    async def test_transfer_signed_success(self):
        """transfer_signed returns tx result."""
        route = respx.post(f"{DEFAULT_NODE_URL}/wallet/transfer/signed").mock(
            return_value=httpx.Response(200, json={
                "tx_hash": "0xabc123",
                "status": "confirmed",
            })
        )
        async with RustChainClient() as client:
            result = await client.transfer_signed(
                from_address="RTCfrom",
                to_address="RTCto",
                amount=100,
                fee=1,
                signature="sighex",
                timestamp=1700000000,
                public_key="pubhex",
                memo="sdk test",
            )
        assert result["tx_hash"] == "0xabc123"
        assert result["status"] == "confirmed"
        assert route.calls[0].request.url.path == "/wallet/transfer/signed"
        assert json.loads(route.calls[0].request.content) == {
            "from_address": "RTCfrom",
            "to_address": "RTCto",
            "amount_rtc": 100,
            "fee_rtc": 1,
            "nonce": 1700000000,
            "signature": "sighex",
            "public_key": "pubhex",
            "memo": "sdk test",
        }

    @pytest.mark.asyncio
    @respx.mock
    async def test_wallet_transfer_with_wallet_sends_fee_rtc(self):
        """wallet_transfer_with_wallet preserves a caller-supplied fee."""
        route = respx.post(f"{DEFAULT_NODE_URL}/wallet/transfer/signed").mock(
            return_value=httpx.Response(200, json={
                "tx_hash": "0xabc123",
                "status": "confirmed",
            })
        )
        respx.get(f"{DEFAULT_NODE_URL}/network/info").mock(
            return_value=httpx.Response(200, json={"chain_id": "rustchain-mainnet-v2"})
        )
        wallet = RustChainWallet.create(strength=128)
        async with RustChainClient() as client:
            await client.wallet_transfer_with_wallet(
                wallet,
                to_address="RTCrecipient123",
                amount=2.5,
                fee=1,
            )

        payload = json.loads(route.calls[0].request.content)
        assert payload["fee_rtc"] == 1.0
        assert payload["amount_rtc"] == 2.5
        assert route.calls[0].request.url.path == "/wallet/transfer/signed"

    @pytest.mark.asyncio
    @respx.mock
    async def test_wallet_transfer_with_wallet_binds_node_chain_id(self):
        """The node's chain_id is sent AND bound into the signed message."""
        info = respx.get(f"{DEFAULT_NODE_URL}/network/info").mock(
            return_value=httpx.Response(200, json={"chain_id": "rustchain-testnet-v2"})
        )
        route = respx.post(f"{DEFAULT_NODE_URL}/wallet/transfer/signed").mock(
            return_value=httpx.Response(200, json={"ok": True})
        )
        wallet = RustChainWallet.create(strength=128)
        async with RustChainClient() as client:
            await client.wallet_transfer_with_wallet(
                wallet, to_address="RTCrecipient123", amount=2.5, memo="m"
            )
            await client.wallet_transfer_with_wallet(
                wallet, to_address="RTCrecipient123", amount=1.0
            )

        assert info.call_count == 1  # cached per client
        payload = json.loads(route.calls[0].request.content)
        assert payload["chain_id"] == "rustchain-testnet-v2"
        assert payload["memo"] == "m"
        message = json.dumps(
            {
                "amount": 2.5,
                "chain_id": "rustchain-testnet-v2",
                "fee": 0.0,
                "from": wallet.address,
                "memo": "m",
                "nonce": str(payload["nonce"]),
                "to": "RTCrecipient123",
            },
            sort_keys=True,
            separators=(",", ":"),
        ).encode()
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

        # Raises InvalidSignature unless the signed bytes include chain_id.
        Ed25519PublicKey.from_public_bytes(bytes.fromhex(payload["public_key"])).verify(
            bytes.fromhex(payload["signature"]), message
        )

    @pytest.mark.asyncio
    @respx.mock
    async def test_wallet_transfer_refuses_invalid_node_chain_id(self):
        """A node that reports no usable chain_id gets no signature."""
        respx.get(f"{DEFAULT_NODE_URL}/network/info").mock(
            return_value=httpx.Response(200, json={"network": "mainnet"})
        )
        route = respx.post(f"{DEFAULT_NODE_URL}/wallet/transfer/signed").mock(
            return_value=httpx.Response(200, json={"ok": True})
        )
        wallet = RustChainWallet.create(strength=128)
        async with RustChainClient() as client:
            with pytest.raises(APIError):
                await client.wallet_transfer_with_wallet(
                    wallet, to_address="RTCrecipient123", amount=1.0
                )
        assert route.call_count == 0

    @pytest.mark.asyncio
    @respx.mock
    async def test_transfer_signed_raises_on_api_error(self):
        """API error raises APIError with status code."""
        respx.post(f"{DEFAULT_NODE_URL}/wallet/transfer/signed").mock(
            return_value=httpx.Response(400, json={"message": "Invalid signature"})
        )
        async with RustChainClient() as client:
            with pytest.raises(APIError) as exc_info:
                await client.transfer_signed(
                    "RTCfrom", "RTCto", 100, 0, "bad", 0, public_key="pubhex"
                )
            assert exc_info.value.status_code == 400


class TestRustChainClientExplorer:
    """Test explorer endpoints."""

    @pytest.mark.asyncio
    @respx.mock
    async def test_explorer_blocks_returns_list(self):
        """explorer_blocks returns list of blocks."""
        respx.get(f"{DEFAULT_NODE_URL}/explorer/blocks").mock(
            return_value=httpx.Response(200, json=[
                {"height": 100, "hash": "0x1"},
                {"height": 99, "hash": "0x2"},
            ])
        )
        async with RustChainClient() as client:
            blocks = await client.explorer_blocks(limit=20)
        assert isinstance(blocks, list)
        assert len(blocks) == 2
        assert blocks[0]["height"] == 100

    @pytest.mark.asyncio
    @respx.mock
    async def test_explorer_transactions_filters_by_address(self):
        """explorer_transactions sends address as param."""
        route = respx.get(f"{DEFAULT_NODE_URL}/explorer/transactions").mock(
            return_value=httpx.Response(200, json=[])
        )
        async with RustChainClient() as client:
            await client.explorer_transactions(address="RTCabc", limit=10)
        assert route.called
        assert route.calls[0].request.url.params["address"] == "RTCabc"


class TestRustChainClientGovernance:
    """Test governance endpoints."""

    @pytest.mark.asyncio
    @respx.mock
    async def test_list_governance_proposals(self):
        """list_governance_proposals returns list."""
        respx.get(f"{DEFAULT_NODE_URL}/governance/proposals").mock(
            return_value=httpx.Response(200, json=[
                {"id": 1, "type": "param_change", "status": "active"},
            ])
        )
        async with RustChainClient() as client:
            proposals = await client.list_governance_proposals()
        assert isinstance(proposals, list)
        assert proposals[0]["id"] == 1

    @pytest.mark.asyncio
    @respx.mock
    async def test_list_governance_proposals_reads_the_node_page_object(self):
        """The node answers with a page object; status is filtered here."""
        route = respx.get(f"{DEFAULT_NODE_URL}/governance/proposals").mock(
            return_value=httpx.Response(200, json={
                "ok": True, "total": 2, "limit": 50, "offset": 0, "count": 2,
                "proposals": [{"id": 2, "status": "active"}, {"id": 1, "status": "failed"}],
            })
        )
        async with RustChainClient() as client:
            everything = await client.list_governance_proposals()
            active = await client.list_governance_proposals(status="active")
        assert [p["id"] for p in everything] == [2, 1]
        assert [p["id"] for p in active] == [2]
        assert "status" not in route.calls[0].request.url.params

    @pytest.mark.asyncio
    @respx.mock
    async def test_governance_posts_send_the_fields_the_node_reads(self):
        propose = respx.post(f"{DEFAULT_NODE_URL}/governance/propose").mock(
            return_value=httpx.Response(201, json={"ok": True, "proposal": {"id": 1}})
        )
        vote = respx.post(f"{DEFAULT_NODE_URL}/governance/vote").mock(
            return_value=httpx.Response(200, json={"ok": True, "vote_weight": 1.0})
        )
        async with RustChainClient() as client:
            created = await client.governance_propose(
                wallet="RTCw", title="T", description="D", nonce="n", signature="aa", public_key="bb"
            )
            voted = await client.governance_vote(
                proposal_id=1, wallet="RTCw", vote="yes", nonce="m", signature="cc", public_key="bb"
            )
        assert created["proposal"]["id"] == 1 and voted["vote_weight"] == 1.0
        assert json.loads(propose.calls[0].request.content) == {
            "wallet": "RTCw", "title": "T", "description": "D",
            "nonce": "n", "signature": "aa", "public_key": "bb",
        }
        assert json.loads(vote.calls[0].request.content) == {
            "proposal_id": 1, "wallet": "RTCw", "vote": "yes",
            "nonce": "m", "signature": "cc", "public_key": "bb",
        }

    @pytest.mark.asyncio
    @respx.mock
    async def test_governance_page_and_detail_paths_and_params(self):
        page = respx.get(f"{DEFAULT_NODE_URL}/governance/proposals").mock(
            return_value=httpx.Response(200, json={"ok": True, "proposals": []})
        )
        detail = respx.get(f"{DEFAULT_NODE_URL}/governance/proposal/7").mock(
            return_value=httpx.Response(200, json={"ok": True, "proposal": {"id": 7}, "votes": []})
        )
        async with RustChainClient() as client:
            await client.governance_proposals_page(limit=5, offset=10)
            result = await client.get_governance_proposal(7, votes_limit=3)
        assert dict(page.calls[0].request.url.params) == {"limit": "5", "offset": "10"}
        assert dict(detail.calls[0].request.url.params) == {"votes_limit": "3"}
        assert result["proposal"]["id"] == 7


class TestRustChainClientAttestation:
    """Test attestation endpoints."""

    @pytest.mark.asyncio
    @respx.mock
    async def test_attest_challenge_returns_challenge(self):
        """attest_challenge returns challenge string."""
        respx.post(f"{DEFAULT_NODE_URL}/attestation/challenge").mock(
            return_value=httpx.Response(200, json={
                "challenge": "random-challenge-string",
                "expires_at": 1700010000,
            })
        )
        async with RustChainClient() as client:
            result = await client.attest_challenge("pk-hex")
        assert result["challenge"] == "random-challenge-string"

    @pytest.mark.asyncio
    @respx.mock
    async def test_attest_submit_success(self):
        """attest_submit returns submission result."""
        respx.post(f"{DEFAULT_NODE_URL}/attestation/submit").mock(
            return_value=httpx.Response(200, json={
                "status": "attested",
                "miner_public_key": "pk-hex",
            })
        )
        async with RustChainClient() as client:
            result = await client.attest_submit("pk-hex", "response", "sig")
        assert result["status"] == "attested"
