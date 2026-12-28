"""
Tests for high-level governance signing helpers (bounty #50 contract).

The manager keeps its legacy helpers (``vote_message`` / ``sign_vote`` /
``propose_raw``) and gains the on-chain contract: integer micro-RTC stake
floor (>= 10 RTC), server-signed ``propose:{miner_id}:{timestamp}`` /
``vote:{miner_id}:{timestamp}`` messages, ``/api/governance/*`` routes, list
parsing with documented keys, and weight-aware tally fetching.
"""

import json

import pytest

from rustchain_sdk import GovernanceManager
from rustchain_sdk.exceptions import APIError, GovernanceError, ValidationError
from rustchain_sdk.governance import (
    ANTIQUITY_WEIGHTS,
    LIFECYCLE_DAYS,
    LIFECYCLE_SECONDS,
    MIN_STAKE_MICRO_RTC,
)


class DummyWallet:
    address = "RTCvoter123"
    public_key_hex = "ab" * 32

    def __init__(self):
        self.messages = []

    def sign(self, message):
        self.messages.append(message)
        return b"\x11" * 64


class DummyClient:
    def __init__(self):
        self.vote_calls = []
        self.propose_calls = []
        self.propose_signed_calls = []
        self.vote_signed_calls = []
        self.list_calls = []
        self.get_proposal_calls = []
        self.get_results_calls = []

    async def governance_vote(self, voter, proposal_id, vote, signature):
        self.vote_calls.append(
            {
                "voter": voter,
                "proposal_id": proposal_id,
                "vote": vote,
                "signature": signature,
            }
        )
        return {"result": "accepted", "proposal_id": proposal_id, "vote": vote}

    async def governance_propose(self, proposer, proposal_type, description, payload):
        self.propose_calls.append(
            {
                "proposer": proposer,
                "proposal_type": proposal_type,
                "description": description,
                "payload": payload,
            }
        )
        return {"proposal_id": 7, "status": "submitted"}

    async def governance_propose_signed(
        self,
        miner_id,
        title,
        description,
        proposal_type,
        signature,
        timestamp,
        parameter_key=None,
        parameter_value=None,
        admin_key=None,
    ):
        self.propose_signed_calls.append(
            {
                "miner_id": miner_id,
                "title": title,
                "description": description,
                "proposal_type": proposal_type,
                "signature": signature,
                "timestamp": timestamp,
                "parameter_key": parameter_key,
                "parameter_value": parameter_value,
                "admin_key": admin_key,
            }
        )
        return {"proposal_id": 7, "status": "active", "expires_at": timestamp + 7 * 86400}

    async def governance_vote_signed(
        self, miner_id, proposal_id, vote, signature, timestamp, admin_key=None
    ):
        self.vote_signed_calls.append(
            {
                "miner_id": miner_id,
                "proposal_id": proposal_id,
                "vote": vote,
                "signature": signature,
                "timestamp": timestamp,
                "admin_key": admin_key,
            }
        )
        return {"ok": True, "proposal_id": proposal_id, "vote": vote, "weight": 2.5}

    async def governance_list_proposals(self, status=None, admin_key=None):
        self.list_calls.append({"status": status, "admin_key": admin_key})
        return {"proposals": [{"id": 1, "title": "Flood veto", "status": "active"}],
                "count": 1}

    async def governance_get_proposal(self, proposal_id, admin_key=None, votes_limit=500):
        self.get_proposal_calls.append(
            {"proposal_id": proposal_id, "admin_key": admin_key,
             "votes_limit": votes_limit}
        )
        return {
            "id": proposal_id,
            "title": "Flood veto",
            "status": "active",
            "votes_for": 2.5,
            "votes_against": 0.0,
            "votes_abstain": 0.0,
            "votes": [{"vote": "for", "weight": 2.5, "miner_id": "alice"}],
        }

    async def governance_get_results(self, proposal_id, admin_key=None):
        self.get_results_calls.append({"proposal_id": proposal_id, "admin_key": admin_key})
        return {"proposal_id": proposal_id, "votes_for": 2.5, "votes_against": 0.0}


class FailingClient(DummyClient):
    async def governance_vote_signed(self, miner_id, proposal_id, vote, signature,
                                     timestamp, admin_key=None):
        self.vote_signed_calls.append(
            {"miner_id": miner_id, "proposal_id": proposal_id, "vote": vote,
             "signature": signature, "timestamp": timestamp}
        )
        raise APIError("miner must be active (attested in last 48h)", status_code=403)


# ---------------------------------------------------------------------------
# Legacy helpers still canonical
# ---------------------------------------------------------------------------


def test_vote_message_is_canonical_and_domain_separated():
    message = GovernanceManager.vote_message(
        voter="RTCvoter123",
        proposal_id=42,
        vote="YES",
        nonce=1700000000,
    )

    assert json.loads(message) == {
        "domain": "rustchain.governance.vote.v1",
        "nonce": 1700000000,
        "proposal_id": 42,
        "vote": "yes",
        "voter": "RTCvoter123",
    }
    assert message == (
        b'{"domain":"rustchain.governance.vote.v1","nonce":1700000000,'
        b'"proposal_id":42,"vote":"yes","voter":"RTCvoter123"}'
    )


def test_sign_vote_returns_payload_with_signature_and_public_key():
    wallet = DummyWallet()
    manager = GovernanceManager(DummyClient(), wallet)

    payload = manager.sign_vote(42, "No", nonce=123)

    assert payload == {
        "voter": "RTCvoter123",
        "proposal_id": 42,
        "vote": "no",
        "signature": (b"\x11" * 64).hex(),
        "public_key": "ab" * 32,
        "nonce": 123,
    }
    assert json.loads(wallet.messages[0])["vote"] == "no"


@pytest.mark.asyncio
async def test_vote_signs_and_submits_to_client():
    wallet = DummyWallet()
    client = DummyClient()
    manager = GovernanceManager(client, wallet)

    result = await manager.vote(9, "abstain")

    assert result == {"ok": True, "proposal_id": 9, "vote": "abstain", "weight": 2.5}
    assert client.vote_calls == []


@pytest.mark.asyncio
async def test_propose_legacy_uses_wallet_address_as_proposer():
    client = DummyClient()
    manager = GovernanceManager(client, DummyWallet())

    result = await manager.propose_raw(
        proposal_type="param_change",
        description="Lower test quorum",
        payload={"key": "quorum", "value": 0.4},
    )

    assert result == {"proposal_id": 7, "status": "submitted"}
    assert client.propose_calls == [
        {
            "proposer": "RTCvoter123",
            "proposal_type": "param_change",
            "description": "Lower test quorum",
            "payload": {"key": "quorum", "value": 0.4},
        }
    ]


@pytest.mark.parametrize("proposal_id", [0, -1, "1"])
def test_vote_rejects_invalid_proposal_id(proposal_id):
    manager = GovernanceManager(DummyClient(), DummyWallet())

    with pytest.raises(ValidationError, match="proposal_id"):
        manager.sign_vote(proposal_id, "yes")


@pytest.mark.parametrize("vote", ["", "maybe", 1])
def test_vote_rejects_invalid_choice(vote):
    manager = GovernanceManager(DummyClient(), DummyWallet())

    with pytest.raises(ValidationError, match="vote"):
        manager.sign_vote(1, vote)


def test_init_requires_wallet_sign_method():
    class NoSignWallet:
        address = "RTCvoter123"

    with pytest.raises(ValidationError, match="wallet.sign"):
        GovernanceManager(DummyClient(), NoSignWallet())


@pytest.mark.asyncio
async def test_vote_wraps_client_errors_as_governance_error():
    manager = GovernanceManager(FailingClient(), DummyWallet())

    with pytest.raises(GovernanceError, match="Failed to submit governance vote"):
        await manager.vote(1, "yes")


# ---------------------------------------------------------------------------
# Bounty #50: propose stake floor + signed server contract
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_propose_stake_exactly_10_rtc_is_ok():
    wallet = DummyWallet()
    client = DummyClient()
    manager = GovernanceManager(client, wallet)

    result = await manager.propose(10, "Flood veto", "Pause flood epochs.",
                                   "feature_activation")

    assert result["proposal_id"] == 7
    call = client.propose_signed_calls[0]
    assert call["miner_id"] == wallet.address
    assert call["title"] == "Flood veto"
    assert call["description"] == "Pause flood epochs."
    assert call["proposal_type"] == "feature_activation"
    assert isinstance(call["signature"], str) and len(call["signature"]) == 128
    assert isinstance(call["timestamp"], int) and call["timestamp"] > 0
    # Canonical signed message: propose:{miner_id}:{timestamp}
    assert wallet.messages[-1] == (
        b"propose:" + wallet.address.encode() + b":" +
        str(call["timestamp"]).encode()
    )


@pytest.mark.asyncio
async def test_propose_stake_9_999_rtc_is_rejected():
    client = DummyClient()
    manager = GovernanceManager(client, DummyWallet())

    with pytest.raises(ValidationError, match="at least 10"):
        await manager.propose(9.999, "Tiny", "body", "feature_activation")

    assert client.propose_signed_calls == []


@pytest.mark.asyncio
async def test_propose_stake_micro_rtc_integer_floor():
    client = DummyClient()
    manager = GovernanceManager(client, DummyWallet())

    with pytest.raises(ValidationError, match="at least 10"):
        await manager.propose("9.999999", "Tiny", "body", "feature_activation")
    assert client.propose_signed_calls == []


@pytest.mark.asyncio
async def test_propose_rejects_bad_category():
    client = DummyClient()
    manager = GovernanceManager(client, DummyWallet())

    with pytest.raises(ValidationError, match="category"):
        await manager.propose(10, "T", "B", "hack_the_chain")
    assert client.propose_signed_calls == []


@pytest.mark.asyncio
async def test_propose_propagates_client_error_as_governance_error():
    class ProposeFailClient(DummyClient):
        async def governance_propose_signed(self, **_kwargs):
            raise APIError("node rejected", status_code=409)

    manager = GovernanceManager(ProposeFailClient(), DummyWallet())

    with pytest.raises(GovernanceError, match="Failed to submit governance proposal"):
        await manager.propose(10, "T", "B", "emergency")


@pytest.mark.asyncio
async def test_propose_parameter_key_passed_through():
    client = DummyClient()
    manager = GovernanceManager(client, DummyWallet())

    await manager.propose(
        10, "Epoch tweak", "Longer epochs.", "parameter_change",
        parameter_key="epoch_length", parameter_value="200",
    )
    call = client.propose_signed_calls[0]
    assert call["parameter_key"] == "epoch_length"
    assert call["parameter_value"] == "200"


# ---------------------------------------------------------------------------
# Bounty #50: list / show contract
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_list_proposals_parses_documented_keys():
    client = DummyClient()
    manager = GovernanceManager(client, DummyWallet())

    result = await manager.list_proposals(status="active", admin_key="env:admin")

    assert isinstance(result, dict)
    assert set(result.keys()) >= {"proposals", "count"}
    assert result["count"] == len(result["proposals"]) == 1
    assert result["proposals"][0]["id"] == 1


@pytest.mark.asyncio
async def test_get_proposal_tally_includes_weight_field():
    client = DummyClient()
    manager = GovernanceManager(client, DummyWallet())

    result = await manager.get_proposal(1)

    assert result["id"] == 1
    votes = result.get("votes", [])
    assert votes, "tally must carry the vote list"
    assert votes[0].get("weight") == 2.5
    assert "votes_for" in result


@pytest.mark.asyncio
async def test_get_proposal_rejects_bad_id():
    manager = GovernanceManager(DummyClient(), DummyWallet())

    with pytest.raises(ValidationError, match="proposal_id"):
        await manager.get_proposal(-1)


@pytest.mark.asyncio
async def test_get_results_round_trip():
    client = DummyClient()
    manager = GovernanceManager(client, DummyWallet())

    result = await manager.get_results(1)

    assert result["proposal_id"] == 1
    assert client.get_results_calls == [{"proposal_id": 1, "admin_key": None}]


# ---------------------------------------------------------------------------
# Bounty #50: vote mapping + server message signing
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_vote_maps_yes_no_to_server_values():
    wallet = DummyWallet()
    client = DummyClient()
    manager = GovernanceManager(client, wallet)

    await manager.vote(1, "yes")
    await manager.vote(2, "no")

    assert client.vote_signed_calls[0]["vote"] == "for"
    assert client.vote_signed_calls[1]["vote"] == "against"
    for signed in client.vote_signed_calls:
        assert signed["miner_id"] == wallet.address
        assert isinstance(signed["timestamp"], int)


@pytest.mark.asyncio
async def test_vote_signs_vote_miner_timestamp_message():
    wallet = DummyWallet()
    client = DummyClient()
    manager = GovernanceManager(client, wallet)

    await manager.vote(7, "abstain", timestamp=1700000000)

    signed = client.vote_signed_calls[0]
    assert signed["vote"] == "abstain"
    assert wallet.messages[-1] == (
        b"vote:" + wallet.address.encode() + b":" + b"1700000000"
    )
    assert signed["signature"] == (b"\x11" * 64).hex()


def test_antiquity_weights_documented_constants():
    assert ANTIQUITY_WEIGHTS["g4"] == 2.5
    assert ANTIQUITY_WEIGHTS["g5"] == 3.0
    assert ANTIQUITY_WEIGHTS["default"] == 1.0
    assert GovernanceManager.antiquity_weight("G4") == 2.5
    assert GovernanceManager.antiquity_weight("g5") == 3.0
    assert GovernanceManager.antiquity_weight("unknown") == 1.0


def test_lifecycle_constants():
    assert LIFECYCLE_DAYS == 7
    assert LIFECYCLE_SECONDS == 7 * 86400
    assert MIN_STAKE_MICRO_RTC == 10_000_000


@pytest.mark.asyncio
async def test_vote_unattested_miner_path_wraps_403_cleanly():
    manager = GovernanceManager(FailingClient(), DummyWallet())

    with pytest.raises(GovernanceError, match="Failed to submit governance vote"):
        await manager.vote(1, "yes")

    assert FailingClient is not None