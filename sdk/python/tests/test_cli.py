# SPDX-License-Identifier: MIT
"""Full CLI coverage suite for the RustChain Python SDK (bounty #17181).

Adds ``sdk/python/tests/test_cli.py``: every command and option invoked at
least once, ``--help`` for each group, success paths on a mocked node,
``--json`` output that parses with documented keys, human output that
contains the key figures, and the error paths (unreachable node, non-JSON
200, HTTP 4xx/5xx, bad address, bad amount ``abc``/negative/``0``, missing
required options) -- each exits non-zero with a message on stderr and
never a traceback.

Regression section asserts the *expected* behaviour of #8564, #8565,
#8566, #8580 and #8618 against current ``main`` (all five fixes are
already merged here, so these are plain passing assertions, not xfails).

HTTP is mocked with ``httpx.MockTransport`` behind the real
``RustChainClient``; wallet signing uses a fake wallet whose
``sign_transfer`` mirrors the real contract (amount/fee run through
``amounts.to_micro_rtc`` so money validation is exercised on the real
code path). No live network.
"""

import json
import re

import httpx
import pytest
from click.testing import CliRunner

from rustchain_sdk import amounts, cli
from rustchain_sdk.client import DEFAULT_NODE_URL, RustChainClient
from rustchain_sdk.exceptions import ValidationError

NODE = "https://node.fixture.test"
FROM_ADDR = "RTC" + "a" * 40
TO_ADDR = "RTC" + "b" * 40
SEED_WORDS = ["abandon"] * 11 + ["about"]
SEED = " ".join(SEED_WORDS)
PUBKEY_HEX = "ab" * 32
TX_HASH = "deadbeefcafe1234"


class FakeWallet:
    """Wallet stand-in mirroring the real from_seed_phrase contract.

    Word-count check matches the real wallet; ``sign_transfer`` validates
    amount/fee through the real ``amounts.to_micro_rtc`` (the exact path
    the real wallet uses) and records the wire payload for assertions.
    """

    public_key_hex = PUBKEY_HEX
    sign_calls = []
    last_transfer = None

    def __init__(self, address=FROM_ADDR, words=None):
        self._address = address
        self._words = list(words) if words else list(SEED_WORDS)

    @classmethod
    def create(cls, strength=128):
        return cls(words=list(SEED_WORDS))

    @property
    def address(self):
        return self._address

    @property
    def seed_phrase(self):
        return self._words

    def export(self):
        return {
            "address": self._address,
            "public_key_hex": self.public_key_hex,
            "seed_phrase": list(self._words),
        }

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
        amount_micro = amounts.to_micro_rtc(amount, "amount")
        fee_micro = amounts.to_micro_rtc(fee, "fee", allow_zero=True)
        type(self).last_transfer = {
            "to_address": to_address,
            "amount_micro": amount_micro,
            "fee_micro": fee_micro,
        }
        type(self).sign_calls.append((to_address, amount, fee))
        return {
            "from_address": self._address,
            "to_address": to_address,
            "amount_rtc": amounts.micro_rtc_to_float(amount_micro),
            "fee_rtc": amounts.micro_rtc_to_float(fee_micro),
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


def assert_ok(result):
    assert result.exit_code == 0, f"exit {result.exit_code}: {result.output}"
    assert result.exception is None or isinstance(result.exception, SystemExit)
    assert "Traceback" not in result.output


def assert_clean_error(result, exit_code=1, needle=None):
    assert result.exit_code == exit_code, (
        f"expected exit {exit_code}, got {result.exit_code}: {result.output}"
    )
    combined = result.output + stderr_of(result)
    assert "Traceback" not in combined, f"traceback leaked: {combined}"
    assert result.exception is None or isinstance(result.exception, SystemExit), (
        f"unexpected exception leaked: {result.exception!r}"
    )
    assert stderr_of(result).strip(), "expected a message on stderr"
    if needle is not None:
        assert needle in stderr_of(result), (
            f"{needle!r} not in stderr: {stderr_of(result)!r}")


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
    monkeypatch.setattr("rustchain_sdk.client.RustChainClient", factory)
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
    FakeWallet.last_transfer = None
    yield


@pytest.fixture()
def fake_wallet(monkeypatch):
    monkeypatch.setattr(cli, "RustChainWallet", FakeWallet)
    return FakeWallet


def send_args(amount="1", seed=SEED):
    args = ["wallet", "send", FROM_ADDR, TO_ADDR, "--seed", seed, "--node", NODE]
    if amount.startswith("-"):
        # Negative positional amounts: Click would otherwise parse '-5' as
        # an option. A trailing '--' stops option parsing only after the
        # real options (--seed/--node) have already been consumed.
        args += ["--", amount]
    else:
        args.append(amount)
    return args


def attest_args(seed=SEED):
    return ["attest", FROM_ADDR, "--seed", seed, "--node", NODE]


# ---------------------------------------------------------------------------
# 1. Every command and option: --help coverage
# ---------------------------------------------------------------------------
class TestHelpCoverage:
    @pytest.mark.parametrize(
        "args",
        [
            ["--help"],
            ["wallet", "--help"],
            ["node", "--help"],
            ["epoch", "--help"],
            ["miners", "--help"],
            ["wallet", "create", "--help"],
            ["wallet", "balance", "--help"],
            ["wallet", "send", "--help"],
            ["node", "status", "--help"],
            ["epoch", "info", "--help"],
            ["miners", "list", "--help"],
            ["attest", "--help"],
        ],
    )
    def test_help_exits_zero(self, runner, args):
        assert_ok(runner.invoke(cli.main, args))

    def test_main_help_lists_commands(self, runner):
        result = runner.invoke(cli.main, ["--help"])
        assert_ok(result)
        for name in ("wallet", "node", "epoch", "miners", "attest"):
            assert name in result.output


# ---------------------------------------------------------------------------
# 1. Success paths with a mocked node: human output + --json keys
# ---------------------------------------------------------------------------
class TestSuccessPaths:
    def test_wallet_create_human(self, runner, monkeypatch):
        monkeypatch.setattr(cli, "RustChainWallet", FakeWallet)
        result = runner.invoke(cli.main, ["wallet", "create"])
        assert_ok(result)
        assert "Wallet created successfully!" in result.output
        assert "Seed Phrase (12 words):" in result.output

    def test_wallet_create_json(self, runner, monkeypatch):
        monkeypatch.setattr(cli, "RustChainWallet", FakeWallet)
        result = runner.invoke(cli.main, ["wallet", "create", "--json"])
        assert_ok(result)
        payload = json.loads(result.output.strip())
        assert "address" in payload and isinstance(payload["address"], str)
        assert isinstance(payload.get("seed_phrase"), list)

    def test_wallet_create_bad_word_count(self, runner, monkeypatch):
        monkeypatch.setattr(cli, "RustChainWallet", FakeWallet)
        result = runner.invoke(cli.main, ["wallet", "create", "--words", "13"])
        assert_clean_error(result, exit_code=1, needle="Error creating wallet")

    def test_wallet_balance_canonical_human(self, runner, monkeypatch):
        install_transport(monkeypatch, ok_routes())
        result = runner.invoke(
            cli.main, ["wallet", "balance", FROM_ADDR, "--node", NODE])
        assert_ok(result)
        assert "Address:  " + FROM_ADDR in result.output
        assert "Balance:  21 RTC" in result.output
        assert "Nonce:    3" in result.output

    def test_wallet_balance_canonical_json(self, runner, monkeypatch):
        install_transport(monkeypatch, ok_routes())
        result = runner.invoke(
            cli.main, ["wallet", "balance", FROM_ADDR, "--node", NODE, "--json"])
        assert_ok(result)
        payload = json.loads(result.output.strip())
        assert payload["amount_rtc"] == 21

    def test_wallet_balance_legacy_human(self, runner, monkeypatch):
        install_transport(monkeypatch, ok_routes({
            ("GET", "/wallet/balance"): httpx.Response(
                200, json={"balance": 42, "nonce": 3})}))
        result = runner.invoke(
            cli.main, ["wallet", "balance", FROM_ADDR, "--node", NODE])
        assert_ok(result)
        assert "Balance:  42 RTC" in result.output

    def test_wallet_balance_unavailable_never_zero_rtc(self, runner, monkeypatch):
        install_transport(monkeypatch, ok_routes({
            ("GET", "/wallet/balance"): httpx.Response(
                200, json={"miner_id": "fixture-miner"})}))
        result = runner.invoke(
            cli.main, ["wallet", "balance", FROM_ADDR, "--node", NODE])
        assert_ok(result)
        assert "Balance:  unavailable" in result.output
        assert "Nonce:    unavailable" in result.output
        assert "0 RTC" not in result.output

    def test_wallet_send_human(self, runner, monkeypatch, fake_wallet):
        install_transport(monkeypatch, ok_routes())
        result = runner.invoke(cli.main, send_args("0.1"))
        assert_ok(result)
        assert "Transfer submitted!" in result.output
        assert "Amount:   0.1 RTC" in result.output
        assert "Fee:      0 RTC" in result.output
        assert TX_HASH in result.output

    def test_wallet_send_json(self, runner, monkeypatch, fake_wallet):
        install_transport(monkeypatch, ok_routes())
        result = runner.invoke(cli.main, send_args("0.1") + ["--json"])
        assert_ok(result)
        payload = json.loads(result.output.strip())
        assert payload["tx_hash"] == TX_HASH
        assert payload["status"] == "submitted"

    def test_node_status_human(self, runner, monkeypatch):
        install_transport(monkeypatch, ok_routes())
        result = runner.invoke(cli.main, ["node", "status", "--node", NODE])
        assert_ok(result)
        assert "Node is healthy" in result.output
        assert "version:  1.2.3" in result.output

    def test_node_group_default_invokes_status(self, runner, monkeypatch):
        install_transport(monkeypatch, ok_routes())
        result = runner.invoke(cli.main, ["node", "--node", NODE])
        assert_ok(result)
        assert "Node is healthy" in result.output

    def test_node_status_json(self, runner, monkeypatch):
        install_transport(monkeypatch, ok_routes())
        result = runner.invoke(cli.main, ["node", "status", "--node", NODE, "--json"])
        assert_ok(result)
        payload = json.loads(result.output.strip())
        assert payload["status"] == "ok"
        assert payload["version"] == "1.2.3"

    def test_epoch_info_human(self, runner, monkeypatch):
        install_transport(monkeypatch, ok_routes())
        result = runner.invoke(cli.main, ["epoch", "info", "--node", NODE])
        assert_ok(result)
        assert "Epoch Info:" in result.output
        assert "epoch_number:  42" in result.output

    def test_epoch_group_default_invokes_info(self, runner, monkeypatch):
        install_transport(monkeypatch, ok_routes())
        result = runner.invoke(cli.main, ["epoch", "--node", NODE])
        assert_ok(result)
        assert "epoch_number:  42" in result.output

    def test_epoch_info_json(self, runner, monkeypatch):
        install_transport(monkeypatch, ok_routes())
        result = runner.invoke(cli.main, ["epoch", "info", "--node", NODE, "--json"])
        assert_ok(result)
        payload = json.loads(result.output.strip())
        assert payload["epoch_number"] == 42

    def test_miners_list_human(self, runner, monkeypatch):
        install_transport(monkeypatch, ok_routes())
        result = runner.invoke(cli.main, ["miners", "list", "--node", NODE])
        assert_ok(result)
        assert "Active Miners (1):" in result.output
        assert "miner-alpha" in result.output

    def test_miners_list_json(self, runner, monkeypatch):
        install_transport(monkeypatch, ok_routes())
        result = runner.invoke(cli.main, ["miners", "list", "--node", NODE, "--json"])
        assert_ok(result)
        payload = json.loads(result.output.strip())
        assert isinstance(payload, list) and payload[0]["miner_id"] == "miner-alpha"

    def test_attest_human(self, runner, monkeypatch, fake_wallet):
        log = install_transport(monkeypatch, ok_routes())
        result = runner.invoke(cli.main, attest_args())
        assert_ok(result)
        assert "Attestation submitted!" in result.output
        assert ("POST", "/attestation/challenge") in log.paths()
        assert ("POST", "/attestation/submit") in log.paths()
        assert FakeWallet.sign_calls == [b"fixture-challenge-123"]

    def test_attest_json_full_pipeline(self, runner, monkeypatch, fake_wallet):
        log = install_transport(monkeypatch, ok_routes())
        result = runner.invoke(cli.main, attest_args() + ["--json"])
        assert_ok(result)
        payload = json.loads(result.output.strip())
        assert payload == {"accepted": True, "status": "attested"}
        # #8566: --json must still run the whole pipeline, not skip it.
        assert ("POST", "/attestation/challenge") in log.paths()
        assert ("POST", "/attestation/submit") in log.paths()
        assert FakeWallet.sign_calls == [b"fixture-challenge-123"]


# ---------------------------------------------------------------------------
# 2. Error paths: non-zero exit, message on stderr, never a traceback
# ---------------------------------------------------------------------------
class TestErrorPaths:
    def test_unreachable_node_exits_1(self, runner, monkeypatch):
        install_transport(monkeypatch, ok_routes({
            ("GET", "/health"): httpx.ConnectError("refused")}))
        result = runner.invoke(cli.main, ["node", "status", "--node", NODE])
        assert_clean_error(result, exit_code=1, needle="Failed to connect")

    def test_balance_http_400_exits_1(self, runner, monkeypatch):
        install_transport(monkeypatch, ok_routes({
            ("GET", "/wallet/balance"): httpx.Response(
                400, json={"error": "bad address"})}))
        result = runner.invoke(
            cli.main, ["wallet", "balance", FROM_ADDR, "--node", NODE])
        assert_clean_error(result, exit_code=1, needle="400")

    def test_miners_http_500_exits_1(self, runner, monkeypatch):
        install_transport(monkeypatch, ok_routes({
            ("GET", "/miners"): httpx.Response(
                500, json={"error": "upstream unavailable"})}))
        result = runner.invoke(cli.main, ["miners", "list", "--node", NODE])
        assert_clean_error(result, exit_code=1, needle="500")

    def test_epoch_non_json_200_exits_1(self, runner, monkeypatch):
        install_transport(monkeypatch, ok_routes({
            ("GET", "/epoch"): httpx.Response(200, text="not json")}))
        result = runner.invoke(cli.main, ["epoch", "info", "--node", NODE])
        assert_clean_error(result, exit_code=1, needle="non-JSON")

    def test_send_5xx_after_submit_exits_3_unknown(self, runner, monkeypatch,
                                                   fake_wallet):
        install_transport(monkeypatch, ok_routes({
            ("POST", "/wallet/transfer/signed"): httpx.Response(
                503, json={"error": "upstream unavailable"})}))
        result = runner.invoke(cli.main, send_args())
        assert_clean_error(result, exit_code=3, needle="result unknown")
        err = stderr_of(result)
        assert "Check the sender balance before trying again" in err
        assert "could pay twice" in err

    def test_send_non_json_200_exits_3(self, runner, monkeypatch, fake_wallet):
        install_transport(monkeypatch, ok_routes({
            ("POST", "/wallet/transfer/signed"): httpx.Response(
                200, text="gateway splash page")}))
        result = runner.invoke(cli.main, send_args())
        assert_clean_error(result, exit_code=3, needle="non-JSON")
        assert "Transfer submitted" not in result.output

    def test_bad_address_mismatch_exits_1(self, runner, monkeypatch, fake_wallet):
        install_transport(monkeypatch, ok_routes())
        wrong_from = "RTC" + "x" * 40
        result = runner.invoke(
            cli.main, ["wallet", "send", wrong_from, TO_ADDR, "1",
                       "--seed", SEED, "--node", NODE])
        assert_clean_error(result, exit_code=1, needle="Address mismatch")

    def test_bad_seed_word_count_exits_1(self, runner, monkeypatch, fake_wallet):
        install_transport(monkeypatch, ok_routes())
        result = runner.invoke(cli.main, send_args(seed="only three words"))
        assert_clean_error(result, exit_code=1, needle="Seed phrase")

    def test_empty_seed_exits_1(self, runner, monkeypatch, fake_wallet):
        install_transport(monkeypatch, ok_routes())
        result = runner.invoke(cli.main, send_args(seed=""))
        assert_clean_error(result, exit_code=1, needle="Seed phrase")

    def test_amount_abc_exits_1(self, runner, monkeypatch, fake_wallet):
        install_transport(monkeypatch, ok_routes())
        result = runner.invoke(cli.main, send_args("abc"))
        assert_clean_error(result, exit_code=1, needle="must be a number")

    def test_amount_negative_exits_1(self, runner, monkeypatch, fake_wallet):
        install_transport(monkeypatch, ok_routes())
        result = runner.invoke(cli.main, send_args("-5"))
        assert_clean_error(result, exit_code=1, needle="greater than zero")

    def test_amount_zero_exits_1(self, runner, monkeypatch, fake_wallet):
        install_transport(monkeypatch, ok_routes())
        result = runner.invoke(cli.main, send_args("0"))
        assert_clean_error(result, exit_code=1, needle="greater than zero")

    def test_amount_seven_decimals_exits_1(self, runner, monkeypatch, fake_wallet):
        install_transport(monkeypatch, ok_routes())
        result = runner.invoke(cli.main, send_args("0.1234567"))
        assert_clean_error(result, exit_code=1, needle="more than 6 decimal places")

    def test_fee_negative_exits_1(self, runner, monkeypatch, fake_wallet):
        install_transport(monkeypatch, ok_routes())
        result = runner.invoke(cli.main, send_args("1") + ["--fee", "-0.1"])
        assert_clean_error(result, exit_code=1, needle="zero or more")

    def test_missing_seed_exits_2(self, runner):
        result = runner.invoke(cli.main, ["wallet", "send", FROM_ADDR, TO_ADDR, "1"])
        assert result.exit_code == 2
        assert "missing option" in stderr_of(result).lower()
        assert "Traceback" not in (result.output + stderr_of(result))

    def test_attest_missing_seed_exits_2(self, runner):
        result = runner.invoke(cli.main, ["attest", FROM_ADDR])
        assert result.exit_code == 2
        assert "Traceback" not in (result.output + stderr_of(result))

    def test_balance_missing_address_exits_2(self, runner):
        result = runner.invoke(cli.main, ["wallet", "balance"])
        assert result.exit_code == 2
        assert "Traceback" not in (result.output + stderr_of(result))


# ---------------------------------------------------------------------------
# 3. Regressions for #8564 / #8565 / #8566 / #8580 / #8618 (expected
#    behaviour; all five fixes are merged on current main, so these are
#    plain passing assertions)
# ---------------------------------------------------------------------------
class TestRegressions:
    def test_8564_fractional_amount_and_fee_accepted(self, runner, monkeypatch,
                                                    fake_wallet):
        install_transport(monkeypatch, ok_routes())
        result = runner.invoke(
            cli.main,
            ["wallet", "send", FROM_ADDR, TO_ADDR, "0.5", "--fee", "0.01",
             "--seed", SEED, "--node", NODE])
        assert_ok(result)
        assert "Amount:   0.5 RTC" in result.output
        assert "Fee:      0.01 RTC" in result.output
        wire = FakeWallet.last_transfer
        assert wire is not None
        assert wire["amount_micro"] == 500000
        assert wire["fee_micro"] == 10000

    def test_8565_node_and_epoch_group_defaults(self, runner, monkeypatch):
        log = install_transport(monkeypatch, ok_routes())
        assert_ok(runner.invoke(cli.main, ["node", "--node", NODE]))
        assert_ok(runner.invoke(cli.main, ["epoch", "--node", NODE]))
        assert ("GET", "/health") in log.paths()
        assert ("GET", "/epoch") in log.paths()

    def test_8566_attest_json_does_not_skip_pipeline(self, runner, monkeypatch,
                                                     fake_wallet):
        log = install_transport(monkeypatch, ok_routes())
        result = runner.invoke(cli.main, attest_args() + ["--json"])
        assert_ok(result)
        assert ("POST", "/attestation/challenge") in log.paths()
        assert ("POST", "/attestation/submit") in log.paths()
        assert FakeWallet.sign_calls == [b"fixture-challenge-123"]
        assert json.loads(result.output.strip())["accepted"] is True

    def test_8580_canonical_not_zero_rtc(self, runner, monkeypatch):
        install_transport(monkeypatch, ok_routes({
            ("GET", "/wallet/balance"): httpx.Response(
                200, json={"amount_rtc": 21, "nonce": 3})}))
        result = runner.invoke(
            cli.main, ["wallet", "balance", FROM_ADDR, "--node", NODE])
        assert_ok(result)
        assert "Balance:  21 RTC" in result.output
        assert "0 RTC" not in result.output

    def test_8580_legacy_balance_not_zero_rtc(self, runner, monkeypatch):
        install_transport(monkeypatch, ok_routes({
            ("GET", "/wallet/balance"): httpx.Response(
                200, json={"balance": 42, "nonce": 3})}))
        result = runner.invoke(
            cli.main, ["wallet", "balance", FROM_ADDR, "--node", NODE])
        assert_ok(result)
        assert "Balance:  42 RTC" in result.output

    def test_8618_exact_decimal_serialisation(self, runner, monkeypatch,
                                              fake_wallet):
        install_transport(monkeypatch, ok_routes())
        result = runner.invoke(cli.main, send_args("0.1"))
        assert_ok(result)
        # The wire payload carries the exact 6-decimal value, no float noise.
        wire = FakeWallet.last_transfer
        assert wire is not None
        assert wire["amount_micro"] == 100000
        assert amounts.micro_rtc_to_str(wire["amount_micro"]) == "0.1"
        # The human output line is exactly "0.1 RTC" (issue #8618: no float
        # artefacts like 0.100000 or 0.30000000000000004 on the money path).
        assert re.search(r"Amount:\s+0\.1 RTC\b", result.output)

    def test_8618_amounts_module_contract(self):
        assert amounts.to_micro_rtc("0.1") == 100000
        assert amounts.to_micro_rtc(0.29) == 290000
        assert amounts.to_micro_rtc("0.29") == 290000
        assert amounts.micro_rtc_to_str(290000) == "0.29"
        with pytest.raises(ValidationError):
            amounts.to_micro_rtc(0.1 + 0.2)  # binary noise -> rejected
        with pytest.raises(ValidationError):
            amounts.to_micro_rtc(True)  # bools are not amounts
        with pytest.raises(ValidationError):
            amounts.to_micro_rtc("1e9")  # out of ledger range


# ---------------------------------------------------------------------------
# 4. The flag itself is wired: --version works and exits 0
# ---------------------------------------------------------------------------
class TestVersionFlag:
    def test_version_flag(self, runner):
        result = runner.invoke(cli.main, ["--version"])
        assert_ok(result)
        assert "rustchain" in result.output