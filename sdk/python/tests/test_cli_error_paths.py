# SPDX-License-Identifier: MIT
"""CLI regression tests for bug-bounty #71 error-path fixes.

Pins the fixed behaviour for three bugs that previously made the CLI
report success (exit 0) or dump a traceback:

1. A non-JSON HTTP 200 (gateway splash page, captive portal, wrong
   service) was mapped by the client to ``{"raw_response": ...}`` and
   every command exited 0 -- ``wallet send`` even printed
   "Transfer submitted!" with an unknown hash.
2. A seed phrase with the wrong word count raised ``ValueError`` out of
   ``_wallet_send``/``_attest`` (only ``RustChainError`` was converted),
   producing a raw traceback instead of a clean error + exit 1.
3. ``attest`` with an empty challenge printed a warning and returned
   exit 0 without attesting.

These tests assert the fixed behaviour directly (they are the flipped
counterparts of the ``xfail(strict=True)`` cases in the #17181 CLI suite).
HTTP is mocked with ``httpx.MockTransport`` behind the real
``RustChainClient``; wallet signing uses a fake wallet. No live network.
"""

import json

import httpx
import pytest
from click.testing import CliRunner

from rustchain_sdk import cli
from rustchain_sdk.client import DEFAULT_NODE_URL, RustChainClient

NODE = "https://node.fixture.test"
FROM_ADDR = "RTC" + "a" * 40
TO_ADDR = "RTC" + "b" * 40
SEED_WORDS = ["abandon"] * 11 + ["about"]
SEED = " ".join(SEED_WORDS)
PUBKEY_HEX = "ab" * 32
TX_HASH = "deadbeefcafe1234"


class FakeWallet:
    """Wallet stand-in mirroring the real from_seed_phrase contract."""

    public_key_hex = PUBKEY_HEX
    sign_calls = []

    def __init__(self, address=FROM_ADDR, words=None):
        self._address = address
        self._words = list(words) if words else list(SEED_WORDS)

    @property
    def address(self):
        return self._address

    @property
    def seed_phrase(self):
        return self._words

    @classmethod
    def from_seed_phrase(cls, words):
        if len(words) not in (12, 24):
            raise ValueError("Seed phrase must be 12 or 24 words")
        return cls(words=words)

    def sign(self, message):
        type(self).sign_calls.append(message)
        return b"\x02" * 64

    def sign_transfer(self, to_address, amount, fee=0, memo="", chain_id=None,
                      nonce=None):
        return {
            "from_address": self._address,
            "to_address": to_address,
            "amount_rtc": float(amount),
            "fee_rtc": float(fee),
            "signature": "02" * 64,
            "nonce": 1_700_000_000_000,
            "public_key": PUBKEY_HEX,
            "memo": memo,
            "chain_id": chain_id,
        }


def make_runner():
    try:
        return CliRunner(mix_stderr=False)
    except TypeError:  # click >= 8.2: stderr is always separate
        return CliRunner()


def stderr_of(result):
    err = getattr(result, "stderr", None)
    return err if err else result.output


def assert_clean_error(result, exit_code=1, needle=None):
    """Non-zero exit, message on stderr, never a traceback."""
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
    assert result.exception is None or isinstance(result.exception, SystemExit)
    assert "Traceback" not in result.output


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
        client._client = httpx.AsyncClient(
            base_url=base_url, transport=httpx.MockTransport(handler)
        )
        return client

    monkeypatch.setattr(cli, "RustChainClient", factory)
    return log


def ok_routes(overrides=None):
    routes = {
        ("GET", "/health"): httpx.Response(
            200, json={"status": "ok", "version": "1.2.3"}
        ),
        ("GET", "/epoch"): httpx.Response(200, json={"epoch_number": 42}),
        ("GET", "/miners"): httpx.Response(
            200, json=[{"miner_id": "miner-alpha"}]
        ),
        ("GET", "/wallet/balance"): httpx.Response(
            200, json={"amount_rtc": 21, "nonce": 3}
        ),
        ("GET", "/network/info"): httpx.Response(
            200, json={"chain_id": "rustchain-fixture-1"}
        ),
        ("POST", "/wallet/transfer/signed"): httpx.Response(
            200, json={"tx_hash": TX_HASH, "status": "submitted"}
        ),
        ("GET", "/attestation/status"): httpx.Response(
            200, json={"status": "not_attested"}
        ),
        ("POST", "/attestation/challenge"): httpx.Response(
            200, json={"challenge": "fixture-challenge-123"}
        ),
        ("POST", "/attestation/submit"): httpx.Response(
            200, json={"accepted": True, "status": "attested"}
        ),
    }
    routes.update(overrides or {})
    return routes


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


def send_args(amount="1", seed=SEED):
    return ["wallet", "send", FROM_ADDR, TO_ADDR, amount,
            "--seed", seed, "--node", NODE]


def attest_args(seed=SEED):
    return ["attest", FROM_ADDR, "--seed", seed, "--node", NODE]


# ---------------------------------------------------------------------------
# Bug 1: non-JSON 200 must exit 1 on every command
# ---------------------------------------------------------------------------
class TestNonJson200:
    def test_balance_non_json_200_exits_1(self, runner, monkeypatch):
        routes = ok_routes({
            ("GET", "/wallet/balance"): httpx.Response(
                200, text="<html>not json</html>")
        })
        install_transport(monkeypatch, routes)
        result = runner.invoke(
            cli.main, ["wallet", "balance", FROM_ADDR, "--node", NODE])
        assert_clean_error(result, exit_code=1, needle="non-JSON")

    def test_send_non_json_200_exits_3_no_success_message(
            self, runner, monkeypatch, fake_wallet):
        routes = ok_routes({
            ("POST", "/wallet/transfer/signed"): httpx.Response(
                200, text="gateway splash page")
        })
        install_transport(monkeypatch, routes)
        result = runner.invoke(cli.main, send_args())
        assert_clean_error(result, exit_code=3, needle="non-JSON")
        assert "Transfer submitted" not in result.output
        # Maintainer follow-up on #8796: a non-JSON reply to a submitted
        # transfer means the result is unknown, not merely failed. The
        # message must tell the user to check the balance before any
        # retry, because a retry signs a new transfer (double-pay risk).
        err = stderr_of(result)
        assert "Transfer result unknown" in err
        assert "Check the sender balance before trying again" in err
        assert "could pay twice" in err

    def test_send_non_json_200_json_mode_reports_unknown(
            self, runner, monkeypatch, fake_wallet):
        routes = ok_routes({
            ("POST", "/wallet/transfer/signed"): httpx.Response(
                200, text="gateway splash page")
        })
        install_transport(monkeypatch, routes)
        result = runner.invoke(cli.main, send_args() + ["--json"])
        assert_clean_error(result, exit_code=3, needle="unknown")
        payload = json.loads(stderr_of(result).strip())
        assert payload["status"] == "unknown"
        assert payload["action"] == "check_balance_before_retry"
        assert "could pay twice" in payload["error"]
        assert "Transfer submitted" not in result.output

    def test_send_non_json_network_info_exits_1(
            self, runner, monkeypatch, fake_wallet):
        routes = ok_routes({
            ("GET", "/network/info"): httpx.Response(200, text="not json")
        })
        log = install_transport(monkeypatch, routes)
        result = runner.invoke(cli.main, send_args())
        assert_clean_error(result, exit_code=1, needle="non-JSON")
        # The failure happened before signing/submitting, so the result
        # is NOT unknown: no double-pay warning, and no transfer POST.
        assert "result unknown" not in stderr_of(result)
        assert "could pay twice" not in stderr_of(result)
        assert ("POST", "/wallet/transfer/signed") not in log.paths()

    def test_node_non_json_200_exits_1(self, runner, monkeypatch):
        routes = ok_routes({
            ("GET", "/health"): httpx.Response(200, text="not json")
        })
        install_transport(monkeypatch, routes)
        result = runner.invoke(cli.main, ["node", "status", "--node", NODE])
        assert_clean_error(result, exit_code=1, needle="non-JSON")

    def test_epoch_non_json_200_exits_1(self, runner, monkeypatch):
        routes = ok_routes({
            ("GET", "/epoch"): httpx.Response(200, text="not json")
        })
        install_transport(monkeypatch, routes)
        result = runner.invoke(cli.main, ["epoch", "info", "--node", NODE])
        assert_clean_error(result, exit_code=1, needle="non-JSON")

    def test_miners_non_json_200_exits_1(self, runner, monkeypatch):
        routes = ok_routes({
            ("GET", "/miners"): httpx.Response(200, text="not json")
        })
        install_transport(monkeypatch, routes)
        result = runner.invoke(cli.main, ["miners", "list", "--node", NODE])
        assert_clean_error(result, exit_code=1, needle="non-JSON")

    def test_attest_non_json_challenge_exits_1_no_submit(
            self, runner, monkeypatch, fake_wallet):
        routes = ok_routes({
            ("POST", "/attestation/challenge"): httpx.Response(
                200, text="not json")
        })
        log = install_transport(monkeypatch, routes)
        result = runner.invoke(cli.main, attest_args())
        assert_clean_error(result, exit_code=1, needle="non-JSON")
        assert ("POST", "/attestation/submit") not in log.paths()
        assert FakeWallet.sign_calls == []

    def test_attest_non_json_status_exits_1(
            self, runner, monkeypatch, fake_wallet):
        routes = ok_routes({
            ("GET", "/attestation/status"): httpx.Response(
                200, text="not json")
        })
        install_transport(monkeypatch, routes)
        result = runner.invoke(cli.main, attest_args())
        assert_clean_error(result, exit_code=1, needle="non-JSON")


# ---------------------------------------------------------------------------
# Bug 2: bad seed phrase is a clean error, never a traceback
# ---------------------------------------------------------------------------
class TestBadSeedPhrase:
    def test_send_bad_seed_word_count_is_clean_error(
            self, runner, monkeypatch, fake_wallet):
        log = install_transport(monkeypatch, ok_routes())
        result = runner.invoke(cli.main, send_args(seed="only three words"))
        assert_clean_error(result, exit_code=1, needle="Seed phrase")
        assert log.requests == []  # fails before any node contact

    def test_attest_bad_seed_word_count_is_clean_error(
            self, runner, monkeypatch, fake_wallet):
        log = install_transport(monkeypatch, ok_routes())
        result = runner.invoke(cli.main, attest_args(seed="only three words"))
        assert_clean_error(result, exit_code=1, needle="Seed phrase")
        assert log.requests == []

    def test_send_empty_seed_is_clean_error(
            self, runner, monkeypatch, fake_wallet):
        install_transport(monkeypatch, ok_routes())
        result = runner.invoke(cli.main, send_args(seed=""))
        assert_clean_error(result, exit_code=1, needle="Seed phrase")


# ---------------------------------------------------------------------------
# Bug 3: empty challenge is a failure, not a silent success
# ---------------------------------------------------------------------------
class TestEmptyChallenge:
    @pytest.mark.parametrize(
        "payload", [{}, {"challenge": ""}, {"challenge": None}]
    )
    def test_attest_empty_challenge_exits_1_no_submit(
            self, runner, monkeypatch, fake_wallet, payload):
        routes = ok_routes({
            ("POST", "/attestation/challenge"): httpx.Response(
                200, json=payload)
        })
        log = install_transport(monkeypatch, routes)
        result = runner.invoke(cli.main, attest_args())
        assert_clean_error(result, exit_code=1, needle="No challenge received")
        assert ("POST", "/attestation/submit") not in log.paths()
        assert FakeWallet.sign_calls == []


# ---------------------------------------------------------------------------
# Happy paths unchanged
# ---------------------------------------------------------------------------
class TestHappyPathsUnchanged:
    def test_balance_valid_json_still_ok(self, runner, monkeypatch):
        install_transport(monkeypatch, ok_routes())
        result = runner.invoke(
            cli.main, ["wallet", "balance", FROM_ADDR, "--node", NODE])
        assert_ok(result)
        assert "Balance:  21 RTC" in result.output

    def test_send_valid_json_still_ok(
            self, runner, monkeypatch, fake_wallet):
        install_transport(monkeypatch, ok_routes())
        result = runner.invoke(cli.main, send_args())
        assert_ok(result)
        assert "Transfer submitted" in result.output
        assert TX_HASH in result.output

    def test_attest_valid_flow_still_submits(
            self, runner, monkeypatch, fake_wallet):
        log = install_transport(monkeypatch, ok_routes())
        result = runner.invoke(cli.main, attest_args())
        assert_ok(result)
        assert "Attestation submitted" in result.output
        assert ("POST", "/attestation/submit") in log.paths()
        assert FakeWallet.sign_calls == [b"fixture-challenge-123"]


# ---------------------------------------------------------------------------
# Lost reply after submission: unknown outcome, never "safe to retry"
# ---------------------------------------------------------------------------
class TestLostReplyAfterSubmit:
    def test_send_read_timeout_exits_3_unknown_wording(
            self, runner, monkeypatch, fake_wallet):
        routes = ok_routes({
            ("POST", "/wallet/transfer/signed"): httpx.ReadTimeout(
                "read timed out")
        })
        log = install_transport(monkeypatch, routes)
        result = runner.invoke(cli.main, send_args())
        assert_clean_error(result, exit_code=3, needle="result unknown")
        err = stderr_of(result)
        assert "Check the sender balance before trying again" in err
        assert "could pay twice" in err
        assert "Transfer submitted" not in result.output
        assert log.paths().count(("POST", "/wallet/transfer/signed")) == 1

    def test_send_read_timeout_json_mode_reports_unknown(
            self, runner, monkeypatch, fake_wallet):
        routes = ok_routes({
            ("POST", "/wallet/transfer/signed"): httpx.ReadTimeout(
                "read timed out")
        })
        install_transport(monkeypatch, routes)
        result = runner.invoke(cli.main, send_args() + ["--json"])
        assert_clean_error(result, exit_code=3, needle="unknown")
        payload = json.loads(stderr_of(result).strip())
        assert payload["status"] == "unknown"
        assert payload["action"] == "check_balance_before_retry"
        assert "could pay twice" in payload["error"]
        assert "Transfer submitted" not in result.output

    def test_send_400_rejection_no_unknown_wording(
            self, runner, monkeypatch, fake_wallet):
        routes = ok_routes({
            ("POST", "/wallet/transfer/signed"): httpx.Response(
                400, json={"error": "invalid signature"})
        })
        install_transport(monkeypatch, routes)
        result = runner.invoke(cli.main, send_args())
        assert_clean_error(result, exit_code=1, needle="invalid signature")
        err = stderr_of(result)
        assert "result unknown" not in err
        assert "could pay twice" not in err
        assert "Transfer submitted" not in result.output

    def test_send_connect_error_no_unknown_wording(
            self, runner, monkeypatch, fake_wallet):
        routes = ok_routes({
            ("POST", "/wallet/transfer/signed"): httpx.ConnectError("refused")
        })
        install_transport(monkeypatch, routes)
        result = runner.invoke(cli.main, send_args())
        assert_clean_error(result, exit_code=1, needle="Failed to connect")
        err = stderr_of(result)
        assert "result unknown" not in err
        assert "could pay twice" not in err


class TestServerErrorAfterSubmit:
    @pytest.mark.parametrize("status", [500, 502, 504])
    def test_send_5xx_exits_3_unknown_wording(
            self, runner, monkeypatch, fake_wallet, status):
        routes = ok_routes({
            ("POST", "/wallet/transfer/signed"): httpx.Response(
                status, json={"error": "upstream unavailable"})
        })
        log = install_transport(monkeypatch, routes)
        result = runner.invoke(cli.main, send_args())
        assert_clean_error(result, exit_code=3, needle="result unknown")
        err = stderr_of(result)
        assert f"HTTP {status}" in err
        assert "Check the sender balance before trying again" in err
        assert "could pay twice" in err
        assert "Transfer submitted" not in result.output
        assert log.paths().count(("POST", "/wallet/transfer/signed")) == 1

    def test_send_help_documents_exit_3(self, runner):
        result = runner.invoke(cli.main, ["wallet", "send", "--help"])
        assert result.exit_code == 0
        help_text = " ".join(result.output.split())
        assert "3 = result unknown" in help_text
        assert "never auto-retry on 3" in help_text
