"""Unit tests for the governance signing helpers.

The contract itself (routes, fields, signed bytes) is checked against the
node's real handlers in tests/test_governance_sdk_live_contract.py.
"""

import json

import pytest

from rustchain_sdk import GovernanceManager, RustChainWallet
from rustchain_sdk.exceptions import APIError, GovernanceError, ValidationError
from rustchain_sdk.governance import describe_error, new_nonce, propose_message, vote_message

WORDS = "abandon ability able about above absent absorb abstract absurd abuse access accident".split()


@pytest.fixture()
def wallet():
    return RustChainWallet.from_seed_phrase(WORDS)


class DummyClient:
    def __init__(self, error=None):
        self.calls = []
        self.error = error

    async def _answer(self, name, kwargs, result):
        self.calls.append((name, kwargs))
        if self.error:
            raise self.error
        return result

    async def governance_propose(self, **kwargs):
        return await self._answer("propose", kwargs, {"ok": True, "proposal": {"id": 7, "title": kwargs["title"]}})

    async def governance_vote(self, **kwargs):
        return await self._answer("vote", kwargs, {"ok": True, "vote_weight": 2.5})

    async def governance_proposals_page(self, **kwargs):
        return await self._answer("list", kwargs, {"ok": True, "proposals": []})

    async def get_governance_proposal(self, proposal_id, **kwargs):
        return await self._answer("show", {"proposal_id": proposal_id, **kwargs}, {"ok": True})


def _verify(wallet, message, signature_hex):
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

    Ed25519PublicKey.from_public_bytes(bytes.fromhex(wallet.public_key_hex)).verify(
        bytes.fromhex(signature_hex), message
    )


def test_messages_are_the_canonical_json_the_node_rebuilds():
    assert propose_message("RTCw", "T", "D", "n1") == b'{"description":"D","nonce":"n1","title":"T","wallet":"RTCw"}'
    assert vote_message("RTCw", 3, "yes", "n2") == b'{"nonce":"n2","proposal_id":3,"vote":"yes","wallet":"RTCw"}'


def test_sign_proposal_strips_text_and_signs_what_it_sends(wallet):
    body = GovernanceManager(DummyClient(), wallet).sign_proposal("  Title ", "\nBody\n", nonce=42)
    assert set(body) == {"wallet", "title", "description", "nonce", "signature", "public_key"}
    assert (body["title"], body["description"], body["nonce"]) == ("Title", "Body", "42")
    assert body["wallet"] == wallet.address and body["public_key"] == wallet.public_key_hex
    _verify(wallet, propose_message(wallet.address, "Title", "Body", "42"), body["signature"])


def test_sign_vote_normalises_choice_and_signs_what_it_sends(wallet):
    body = GovernanceManager(DummyClient(), wallet).sign_vote(5, " YES ", nonce="abc")
    assert set(body) == {"proposal_id", "wallet", "vote", "nonce", "signature", "public_key"}
    assert body["vote"] == "yes" and body["proposal_id"] == 5
    _verify(wallet, vote_message(wallet.address, 5, "yes", "abc"), body["signature"])


def test_each_request_gets_a_new_nonce(wallet):
    manager = GovernanceManager(DummyClient(), wallet)
    assert manager.sign_vote(1, "no")["nonce"] != manager.sign_vote(1, "no")["nonce"]
    assert new_nonce() != new_nonce()


@pytest.mark.parametrize("vote", ["abstain", "for", "", None, 1])
def test_only_yes_and_no_are_votes(wallet, vote):
    with pytest.raises(ValidationError):
        GovernanceManager(DummyClient(), wallet).sign_vote(1, vote)


@pytest.mark.parametrize("proposal_id", [0, -1, "1", 1.0, True, None])
def test_proposal_id_must_be_a_positive_integer(wallet, proposal_id):
    with pytest.raises(ValidationError):
        GovernanceManager(DummyClient(), wallet).sign_vote(proposal_id, "yes")


@pytest.mark.parametrize("title,description,nonce", [
    ("", "d", None), ("   ", "d", None), ("t", "", None), ("t", "x" * 4001, None),
    ("t", "d", ""), ("t", "d", True), ("t", "d", 1.5), (None, "d", None),
])
def test_bad_proposal_input_is_refused_before_signing(wallet, title, description, nonce):
    with pytest.raises(ValidationError):
        GovernanceManager(DummyClient(), wallet).sign_proposal(title, description, nonce=nonce)


def test_wallet_whose_address_is_not_its_key_address_is_refused(wallet):
    class Mismatched:
        address = "RTC" + "0" * 40
        public_key_hex = wallet.public_key_hex

        def sign(self, message):
            return b"\x00" * 64

    with pytest.raises(ValidationError, match="not the address"):
        GovernanceManager(DummyClient(), Mismatched())


def test_read_only_manager_needs_no_wallet_but_cannot_sign():
    manager = GovernanceManager(DummyClient())
    with pytest.raises(ValidationError, match="wallet is required"):
        manager.sign_vote(1, "yes")
    with pytest.raises(ValidationError):
        GovernanceManager(None)


@pytest.mark.asyncio
async def test_propose_and_vote_send_exactly_the_signed_body(wallet):
    client = DummyClient()
    manager = GovernanceManager(client, wallet)
    proposal = await manager.propose("Title", "Body", nonce="n1")
    result = await manager.vote(7, "no", nonce="n2")
    assert proposal == {"id": 7, "title": "Title"} and result["vote_weight"] == 2.5
    (_, sent_proposal), (_, sent_vote) = client.calls
    assert sent_proposal == manager.sign_proposal("Title", "Body", nonce="n1")
    assert sent_vote == manager.sign_vote(7, "no", nonce="n2")


@pytest.mark.asyncio
async def test_list_and_show_pass_paging_through(wallet):
    client = DummyClient()
    manager = GovernanceManager(client)
    await manager.list_proposals(limit=5, offset=10)
    await manager.get_proposal(3, votes_limit=2)
    assert client.calls == [
        ("list", {"limit": 5, "offset": 10}),
        ("show", {"proposal_id": 3, "votes_limit": 2, "votes_offset": None}),
    ]


@pytest.mark.asyncio
async def test_node_rejection_becomes_governance_error_with_the_code(wallet):
    body = {"ok": False, "error": "inactive_miner", "reason": "miner_not_attested"}
    client = DummyClient(error=APIError("API error 403: inactive_miner", status_code=403, response_body=body))
    with pytest.raises(GovernanceError) as err:
        await GovernanceManager(client, wallet).vote(1, "yes")
    assert "inactive_miner" in str(err.value) and "miner_not_attested" in str(err.value)
    assert err.value.details == {"status_code": 403, "response": body}


def test_describe_error_falls_back_to_the_plain_message():
    assert describe_error(APIError("API error 500: boom", status_code=500)) == "API error 500: boom"
    text = describe_error(APIError("x", status_code=403, response_body={
        "error": "insufficient_balance_to_propose", "required_gt_rtc": 10.0, "balance_rtc": 1.0}))
    assert "10.0" in text and "1.0" in text
    assert json.dumps(text)
