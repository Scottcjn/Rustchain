#!/usr/bin/env python3
"""Tests for tools/beacon_agentfolio_trust.py.

Pure-function tests: join-body keys, the local pubkey_hex check, the hardware
weights (which must match the node's table), the two-layer trust score, and
that the doc does not claim more than the code does.
"""

import ast
import pathlib
import sys
from decimal import Decimal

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
    ATTESTATION_TTL_SECONDS,
    ATTESTATION_WEIGHT_G4,
    ATTESTATION_WEIGHT_G5,
    NodeAttestation,
    TrustScore,
    attestation_from_miner_row,
    agents_url,
    attestation_weight,
    beacon_register,
    join_url,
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
        "aabbccddeeff",     # even hex but not 32 bytes
    ],
)
def test_verify_pubkey_invalid_returns_explicit_400_dict(bad_pubkey):
    assert verify_pubkey(bad_pubkey) == {"error": "invalid pubkey_hex"}


def test_verify_pubkey_valid_and_prefix_handling():
    assert verify_pubkey(VALID_PUBKEY) == {"ok": True, "pubkey_hex": VALID_PUBKEY.lower()}
    prefixed = "0x" + VALID_PUBKEY
    assert verify_pubkey(prefixed) == {"ok": True, "pubkey_hex": VALID_PUBKEY.lower()}
    # The server accepts only 32-byte keys: 20 bytes and 33 bytes are refused.
    assert "error" in verify_pubkey("ab" * 20)
    assert "error" in verify_pubkey("ab" * 33)
    assert verify_pubkey("ab" * 32) == {"ok": True, "pubkey_hex": "ab" * 32}


NOW = 1_800_000_000
FRESH = NOW - 600


def _att(arch="g4", multiplier=None, last=FRESH):
    return NodeAttestation(
        miner_id="miner-1",
        device_arch=arch,
        last_attest=last,
        antiquity_multiplier=None if multiplier is None else Decimal(str(multiplier)),
    )


def _node_weights():
    """Read HARDWARE_WEIGHTS-style literals for g4/g5 from the node source."""
    source = (REPO_ROOT / "node" / "rip_200_round_robin_1cpu1vote.py").read_text(encoding="utf-8")
    found = {}
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Dict):
            for key, value in zip(node.keys, node.values):
                if (
                    isinstance(key, ast.Constant)
                    and key.value in ("g4", "g5")
                    and isinstance(value, ast.Constant)
                    and isinstance(value.value, (int, float))
                ):
                    found.setdefault(key.value, set()).add(float(value.value))
    return found


def test_weights_match_the_node_table():
    """G4 = 2.5 and G5 = 2.0 in the node; G5 is below G4."""
    node = _node_weights()
    assert node == {"g4": {2.5}, "g5": {2.0}}
    assert ATTESTATION_WEIGHT_G4 == 2.5 and ATTESTATION_WEIGHT_G5 == 2.0
    assert float(attestation_weight("G4")) == 2.5
    assert float(attestation_weight("g5")) == 2.0
    assert attestation_weight("g5") < attestation_weight("g4")


def test_attestation_weight_default():
    assert float(attestation_weight(None)) == 1.0
    assert float(attestation_weight("")) == 1.0
    assert float(attestation_weight("x86_64")) == 1.0


def test_trust_score_has_two_layers():
    score = trust_score(0.8, _att("g4"), NOW)
    assert isinstance(score, TrustScore)
    assert score.agentfolio_score == 0.8
    assert score.hardware_weight == 2.5
    assert score.combined == 2.0
    assert score.attested is True
    assert trust_score(0.8, _att("g5"), NOW).combined == 1.6


def test_trust_score_depends_on_agentfolio_score():
    high = trust_score(0.9, _att("g4"), NOW)
    low = trust_score(0.1, _att("g4"), NOW)
    assert high.hardware_weight == low.hardware_weight == 2.5
    assert high.combined == 2.25 and low.combined == 0.25
    assert trust_score(0, _att("g4"), NOW).combined == 0.0


def test_trust_score_without_attestation_is_reputation_only():
    score = trust_score(0.8, None, NOW)
    assert (score.hardware_weight, score.combined, score.attested) == (1.0, 0.8, False)


def test_self_reported_record_cannot_be_passed_as_attestation():
    """The old API scored {"attested": true, "hardware_class": "g5"} at the top."""
    forged = {"attested": True, "verified": True, "hardware_class": "g4", "tier": "g4"}
    with pytest.raises(TypeError):
        trust_score(0.8, forged, NOW)
    with pytest.raises((TypeError, ValueError)):
        trust_score(forged, None, NOW)
    # A row without the node's fields is not an attestation either.
    assert attestation_from_miner_row(forged) is None


@pytest.mark.parametrize("bad", [None, "0.8", True, -0.1, 1.01, 5, float("nan"), float("inf")])
def test_trust_score_rejects_bad_agentfolio_score(bad):
    with pytest.raises(ValueError):
        trust_score(bad, _att("g4"), NOW)


def test_expired_or_future_attestation_does_not_count():
    old = _att("g4", last=NOW - ATTESTATION_TTL_SECONDS - 1)
    score = trust_score(0.8, old, NOW)
    assert (score.hardware_weight, score.combined, score.attested) == (1.0, 0.8, False)
    edge = _att("g4", last=NOW - ATTESTATION_TTL_SECONDS)
    assert trust_score(0.8, edge, NOW).hardware_weight == 2.5
    future = _att("g4", last=NOW + 60)
    assert trust_score(0.8, future, NOW).hardware_weight == 1.0


def test_node_multiplier_is_used_when_the_node_reports_one():
    # The node's own number wins over the two-entry fallback table.
    assert trust_score(1, _att("g4", multiplier=2.2), NOW).hardware_weight == 2.2
    assert trust_score(1, _att("sparc_v8", multiplier=2.9), NOW).hardware_weight == 2.9


def test_attestation_never_lowers_the_weight_below_one():
    # Modern ARM is 0.0005 on the node; attesting must not score below not attesting.
    score = trust_score(0.8, _att("aarch64", multiplier=0.0005), NOW)
    assert score.hardware_weight == 1.0 and score.combined == 0.8 and score.attested is True
    assert trust_score(0.8, _att("x86_64"), NOW).hardware_weight == 1.0


def test_attestation_from_miner_row_reads_node_fields():
    row = {
        "antiquity_multiplier": 2.5,
        "device_arch": "G4",
        "device_family": "PowerPC",
        "entropy_score": 0.1,
        "first_attest": FRESH - 1000,
        "hardware_type": "PowerPC G4 (Vintage)",
        "last_attest": FRESH,
        "miner": " dual-g4-125 ",
    }
    att = attestation_from_miner_row(row)
    assert att == NodeAttestation("dual-g4-125", "g4", FRESH, Decimal("2.5"))
    assert trust_score(0.5, att, NOW).combined == 1.25
    # No multiplier in the row: fall back to the class.
    del row["antiquity_multiplier"]
    assert trust_score(0.5, attestation_from_miner_row(row), NOW).hardware_weight == 2.5


@pytest.mark.parametrize(
    "row",
    [
        None,
        "g4",
        [],
        {},
        {"miner": "m"},
        {"last_attest": FRESH},
        {"miner": "", "last_attest": FRESH},
        {"miner": 7, "last_attest": FRESH},
        {"miner": "m", "last_attest": "yesterday"},
        {"miner": "m", "last_attest": True},
        {"miner": "m", "last_attest": 0},
        {"miner": "m", "last_attest": float("nan")},
    ],
)
def test_attestation_from_miner_row_rejects_unusable_rows(row):
    assert attestation_from_miner_row(row) is None


@pytest.mark.parametrize("bad", ["2.5", True, -1, float("nan"), float("inf"), None])
def test_bad_multiplier_in_row_falls_back_to_class(bad):
    att = attestation_from_miner_row({"miner": "m", "last_attest": FRESH, "device_arch": "g5", "antiquity_multiplier": bad})
    assert att.antiquity_multiplier is None
    assert trust_score(1, att, NOW).hardware_weight == 2.0


def test_match_agent_is_gone():
    """The client copy of the server's upsert rule was removed."""
    import beacon_agentfolio_trust as mod

    assert not hasattr(mod, "match_agent")


def test_join_and_agents_urls():
    assert join_url() == "https://rustchain.org/beacon/join"
    assert join_url("https://rustchain.org/beacon") == "https://rustchain.org/beacon/join"
    assert agents_url() == "https://rustchain.org/beacon/api/agents"


def test_doc_claims_only_what_the_code_does():
    spec = (REPO_ROOT / "docs" / "beacon_agentfolio_trust.md").read_text(encoding="utf-8")
    lowered = spec.lower()
    assert "tools/beacon_agentfolio_trust.py" in spec
    assert "not a deliverable of bounty #2890" in lowered
    assert "no network" in lowered
    # The weights in the doc are the node's.
    assert "G4 | 2.5" in spec and "G5 | 2.0" in spec
    assert "3.0" not in spec
    # Both layers are described, and the removed helper is not offered.
    assert "agentfolio_score * hardware_weight" in spec
    assert "attestation_from_miner_row" in spec
    assert "match_agent(" not in spec
    # Every function the doc names in code style exists in the module.
    import re

    import beacon_agentfolio_trust as mod

    for name in set(re.findall(r"`([a-z_]+)\(", spec)):
        assert hasattr(mod, name), name


def test_module_docstring_states_scope_and_weights():
    import beacon_agentfolio_trust as mod

    doc = mod.__doc__ or ""
    assert "NOT one of that bounty's deliverables" in doc
    assert "ATTESTATION_WEIGHT_G5    = 2.0" in doc
    assert "3.0" not in doc
