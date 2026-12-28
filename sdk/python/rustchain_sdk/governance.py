"""
High-level governance helpers for RustChain.

The low-level client exposes governance endpoints, while RustChainWallet owns
the signing key. GovernanceManager ties the two together without requiring
callers to hand-build or remember the canonical vote payload.

Bounty #50 client-side contract (``node/governance.py`` server routes, all
mounted under ``/api/governance``):

  POST /api/governance/propose      -- create proposal (signed:
                                      ``propose:{miner_id}:{timestamp}``)
  GET  /api/governance/proposals    -- list proposals (+ optional status filter)
  GET  /api/governance/proposal/<n> -- proposal detail + vote tally (weights)
  POST /api/governance/vote         -- cast vote (signed:
                                      ``vote:{miner_id}:{timestamp}``)
  GET  /api/governance/results/<n>  -- final results

Money is always integer micro-RTC (``amounts.to_micro_rtc``), never float.
The 10 RTC proposal stake is enforced client-side (MIN_STAKE_MICRO_RTC) so a
wallet that cannot pay the fee never signs or contacts the node.

Voting: 1 RTC = 1 vote, but only for attested (active) miners -- the node
rejects unattested miner ids with HTTP 403. The server multiplies each vote by
the miner's hardware antiquity weight (G4 = 2.5x, G5 = 3.0x, ...); the client
carries the same map as ANTIQUITY_WEIGHTS for display and local estimates.
The authoritative weight is the node's ``miners.antiquity_multiplier`` and is
returned in every vote response (``weight``) and tally (``votes_for`` etc. are
antiquity-weighted sums).

Lifecycle: Draft -> Active (7 days) -> Passed/Failed. The node stores a
proposal as ``active`` for VOTING_WINDOW_SECONDS (7 * 86400); the client keeps
LIFECYCLE_DAYS = 7 as the documented constant.
"""

import json
import time
from typing import Any, Dict, Optional

from .amounts import MICRO_RTC_PER_RTC, to_micro_rtc
from .exceptions import GovernanceError, ValidationError

#: Proposal stake floor, in integer micro-RTC (10 RTC). Never a float.
MIN_STAKE_MICRO_RTC = 10_000_000
#: Documented voting-window length in days (Draft -> Active -> Passed/Failed).
LIFECYCLE_DAYS = 7
#: Seconds an proposal stays active. Server-side VOTING_WINDOW_SECONDS.
LIFECYCLE_SECONDS = LIFECYCLE_DAYS * 86400

#: Documented hardware antiquity vote-weight map (1 RTC = 1 vote, weighted by
#: antiquity multiplier). Keys are lower-case architecture labels. G4 = 2.5x,
#: G5 = 3.0x, matching the chain's PoA reward tiers. The node is the source of
#: truth (miners.antiquity_multiplier); this map is for client display and
#: pre-vote estimates.
ANTIQUITY_WEIGHTS: Dict[str, float] = {
    # PowerPC / classic Mac
    "g4": 2.5,
    "g5": 3.0,
    "g3": 1.8,
    "powerpc": 2.5,
    "powerpc g4": 2.5,
    "powerpc g5": 3.0,
    # 68K Mac and other pre-2006 classics
    "68k": 2.5,
    "m68k": 2.5,
    "68000": 2.5,
    "68030": 2.5,
    "6502": 2.5,
    # SPARC / MIPS / PA-RISC / Alpha / zSeries
    "sparc": 2.5,
    "ultrasparc": 2.5,
    "mips": 2.5,
    "mips_r5000": 2.5,
    "n64_mips": 2.5,
    "parisc": 2.5,
    "alpha": 2.5,
    "alpha_21164": 2.5,
    "s390": 2.5,
    "zseries": 2.5,
    # Vintage x86
    "486": 2.5,
    "i486": 2.5,
    "pentium": 2.5,
    "pentium4": 2.5,
    "pentium_m": 2.5,
    "athlon64": 2.5,
    "opteron": 2.5,
    "cyrix_6x86": 2.5,
    "xscale": 2.5,
    "arm9": 2.5,
    # Modern hardware settles at the neutral rate.
    "modern": 1.0,
    "x86": 1.0,
    "x86_64": 1.0,
    "amd64": 1.0,
    "arm64": 1.0,
    "aarch64": 1.0,
    "default": 1.0,
}

#: Client-side proposal categories (server PROPOSAL_TYPES).
PROPOSAL_TYPES = ("parameter_change", "feature_activation", "emergency")

#: Vote choices accepted by the client (yes/no/abstain are aliases for the
#: server's for/against/abstain).
VALID_VOTES = frozenset({"yes", "no", "abstain", "for", "against"})

#: Map the friendly client choices onto the server's wire values.
VOTE_TO_SERVER = {"yes": "for", "no": "against", "abstain": "abstain",
                  "for": "for", "against": "against"}

VOTE_DOMAIN = "rustchain.governance.vote.v1"
PROPOSE_DOMAIN = "rustchain.governance.propose.v1"


class GovernanceManager:
    """Sign and submit governance actions with a RustChain wallet."""

    def __init__(self, client: Any, wallet: Any):
        if client is None:
            raise ValidationError("client is required")
        if wallet is None:
            raise ValidationError("wallet is required")
        if not getattr(wallet, "address", None):
            raise ValidationError("wallet.address is required")
        if not callable(getattr(wallet, "sign", None)):
            raise ValidationError("wallet.sign(message) is required")

        self.client = client
        self.wallet = wallet

    # ------------------------------------------------------------------
    # Canonical signed messages (server contract: f"{action}:{id}:{ts}")
    # ------------------------------------------------------------------

    @classmethod
    def action_message(cls, action: str, miner_id: str, timestamp: int) -> bytes:
        """Build the canonical byte payload the node verifies for an action."""
        if not action or not isinstance(action, str):
            raise ValidationError("action must be a non-empty string")
        if not miner_id or not isinstance(miner_id, str):
            raise ValidationError("miner_id must be a non-empty string")
        if not isinstance(timestamp, int) or timestamp < 0:
            raise ValidationError("timestamp must be a non-negative integer")
        return f"{action}:{miner_id}:{timestamp}".encode()

    @classmethod
    def vote_message(
        cls,
        voter: str,
        proposal_id: int,
        vote: str,
        nonce: Optional[int] = None,
    ) -> bytes:
        """Build the canonical byte payload signed for a governance vote."""
        cls._validate_voter(voter)
        cls._validate_proposal_id(proposal_id)
        vote_value = cls._normalize_vote(vote)

        payload: Dict[str, Any] = {
            "domain": VOTE_DOMAIN,
            "proposal_id": int(proposal_id),
            "vote": vote_value,
            "voter": voter,
        }
        if nonce is not None:
            if not isinstance(nonce, int) or nonce < 0:
                raise ValidationError("nonce must be a non-negative integer")
            payload["nonce"] = nonce

        return json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")

    def sign_action(self, action: str, timestamp: Optional[int] = None) -> Dict[str, Any]:
        """Sign ``f"{action}:{wallet.address}:{timestamp}"`` with the wallet."""
        ts = int(timestamp if timestamp is not None else time.time())
        message = self.action_message(action, self.wallet.address, ts)
        try:
            signature = self.wallet.sign(message)
        except Exception as exc:
            raise GovernanceError(f"Failed to sign {action}: {exc}") from exc
        return {
            "miner_id": self.wallet.address,
            "signature": signature.hex() if isinstance(signature, bytes) else str(signature),
            "timestamp": ts,
            "message": message,
        }

    def sign_vote(
        self,
        proposal_id: int,
        vote: str,
        nonce: Optional[int] = None,
    ) -> Dict[str, Any]:
        """
        Return a signed governance vote payload without submitting it.

        This is useful for dry-runs, audit logs, and tests. The public key is
        included for callers that need to show which wallet key produced the
        signature, even though the current low-level endpoint only requires the
        signature string.
        """
        vote_value = self._normalize_vote(vote)
        message = self.vote_message(self.wallet.address, proposal_id, vote_value, nonce=nonce)
        try:
            signature = self.wallet.sign(message)
        except Exception as exc:
            raise GovernanceError(f"Failed to sign governance vote: {exc}") from exc

        payload: Dict[str, Any] = {
            "voter": self.wallet.address,
            "proposal_id": int(proposal_id),
            "vote": vote_value,
            "signature": signature.hex(),
        }
        public_key = getattr(self.wallet, "public_key_hex", None)
        if public_key:
            payload["public_key"] = public_key
        if nonce is not None:
            payload["nonce"] = nonce
        return payload

    def sign_server_vote(
        self,
        proposal_id: int,
        vote: str,
        timestamp: Optional[int] = None,
    ) -> Dict[str, Any]:
        """Sign the server-verified ``vote:{miner_id}:{timestamp}`` payload."""
        vote_value = self._normalize_vote(vote)
        server_vote = VOTE_TO_SERVER.get(vote_value, vote_value)
        ts = int(timestamp if timestamp is not None else time.time())
        signed = self.sign_action("vote", timestamp=ts)
        return {
            "miner_id": signed["miner_id"],
            "proposal_id": int(proposal_id),
            "vote": server_vote,
            "signature": signed["signature"],
            "timestamp": signed["timestamp"],
        }

    async def vote(
        self,
        proposal_id: int,
        vote: str,
        wallet: Any = None,
        timestamp: Optional[int] = None,
        admin_key: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Sign and submit a governance vote through the wrapped client.

        ``wallet`` defaults to the manager's wallet; passing a different wallet
        lets one manager instance vote on behalf of several miner keys.
        """
        signer = wallet if wallet is not None else self.wallet
        vote_value = self._normalize_vote(vote)
        server_vote = VOTE_TO_SERVER.get(vote_value, vote_value)
        ts = int(timestamp if timestamp is not None else time.time())
        message = self.action_message("vote", signer.address, ts)
        try:
            signature = signer.sign(message)
        except Exception as exc:
            raise GovernanceError(f"Failed to sign governance vote: {exc}") from exc
        signed_payload = {
            "miner_id": signer.address,
            "proposal_id": int(proposal_id),
            "vote": server_vote,
            "signature": signature.hex() if isinstance(signature, bytes) else str(signature),
            "timestamp": ts,
        }
        try:
            if hasattr(self.client, "governance_vote_signed"):
                return await self.client.governance_vote_signed(
                    **signed_payload, admin_key=admin_key
                )
            # Backwards-compatible wire format (legacy /governance/vote route).
            return await self.client.governance_vote(
                voter=signer.address,
                proposal_id=int(proposal_id),
                vote=server_vote,
                signature=signed_payload["signature"],
            )
        except Exception as exc:
            raise GovernanceError(f"Failed to submit governance vote: {exc}") from exc

    # ------------------------------------------------------------------
    # Proposals (bounty #50 client contract)
    # ------------------------------------------------------------------

    async def propose(
        self,
        stake_rtc: Any,
        title: str,
        body: str,
        category: str,
        *,
        parameter_key: Optional[str] = None,
        parameter_value: Optional[str] = None,
        timestamp: Optional[int] = None,
        admin_key: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        Create a governance proposal.

        ``stake_rtc`` is the proposal stake in RTC. The chain charges a 10 RTC
        proposal fee, so the client enforces ``stake >= 10 RTC`` (exactly
        10_000_000 micro-RTC) as an integer micro-RTC comparison -- never a
        float -- and raises a clean ``ValidationError`` ("at least 10") when
        the stake is short. Nothing is signed or sent on a short stake.
        """
        micro_stake = to_micro_rtc(stake_rtc, "stake_rtc")
        if micro_stake < MIN_STAKE_MICRO_RTC:
            raise ValidationError(
                f"proposal stake must be at least 10 RTC "
                f"({MIN_STAKE_MICRO_RTC:_} micro-RTC), got {micro_stake:_} micro-RTC"
            )
        if not title or not isinstance(title, str):
            raise ValidationError("title must be a non-empty string")
        if not body or not isinstance(body, str):
            raise ValidationError("body must be a non-empty string")
        if category not in PROPOSAL_TYPES:
            choices = ", ".join(PROPOSAL_TYPES)
            raise ValidationError(f"category must be one of: {choices}")

        ts = int(timestamp if timestamp is not None else time.time())
        signed = self.sign_action("propose", timestamp=ts)
        try:
            return await self.client.governance_propose_signed(
                miner_id=signed["miner_id"],
                title=title,
                description=body,
                proposal_type=category,
                signature=signed["signature"],
                timestamp=ts,
                parameter_key=parameter_key,
                parameter_value=parameter_value,
                admin_key=admin_key,
            )
        except Exception as exc:
            raise GovernanceError(f"Failed to submit governance proposal: {exc}") from exc

    async def propose_raw(
        self,
        proposal_type: str,
        description: str,
        payload: Dict[str, Any],
    ) -> Dict[str, Any]:
        """Submit a governance proposal using the wallet address as proposer.

        Legacy/low-level helper kept for backwards compatibility; new callers
        should use :meth:`propose`, which enforces the 10 RTC stake and signs
        the server-verified ``propose:{miner_id}:{timestamp}`` message.
        """
        if not proposal_type or not isinstance(proposal_type, str):
            raise ValidationError("proposal_type must be a non-empty string")
        if not description or not isinstance(description, str):
            raise ValidationError("description must be a non-empty string")
        if not isinstance(payload, dict):
            raise ValidationError("payload must be a dict")

        try:
            return await self.client.governance_propose(
                proposer=self.wallet.address,
                proposal_type=proposal_type,
                description=description,
                payload=payload,
            )
        except Exception as exc:
            raise GovernanceError(f"Failed to submit governance proposal: {exc}") from exc

    async def list_proposals(
        self,
        status: Optional[str] = None,
        admin_key: Optional[str] = None,
    ) -> Dict[str, Any]:
        """List proposals (``GET /api/governance/proposals``).

        Returns the server object ``{"proposals": [...], "count": n}``.
        """
        try:
            return await self.client.governance_list_proposals(status=status, admin_key=admin_key)
        except Exception as exc:
            raise GovernanceError(f"Failed to list governance proposals: {exc}") from exc

    async def get_proposal(
        self,
        proposal_id: int,
        admin_key: Optional[str] = None,
        votes_limit: int = 500,
    ) -> Dict[str, Any]:
        """Fetch one proposal with its vote tally (``GET /api/governance/proposal/<id>``).

        The returned ``votes`` entries include the server-computed antiquity
        ``weight`` field, so the tally is always weight-aware.
        """
        if not isinstance(proposal_id, int) or proposal_id <= 0:
            raise ValidationError("proposal_id must be a positive integer")
        try:
            return await self.client.governance_get_proposal(
                proposal_id, admin_key=admin_key, votes_limit=votes_limit
            )
        except Exception as exc:
            raise GovernanceError(f"Failed to fetch governance proposal: {exc}") from exc

    async def get_results(
        self,
        proposal_id: int,
        admin_key: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Fetch final results (``GET /api/governance/results/<id>``)."""
        if not isinstance(proposal_id, int) or proposal_id <= 0:
            raise ValidationError("proposal_id must be a positive integer")
        try:
            return await self.client.governance_get_results(proposal_id, admin_key=admin_key)
        except Exception as exc:
            raise GovernanceError(f"Failed to fetch governance results: {exc}") from exc

    # ------------------------------------------------------------------
    # Validators
    # ------------------------------------------------------------------

    @classmethod
    def _validate_voter(cls, voter: str) -> None:
        if not voter or not isinstance(voter, str):
            raise ValidationError("voter must be a non-empty string")

    @classmethod
    def _validate_proposal_id(cls, proposal_id: int) -> None:
        if not isinstance(proposal_id, int) or proposal_id <= 0:
            raise ValidationError("proposal_id must be a positive integer")

    @classmethod
    def _normalize_vote(cls, vote: str) -> str:
        if not isinstance(vote, str):
            raise ValidationError("vote must be a string")
        vote_value = vote.strip().lower()
        if vote_value not in VALID_VOTES:
            choices = ", ".join(sorted(VALID_VOTES))
            raise ValidationError(f"vote must be one of: {choices}")
        return vote_value

    @classmethod
    def antiquity_weight(cls, arch: str) -> float:
        """Look up the documented client-side antiquity weight for ``arch``."""
        if not isinstance(arch, str) or not arch:
            return ANTIQUITY_WEIGHTS["default"]
        return ANTIQUITY_WEIGHTS.get(arch.strip().lower(), ANTIQUITY_WEIGHTS["default"])
