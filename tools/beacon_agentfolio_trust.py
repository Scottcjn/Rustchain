#!/usr/bin/env python3
"""
AgentFolio <-> Beacon trust helpers: local, pure functions only.

Written for the discussion in Scottcjn/rustchain-bounties#2890. This module is
NOT one of that bounty's deliverables by itself: it makes no network calls,
nothing in the repository imports it, and it has not been run against a live
Beacon or AgentFolio service. See docs/beacon_agentfolio_trust.md.

What is here:
    verify_pubkey / beacon_register   build and sanity-check a Beacon join body
    NodeAttestation                   what the RustChain node says about a miner
    attestation_from_miner_row        build one from a row of GET /api/miners
    trust_score                       combine an AgentFolio reputation score
                                      with a node attestation (two layers)
    join_url / agents_url             URL helpers

Constants:
    BEACON_ATLAS_BASE        = "https://rustchain.org/beacon"
    BEACON_JOIN_PATH         = "/join"         (POST /beacon/join in node/beacon_api.py)
    BEACON_AGENTS_PATH       = "/api/agents"   (GET answers at BEACON_ATLAS_BASE)
    BEACON_CHAT_PORT         = 8071            (port nginx proxies /beacon/api/ to)
    BEACON_ATLAS_TABLE       = "relay_agents"  (table in node/beacon_api.py)
    AGENTFOLIO_SATP_BASE     = "https://agentfolio.bot/api"   (not verified)
    ATTESTATION_WEIGHT_G4    = 2.5   same value as "g4" in
    ATTESTATION_WEIGHT_G5    = 2.0   same value as "g5" in
                                     node/rip_200_round_robin_1cpu1vote.py
    ATTESTATION_WEIGHT_DEFAULT = 1.0 no attestation, or an expired one
    ATTESTATION_TTL_SECONDS  = 86400 an attestation older than this does not count
    MIN_PUBKEY_HEX_CHARS     = 64   (32 bytes, the only length beacon_join accepts)
    INVALID_PUBKEY_ERROR     = {"error": "invalid pubkey_hex"}

Trust rule:
    combined = agentfolio_score * hardware_weight

    agentfolio_score  the reputation layer: a number from 0 to 1 that the
                      CALLER read from the AgentFolio registry.
    hardware_weight   the provenance layer: taken from a NodeAttestation that
                      the CALLER built from the RustChain node's own answer
                      about the miner. 1.0 when there is no attestation or it
                      has expired. An attestation never lowers the weight
                      below 1.0.

    Neither input is read from the agent's own record. A record that says
    {"attested": true, "hardware_class": "g4"} about itself changes nothing.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Dict, Mapping, Optional

# --- Protocol constants -------------------------------------------------------

BEACON_ATLAS_BASE = "https://rustchain.org/beacon"
BEACON_JOIN_PATH = "/join"
BEACON_AGENTS_PATH = "/api/agents"
BEACON_CHAT_PORT = 8071
BEACON_ATLAS_TABLE = "relay_agents"
AGENTFOLIO_SATP_BASE = "https://agentfolio.bot/api"
ATTESTATION_WEIGHT_G4 = 2.5
ATTESTATION_WEIGHT_G5 = 2.0
ATTESTATION_WEIGHT_DEFAULT = 1.0
ATTESTATION_TTL_SECONDS = 86400
MIN_PUBKEY_HEX_CHARS = 64
INVALID_PUBKEY_ERROR: Dict[str, str] = {"error": "invalid pubkey_hex"}

_HEX_RE = re.compile(r"^[0-9a-fA-F]+$")
# Fallback weights for the two PowerPC classes, used only when the node's row
# does not carry its own ``antiquity_multiplier``. The values are the "g4" and
# "g5" entries of node/rip_200_round_robin_1cpu1vote.py; the node's table is
# the authority and has many more classes.
_ATTESTATION_WEIGHTS: Dict[str, Decimal] = {
    "g4": Decimal("2.5"),
    "g5": Decimal("2.0"),
}
_ONE = Decimal("1.0")


def _clean_pubkey_hex(pubkey_hex: Any) -> Optional[str]:
    """Strip and de-prefix a pubkey_hex value; None when it is not a string."""
    if not isinstance(pubkey_hex, str):
        return None
    clean = pubkey_hex.strip()
    if clean.startswith(("0x", "0X")):
        clean = clean[2:]
    return clean or None


def verify_pubkey(pubkey_hex: Any) -> Dict[str, Any]:
    """Validate a pubkey_hex value and return the 400 error path on failure.

    A local sanity check before sending a join request. It is looser than the
    join handler in node/beacon_api.py, which also requires exactly 32 bytes
    (64 hex characters); the server's answer is what counts. Rules here:
      - must be a string (after optional 0x/0X stripping),
      - must not be empty,
      - must have an even number of hex characters (odd length cannot be hex bytes),
      - must contain only hexadecimal characters,
      - must be exactly MIN_PUBKEY_HEX_CHARS hex characters (32 bytes), the only
        length the server's beacon_join handler accepts.

    Returns:
        {"ok": True, "pubkey_hex": "<cleaned lowercase hex>"} on success, or
        {"error": "invalid pubkey_hex"} -- the explicit 400-path body -- on failure.
    """
    clean = _clean_pubkey_hex(pubkey_hex)
    if clean is None:
        return dict(INVALID_PUBKEY_ERROR)
    if len(clean) % 2 != 0:
        return dict(INVALID_PUBKEY_ERROR)
    if not _HEX_RE.match(clean):
        return dict(INVALID_PUBKEY_ERROR)
    if len(clean) != MIN_PUBKEY_HEX_CHARS:
        return dict(INVALID_PUBKEY_ERROR)
    return {"ok": True, "pubkey_hex": clean.lower()}


def attestation_weight(hardware_class: Optional[str]) -> Decimal:
    """Fallback weight for a hardware class: G4 -> 2.5, G5 -> 2.0, else 1.0.

    Prefer the ``antiquity_multiplier`` the node reports for the miner; this
    two-entry table is only for rows that do not carry one.
    """
    if not isinstance(hardware_class, str):
        return _ONE
    return _ATTESTATION_WEIGHTS.get(hardware_class.strip().lower(), _ONE)


@dataclass(frozen=True)
class NodeAttestation:
    """What the RustChain node reports about one miner.

    Build this from the node's own answer (see ``attestation_from_miner_row``),
    never from fields the agent supplies about itself.

    miner_id             the miner the node attested
    device_arch          the node's verified architecture label, e.g. "g4"
    last_attest          unix time of the node's last accepted attestation
    antiquity_multiplier the node's multiplier for this miner, when reported
    """

    miner_id: str
    device_arch: str
    last_attest: int
    antiquity_multiplier: Optional[Decimal] = None

    def is_current(self, now: float) -> bool:
        """True when the attestation is not older than the TTL and not in the future."""
        return 0 <= now - self.last_attest <= ATTESTATION_TTL_SECONDS

    def weight(self, now: float) -> Decimal:
        """Hardware weight at time *now*; 1.0 when the attestation is not current."""
        if not self.is_current(now):
            return _ONE
        raw = self.antiquity_multiplier
        if raw is None:
            raw = attestation_weight(self.device_arch)
        return max(_ONE, raw)


def attestation_from_miner_row(row: Any) -> Optional[NodeAttestation]:
    """Build a NodeAttestation from one row of the node's ``GET /api/miners``.

    The caller fetches the list from the node and picks the row for the miner
    it has already linked to the agent; this function does no lookup and no
    network I/O. Returns None when the row is not usable (missing miner id or
    ``last_attest``), which ``trust_score`` treats as "no attestation".
    """
    if not isinstance(row, Mapping):
        return None
    miner = row.get("miner")
    last = row.get("last_attest")
    if not isinstance(miner, str) or not miner.strip():
        return None
    if isinstance(last, bool) or not isinstance(last, (int, float)) or not math.isfinite(last) or last <= 0:
        return None
    arch = row.get("device_arch")
    multiplier: Optional[Decimal] = None
    raw = row.get("antiquity_multiplier")
    if isinstance(raw, (int, float)) and not isinstance(raw, bool) and math.isfinite(raw) and raw >= 0:
        multiplier = Decimal(str(raw))
    return NodeAttestation(
        miner_id=miner.strip(),
        device_arch=arch.strip().lower() if isinstance(arch, str) else "",
        last_attest=int(last),
        antiquity_multiplier=multiplier,
    )


@dataclass(frozen=True)
class TrustScore:
    """Both layers and their product. ``combined = agentfolio_score * hardware_weight``."""

    agentfolio_score: float
    hardware_weight: float
    combined: float
    attested: bool  # the node attestation was present and current


def trust_score(agentfolio_score: Any, attestation: Optional[NodeAttestation], now: float) -> TrustScore:
    """Combine the reputation layer and the provenance layer.

    agentfolio_score  a number from 0 to 1 the caller read from the AgentFolio
                      registry. Anything else raises ValueError: a missing
                      reputation is not silently treated as a score.
    attestation       a NodeAttestation the caller built from the RustChain
                      node's answer, or None when the node has no attestation
                      for the agent's miner.
    now               current unix time, passed in so the result is repeatable.

    The hardware weight is 1.0 without a current attestation, so the combined
    score is then the AgentFolio score alone. Computed with decimal.Decimal.
    """
    if isinstance(agentfolio_score, bool) or not isinstance(agentfolio_score, (int, float, Decimal)):
        raise ValueError("agentfolio_score must be a number from 0 to 1")
    reputation = Decimal(str(agentfolio_score))
    if not reputation.is_finite() or reputation < 0 or reputation > 1:
        raise ValueError("agentfolio_score must be a number from 0 to 1")
    if attestation is not None and not isinstance(attestation, NodeAttestation):
        raise TypeError("attestation must be a NodeAttestation built from the node's answer, or None")
    current = attestation is not None and attestation.is_current(now)
    weight = attestation.weight(now) if current else _ONE
    return TrustScore(
        agentfolio_score=float(reputation),
        hardware_weight=float(weight),
        combined=float(reputation * weight),
        attested=current,
    )


def beacon_register(agent_id: Any, pubkey_hex: Any, metadata: Optional[Mapping[str, Any]] = None) -> Dict[str, Any]:
    """Build a Beacon join body with the keys agent_id, pubkey_hex, metadata.

    A pubkey_hex that fails verify_pubkey returns {"error": "invalid pubkey_hex"}
    instead of a body. This only builds the dict. What happens to an existing
    agent_id (update, refuse a changed key, require a signature) is decided by
    the server; send the request and report the server's answer.
    """
    if not isinstance(agent_id, str) or not agent_id.strip():
        return {"error": "invalid agent_id"}
    checked = verify_pubkey(pubkey_hex)
    if "error" in checked:
        return checked
    if metadata is None:
        metadata = {}
    return {
        "agent_id": agent_id.strip(),
        "pubkey_hex": checked["pubkey_hex"],
        "metadata": dict(metadata) if isinstance(metadata, Mapping) else {},
    }


def join_url(base: str = BEACON_ATLAS_BASE) -> str:
    """BEACON_ATLAS_BASE + BEACON_JOIN_PATH: the POST /beacon/join route in node/beacon_api.py."""
    return f"{base.rstrip('/')}{BEACON_JOIN_PATH}"


def agents_url(base: str = BEACON_ATLAS_BASE) -> str:
    """BEACON_ATLAS_BASE + BEACON_AGENTS_PATH (the public agent list)."""
    return f"{base.rstrip('/')}{BEACON_AGENTS_PATH}"
