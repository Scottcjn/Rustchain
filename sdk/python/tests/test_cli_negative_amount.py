# SPDX-License-Identifier: MIT
"""CLI tests for negative/fractional wallet-send amounts (#bug: positional
AMOUNT starting with '-' was parsed as a Click option, producing exit 2
'No such option' instead of reaching the clean validation path).

After the fix (``type=click.UNPROCESSED`` on the amount argument) the
literal token passes through Click untouched and ``amounts.to_micro_rtc``
validates it, giving exit 1 with 'greater than zero' for negative inputs.
"""

import json

import httpx
import pytest
from click.testing import CliRunner

from rustchain_sdk import cli
from rustchain_sdk.amounts import to_micro_rtc
from rustchain_sdk.client import RustChainClient

NODE = "https://node.fixture.test"
FROM_ADDR = "RTC" + "a" * 40
TO_ADDR = "RTC" + "b" * 40
SEED_WORDS = ["abandon"] * 11 + ["about"]
SEED = " ".join(SEED_WORDS)
PUBKEY_HEX = "ab" * 32
TX_HASH = "deadbeefcafe1234"


class FakeWallet:
    """Wallet stand-in that validates amounts through to_micro_rtc."""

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
        # Mirror the real wallet: validate amount and fee through
        # to_micro_rtc so negative/zero/abc inputs raise ValidationError.
        to_micro_rtc(amount, "amount")
        to_micro_rtc(fee, "fee", allow_zero=True)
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
    except TypeError:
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
    assert "No such option" not in combined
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

    def factory(base_url=None, **_kwargs):
        client = RustChainClient(base_url=base_url or NODE)
        client._client = httpx.AsyncClient(
            base_url=base_url or NODE, transport=httpx.MockTransport(handler)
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


# ---------------------------------------------------------------------------
# Negative / zero / non-numeric amounts reach validation (exit 1)
# ---------------------------------------------------------------------------
class TestNegativeAmountValidation:
    def test_send_amount_negative_minus_5_clean_exit_1(
            self, runner, monkeypatch, fake_wallet):
        install_transport(monkeypatch, ok_routes())
        result = runner.invoke(cli.main, send_args("-5"))
        assert_clean_error(result, exit_code=1, needle="greater than zero")
        assert "No such option" not in stderr_of(result)

    def test_send_amount_negative_minus_0_1_clean_exit_1(
            self, runner, monkeypatch, fake_wallet):
        install_transport(monkeypatch, ok_routes())
        result = runner.invoke(cli.main, send_args("-0.1"))
        assert_clean_error(result, exit_code=1, needle="greater than zero")
        assert "No such option" not in stderr_of(result)

    def test_send_amount_abc_still_exit_1(
            self, runner, monkeypatch, fake_wallet):
        install_transport(monkeypatch, ok_routes())
        result = runner.invoke(cli.main, send_args("abc"))
        assert_clean_error(result, exit_code=1)
        assert "No such option" not in stderr_of(result)

    def test_send_amount_zero_still_exit_1(
            self, runner, monkeypatch, fake_wallet):
        install_transport(monkeypatch, ok_routes())
        result = runner.invoke(cli.main, send_args("0"))
        assert_clean_error(result, exit_code=1, needle="greater than zero")
        assert "No such option" not in stderr_of(result)


# ---------------------------------------------------------------------------
# Happy path unchanged: 0.1 still succeeds
# ---------------------------------------------------------------------------
class TestHappyPathUnchanged:
    def test_send_amount_0_1_still_success(
            self, runner, monkeypatch, fake_wallet):
        install_transport(monkeypatch, ok_routes())
        result = runner.invoke(cli.main, send_args("0.1"))
        assert_ok(result)
        assert "Amount:   0.1 RTC" in result.output