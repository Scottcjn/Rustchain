#!/usr/bin/env python3
"""Tests for tools/beacon_agentfolio_trust.py (bounty #2890 spec + reference impl).

Pure-function tests: builder JSON keys, the #2127 upsert rule, the 400 error
path for malformed pubkey_hex, decimal-exact trust-score math, and the spec
file requirements (migration window, 51-agent baseline, both #2127 endpoints).
"""

import pathlib
import sys

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
TOOLS_DIR = REPO_ROOT / "tools"
sys.path.insert(0, str(TOOLS_DIR))

import pytest  # noqa: E402

from beacon_agentfolio_trust import (  # noqa: E402
    AGENTFOLIO_SATP_BASE,
    BEACON_AGENTS_PATH,
    BEACON_ATLAS_TABLE,
    BEACON_CHAT_PORT,
    BEACON_JOIN_PATH,
    INVALID_PUBKEY_ERROR,
    MIGRATION_WINDOW_DAYS_MAX,
    MIGRATION_WINDOW_DAYS_MIN,
    agents_url,
    attestation_weight,
    beacon_register,
    join_url,
    match_agent,
    trust_score,
    verify_pubkey,
)

VALID_PUBKEY = "9f86d081884c7d659a2feaa0c55ad015a3bf4f1b2b0b822cd15d6c15b0f00a08"  # 64 hex


def test_beacon_register_exact_json_keys():
    """Builder produces the exact JSON keys the bounty API needs."""
    payload = beacon_register("bcn_sophia_a1b2c3", VALID_PUBKEY, {"source": "moltbook"})
    assert set(payload.keys()) == {"agent_id", "pubkey_hex", "metadata"}
    assert payload["agent_id"] == "bcn_sophia_a1b2c3"
    assert payload["pubkey_hex"] == VALID_PUBKEY.lower()
    assert payload["metadata"] == {"source": "moltbook"}


def test_beacon_register_preserves_metadata_dict():
    payload = beacon_register("bcn_agent_01", "aa" * 32, {"karma": 5000, "source": "moltbook"})
    assert payload["metadata"] == {"karma": 5000, "source": "moltbook"}


def test_beacon_register_invalid_pubkey_returns_400_path():
    assert beacon_register("bcn_agent_01", "abc", {"source": "moltbook"}) == INVALID_PUBKEY_ERROR
    assert beacon_register("bcn_agent_01", "zz" * 21, {"source": "moltbook"}) == INVALID_PUBKEY_ERROR


def test_beacon_register_rejects_bad_agent_id():
    assert beacon_register("", VALID_PUBKEY) == {"error": "invalid agent_id"}
    assert beacon_register(12345, VALID_PUBKEY) == {"error": "invalid agent_id"}


@pytest.mark.parametrize(
    "bad_pubkey",
    [
        "abc",              # odd length
        "9f86d081884c7d65",  # odd length (16 chars)
        "zz" * 21,          # non-hex characters (42 chars, even)
        "0x" + "ab" * 21 + "c",  # odd after 0x strip
        "",                 # empty
        None,               # not a string
        12345,              # not a string
        "aabbccddeeff",     # even hex but below the 40-hex-ish floor
    ],
)
def test_verify_pubkey_invalid_returns_explicit_400_dict(bad_pubkey):
    assert verify_pubkey(bad_pubkey) == {"error": "invalid pubkey_hex"}


def test_verify_pubkey_valid_and_prefix_handling():
    assert verify_pubkey(VALID_PUBKEY) == {"ok": True, "pubkey_hex": VALID_PUBKEY.lower()}
    prefixed = "0x" + VALID_PUBKEY
    assert verify_pubkey(prefixed) == {"ok": True, "pubkey_hex": VALID_PUBKEY.lower()}
    # Exactly 40 hex chars (20 bytes) meets the 40-hex-ish floor.
    assert verify_pubkey("ab" * 20) == {"ok": True, "pubkey_hex": "ab" * 20}


def test_match_agent_upsert_rule_updates_same_id():
    existing = [
        {"agent_id": "bcn_sophia_a1b2c3", "pubkey_hex": "11" * 32, "metadata": {"source": "moltbook", "karma": 100}}
    ]
    # Same agent_id, different payload: must UPDATE the row, not error.
    payload = {"agent_id": "bcn_sophia_a1b2c3", "pubkey_hex": "ff" * 32, "metadata": {"source": "agentfolio", "karma": 5000}}
    merged = match_agent(existing, "bcn_sophia_a1b2c3", payload)
    assert merged["_upsert"] == "update"
    # Update marker present even when the incoming pubkey differs (server rule:
    # pubkey_hex is immutable after registration, so the stored key is kept).
    assert merged["pubkey_hex"] == "11" * 32
    assert merged["agent_id"] == "bcn_sophia_a1b2c3"
    assert merged["metadata"] == {"source": "agentfolio", "karma": 5000}


def test_match_agent_same_pubkey_update_still_updates():
    existing = [{"agent_id": "bcn_agent_01", "pubkey_hex": "aa" * 32, "metadata": {"old": True}}]
    payload = {"agent_id": "bcn_agent_01", "pubkey_hex": "aa" * 32, "metadata": {"new": True}}
    merged = match_agent(existing, "bcn_agent_01", payload)
    assert merged["_upsert"] == "update"
    assert merged["pubkey_hex"] == "aa" * 32
    assert merged["metadata"] == {"new": True}


def test_match_agent_unknown_id_creates_row():
    payload = {"agent_id": "bcn_new_agent", "pubkey_hex": "bb" * 32, "metadata": {"source": "moltbook"}}
    created = match_agent([], "bcn_new_agent", payload)
    assert created["_upsert"] == "create"
    assert created["agent_id"] == "bcn_new_agent"
    assert created["pubkey_hex"] == "bb" * 32
    assert created["metadata"] == {"source": "moltbook"}


def test_trust_score_unattested_is_one():
    assert trust_score({"attested": False, "hardware_class": "G4"}) == 1.0
    assert trust_score({"hardware_class": "G5"}) == 1.0
    assert trust_score({}) == 1.0


def test_trust_score_attested_g4_is_two_point_five():
    record = {"attested": True, "hardware_class": "G4"}
    score = trust_score(record)
    assert score == 2.5
    # No float noise: decimal-exact comparison.
    from decimal import Decimal
    assert Decimal(str(score)) == Decimal("2.5")


def test_trust_score_attested_g5_is_three():
    record = {"attested": True, "tier": "g5"}
    score = trust_score(record)
    assert score == 3.0
    from decimal import Decimal
    assert Decimal(str(score)) == Decimal("3.0")


def test_trust_score_attested_unknown_class_defaults_to_one():
    assert trust_score({"attested": True, "hardware_class": "x86_64"}) == 1.0
    assert trust_score({"attested": True}) == 1.0


def test_attestation_weight_map():
    assert float(attestation_weight("G4")) == 2.5
    assert float(attestation_weight("g5")) == 3.0
    assert float(attestation_weight(None)) == 1.0
    assert float(attestation_weight("")) == 1.0


def test_join_and_agents_urls():
    assert join_url() == "https://rustchain.org/beacon/api/join"
    assert join_url("https://rustchain.org/beacon") == "https://rustchain.org/beacon/api/join"
    assert agents_url() == "https://rustchain.org/beacon/api/agents"


def test_spec_file_exists_and_covers_required_topics():
    spec = (REPO_ROOT / "docs" / "beacon_agentfolio_trust.md").read_text(encoding="utf-8")
    assert "beacon_agentfolio_trust" in spec
    # Migration window (60-90 days) note for Moltbook -> AgentFolio orphans.
    assert "60" in spec and "90" in spec
    assert "migration window" in spec.lower()
    assert "moltbook" in spec.lower()
    # 51 agents baseline from issue #2127.
    assert "51" in spec
    # Both endpoints from #2127.
    assert "POST /api/join" in spec
    assert "GET /api/agents" in spec
    # beacon_chat.py port 8071 and relay_agents table.
    assert "8071" in spec
    assert "relay_agents" in spec
    # Mermaid sequence diagram: register -> attest -> trust-update.
    assert "sequenceDiagram" in spec
    assert "POST /api/join" in spec
    assert "trust_score" in spec.lower() or "trust-update" in spec.lower()


def test_module_docstring_constants_present():
    import beacon_agentfolio_trust as mod
    doc = mod.__doc__ or ""
    assert "200 RTC" in doc or "2890" in doc
    assert "8071" in doc
    assert "relay_agents" in doc
    assert "2.5" in doc and "3.0" in doc