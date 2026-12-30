"""
Governance helpers for RustChain.

These match the routes the node serves in
``node/rustchain_v2_integrated_v2.2.1_rip200.py``:

    POST /governance/propose          wallet, title, description, nonce,
                                      signature, public_key
    GET  /governance/proposals        ?limit=&offset=
    GET  /governance/proposal/<id>    ?votes_limit=&votes_offset=
    POST /governance/vote             proposal_id, wallet, vote (yes/no),
                                      nonce, signature, public_key

The node checks that ``wallet`` is the address of ``public_key`` and verifies
an Ed25519 signature over canonical JSON (sorted keys, compact separators) of
the fields shown in :func:`propose_message` and :func:`vote_message`.

Rules such as the minimum balance to propose, the "active miner" requirement
to vote and the vote weight are applied by the node. This module does not
repeat them; it reports what the node answers.
"""

import hashlib
import json
import secrets
import time
from typing import Any, Dict, List, Optional

from .exceptions import APIError, GovernanceError, RustChainError, ValidationError

VALID_VOTES = frozenset({"yes", "no"})
# Mirrors GOVERNANCE_DESCRIPTION_MAX_LEN on the node; checked here only to
# fail before signing. The node remains the authority.
DESCRIPTION_MAX_LEN = 4000

# What each node error code means, for messages shown to people.
ERROR_HINTS = {
    "wallet_does_not_match_public_key": "the wallet address is not the address of the signing key",
    "invalid_signature": "the node rejected the signature",
    "invalid_public_key": "the public key is not valid hex",
    "insufficient_balance_to_propose": "the wallet balance is not above the minimum needed to propose",
    "nonce_already_used": "this nonce was already used by this wallet; sign again with a new one",
    "description_too_long": "the description is longer than the node allows",
    "proposal_not_found": "no proposal has that id",
    "proposal_not_active": "voting on this proposal has closed",
    "already_voted": "this wallet has already voted on this proposal",
    "inactive_miner": "only wallets with a recent miner attestation can vote",
    "no_balance": "the wallet has no balance, so its vote has no weight",
}


def new_nonce() -> str:
    """A fresh single-use nonce. The node stores nonces as strings."""
    return f"{int(time.time() * 1000)}-{secrets.token_hex(8)}"


def _canonical(payload: Dict[str, Any]) -> bytes:
    return json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()


def _clean_text(value: Any, name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValidationError(f"{name} must be a non-empty string")
    # The node strips these fields before it rebuilds the signed message.
    return value.strip()


def _clean_nonce(nonce: Any) -> str:
    if nonce is None:
        return new_nonce()
    if isinstance(nonce, bool) or not isinstance(nonce, (str, int)):
        raise ValidationError("nonce must be a string or an integer")
    text = str(nonce).strip()
    if not text:
        raise ValidationError("nonce must not be empty")
    return text


def _clean_proposal_id(proposal_id: Any) -> int:
    if isinstance(proposal_id, bool) or not isinstance(proposal_id, int) or proposal_id <= 0:
        raise ValidationError("proposal_id must be a positive integer")
    return proposal_id


def _clean_vote(vote: Any) -> str:
    value = vote.strip().lower() if isinstance(vote, str) else ""
    if value not in VALID_VOTES:
        raise ValidationError("vote must be 'yes' or 'no'")
    return value


def propose_message(wallet: str, title: str, description: str, nonce: str) -> bytes:
    """Bytes the node verifies for ``POST /governance/propose``."""
    return _canonical({
        "description": description,
        "nonce": nonce,
        "title": title,
        "wallet": wallet,
    })


def vote_message(wallet: str, proposal_id: int, vote: str, nonce: str) -> bytes:
    """Bytes the node verifies for ``POST /governance/vote``."""
    return _canonical({
        "proposal_id": proposal_id,
        "wallet": wallet,
        "vote": vote,
        "nonce": nonce,
    })


def describe_error(exc: BaseException) -> str:
    """A one-line explanation of a governance failure, using the node's code."""
    if isinstance(exc, APIError):
        body = exc.response_body or {}
        code = body.get("error")
        if isinstance(code, str) and code in ERROR_HINTS:
            text = f"{code}: {ERROR_HINTS[code]}"
            if code == "insufficient_balance_to_propose" and "required_gt_rtc" in body:
                text += f" (need more than {body['required_gt_rtc']} RTC, have {body.get('balance_rtc')})"
            if code == "inactive_miner" and body.get("reason"):
                text += f" ({body['reason']})"
            if code == "proposal_not_active" and body.get("status"):
                text += f" (status: {body['status']})"
            return text
    return str(exc)


class GovernanceManager:
    """Sign and submit governance actions with a RustChain wallet.

    ``wallet`` may be omitted for read-only use (``list_proposals`` and
    ``get_proposal``).
    """

    VALID_VOTES = VALID_VOTES

    def __init__(self, client: Any, wallet: Any = None):
        if client is None:
            raise ValidationError("client is required")
        if wallet is not None:
            if not getattr(wallet, "address", None):
                raise ValidationError("wallet.address is required")
            if not callable(getattr(wallet, "sign", None)):
                raise ValidationError("wallet.sign(message) is required")
            if not getattr(wallet, "public_key_hex", None):
                raise ValidationError("wallet.public_key_hex is required")
            try:
                derived = "RTC" + hashlib.sha256(bytes.fromhex(wallet.public_key_hex)).hexdigest()[:40]
            except ValueError as exc:
                raise ValidationError("wallet.public_key_hex is not valid hex") from exc
            if derived != wallet.address:
                # The node would answer wallet_does_not_match_public_key.
                raise ValidationError(
                    "wallet.address is not the address of wallet.public_key_hex; "
                    "governance requests must be signed by the wallet's own key"
                )
        self.client = client
        self.wallet = wallet

    def _require_wallet(self) -> Any:
        if self.wallet is None:
            raise ValidationError("a wallet is required to sign governance requests")
        return self.wallet

    def _sign(self, message: bytes, what: str) -> str:
        try:
            signature = self._require_wallet().sign(message)
        except RustChainError:
            raise
        except Exception as exc:
            raise GovernanceError(f"Failed to sign governance {what}: {exc}") from exc
        return signature.hex()

    def sign_proposal(self, title: str, description: str, nonce: Any = None) -> Dict[str, Any]:
        """Return the signed body for ``POST /governance/propose`` without sending it."""
        wallet = self._require_wallet()
        title = _clean_text(title, "title")
        description = _clean_text(description, "description")
        if len(description) > DESCRIPTION_MAX_LEN:
            raise ValidationError(f"description must be at most {DESCRIPTION_MAX_LEN} characters")
        nonce = _clean_nonce(nonce)
        message = propose_message(wallet.address, title, description, nonce)
        return {
            "wallet": wallet.address,
            "title": title,
            "description": description,
            "nonce": nonce,
            "signature": self._sign(message, "proposal"),
            "public_key": wallet.public_key_hex,
        }

    def sign_vote(self, proposal_id: int, vote: str, nonce: Any = None) -> Dict[str, Any]:
        """Return the signed body for ``POST /governance/vote`` without sending it."""
        wallet = self._require_wallet()
        proposal_id = _clean_proposal_id(proposal_id)
        vote = _clean_vote(vote)
        nonce = _clean_nonce(nonce)
        message = vote_message(wallet.address, proposal_id, vote, nonce)
        return {
            "proposal_id": proposal_id,
            "wallet": wallet.address,
            "vote": vote,
            "nonce": nonce,
            "signature": self._sign(message, "vote"),
            "public_key": wallet.public_key_hex,
        }

    async def propose(self, title: str, description: str, nonce: Any = None) -> Dict[str, Any]:
        """Sign and submit a proposal. Returns the node's ``proposal`` object."""
        body = self.sign_proposal(title, description, nonce=nonce)
        try:
            result = await self.client.governance_propose(**body)
        except APIError as exc:
            raise GovernanceError(
                f"Proposal rejected: {describe_error(exc)}",
                details={"status_code": exc.status_code, "response": exc.response_body},
            ) from exc
        proposal = result.get("proposal") if isinstance(result, dict) else None
        return proposal if isinstance(proposal, dict) else result

    async def vote(self, proposal_id: int, vote: str, nonce: Any = None) -> Dict[str, Any]:
        """Sign and submit a vote. Returns the node's answer, including the weight it applied."""
        body = self.sign_vote(proposal_id, vote, nonce=nonce)
        try:
            return await self.client.governance_vote(**body)
        except APIError as exc:
            raise GovernanceError(
                f"Vote rejected: {describe_error(exc)}",
                details={"status_code": exc.status_code, "response": exc.response_body},
            ) from exc

    async def list_proposals(
        self, limit: Optional[int] = None, offset: Optional[int] = None
    ) -> Dict[str, Any]:
        """One page of proposals, newest first, as the node returns it."""
        return await self.client.governance_proposals_page(limit=limit, offset=offset)

    async def get_proposal(
        self,
        proposal_id: int,
        votes_limit: Optional[int] = None,
        votes_offset: Optional[int] = None,
    ) -> Dict[str, Any]:
        """One proposal with its votes, as the node returns it."""
        return await self.client.get_governance_proposal(
            _clean_proposal_id(proposal_id), votes_limit=votes_limit, votes_offset=votes_offset
        )


__all__: List[str] = [
    "DESCRIPTION_MAX_LEN",
    "ERROR_HINTS",
    "GovernanceManager",
    "VALID_VOTES",
    "describe_error",
    "new_nonce",
    "propose_message",
    "vote_message",
]
