#!/usr/bin/env python3
"""
AgentFolio <-> Beacon dual-layer trust exchange -- reference implementation.

Bounty: Scottcjn/rustchain-bounties#2890 "AgentFolio <-> Beacon Dual-Layer Trust
Integration" (spec + reference implementation half). The bounty body raised the
pool to 200 RTC and the @0xbrainkid priority claim expired 2026-04-16, so
competing implementations are accepted.

This module is deliberately pure: dict payload builders, a GET /api/agents list
matcher implementing the upsert rule, a pubkey_hex validator producing the 400
error path, and a trust-score function driven by RustChain attestation weight.
No network I/O, no live AgentFolio/Beacon infra is required; tests mock it.

Protocol constants (docstring constants):
    BEACON_ATLAS_BASE        = "https://rustchain.org/beacon"   public Atlas routes
    BEACON_JOIN_PATH         = "/api/join"                      POST upsert (issue #2127)
    BEACON_AGENTS_PATH       = "/api/agents"                    GET list (issue #2127)
    BEACON_CHAT_PORT         = 8071                             beacon_chat.py server port
    BEACON_ATLAS_DB          = "/root/beacon/beacon_atlas.db"   server DB path
    BEACON_ATLAS_TABLE       = "relay_agents"                   server table (issue #2127)
    AGENTFOLIO_SATP_BASE     = "https://agentfolio.bot/api"     SATP trust registry (ref)
    MOLTBOOK_EXODUS_FRACTION = 0.85                             ~1.1M of ~1.3M agents left
    MIGRATION_WINDOW_DAYS_MIN = 60                              migration window lower bound
    MIGRATION_WINDOW_DAYS_MAX = 90                              migration window upper bound
    ATTESTATION_WEIGHT_G4    = 2.5                              attested PowerPC G4 tier
    ATTESTATION_WEIGHT_G5    = 3.0                              attested Power Mac G5 tier
    ATTESTATION_WEIGHT_DEFAULT = 1.0                            unattested / unknown tier
    MIN_PUBKEY_HEX_CHARS     = 40                               "40-hex-ish" sanity floor
    INVALID_PUBKEY_ERROR     = {"error": "invalid pubkey_hex"}  explicit 400-path body

Trust propagation rule (see docs/beacon_agentfolio_trust.md):
    score = attestation_weight(hardware_class) if attested else 1.0
    G4 -> 2.5, G5 -> 3.0, unknown/unattested -> 1.0. Multipliers are exact
    decimal literals (no float noise): trust_score returns float for JSON
    friendliness but is computed via decimal.Decimal.
"""

from __future__ import annotations

import re
from decimal import Decimal
from typing import Any, Dict, Iterable, Mapping, Optional

# --- Protocol constants -------------------------------------------------------

BEACON_ATLAS_BASE = "https://rustchain.org/beacon"
BEACON_JOIN_PATH = "/api/join"
BEACON_AGENTS_PATH = "/api/agents"
BEACON_CHAT_PORT = 8071
BEACON_ATLAS_DB = "/root/beacon/beacon_atlas.db"
BEACON_ATLAS_TABLE = "relay_agents"
AGENTFOLIO_SATP_BASE = "https://agentfolio.bot/api"
MOLTBOOK_EXODUS_FRACTION = 0.85
MIGRATION_WINDOW_DAYS_MIN = 60
MIGRATION_WINDOW_DAYS_MAX = 90
ATTESTATION_WEIGHT_G4 = 2.5
ATTESTATION_WEIGHT_G5 = 3.0
ATTESTATION_WEIGHT_DEFAULT = 1.0
MIN_PUBKEY_HEX_CHARS = 40
INVALID_PUBKEY_ERROR: Dict[str, str] = {"error": "invalid pubkey_hex"}

_HEX_RE = re.compile(r"^[0-9a-fA-F]+$")
# Attestation weight map: hardware class -> exact decimal multiplier.
_ATTESTATION_WEIGHTS: Dict[str, Decimal] = {
    "g4": Decimal("2.5"),
    "g5": Decimal("3.0"),
}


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

    The Beacon Atlas join handler (beacon_chat.py, port 8071) rejects malformed
    pubkey_hex with HTTP 400. This reference mirrors that contract locally:
      - must be a string (after optional 0x/0X stripping),
      - must not be empty,
      - must have an even number of hex characters (odd length cannot be hex bytes),
      - must contain only hexadecimal characters,
      - must be at least MIN_PUBKEY_HEX_CHARS hex characters long (40-hex-ish floor).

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
    if len(clean) < MIN_PUBKEY_HEX_CHARS:
        return dict(INVALID_PUBKEY_ERROR)
    return {"ok": True, "pubkey_hex": clean.lower()}


def attestation_weight(hardware_class: Optional[str]) -> Decimal:
    """Map a RustChain hardware-attestation tier to its trust multiplier.

    G4 (PowerPC G4, 2.5x antiquity) -> 2.5; G5 -> 3.0; anything else -> 1.0.
    """
    if not isinstance(hardware_class, str):
        return Decimal(str(ATTESTATION_WEIGHT_DEFAULT))
    return _ATTESTATION_WEIGHTS.get(hardware_class.strip().lower(), Decimal(str(ATTESTATION_WEIGHT_DEFAULT)))


def trust_score(record: Mapping[str, Any]) -> float:
    """Derive the dual-layer trust score from a Beacon/relay_agents-style record.

    The attestation weight (G4 2.5 / G5 3.0 / default 1.0) only applies when the
    record carries an attested flag; unattested agents score exactly 1.0.

    Accepted attestation flags: "attested", "is_attested", "verified" (truthy).
    Accepted hardware-class keys: "hardware_class", "tier", "class".

    Computed with decimal.Decimal so there is no float noise: unattested is
    exactly 1.0, attested G4 is exactly 2.5, attested G5 is exactly 3.0.
    """
    attested = False
    for flag in ("attested", "is_attested", "verified"):
        value = record.get(flag)
        if value is not None:
            attested = bool(value)
            break
    if not attested:
        return float(Decimal(str(ATTESTATION_WEIGHT_DEFAULT)))
    for key in ("hardware_class", "tier", "class"):
        value = record.get(key)
        if value is not None:
            return float(attestation_weight(value))
    return float(Decimal(str(ATTESTATION_WEIGHT_DEFAULT)))


def beacon_register(agent_id: Any, pubkey_hex: Any, metadata: Optional[Mapping[str, Any]] = None) -> Dict[str, Any]:
    """Build the POST /api/join payload for the Beacon Atlas (bounty #2127 contract).

    The exact JSON keys the bounty API needs are: agent_id, pubkey_hex, metadata.
    A malformed pubkey_hex short-circuits with the explicit 400-path body
    {"error": "invalid pubkey_hex"} instead of a payload (verify_pubkey contract).

    Upsert rule (issue #2127 acceptance): the same agent_id updates the existing
    relay_agents row -- it never errors. The server additionally refuses to
    overwrite an existing agent's pubkey_hex (identity immutability); the
    match_agent() helper below implements that client-side.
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


def match_agent(agents: Iterable[Mapping[str, Any]], agent_id: Any, payload: Mapping[str, Any]) -> Dict[str, Any]:
    """GET /api/agents list matcher -- the upsert rule from bounty #2127.

    Same agent_id -> update the existing relay_agents row (never error):
      * metadata is replaced by the incoming payload's metadata,
      * pubkey_hex is NEVER overwritten (server rule: public key is immutable
        after registration; a differing incoming pubkey_hex is ignored),
      * the returned row carries the marker "_upsert": "update".
    Unknown agent_id -> a new row is materialized with "_upsert": "create".
    """
    if not isinstance(agent_id, str) or not agent_id.strip():
        return {"error": "invalid agent_id"}
    agent_id = agent_id.strip()
    incoming_pubkey = payload.get("pubkey_hex") if isinstance(payload, Mapping) else None
    incoming_metadata = payload.get("metadata") if isinstance(payload, Mapping) else None
    for row in agents:
        if isinstance(row, Mapping) and str(row.get("agent_id")) == agent_id:
            merged = dict(row)
            merged["metadata"] = dict(incoming_metadata) if isinstance(incoming_metadata, Mapping) else {}
            # Server rule: pubkey_hex is immutable on existing agents. Keep the
            # stored value even when the incoming payload differs.
            merged["pubkey_hex"] = row.get("pubkey_hex", incoming_pubkey)
            merged["_upsert"] = "update"
            return merged
    created = {"agent_id": agent_id, "pubkey_hex": incoming_pubkey, "metadata": dict(incoming_metadata) if isinstance(incoming_metadata, Mapping) else {}}
    created["_upsert"] = "create"
    return created


def join_url(base: str = BEACON_ATLAS_BASE) -> str:
    """Full POST /api/join URL (public Atlas route /beacon/join maps to it)."""
    return f"{base.rstrip('/')}{BEACON_JOIN_PATH}"


def agents_url(base: str = BEACON_ATLAS_BASE) -> str:
    """Full GET /api/agents URL (public Atlas route /beacon/atlas maps to it)."""
    return f"{base.rstrip('/')}{BEACON_AGENTS_PATH}"