"""
RustChain Async HTTP Client
Provides async access to the RustChain network RPC API.
"""

import re

import httpx
from typing import Dict, List, Any, Optional

from .exceptions import (
    RustChainError,
    ConnectionError as RCConnectionError,
    APIError,
    NonJSONResponseError,
    ResponseLostError,
    TransferResultUnknownError,
)


# Same accepted shape as the node (payout_preflight.validate_wallet_transfer_signed).
_CHAIN_ID_RE = re.compile(r"[A-Za-z0-9._-]{1,64}")
DEFAULT_NODE_URL = "https://rustchain.org"


class RustChainClient:
    """
    Async HTTP client for the RustChain blockchain network.

    Args:
        base_url: Base URL of the RustChain node RPC endpoint.
                   Defaults to "https://rustchain.org".
        timeout: Request timeout in seconds. Defaults to 30.

    Example:
        import asyncio
        from rustchain_sdk import RustChainClient

        async def main():
            client = RustChainClient()
            health = await client.health()
            print(health)
            balance = await client.get_balance("RTC...")
            print(balance)

        asyncio.run(main())
    """

    def __init__(
        self,
        base_url: str = DEFAULT_NODE_URL,
        timeout: float = 30.0,
        verify: Optional[bool] = None,
    ):
        self._base_url = base_url.rstrip("/")
        self._timeout = timeout
        self._client: Optional[httpx.AsyncClient] = None
        self._chain_id: Optional[str] = None
        # Use pinned cert if available, else system CA bundle
        import os
        if verify is not None:
            self._tls_verify = verify
        else:
            cert = os.path.expanduser("~/.rustchain/node_cert.pem")
            if os.path.exists(cert):
                self._tls_verify = cert
            else:
                import logging
                logging.warning("RustChain node cert not found at ~/.rustchain/node_cert.pem. Falling back to system CA (SSL verification may fail for self-signed nodes). Set verify=False or use R_CA_CERT= to override.")
                self._tls_verify = True

    async def _get_client(self) -> httpx.AsyncClient:
        """Lazily create the HTTP client."""
        if self._client is None:
            self._client = httpx.AsyncClient(
                base_url=self._base_url,
                timeout=self._timeout,
                verify=self._tls_verify,
            )
        return self._client

    @staticmethod
    def _parse_json_response(response: httpx.Response) -> Any:
        """
        Parse a 2xx response body as JSON.

        A 2xx body that is not JSON (gateway splash page, captive portal,
        wrong service behind the URL) is an API error, never a success:
        callers must not mistake it for a completed operation, above all
        not for a submitted transfer. The body excerpt in the error is
        truncated so an unbounded response is never echoed back.
        """
        try:
            return response.json()
        except Exception:
            excerpt = (response.text or "")[:200]
            raise NonJSONResponseError(
                f"Node returned a non-JSON response "
                f"(HTTP {response.status_code}): {excerpt!r}",
                status_code=response.status_code,
            )

    async def _post(
        self,
        path: str,
        params: Optional[Dict[str, Any]] = None,
        json_data: Optional[Dict[str, Any]] = None,
        headers: Optional[Dict[str, str]] = None,
    ) -> Any:
        """
        Internal POST helper.

        Args:
            path: API endpoint path (e.g. "/health").
            params: Optional query parameters.
            json_data: Optional JSON body.

        Returns:
            Parsed JSON response.

        Raises:
            RCConnectionError: On connection failure.
            APIError: On API-level errors.
        """
        try:
            client = await self._get_client()
            response = await client.post(
                path,
                params=params,
                json=json_data,
                headers=headers,
            )
            response.raise_for_status()
            return self._parse_json_response(response)
        except httpx.ConnectError as e:
            # Never reached the node: nothing was submitted, so this
            # stays a plain connection error, safe to retry.
            raise RCConnectionError(f"Failed to connect to {self._base_url}: {e}")
        except (httpx.ReadTimeout, httpx.ReadError,
                httpx.RemoteProtocolError) as e:
            # The request was sent but no usable reply arrived. The
            # node may have processed it, so callers must not treat
            # this as a plain failure -- on the transfer path a blind
            # retry could pay twice.
            raise ResponseLostError(
                f"Request to {path} was sent but no usable reply "
                f"arrived ({type(e).__name__}: {e})"
            ) from e
        except httpx.HTTPStatusError as e:
            error_body = None
            try:
                error_body = e.response.json()
                message = error_body.get("message") or error_body.get("error") or str(e)
            except Exception:
                message = str(e)
            raise APIError(
                f"API error {e.response.status_code}: {message}",
                status_code=e.response.status_code,
                response_body=error_body if isinstance(error_body, dict) else None,
            )
        except RustChainError:
            raise
        except Exception as e:
            raise RustChainError(f"Unexpected error: {e}")

    async def _get(
        self,
        path: str,
        params: Optional[Dict[str, Any]] = None,
        headers: Optional[Dict[str, str]] = None,
    ) -> Any:
        """
        Internal GET helper.

        Args:
            path: API endpoint path.
            params: Optional query parameters.

        Returns:
            Parsed JSON response.

        Raises:
            RCConnectionError: On connection failure.
            APIError: On API-level errors.
        """
        try:
            client = await self._get_client()
            response = await client.get(
                path, params=params, follow_redirects=False, headers=headers
            )
            if 300 <= response.status_code < 400:
                location = response.headers.get("location", "")
                raise APIError(
                    f"API redirected: HTTP {response.status_code} to {location}",
                    status_code=response.status_code,
                )
            response.raise_for_status()
            return self._parse_json_response(response)
        except httpx.ConnectError as e:
            raise RCConnectionError(f"Failed to connect to {self._base_url}: {e}")
        except httpx.HTTPStatusError as e:
            error_body = None
            try:
                error_body = e.response.json()
                message = error_body.get("message") or error_body.get("error") or str(e)
            except Exception:
                message = str(e)
            raise APIError(
                f"API error {e.response.status_code}: {message}",
                status_code=e.response.status_code,
                response_body=error_body if isinstance(error_body, dict) else None,
            )
        except RustChainError:
            raise
        except Exception as e:
            raise RustChainError(f"Unexpected error: {e}")

    async def _post_object(
        self,
        path: str,
        params: Optional[Dict[str, Any]] = None,
        json_data: Optional[Dict[str, Any]] = None,
        headers: Optional[Dict[str, str]] = None,
    ) -> Dict[str, Any]:
        result = await self._post(path, params=params, json_data=json_data, headers=headers)
        if not isinstance(result, dict):
            raise APIError("Expected JSON object response")
        return result

    async def _get_object(
        self,
        path: str,
        params: Optional[Dict[str, Any]] = None,
        headers: Optional[Dict[str, str]] = None,
    ) -> Dict[str, Any]:
        result = await self._get(path, params=params, headers=headers)
        if not isinstance(result, dict):
            raise APIError("Expected JSON object response")
        return result

    async def close(self) -> None:
        """Close the underlying HTTP client."""
        if self._client is not None:
            await self._client.aclose()
            self._client = None

    async def __aenter__(self) -> "RustChainClient":
        return self

    async def __aexit__(self, *args) -> None:
        await self.close()

    # ─────────────────────────────────────────────────────────────────
    # Health & Network
    # ─────────────────────────────────────────────────────────────────

    async def health(self) -> Dict[str, Any]:
        """
        Check node health status.

        Returns:
            Health status dict with node info.
        """
        return await self._get_object("/health")

    async def network_info(self) -> Dict[str, Any]:
        """Get network info (``chain_id``, network, version) from ``/network/info``."""
        return await self._get_object("/network/info")

    async def get_chain_id(self) -> str:
        """
        The node's chain id, which signed transfers must bind (cross-network
        replay protection). Fetched from ``/network/info`` once and cached.
        """
        if self._chain_id is None:
            chain_id = (await self.network_info()).get("chain_id")
            if not isinstance(chain_id, str) or not _CHAIN_ID_RE.fullmatch(chain_id):
                raise APIError(f"Node returned invalid chain_id: {chain_id!r}")
            self._chain_id = chain_id
        return self._chain_id

    async def get_epoch(self) -> Dict[str, Any]:
        """
        Get current epoch information.

        Returns:
            Dict with epoch number, start_time, end_time, etc.
        """
        return await self._get_object("/epoch")

    async def get_headers_tip(self) -> Dict[str, Any]:
        """
        Get the current headers tip (chain head).

        Returns:
            Dict with header height, hash, timestamp, etc.
        """
        return await self._get_object("/headers/tip")

    # ─────────────────────────────────────────────────────────────────
    # Miners & Attestation
    # ─────────────────────────────────────────────────────────────────

    async def get_miners(self) -> List[Dict[str, Any]]:
        """
        Get list of active miners.

        Returns:
            List of miner info dicts.
        """
        result = await self._get("/miners")
        if isinstance(result, list):
            return result
        if isinstance(result, dict):
            for key in ("miners", "data", "items"):
                miners = result.get(key)
                if isinstance(miners, list):
                    return miners
        return []

    async def get_attestation_status(self, miner_public_key: str) -> Dict[str, Any]:
        """
        Get attestation status for a miner.

        Args:
            miner_public_key: The miner's public key.

        Returns:
            Attestation status dict.
        """
        return await self._get_object(
            "/attestation/status",
            params={"miner_public_key": miner_public_key},
        )

    async def attest_challenge(self, miner_public_key: str) -> Dict[str, Any]:
        """
        Request an attestation challenge for a miner.

        Args:
            miner_public_key: The miner's public key.

        Returns:
            Challenge dict with challenge string and expiry.
        """
        return await self._post_object(
            "/attestation/challenge",
            json_data={"miner_public_key": miner_public_key},
        )

    async def attest_submit(
        self,
        miner_public_key: str,
        challenge_response: str,
        signature: str,
    ) -> Dict[str, Any]:
        """
        Submit an attestation response.

        Args:
            miner_public_key: The miner's public key.
            challenge_response: The challenge response string.
            signature: Ed25519 signature over the challenge.

        Returns:
            Submission result dict.
        """
        return await self._post_object(
            "/attestation/submit",
            json_data={
                "miner_public_key": miner_public_key,
                "challenge_response": challenge_response,
                "signature": signature,
            },
        )

    async def get_bounty_multiplier(self) -> Dict[str, Any]:
        """
        Get the current bounty multiplier for attestation.

        Returns:
            Bounty multiplier info.
        """
        return await self._get_object("/attestation/bounty_multiplier")

    # ─────────────────────────────────────────────────────────────────
    # Wallet & Balances
    # ─────────────────────────────────────────────────────────────────

    async def get_balance(self, wallet_address: str) -> Dict[str, Any]:
        """
        Get balance for a wallet address.

        Args:
            wallet_address: The RTC wallet address.

        Returns:
            Dict with balance, nonce, etc.
        """
        return await self._get_object(
            "/wallet/balance",
            params={"address": wallet_address},
        )

    async def get_wallet_balance(self, miner_id: str) -> Dict[str, Any]:
        """
        Get wallet balance by miner ID.

        Args:
            miner_id: The miner identifier.

        Returns:
            Dict with wallet balance info.
        """
        return await self._get_object(
            "/wallet/balance",
            params={"miner_id": miner_id},
        )

    async def get_wallet_history(
        self,
        wallet_address: str,
        limit: int = 50,
    ) -> Dict[str, Any]:
        """
        Get transaction history for a wallet.

        Args:
            wallet_address: The wallet address.
            limit: Max number of transactions to return.

        Returns:
            Dict with transactions list and metadata.
        """
        return await self._get_object(
            "/wallet/history",
            params={"address": wallet_address, "limit": limit},
        )

    async def wallet_transfer_with_wallet(
        self,
        wallet,
        to_address: str,
        amount: float,
        fee: float = 0,
        memo: str = "",
        chain_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        Build and submit a signed transfer using a RustChainWallet.

        Args:
            wallet: A RustChainWallet instance.
            to_address: Recipient wallet address.
            amount: Amount to transfer in RTC.
            fee: Transaction fee in RTC.
            memo: Optional transfer memo (signed).
            chain_id: Chain id to bind into the signature. Defaults to the
                node's own chain id (``/network/info``); never sent chain-less.

        Returns:
            Transaction result dict.
        """
        explicit_chain_id = chain_id is not None
        if not explicit_chain_id:
            chain_id = await self.get_chain_id()
        try:
            return await self._submit_signed_with_wallet(wallet, to_address, amount, fee, memo, chain_id)
        except APIError as e:
            # A cached chain_id the node no longer recognizes (node switched
            # networks): refetch once and re-sign with a fresh nonce.
            mismatch = e.status_code == 400 and "chain_id does not match" in str(
                e.response_body.get("error", "")
            )
            if explicit_chain_id or not mismatch:
                raise
            self._chain_id = None
            chain_id = await self.get_chain_id()
            return await self._submit_signed_with_wallet(wallet, to_address, amount, fee, memo, chain_id)

    async def _submit_signed_with_wallet(self, wallet, to_address, amount, fee, memo, chain_id):
        transfer = wallet.sign_transfer(
            to_address, amount, fee, memo=memo, chain_id=chain_id
        )
        return await self.transfer_signed(
            from_address=transfer["from_address"],
            to_address=transfer["to_address"],
            amount=transfer["amount_rtc"],
            fee=transfer["fee_rtc"],
            signature=transfer["signature"],
            timestamp=transfer["nonce"],
            public_key=transfer["public_key"],
            memo=transfer.get("memo", ""),
            chain_id=transfer.get("chain_id"),
        )

    # ─────────────────────────────────────────────────────────────────
    # Transfers
    # ─────────────────────────────────────────────────────────────────

    async def transfer_signed(
        self,
        from_address: str,
        to_address: str,
        amount: float,
        fee: float,
        signature: str,
        timestamp: int,
        public_key: Optional[str] = None,
        memo: str = "",
        chain_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        Submit a signed transfer transaction.

        Args:
            from_address: Sender wallet address.
            to_address: Recipient wallet address.
            amount: Amount in RTC.
            fee: Transaction fee in RTC.
            signature: Hex-encoded Ed25519 signature.
            timestamp: Unique transfer nonce.
            public_key: Sender public key matching from_address.
            memo: Optional transfer memo.
            chain_id: Optional chain/network id.

        Returns:
            Transaction result dict with tx_hash, status, etc.
        """
        payload = {
            "from_address": from_address,
            "to_address": to_address,
            "amount_rtc": amount,
            "fee_rtc": fee,
            "nonce": timestamp,
            "signature": signature,
            "public_key": public_key or "",
        }
        if memo:
            payload["memo"] = memo
        if chain_id:
            payload["chain_id"] = chain_id

        try:
            return await self._post_object(
                "/wallet/transfer/signed", json_data=payload
            )
        except (NonJSONResponseError, ResponseLostError) as e:
            # The signed transfer was submitted, but the reply was not
            # JSON -- or no usable reply arrived at all -- so nothing
            # confirms whether it was accepted. Say so plainly: a blind
            # retry signs a new transfer and could pay twice. The
            # balance check has to come first. A ConnectError never
            # reaches here (nothing was submitted) and an HTTP 4xx is
            # a plain rejection; both stay unwarned.
            if isinstance(e, NonJSONResponseError):
                detail = f"the reply was not JSON ({e})"
            else:
                detail = f"the reply was lost ({e})"
            raise TransferResultUnknownError(
                "Transfer result unknown: the signed transfer was "
                f"submitted, but {detail}. "
                "Check the sender balance before trying again -- "
                "a retry signs a new transfer and could pay twice.",
                status_code=getattr(e, "status_code", None),
            ) from e
        except APIError as e:
            # A 5xx (e.g. nginx 502/504 while the node is still working)
            # does not prove rejection: the transfer may have gone
            # through. A 4xx is a plain rejection and stays as-is.
            if e.status_code is None or not 500 <= e.status_code < 600:
                raise
            raise TransferResultUnknownError(
                "Transfer result unknown: the signed transfer was "
                f"submitted, but the node replied HTTP {e.status_code}. "
                "Check the sender balance before trying again -- "
                "a retry signs a new transfer and could pay twice.",
                status_code=e.status_code,
                response_body=e.response_body,
            ) from e

    # ─────────────────────────────────────────────────────────────────
    # Beacon
    # ─────────────────────────────────────────────────────────────────

    async def beacon_submit(self, envelope: Dict) -> Dict[str, Any]:
        """
        Submit a beacon envelope.

        Args:
            envelope: Beacon envelope dict.

        Returns:
            Submission result.
        """
        return await self._post_object("/beacon/submit", json_data={"envelope": envelope})

    # ─────────────────────────────────────────────────────────────────
    # Governance
    # ─────────────────────────────────────────────────────────────────

    async def governance_propose(
        self,
        proposer: str,
        proposal_type: str,
        description: str,
        payload: Dict,
    ) -> Dict[str, Any]:
        """
        Submit a governance proposal.

        Args:
            proposer: Proposer's wallet address.
            proposal_type: Type of proposal (e.g. "param_change", "treasury").
            description: Human-readable description.
            payload: Proposal-specific payload dict.

        Returns:
            Proposal result with proposal_id.
        """
        return await self._post_object(
            "/governance/propose",
            json_data={
                "proposer": proposer,
                "proposal_type": proposal_type,
                "description": description,
                "payload": payload,
            },
        )

    async def governance_vote(
        self,
        voter: str,
        proposal_id: int,
        vote: str,
        signature: str,
    ) -> Dict[str, Any]:
        """
        Cast a vote on a governance proposal.

        Args:
            voter: Voter's wallet address.
            proposal_id: ID of the proposal.
            vote: Vote choice ("yes", "no", or "abstain").
            signature: Ed25519 signature over the vote.

        Returns:
            Vote submission result.
        """
        return await self._post_object(
            "/governance/vote",
            json_data={
                "voter": voter,
                "proposal_id": proposal_id,
                "vote": vote,
                "signature": signature,
            },
        )

    async def list_governance_proposals(self, status: str = None) -> List[Dict[str, Any]]:
        """
        List governance proposals.

        Args:
            status: Optional filter: "active", "passed", "rejected", "executed".

        Returns:
            List of proposal dicts.
        """
        params = {}
        if status:
            params["status"] = status
        result = await self._get("/governance/proposals", params=params)
        if isinstance(result, list):
            return result
        if isinstance(result, dict):
            proposals = result.get("proposals", [])
            if isinstance(proposals, list):
                return proposals
        return []

    # ─────────────────────────────────────────────────────────────────
    # Governance (signed, /api/governance/* server contract)
    # ─────────────────────────────────────────────────────────────────

    async def governance_propose_signed(
        self,
        miner_id: str,
        title: str,
        description: str,
        proposal_type: str,
        signature: str,
        timestamp: int,
        parameter_key: Optional[str] = None,
        parameter_value: Optional[str] = None,
        admin_key: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        Submit a signed governance proposal to ``POST /api/governance/propose``.

        The caller must have signed the canonical message
        ``f"propose:{miner_id}:{timestamp}"`` with the Ed25519 key that
        controls ``miner_id`` (the node verifies this server-side).
        """
        body: Dict[str, Any] = {
            "miner_id": miner_id,
            "title": title,
            "description": description,
            "proposal_type": proposal_type,
            "signature": signature,
            "timestamp": int(timestamp),
        }
        if parameter_key is not None:
            body["parameter_key"] = parameter_key
        if parameter_value is not None:
            body["parameter_value"] = parameter_value
        headers = {"X-Admin-Key": admin_key} if admin_key else None
        return await self._post_object(
            "/api/governance/propose", json_data=body, headers=headers
        )

    async def governance_vote_signed(
        self,
        miner_id: str,
        proposal_id: int,
        vote: str,
        signature: str,
        timestamp: int,
        admin_key: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        Cast a signed vote on ``POST /api/governance/vote``.

        The caller must have signed the canonical message
        ``f"vote:{miner_id}:{timestamp}"`` with the Ed25519 key that
        controls ``miner_id`` (an active attestation is required server-side).
        """
        headers = {"X-Admin-Key": admin_key} if admin_key else None
        return await self._post_object(
            "/api/governance/vote",
            json_data={
                "miner_id": miner_id,
                "proposal_id": int(proposal_id),
                "vote": vote,
                "signature": signature,
                "timestamp": int(timestamp),
            },
            headers=headers,
        )

    async def governance_list_proposals(
        self,
        status: Optional[str] = None,
        admin_key: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        List proposals from ``GET /api/governance/proposals``.

        Returns the server's ``{"proposals": [...], "count": n}`` object.
        Some deployments gate this route behind ``X-Admin-Key``; pass
        ``admin_key`` when the node requires it.
        """
        params: Dict[str, Any] = {}
        if status:
            params["status"] = status
        headers = {"X-Admin-Key": admin_key} if admin_key else None
        result = await self._get("/api/governance/proposals", params=params, headers=headers)
        if isinstance(result, dict):
            return result
        if isinstance(result, list):
            return {"proposals": result, "count": len(result)}
        return {"proposals": [], "count": 0}

    async def governance_get_proposal(
        self,
        proposal_id: int,
        admin_key: Optional[str] = None,
        votes_limit: int = 500,
    ) -> Dict[str, Any]:
        """
        Fetch one proposal with its vote tally from
        ``GET /api/governance/proposal/<id>``.

        The returned ``votes`` entries carry the server-computed antiquity
        ``weight`` field (1 RTC = 1 vote, weighted by hardware antiquity).
        """
        headers = {"X-Admin-Key": admin_key} if admin_key else None
        return await self._get_object(
            f"/api/governance/proposal/{int(proposal_id)}",
            params={"votes_limit": int(votes_limit)},
            headers=headers,
        )

    async def governance_get_results(
        self,
        proposal_id: int,
        admin_key: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Fetch final results from ``GET /api/governance/results/<id>``."""
        headers = {"X-Admin-Key": admin_key} if admin_key else None
        return await self._get_object(
            f"/api/governance/results/{int(proposal_id)}", headers=headers
        )

    # ─────────────────────────────────────────────────────────────────
    # Explorer
    # ─────────────────────────────────────────────────────────────────

    async def explorer_blocks(self, limit: int = 20) -> List[Dict[str, Any]]:
        """
        Get recent blocks from the explorer.

        Args:
            limit: Number of blocks to return.

        Returns:
            List of block dicts.
        """
        result = await self._get("/explorer/blocks", params={"limit": limit})
        if isinstance(result, list):
            return result
        if isinstance(result, dict):
            blocks = result.get("blocks", [])
            if isinstance(blocks, list):
                return blocks
        return []

    async def explorer_transactions(
        self,
        address: str = None,
        limit: int = 20,
    ) -> List[Dict[str, Any]]:
        """
        Get transactions from the explorer.

        Args:
            address: Optional address filter.
            limit: Number of transactions to return.

        Returns:
            List of transaction dicts.
        """
        params = {"limit": limit}
        if address:
            params["address"] = address
        result = await self._get("/explorer/transactions", params=params)
        if isinstance(result, list):
            return result
        if isinstance(result, dict):
            transactions = result.get("transactions", [])
            if isinstance(transactions, list):
                return transactions
        return []

    # ─────────────────────────────────────────────────────────────────
    # Epoch & Rewards
    # ─────────────────────────────────────────────────────────────────

    async def get_epoch_rewards(self, epoch_number: int) -> Dict[str, Any]:
        """
        Get reward distribution for a specific epoch.

        Args:
            epoch_number: The epoch number.

        Returns:
            Dict with reward distribution info.
        """
        return await self._get_object(
            "/epoch/rewards",
            params={"epoch_number": epoch_number},
        )
