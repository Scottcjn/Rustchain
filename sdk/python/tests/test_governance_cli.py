# SPDX-License-Identifier: MIT
"""CLI tests for the bounty #50 governance group (``rustchain governance``).

HTTP is mocked with ``httpx.MockTransport`` behind the real ``RustChainClient``;
wallet signing uses a fake wallet (``sign`` records the canonical messages).
No live network.

Contract pinned:
  * ``propose`` enforces the 10 RTC stake client-side as integer micro-RTC:
    exactly 10 RTC passes, 9.999 RTC is a clean exit 1 mentioning "at least 10".
  * The proposer signs the server-verified ``propose:{miner_id}:{timestamp}``
    message and POSTs it to ``/api/governance/propose``.
  * ``list --json`` parses and carries the documented keys (``proposals``,
    ``count``).
  * ``vote`` signs ``vote:{miner_id}:{timestamp}`` (yes/no/abstain are mapped
    to the server's for/against/abstain), and an unattested-miner rejection
    (HTTP 403) is a clean exit 1, never a traceback.
  * ``show`` prints the proposal tally; the tally includes the antiquity
    ``weight`` field.
  * ``--json`` output always parses; error paths never leak a traceback.
"""

import json

import httpx
import pytest
from click.testing import CliRunner

from rustchain_sdk import cli
from rustchain_sdk.client import DEFAULT_NODE_URL, RustChainClient

NODE = "https://node.fixture.test"
SEED_WORDS = ["abandon"] * 11 + ["about"]
SEED = " ".join(SEED_WORDS)
MINER = "RTC" + "a" * 40
PROPOSE_OK = {"ok": True, "proposal_id": 1, "status": "active", "expires_at": 2000000000}


class FakeWallet:
    """Wallet stand-in mirroring the real from_seed_phrase / sign contract."""

    public_key_hex = "ab" * 32
    sign_calls = []

    def __init__(self, address=MINER):
        self._address = address

    @property
    def address(self):
        return self._address

    @classmethod
    def from_seed_phrase(cls, words):
        return cls()

    def sign(self, message):
        type(self).sign_calls.append(message)
        return b"\x03" * 64


class TransportLog:
    def __init__(self):
        self.requests = []

    def paths(self):
        return [(m, p) for (m, p, _b) in self.requests]


def install_transport(monkeypatch, routes):
    log = TransportLog()

    def handler(request):
        body = None
        if request.content:
            try:
                body = json.loads(request.content)
            except ValueError:
                body = None
        log.requests.append((request.method, request.url.path, body))
        route = routes.get((request.method, request.url.path))
        if isinstance(route, Exception):
            raise route
        if route is None:
            return httpx.Response(
                404, json={"error": f"no fixture route for {request.url.path}"}
            )
        return route

    def factory(base_url=DEFAULT_NODE_URL, **_kwargs):
        client = RustChainClient(base_url=base_url)
        client._client = httpx.AsyncClient(  # noqa: SLF001
            base_url=base_url, transport=httpx.MockTransport(handler)
        )
        return client

    monkeypatch.setattr(cli, "RustChainClient", factory)
    return log


def ok_routes(overrides=None):
    routes = {
        ("POST", "/api/governance/propose"): httpx.Response(201, json=PROPOSE_OK),
        ("GET", "/api/governance/proposals"): httpx.Response(
            200, json={"proposals": [{"id": 1, "title": "Flood veto"}], "count": 1}
        ),
        ("POST", "/api/governance/vote"): httpx.Response(
            200, json={"ok": True, "proposal_id": 1, "vote": "for", "weight": 2.5}
        ),
        ("GET", "/api/governance/proposal/1"): httpx.Response(
            200,
            json={
                "id": 1,
                "title": "Flood veto",
                "status": "active",
                "proposed_by": MINER,
                "votes_for": 2.5,
                "votes_against": 0.0,
                "votes_abstain": 0.0,
                "votes": [{"vote": "for", "weight": 2.5, "miner_id": "alice"}],
            },
        ),
    }
    routes.update(overrides or {})
    return routes


def make_runner():
    try:
        return CliRunner(mix_stderr=False)
    except TypeError:  # click >= 8.2: stderr is always separate
        return CliRunner()


def stderr_of(result):
    err = getattr(result, "stderr", None)
    return err if err else result.output


def assert_clean_error(result, exit_code=1, needle=None):
    assert result.exit_code == exit_code, (
        f"expected exit {exit_code}, got {result.exit_code}: {result.output}"
    )
    combined = result.output + stderr_of(result)
    assert "Traceback" not in combined
    assert result.exception is None or isinstance(result.exception, SystemExit), (
        f"unexpected exception leaked: {result.exception!r}"
    )
    assert stderr_of(result).strip(), "expected a message on stderr"
    if needle is not None:
        assert needle in stderr_of(result)


def assert_ok(result):
    assert result.exit_code == 0, f"exit {result.exit_code}: {result.output}"
    assert "Traceback" not in result.output


@pytest.fixture()
def runner():
    return make_runner()


@pytest.fixture(autouse=True)
def _reset_fake_wallet():
    FakeWallet.sign_calls = []
    yield


@pytest.fixture()
def fake_wallet(monkeypatch):
    monkeypatch.setattr(cli, "RustChainWallet", FakeWallet)
    return FakeWallet


# ---------------------------------------------------------------------------
# propose: stake floor + signing
# ---------------------------------------------------------------------------


class TestGovernancePropose:
    def test_stake_exactly_10_rtc_is_ok(self, runner, monkeypatch, fake_wallet):
        log = install_transport(monkeypatch, ok_routes())
        result = runner.invoke(
            cli.main,
            [
                "governance", "propose", "Flood veto", "Pause flood epochs.",
                "feature_activation", "--stake", "10", "--seed", SEED,
                "--node", NODE, "--json",
            ],
        )
        assert_ok(result)
        payload = json.loads(result.output.strip())
        assert payload.get("proposal_id") == 1
        assert ("POST", "/api/governance/propose") in log.paths()

    def test_stake_9_999_rtc_rejected_clean_exit_at_least_10(
        self, runner, monkeypatch, fake_wallet
    ):
        log = install_transport(monkeypatch, ok_routes())
        result = runner.invoke(
            cli.main,
            [
                "governance", "propose", "Tiny stake", "body",
                "feature_activation", "--stake", "9.999", "--seed", SEED,
                "--node", NODE,
            ],
        )
        assert_clean_error(result, exit_code=1, needle="at least 10")
        assert log.requests == [], "short stake must not contact the node"
        assert FakeWallet.sign_calls == [], "short stake must not sign"

    def test_propose_signs_server_message_and_posts(
        self, runner, monkeypatch, fake_wallet
    ):
        log = install_transport(monkeypatch, ok_routes())
        result = runner.invoke(
            cli.main,
            [
                "governance", "propose", "Flood veto", "Pause flood epochs.",
                "feature_activation", "--stake", "10", "--seed", SEED,
                "--node", NODE,
            ],
        )
        assert_ok(result)
        assert FakeWallet.sign_calls, "wallet sign must be called for propose"
        message = FakeWallet.sign_calls[-1]
        assert message.startswith(b"propose:" + MINER.encode() + b":")
        assert ("POST", "/api/governance/propose") in log.paths()

    def test_invalid_category_rejected_clean(self, runner, monkeypatch, fake_wallet):
        log = install_transport(monkeypatch, ok_routes())
        result = runner.invoke(
            cli.main,
            [
                "governance", "propose", "T", "B", "hack_the_chain",
                "--stake", "10", "--seed", SEED, "--node", NODE,
            ],
        )
        assert_clean_error(result, exit_code=1, needle="category")
        assert log.requests == []

    def test_propose_json_output_parses(self, runner, monkeypatch, fake_wallet):
        install_transport(monkeypatch, ok_routes())
        result = runner.invoke(
            cli.main,
            [
                "governance", "propose", "Flood veto", "body",
                "feature_activation", "--stake", "10", "--seed", SEED,
                "--node", NODE, "--json",
            ],
        )
        assert_ok(result)
        parsed = json.loads(result.output.strip())
        assert parsed.get("ok") is True


# ---------------------------------------------------------------------------
# list: documented keys, --json parses
# ---------------------------------------------------------------------------


class TestGovernanceList:
    def test_list_json_parses_with_documented_keys(self, runner, monkeypatch):
        install_transport(monkeypatch, ok_routes())
        result = runner.invoke(
            cli.main, ["governance", "list", "--node", NODE, "--json"]
        )
        assert_ok(result)
        data = json.loads(result.output.strip())
        assert isinstance(data.get("proposals"), list)
        assert isinstance(data.get("count"), int)
        assert data["count"] == len(data["proposals"]) == 1

    def test_list_error_path_never_traceback(self, runner, monkeypatch):
        routes = ok_routes({
            ("GET", "/api/governance/proposals"): httpx.Response(
                500, json={"error": "internal error"})})
        install_transport(monkeypatch, routes)
        result = runner.invoke(cli.main, ["governance", "list", "--node", NODE])
        assert_clean_error(result, exit_code=1)


# ---------------------------------------------------------------------------
# vote: signed, yes/no mapping, unattested-miner clean error
# ---------------------------------------------------------------------------


class TestGovernanceVote:
    def test_vote_signed_calls_wallet_sign(self, runner, monkeypatch, fake_wallet):
        log = install_transport(monkeypatch, ok_routes())
        result = runner.invoke(
            cli.main,
            [
                "governance", "vote", "1", "yes", "--seed", SEED,
                "--node", NODE, "--json",
            ],
        )
        assert_ok(result)
        assert FakeWallet.sign_calls, "vote must sign with the wallet"
        message = FakeWallet.sign_calls[-1]
        assert message.startswith(b"vote:" + MINER.encode() + b":")
        assert ("POST", "/api/governance/vote") in log.paths()

    def test_vote_abstain_maps_to_server_value(self, runner, monkeypatch, fake_wallet):
        log = install_transport(monkeypatch, ok_routes())
        result = runner.invoke(
            cli.main,
            [
                "governance", "vote", "1", "abstain", "--seed", SEED,
                "--node", NODE,
            ],
        )
        assert_ok(result)
        assert ("POST", "/api/governance/vote") in log.paths()

    def test_vote_unattested_miner_clean_error_no_traceback(
        self, runner, monkeypatch, fake_wallet
    ):
        routes = ok_routes({
            ("POST", "/api/governance/vote"): httpx.Response(
                403, json={"error": "miner must be active (attested in last 48h)"})})
        install_transport(monkeypatch, routes)
        result = runner.invoke(
            cli.main,
            [
                "governance", "vote", "1", "yes", "--seed", SEED,
                "--node", NODE, "--json",
            ],
        )
        assert_clean_error(result, exit_code=1)
        parsed = json.loads(stderr_of(result).strip())
        assert parsed.get("status") == "error"

    def test_vote_invalid_choice_clean_error(self, runner, monkeypatch, fake_wallet):
        log = install_transport(monkeypatch, ok_routes())
        result = runner.invoke(
            cli.main,
            [
                "governance", "vote", "1", "maybe", "--seed", SEED,
                "--node", NODE,
            ],
        )
        assert_clean_error(result, exit_code=1, needle="vote must be one of")
        assert log.requests == []


# ---------------------------------------------------------------------------
# show: tally includes the antiquity weight field
# ---------------------------------------------------------------------------


class TestGovernanceShow:
    def test_show_tally_includes_weight_field(self, runner, monkeypatch):
        install_transport(monkeypatch, ok_routes())
        result = runner.invoke(
            cli.main, ["governance", "show", "1", "--node", NODE, "--json"]
        )
        assert_ok(result)
        data = json.loads(result.output.strip())
        votes = data.get("votes", [])
        assert votes and votes[0].get("weight") == 2.5

    def test_show_not_found_clean_error(self, runner, monkeypatch):
        routes = ok_routes({("GET", "/api/governance/proposal/1"): httpx.Response(
            404, json={"error": "proposal not found"})})
        log = install_transport(monkeypatch, routes)
        result = runner.invoke(cli.main, ["governance", "show", "1", "--node", NODE])
        assert_clean_error(result, exit_code=1)
        assert ("GET", "/api/governance/proposal/1") in log.paths()