# SPDX-License-Identifier: MIT
"""Click CliRunner test suite for the RustChain Python SDK CLI.

Bounty: Scottcjn/rustchain-bounties#17181 — ``sdk/python/rustchain_sdk/cli.py``
previously had no tests at all.

Coverage
--------
* Every command and option of ``rustchain_sdk.cli:main`` is invoked at least
  once: ``--help`` per group/leaf, success paths against mocked node JSON,
  ``--json`` output parsed and key-checked, human output checked for the
  key figures.
* Error paths (unreachable node, HTTP 4xx/5xx, bad address, bad amount,
  missing required options) must exit non-zero with a message on stderr and
  never a traceback.
* Regression tests pin the *fixed* behaviour for Rustchain#8564 (fractional
  amounts), #8565 (``node status`` / ``epoch info`` grammar), #8566
  (``attest --json`` runs the full flow), #8580 (canonical ``amount_rtc``
  balance rendering) and #8618 (no float money — exact micro-RTC).

Mocking choice (declared in ``sdk/python/requirements-dev.txt``):
``httpx.MockTransport`` behind the *real* ``RustChainClient``, injected by
monkeypatching ``cli.RustChainClient`` with a factory that presets the
transport. No live network is touched. Wallet signing uses a fake wallet
whose ``sign_transfer`` runs the real ``amounts.to_micro_rtc`` validation;
a small set of end-to-end tests uses the real Ed25519 wallet when
``cryptography`` is available.

Two behaviours the CLI does not yet meet are encoded as
``xfail(strict=True)`` so they flip to hard failures the day they are fixed:

* a non-JSON 200 response is mapped by the client to
  ``{"raw_response": ...}`` and the CLI exits 0 instead of failing;
* a seed phrase with the wrong word count raises ``ValueError`` out of
  ``_wallet_send``/``_attest`` (only ``RustChainError`` is converted to a
  clean CLI error), which is a traceback in a real terminal.
"""

import json
import sys
from decimal import Decimal
from pathlib import Path

import pytest

# ---------------------------------------------------------------------------
# Imports. The pure-logic amount tests must also run in minimal environments
# without click/httpx installed (the package __init__ imports the HTTP
# client), so amounts/exceptions fall back to a direct file load. In CI the
# normal package import succeeds and the fallback never runs.
# ---------------------------------------------------------------------------
try:
    from rustchain_sdk.amounts import (
        MICRO_RTC_PER_RTC,
        micro_rtc_to_float,
        micro_rtc_to_str,
        to_micro_rtc,
    )
    from rustchain_sdk.exceptions import ValidationError
except ImportError:  # pragma: no cover - minimal-env fallback
    import importlib.util
    import types

    _sdk_dir = Path(__file__).resolve().parents[1] / "rustchain_sdk"

    # Stub package (without running its httpx-importing __init__) so the
    # relative import inside amounts.py resolves.
    _pkg = types.ModuleType("rustchain_sdk")
    _pkg.__path__ = [str(_sdk_dir)]
    sys.modules.setdefault("rustchain_sdk", _pkg)

    def _load(name):
        spec = importlib.util.spec_from_file_location(
            f"rustchain_sdk.{name}", _sdk_dir / f"{name}.py"
        )
        mod = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = mod
        spec.loader.exec_module(mod)
        return mod

    _exc = _load("exceptions")
    _amounts = _load("amounts")
    MICRO_RTC_PER_RTC = _amounts.MICRO_RTC_PER_RTC
    micro_rtc_to_float = _amounts.micro_rtc_to_float
    micro_rtc_to_str = _amounts.micro_rtc_to_str
    to_micro_rtc = _amounts.to_micro_rtc
    ValidationError = _exc.ValidationError

try:
    import httpx
    from click.testing import CliRunner

    from rustchain_sdk import cli
    from rustchain_sdk.client import DEFAULT_NODE_URL, RustChainClient

    HAS_CLI = True
except ImportError:  # pragma: no cover - click/httpx absent locally
    HAS_CLI = False

requires_cli = pytest.mark.skipif(
    not HAS_CLI, reason="click/httpx not installed in this environment"
)

# ---------------------------------------------------------------------------
# Fixtures and fakes
# ---------------------------------------------------------------------------
NODE = "https://node.fixture.test"
FROM_ADDR = "RTC" + "a" * 40
TO_ADDR = "RTC" + "b" * 40
OTHER_ADDR = "RTC" + "c" * 40
SEED_WORDS = ["abandon"] * 11 + ["about"]
SEED = " ".join(SEED_WORDS)
PUBKEY_HEX = "ab" * 32
TX_HASH = "deadbeefcafe1234"


class FakeWallet:
    """Wallet stand-in with real amount validation via to_micro_rtc."""

    public_key_hex = PUBKEY_HEX
    create_strengths = []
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
    def create(cls, strength=128):
        cls.create_strengths.append(strength)
        words = SEED_WORDS if strength == 128 else SEED_WORDS + SEED_WORDS
        return cls(words=words)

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
        amount_i64 = to_micro_rtc(amount, "amount")
        fee_i64 = to_micro_rtc(fee, "fee", allow_zero=True)
        result = {
            "from": self._address,
            "to": to_address,
            "amount": micro_rtc_to_float(amount_i64),
            "fee": micro_rtc_to_float(fee_i64),
            "amount_i64": amount_i64,
            "fee_i64": fee_i64,
            "timestamp": 1_700_000_000_000,
            "from_address": self._address,
            "to_address": to_address,
            "amount_rtc": micro_rtc_to_float(amount_i64),
            "fee_rtc": micro_rtc_to_float(fee_i64),
            "nonce": 1_700_000_000_000,
            "signature": "02" * 64,
            "public_key": PUBKEY_HEX,
            "memo": memo,
        }
        if chain_id:
            result["chain_id"] = chain_id
        return result

    def export(self):
        return {
            "version": 1,
            "address": self._address,
            "seed_phrase": self._words,
            "derivation_path": "m/44'/0'/0'/0/0",
        }


class MismatchWallet(FakeWallet):
    """Seed phrase derives a different address than the one requested."""

    @classmethod
    def from_seed_phrase(cls, words):
        if len(words) not in (12, 24):
            raise ValueError("Seed phrase must be 12 or 24 words")
        return cls(address=OTHER_ADDR, words=words)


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
        self.requests = []  # (method, path, json_body_or_None, query)
        self.base_urls = []

    def paths(self):
        return [(m, p) for (m, p, _b, _q) in self.requests]

    def body_for(self, method, path):
        for (m, p, body, _q) in self.requests:
            if m == method and p == path:
                return body
        raise AssertionError(f"no {method} {path} request recorded: {self.requests}")


def install_transport(monkeypatch, routes):
    """Route the real RustChainClient through httpx.MockTransport.

    ``routes`` maps (method, path) -> httpx.Response | Exception |
    callable(request) -> Response.
    """
    log = TransportLog()

    def handler(request):
        body = None
        if request.content:
            try:
                body = json.loads(request.content)
            except ValueError:
                body = None
        log.requests.append(
            (request.method, request.url.path, body, dict(request.url.params))
        )
        route = routes.get((request.method, request.url.path))
        if route is None:
            return httpx.Response(
                404, json={"error": f"no fixture route for {request.url.path}"}
            )
        if isinstance(route, Exception):
            raise route
        if callable(route):
            return route(request)
        return route

    def factory(base_url=DEFAULT_NODE_URL, **_kwargs):
        log.base_urls.append(base_url)
        client = RustChainClient(base_url=base_url)
        client._client = httpx.AsyncClient(
            base_url=base_url, transport=httpx.MockTransport(handler)
        )
        return client

    monkeypatch.setattr(cli, "RustChainClient", factory)
    return log


@pytest.fixture()
def runner():
    return make_runner()


@pytest.fixture(autouse=True)
def _reset_fake_wallet():
    FakeWallet.create_strengths = []
    FakeWallet.sign_calls = []
    yield


@pytest.fixture()
def fake_wallet(monkeypatch):
    monkeypatch.setattr(cli, "RustChainWallet", FakeWallet)
    return FakeWallet


def ok_routes(overrides=None):
    """Happy-path node fixture covering every endpoint the CLI calls."""
    routes = {
        ("GET", "/health"): httpx.Response(
            200, json={"status": "ok", "version": "1.2.3", "height": 4242}
        ),
        ("GET", "/epoch"): httpx.Response(
            200,
            json={"epoch_number": 42, "start_time": 1700000000,
                  "end_time": 1700064000, "total_miners": 7},
        ),
        ("GET", "/miners"): httpx.Response(
            200,
            json=[
                {"miner_id": "miner-alpha", "hardware": "fixture-1"},
                {"miner_id": "miner-beta", "hardware": "fixture-2"},
            ],
        ),
        ("GET", "/wallet/balance"): httpx.Response(
            200, json={"amount_i64": 21000000, "amount_rtc": 21,
                       "miner_id": "fixture-miner"}
        ),
        ("GET", "/network/info"): httpx.Response(
            200, json={"chain_id": "rustchain-fixture-1", "network": "fixture"}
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


# ---------------------------------------------------------------------------
# Help, version, parser errors
# ---------------------------------------------------------------------------
@requires_cli
class TestHelpAndVersion:
    @pytest.mark.parametrize(
        "args, needles",
        [
            (["--help"], ["wallet", "node", "epoch", "miners", "attest"]),
            (["wallet", "--help"], ["create", "balance", "send"]),
            (["wallet", "create", "--help"], ["--words", "--json"]),
            (["wallet", "balance", "--help"], ["ADDRESS", "--node", "--json"]),
            (
                ["wallet", "send", "--help"],
                ["FROM_ADDRESS", "TO_ADDRESS", "AMOUNT", "--fee", "--seed",
                 "--node", "--json"],
            ),
            (["node", "--help"], ["status", "--node", "--json"]),
            (["node", "status", "--help"], ["--node", "--json"]),
            (["epoch", "--help"], ["info", "--node", "--json"]),
            (["epoch", "info", "--help"], ["--node", "--json"]),
            (["miners", "--help"], ["list"]),
            (["miners", "list", "--help"], ["--node", "--json"]),
            (["attest", "--help"], ["WALLET_ADDRESS", "--seed", "--node", "--json"]),
        ],
    )
    def test_help_for_every_command(self, runner, args, needles):
        result = runner.invoke(cli.main, args)
        assert_ok(result)
        assert "Usage:" in result.output
        for needle in needles:
            assert needle in result.output, f"{needle!r} missing from {args} help"

    def test_version(self, runner):
        result = runner.invoke(cli.main, ["--version"])
        assert_ok(result)
        assert cli.__version__ in result.output
        assert "rustchain" in result.output

    def test_unknown_command_exits_2(self, runner):
        result = runner.invoke(cli.main, ["bogus-command"])
        assert_clean_error(result, exit_code=2, needle="No such command")

    def test_unknown_option_exits_2(self, runner):
        result = runner.invoke(cli.main, ["wallet", "balance", FROM_ADDR, "--bogus"])
        assert_clean_error(result, exit_code=2, needle="No such option")

    def test_regression_8565_node_status_rejects_extra_argument(self, runner):
        # The documented subcommand exists now, but stray args still fail.
        result = runner.invoke(cli.main, ["node", "status", "extra"])
        assert_clean_error(result, exit_code=2, needle="unexpected extra argument")


# ---------------------------------------------------------------------------
# wallet create
# ---------------------------------------------------------------------------
@requires_cli
class TestWalletCreate:
    def test_create_human_output(self, runner, fake_wallet):
        result = runner.invoke(cli.main, ["wallet", "create"])
        assert_ok(result)
        assert "Wallet created successfully" in result.output
        assert FROM_ADDR in result.output
        assert PUBKEY_HEX in result.output
        assert "Seed Phrase (12 words)" in result.output
        assert "SAVE YOUR SEED PHRASE" in result.output
        assert FakeWallet.create_strengths == [128]

    def test_create_24_words(self, runner, fake_wallet):
        result = runner.invoke(cli.main, ["wallet", "create", "--words", "24"])
        assert_ok(result)
        assert "Seed Phrase (24 words)" in result.output
        assert FakeWallet.create_strengths == [256]

    def test_create_json_output(self, runner, fake_wallet):
        result = runner.invoke(cli.main, ["wallet", "create", "--json"])
        assert_ok(result)
        payload = json.loads(result.output)
        assert payload["address"] == FROM_ADDR
        assert payload["seed_phrase"] == SEED_WORDS
        assert payload["version"] == 1
        assert "derivation_path" in payload

    def test_create_invalid_word_count_exits_1(self, runner, fake_wallet):
        result = runner.invoke(cli.main, ["wallet", "create", "--words", "13"])
        assert_clean_error(result, exit_code=1, needle="must be 12 or 24")

    def test_create_non_integer_words_exits_2(self, runner, fake_wallet):
        result = runner.invoke(cli.main, ["wallet", "create", "--words", "abc"])
        assert_clean_error(result, exit_code=2, needle="Invalid value for '--words'")

    def test_create_with_real_wallet(self, runner):
        pytest.importorskip("cryptography")
        result = runner.invoke(cli.main, ["wallet", "create", "--json"])
        assert_ok(result)
        payload = json.loads(result.output)
        assert payload["address"].startswith("RTC")
        assert len(payload["address"]) == 43
        assert len(payload["seed_phrase"]) == 12


# ---------------------------------------------------------------------------
# wallet balance — includes regression #8580
# ---------------------------------------------------------------------------
@requires_cli
class TestWalletBalance:
    def _invoke(self, runner, monkeypatch, payload, extra=()):
        routes = ok_routes(
            {("GET", "/wallet/balance"): httpx.Response(200, json=payload)}
        )
        log = install_transport(monkeypatch, routes)
        result = runner.invoke(
            cli.main, ["wallet", "balance", FROM_ADDR, "--node", NODE, *extra]
        )
        return result, log

    def test_regression_8580_canonical_amount_rtc(self, runner, monkeypatch):
        result, log = self._invoke(
            runner, monkeypatch,
            {"amount_i64": 21000000, "amount_rtc": 21, "miner_id": "fixture"},
        )
        assert_ok(result)
        assert f"Address:  {FROM_ADDR}" in result.output
        assert "Balance:  21 RTC" in result.output
        assert "Nonce:    unavailable" in result.output
        assert "0 RTC" not in result.output
        # The requested address is what reached the node.
        _m, _p, _b, query = log.requests[0]
        assert query == {"address": FROM_ADDR}
        assert log.base_urls == [NODE]

    def test_regression_8580_legacy_balance_and_nonce(self, runner, monkeypatch):
        result, _ = self._invoke(
            runner, monkeypatch, {"balance": 42, "nonce": 3}
        )
        assert_ok(result)
        assert "Balance:  42 RTC" in result.output
        assert "Nonce:    3" in result.output

    def test_regression_8580_amount_i64_fallback(self, runner, monkeypatch):
        result, _ = self._invoke(runner, monkeypatch, {"amount_i64": 5500000})
        assert_ok(result)
        assert "Balance:  5.5 RTC" in result.output

    def test_regression_8580_missing_fields_render_unavailable(
        self, runner, monkeypatch
    ):
        result, _ = self._invoke(runner, monkeypatch, {"miner_id": "fixture"})
        assert_ok(result)
        assert "Balance:  unavailable" in result.output
        assert "Nonce:    unavailable" in result.output
        assert "0 RTC" not in result.output

    def test_explicit_zero_balance_renders_zero(self, runner, monkeypatch):
        result, _ = self._invoke(
            runner, monkeypatch, {"amount_rtc": 0, "amount_i64": 0}
        )
        assert_ok(result)
        assert "Balance:  0 RTC" in result.output

    def test_balance_json_output_is_exact_payload(self, runner, monkeypatch):
        payload = {"amount_i64": 21000000, "amount_rtc": 21, "miner_id": "fx"}
        result, _ = self._invoke(runner, monkeypatch, payload, extra=("--json",))
        assert_ok(result)
        assert json.loads(result.output) == payload

    def test_balance_default_node_url(self, runner, monkeypatch):
        log = install_transport(monkeypatch, ok_routes())
        result = runner.invoke(cli.main, ["wallet", "balance", FROM_ADDR])
        assert_ok(result)
        assert log.base_urls == [DEFAULT_NODE_URL]

    def test_balance_bad_address_node_400_exits_1(self, runner, monkeypatch):
        routes = ok_routes({
            ("GET", "/wallet/balance"): httpx.Response(
                400, json={"error": "invalid wallet address"}
            )
        })
        install_transport(monkeypatch, routes)
        result = runner.invoke(
            cli.main, ["wallet", "balance", "not-an-address", "--node", NODE]
        )
        assert_clean_error(result, exit_code=1, needle="invalid wallet address")
        assert "API error 400" in stderr_of(result)

    @pytest.mark.parametrize("status", [404, 500, 503])
    def test_balance_http_error_exits_1(self, runner, monkeypatch, status):
        routes = ok_routes({
            ("GET", "/wallet/balance"): httpx.Response(
                status, json={"error": "fixture failure"}
            )
        })
        install_transport(monkeypatch, routes)
        result = runner.invoke(
            cli.main, ["wallet", "balance", FROM_ADDR, "--node", NODE]
        )
        assert_clean_error(result, exit_code=1, needle=f"API error {status}")

    def test_balance_unreachable_node_exits_1(self, runner, monkeypatch):
        routes = ok_routes({
            ("GET", "/wallet/balance"): httpx.ConnectError("Connection refused")
        })
        install_transport(monkeypatch, routes)
        result = runner.invoke(
            cli.main, ["wallet", "balance", FROM_ADDR, "--node", NODE]
        )
        assert_clean_error(result, exit_code=1, needle="Failed to connect")

    def test_balance_missing_address_exits_2(self, runner):
        result = runner.invoke(cli.main, ["wallet", "balance"])
        assert_clean_error(result, exit_code=2, needle="Missing argument 'ADDRESS'")

    @pytest.mark.xfail(
        strict=True,
        reason="client maps non-JSON 200 to {'raw_response': ...}; CLI exits 0 "
               "instead of failing (needs client-level fix)",
    )
    def test_balance_non_json_200_exits_nonzero(self, runner, monkeypatch):
        routes = ok_routes({
            ("GET", "/wallet/balance"): httpx.Response(
                200, text="<html>not json</html>"
            )
        })
        install_transport(monkeypatch, routes)
        result = runner.invoke(
            cli.main, ["wallet", "balance", FROM_ADDR, "--node", NODE]
        )
        assert_clean_error(result, exit_code=1)


# ---------------------------------------------------------------------------
# wallet send — includes regressions #8564 and #8618
# ---------------------------------------------------------------------------
@requires_cli
class TestWalletSend:
    def _invoke(self, runner, monkeypatch, args, routes=None, wallet=FakeWallet):
        monkeypatch.setattr(cli, "RustChainWallet", wallet)
        log = install_transport(monkeypatch, routes or ok_routes())
        result = runner.invoke(cli.main, args)
        return result, log

    def _send_args(self, amount="1", fee=None, extra=()):
        # Options first, positionals last: a dash-prefixed amount (e.g. "-5")
        # would otherwise be parsed by Click as an unknown option (exit 2)
        # instead of reaching amount validation (exit 1).
        args = ["wallet", "send", "--seed", SEED, "--node", NODE]
        if fee is not None:
            args += [f"--fee={fee}"]
        args += list(extra)
        if str(amount).startswith("-"):
            args += ["--"]
        return args + [FROM_ADDR, TO_ADDR, amount]

    def test_send_success_human_output(self, runner, monkeypatch):
        result, log = self._invoke(
            runner, monkeypatch, self._send_args("2", fee="0.01")
        )
        assert_ok(result)
        assert "Transfer submitted" in result.output
        assert f"From:     {FROM_ADDR}" in result.output
        assert f"To:       {TO_ADDR}" in result.output
        assert "Amount:   2 RTC" in result.output
        assert "Fee:      0.01 RTC" in result.output
        assert "Status:   submitted" in result.output
        assert f"TX Hash:  {TX_HASH}" in result.output
        body = log.body_for("POST", "/wallet/transfer/signed")
        assert body["from_address"] == FROM_ADDR
        assert body["to_address"] == TO_ADDR
        assert body["chain_id"] == "rustchain-fixture-1"
        assert body["signature"] == "02" * 64
        assert body["public_key"] == PUBKEY_HEX

    def test_send_success_json_output(self, runner, monkeypatch):
        result, _ = self._invoke(
            runner, monkeypatch, self._send_args("2", extra=("--json",))
        )
        assert_ok(result)
        payload = json.loads(result.output)
        assert payload == {"tx_hash": TX_HASH, "status": "submitted"}

    def test_send_default_fee_is_zero(self, runner, monkeypatch):
        result, log = self._invoke(runner, monkeypatch, self._send_args("3"))
        assert_ok(result)
        assert "Fee:      0 RTC" in result.output
        body = log.body_for("POST", "/wallet/transfer/signed")
        assert body["fee_rtc"] == 0.0

    def test_regression_8564_fractional_amount_and_fee(self, runner, monkeypatch):
        # 0.5 RTC amount and 0.01 RTC fee were rejected by the old int parser.
        result, log = self._invoke(
            runner, monkeypatch, self._send_args("0.5", fee="0.01")
        )
        assert_ok(result)
        body = log.body_for("POST", "/wallet/transfer/signed")
        assert body["amount_rtc"] == 0.5
        assert body["fee_rtc"] == 0.01

    def test_regression_8564_readme_example_10_5(self, runner, monkeypatch):
        result, log = self._invoke(runner, monkeypatch, self._send_args("10.5"))
        assert_ok(result)
        body = log.body_for("POST", "/wallet/transfer/signed")
        assert body["amount_rtc"] == 10.5

    @pytest.mark.parametrize(
        "amount, micro, wire_json",
        [("0.1", 100000, "0.1"), ("0.29", 290000, "0.29"),
         ("10.5", 10500000, "10.5"), ("0.000001", 1, "1e-06"),
         ("1", 1000000, "1.0")],
    )
    def test_regression_8618_amount_serialises_exactly(
        self, runner, monkeypatch, amount, micro, wire_json
    ):
        result, log = self._invoke(runner, monkeypatch, self._send_args(amount))
        assert_ok(result)
        body = log.body_for("POST", "/wallet/transfer/signed")
        # The wire value is the exact 6-decimal amount, never binary noise
        # such as 0.28999999999999998.
        assert json.dumps({"amount_rtc": body["amount_rtc"]}) == (
            f'{{"amount_rtc": {wire_json}}}'
        )
        assert Decimal(str(body["amount_rtc"])) * MICRO_RTC_PER_RTC == micro

    @pytest.mark.parametrize(
        "amount, needle",
        [
            ("abc", "must be a number"),
            ("-5", "must be greater than zero"),
            ("0", "must be greater than zero"),
            ("0.0000001", "more than 6 decimal places"),
            ("1000000000", "too large"),
        ],
    )
    def test_send_bad_amount_exits_1(self, runner, monkeypatch, amount, needle):
        result, log = self._invoke(runner, monkeypatch, self._send_args(amount))
        assert_clean_error(result, exit_code=1, needle=needle)
        # Validation happens before anything is submitted to the node.
        assert ("POST", "/wallet/transfer/signed") not in log.paths()

    @pytest.mark.parametrize(
        "fee, needle",
        [("abc", "must be a number"), ("-0.01", "zero or more"),
         ("0.0000001", "more than 6 decimal places")],
    )
    def test_send_bad_fee_exits_1(self, runner, monkeypatch, fee, needle):
        result, log = self._invoke(
            runner, monkeypatch, self._send_args("1", fee=fee)
        )
        assert_clean_error(result, exit_code=1, needle=needle)
        assert ("POST", "/wallet/transfer/signed") not in log.paths()

    def test_send_missing_seed_exits_2(self, runner):
        result = runner.invoke(
            cli.main, ["wallet", "send", FROM_ADDR, TO_ADDR, "1"]
        )
        assert_clean_error(result, exit_code=2, needle="Missing option '--seed'")

    def test_send_missing_amount_exits_2(self, runner):
        result = runner.invoke(
            cli.main, ["wallet", "send", FROM_ADDR, TO_ADDR, "--seed", SEED]
        )
        assert_clean_error(result, exit_code=2, needle="Missing argument 'AMOUNT'")

    def test_send_seed_address_mismatch_exits_1(self, runner, monkeypatch):
        result, log = self._invoke(
            runner, monkeypatch, self._send_args("1"), wallet=MismatchWallet
        )
        assert_clean_error(result, exit_code=1, needle="Address mismatch")
        assert log.requests == []

    @pytest.mark.xfail(
        strict=True,
        reason="from_seed_phrase ValueError is not converted to a clean CLI "
               "error in _wallet_send (only RustChainError is caught)",
    )
    def test_send_bad_seed_word_count_is_clean_error(self, runner, monkeypatch):
        args = ["wallet", "send", FROM_ADDR, TO_ADDR, "1",
                "--seed", "only three words", "--node", NODE]
        result, _ = self._invoke(runner, monkeypatch, args)
        assert_clean_error(result, exit_code=1, needle="Seed phrase")

    def test_send_node_rejects_transfer_400(self, runner, monkeypatch):
        routes = ok_routes({
            ("POST", "/wallet/transfer/signed"): httpx.Response(
                400, json={"error": "insufficient balance"}
            )
        })
        result, _ = self._invoke(
            runner, monkeypatch, self._send_args("1"), routes=routes
        )
        assert_clean_error(result, exit_code=1, needle="insufficient balance")
        assert "API error 400" in stderr_of(result)

    def test_send_unreachable_node_exits_1(self, runner, monkeypatch):
        routes = ok_routes({
            ("GET", "/network/info"): httpx.ConnectError("Connection refused")
        })
        result, _ = self._invoke(
            runner, monkeypatch, self._send_args("1"), routes=routes
        )
        assert_clean_error(result, exit_code=1, needle="Failed to connect")

    def test_send_invalid_chain_id_from_node_exits_1(self, runner, monkeypatch):
        routes = ok_routes({
            ("GET", "/network/info"): httpx.Response(
                200, json={"chain_id": "bad chain id!"}
            )
        })
        result, _ = self._invoke(
            runner, monkeypatch, self._send_args("1"), routes=routes
        )
        assert_clean_error(result, exit_code=1, needle="invalid chain_id")

    @pytest.mark.xfail(
        strict=True,
        reason="client maps non-JSON 200 to {'raw_response': ...}; CLI exits 0 "
               "instead of failing (needs client-level fix)",
    )
    def test_send_non_json_200_exits_nonzero(self, runner, monkeypatch):
        routes = ok_routes({
            ("POST", "/wallet/transfer/signed"): httpx.Response(
                200, text="gateway splash page"
            )
        })
        result, _ = self._invoke(
            runner, monkeypatch, self._send_args("1"), routes=routes
        )
        assert_clean_error(result, exit_code=1)

    def test_send_end_to_end_real_wallet_signature(self, runner, monkeypatch):
        pytest.importorskip("cryptography")
        from cryptography.hazmat.primitives.asymmetric.ed25519 import (
            Ed25519PublicKey,
        )
        from rustchain_sdk.wallet import RustChainWallet

        wallet = RustChainWallet.from_seed_phrase(SEED_WORDS)
        log = install_transport(monkeypatch, ok_routes())
        result = runner.invoke(
            cli.main,
            ["wallet", "send", wallet.address, TO_ADDR, "0.29",
             "--fee", "0.01", "--seed", SEED, "--node", NODE],
        )
        assert_ok(result)
        body = log.body_for("POST", "/wallet/transfer/signed")
        assert json.dumps({"amount_rtc": body["amount_rtc"]}) == (
            '{"amount_rtc": 0.29}'
        )
        # The signature verifies over the canonical signed message.
        message = json.dumps(
            {
                "from": body["from_address"],
                "to": body["to_address"],
                "amount": body["amount_rtc"],
                "fee": body["fee_rtc"],
                "memo": body.get("memo", ""),
                "nonce": str(body["nonce"]),
                "chain_id": body["chain_id"],
            },
            sort_keys=True, separators=(",", ":"),
        ).encode()
        Ed25519PublicKey.from_public_bytes(
            bytes.fromhex(body["public_key"])
        ).verify(bytes.fromhex(body["signature"]), message)


# ---------------------------------------------------------------------------
# node status / epoch info — includes regression #8565
# ---------------------------------------------------------------------------
@requires_cli
class TestNodeStatus:
    def test_regression_8565_documented_node_status_command(
        self, runner, monkeypatch
    ):
        log = install_transport(monkeypatch, ok_routes())
        result = runner.invoke(cli.main, ["node", "status", "--node", NODE])
        assert_ok(result)
        assert "Node is healthy" in result.output
        assert "status:  ok" in result.output
        assert "version:  1.2.3" in result.output
        assert "height:  4242" in result.output
        assert log.paths() == [("GET", "/health")]
        assert log.base_urls == [NODE]

    def test_regression_8565_bare_node_still_works(self, runner, monkeypatch):
        install_transport(monkeypatch, ok_routes())
        result = runner.invoke(cli.main, ["node", "--node", NODE])
        assert_ok(result)
        assert "Node is healthy" in result.output

    def test_node_status_json_output(self, runner, monkeypatch):
        install_transport(monkeypatch, ok_routes())
        result = runner.invoke(
            cli.main, ["node", "status", "--node", NODE, "--json"]
        )
        assert_ok(result)
        assert json.loads(result.output) == {
            "status": "ok", "version": "1.2.3", "height": 4242
        }

    def test_node_status_non_ok_status(self, runner, monkeypatch):
        routes = ok_routes({
            ("GET", "/health"): httpx.Response(
                200, json={"status": "degraded", "version": "1.2.3"}
            )
        })
        install_transport(monkeypatch, routes)
        result = runner.invoke(cli.main, ["node", "status", "--node", NODE])
        assert_ok(result)
        assert "Node status: degraded" in result.output

    @pytest.mark.parametrize("status", [500, 503])
    def test_node_http_error_exits_1(self, runner, monkeypatch, status):
        routes = ok_routes({
            ("GET", "/health"): httpx.Response(
                status, json={"message": "node under maintenance"}
            )
        })
        install_transport(monkeypatch, routes)
        result = runner.invoke(cli.main, ["node", "status", "--node", NODE])
        assert_clean_error(result, exit_code=1, needle="node under maintenance")
        assert f"API error {status}" in stderr_of(result)

    def test_node_unreachable_exits_1(self, runner, monkeypatch):
        routes = ok_routes({
            ("GET", "/health"): httpx.ConnectError("Connection refused")
        })
        install_transport(monkeypatch, routes)
        result = runner.invoke(cli.main, ["node", "status", "--node", NODE])
        assert_clean_error(result, exit_code=1, needle="Failed to connect")

    @pytest.mark.xfail(
        strict=True,
        reason="client maps non-JSON 200 to {'raw_response': ...}; CLI exits 0 "
               "instead of failing (needs client-level fix)",
    )
    def test_node_non_json_200_exits_nonzero(self, runner, monkeypatch):
        routes = ok_routes({
            ("GET", "/health"): httpx.Response(200, text="not json")
        })
        install_transport(monkeypatch, routes)
        result = runner.invoke(cli.main, ["node", "status", "--node", NODE])
        assert_clean_error(result, exit_code=1)


@requires_cli
class TestEpochInfo:
    def test_regression_8565_documented_epoch_info_command(
        self, runner, monkeypatch
    ):
        log = install_transport(monkeypatch, ok_routes())
        result = runner.invoke(cli.main, ["epoch", "info", "--node", NODE])
        assert_ok(result)
        assert "Epoch Info:" in result.output
        assert "epoch_number:  42" in result.output
        assert "total_miners:  7" in result.output
        assert log.paths() == [("GET", "/epoch")]

    def test_regression_8565_bare_epoch_still_works(self, runner, monkeypatch):
        install_transport(monkeypatch, ok_routes())
        result = runner.invoke(cli.main, ["epoch", "--node", NODE])
        assert_ok(result)
        assert "epoch_number:  42" in result.output

    def test_epoch_json_output(self, runner, monkeypatch):
        install_transport(monkeypatch, ok_routes())
        result = runner.invoke(cli.main, ["epoch", "info", "--node", NODE, "--json"])
        assert_ok(result)
        payload = json.loads(result.output)
        assert payload["epoch_number"] == 42
        assert payload["start_time"] == 1700000000
        assert payload["end_time"] == 1700064000

    @pytest.mark.parametrize("status", [404, 500])
    def test_epoch_http_error_exits_1(self, runner, monkeypatch, status):
        routes = ok_routes({
            ("GET", "/epoch"): httpx.Response(
                status, json={"error": "epoch unavailable"}
            )
        })
        install_transport(monkeypatch, routes)
        result = runner.invoke(cli.main, ["epoch", "info", "--node", NODE])
        assert_clean_error(result, exit_code=1, needle=f"API error {status}")

    def test_epoch_unreachable_exits_1(self, runner, monkeypatch):
        routes = ok_routes({
            ("GET", "/epoch"): httpx.ConnectError("Connection refused")
        })
        install_transport(monkeypatch, routes)
        result = runner.invoke(cli.main, ["epoch", "info", "--node", NODE])
        assert_clean_error(result, exit_code=1, needle="Failed to connect")

    @pytest.mark.xfail(
        strict=True,
        reason="client maps non-JSON 200 to {'raw_response': ...}; CLI exits 0 "
               "instead of failing (needs client-level fix)",
    )
    def test_epoch_non_json_200_exits_nonzero(self, runner, monkeypatch):
        routes = ok_routes({
            ("GET", "/epoch"): httpx.Response(200, text="not json")
        })
        install_transport(monkeypatch, routes)
        result = runner.invoke(cli.main, ["epoch", "info", "--node", NODE])
        assert_clean_error(result, exit_code=1)


# ---------------------------------------------------------------------------
# miners list
# ---------------------------------------------------------------------------
@requires_cli
class TestMinersList:
    def test_miners_list_human_output(self, runner, monkeypatch):
        log = install_transport(monkeypatch, ok_routes())
        result = runner.invoke(cli.main, ["miners", "list", "--node", NODE])
        assert_ok(result)
        assert "Active Miners (2):" in result.output
        assert "miner-alpha" in result.output
        assert "miner-beta" in result.output
        assert log.paths() == [("GET", "/miners")]

    def test_miners_list_json_output(self, runner, monkeypatch):
        install_transport(monkeypatch, ok_routes())
        result = runner.invoke(
            cli.main, ["miners", "list", "--node", NODE, "--json"]
        )
        assert_ok(result)
        payload = json.loads(result.output)
        assert [m["miner_id"] for m in payload] == ["miner-alpha", "miner-beta"]

    def test_miners_list_dict_wrapped_response(self, runner, monkeypatch):
        routes = ok_routes({
            ("GET", "/miners"): httpx.Response(
                200, json={"miners": [{"miner_id": "only-miner"}], "count": 1}
            )
        })
        install_transport(monkeypatch, routes)
        result = runner.invoke(cli.main, ["miners", "list", "--node", NODE])
        assert_ok(result)
        assert "Active Miners (1):" in result.output
        assert "only-miner" in result.output

    def test_miners_list_empty(self, runner, monkeypatch):
        routes = ok_routes({
            ("GET", "/miners"): httpx.Response(200, json=[])
        })
        install_transport(monkeypatch, routes)
        result = runner.invoke(cli.main, ["miners", "list", "--node", NODE])
        assert_ok(result)
        assert "Active Miners (0):" in result.output

    @pytest.mark.parametrize("status", [500, 502])
    def test_miners_http_error_exits_1(self, runner, monkeypatch, status):
        routes = ok_routes({
            ("GET", "/miners"): httpx.Response(
                status, json={"error": "miners unavailable"}
            )
        })
        install_transport(monkeypatch, routes)
        result = runner.invoke(cli.main, ["miners", "list", "--node", NODE])
        assert_clean_error(result, exit_code=1, needle=f"API error {status}")

    def test_miners_unreachable_exits_1(self, runner, monkeypatch):
        routes = ok_routes({
            ("GET", "/miners"): httpx.ConnectError("Connection refused")
        })
        install_transport(monkeypatch, routes)
        result = runner.invoke(cli.main, ["miners", "list", "--node", NODE])
        assert_clean_error(result, exit_code=1, needle="Failed to connect")

    @pytest.mark.xfail(
        strict=True,
        reason="client maps non-JSON 200 to {'raw_response': ...} and "
               "get_miners returns []; CLI exits 0 instead of failing "
               "(needs client-level fix)",
    )
    def test_miners_non_json_200_exits_nonzero(self, runner, monkeypatch):
        routes = ok_routes({
            ("GET", "/miners"): httpx.Response(200, text="not json")
        })
        install_transport(monkeypatch, routes)
        result = runner.invoke(cli.main, ["miners", "list", "--node", NODE])
        assert_clean_error(result, exit_code=1)


# ---------------------------------------------------------------------------
# attest — includes regression #8566
# ---------------------------------------------------------------------------
@requires_cli
class TestAttest:
    def _invoke(self, runner, monkeypatch, extra=(), routes=None,
                wallet=FakeWallet, address=FROM_ADDR, seed=SEED):
        monkeypatch.setattr(cli, "RustChainWallet", wallet)
        log = install_transport(monkeypatch, routes or ok_routes())
        result = runner.invoke(
            cli.main,
            ["attest", address, "--seed", seed, "--node", NODE, *extra],
        )
        return result, log

    def test_attest_human_full_flow(self, runner, monkeypatch):
        result, log = self._invoke(runner, monkeypatch)
        assert_ok(result)
        assert "Requesting attestation challenge" in result.output
        assert "Submitting attestation" in result.output
        assert "Attestation submitted" in result.output
        assert log.paths() == [
            ("GET", "/attestation/status"),
            ("POST", "/attestation/challenge"),
            ("POST", "/attestation/submit"),
        ]
        assert FakeWallet.sign_calls == [b"fixture-challenge-123"]
        body = log.body_for("POST", "/attestation/submit")
        assert body["miner_public_key"] == PUBKEY_HEX
        assert body["challenge_response"] == "fixture-challenge-123"
        assert body["signature"] == "02" * 64

    def test_regression_8566_attest_json_runs_full_pipeline(
        self, runner, monkeypatch
    ):
        # --json must only change rendering, never skip the attestation.
        result, log = self._invoke(runner, monkeypatch, extra=("--json",))
        assert_ok(result)
        assert json.loads(result.output) == {
            "accepted": True, "status": "attested"
        }
        assert log.paths() == [
            ("GET", "/attestation/status"),
            ("POST", "/attestation/challenge"),
            ("POST", "/attestation/submit"),
        ]
        assert FakeWallet.sign_calls == [b"fixture-challenge-123"]

    def test_attest_no_challenge_does_not_submit(self, runner, monkeypatch):
        routes = ok_routes({
            ("POST", "/attestation/challenge"): httpx.Response(200, json={})
        })
        result, log = self._invoke(runner, monkeypatch, routes=routes)
        assert_ok(result)
        assert "No challenge received" in result.output
        assert ("POST", "/attestation/submit") not in log.paths()
        assert FakeWallet.sign_calls == []

    def test_attest_seed_address_mismatch_exits_1(self, runner, monkeypatch):
        result, log = self._invoke(runner, monkeypatch, wallet=MismatchWallet)
        assert_clean_error(result, exit_code=1, needle="Address mismatch")
        assert log.requests == []

    def test_attest_missing_seed_exits_2(self, runner):
        result = runner.invoke(cli.main, ["attest", FROM_ADDR])
        assert_clean_error(result, exit_code=2, needle="Missing option '--seed'")

    def test_attest_missing_address_exits_2(self, runner):
        result = runner.invoke(cli.main, ["attest", "--seed", SEED])
        assert_clean_error(
            result, exit_code=2, needle="Missing argument 'WALLET_ADDRESS'"
        )

    @pytest.mark.xfail(
        strict=True,
        reason="from_seed_phrase ValueError is not converted to a clean CLI "
               "error in _attest (only RustChainError is caught)",
    )
    def test_attest_bad_seed_word_count_is_clean_error(self, runner, monkeypatch):
        result, _ = self._invoke(runner, monkeypatch, seed="only three words")
        assert_clean_error(result, exit_code=1, needle="Seed phrase")

    @pytest.mark.parametrize(
        "route_key",
        [("GET", "/attestation/status"), ("POST", "/attestation/challenge"),
         ("POST", "/attestation/submit")],
    )
    def test_attest_http_error_at_any_step_exits_1(
        self, runner, monkeypatch, route_key
    ):
        routes = ok_routes({
            route_key: httpx.Response(500, json={"error": "attestation down"})
        })
        result, _ = self._invoke(runner, monkeypatch, routes=routes)
        assert_clean_error(result, exit_code=1, needle="API error 500")

    def test_attest_unreachable_exits_1(self, runner, monkeypatch):
        routes = ok_routes({
            ("GET", "/attestation/status"): httpx.ConnectError("refused")
        })
        result, _ = self._invoke(runner, monkeypatch, routes=routes)
        assert_clean_error(result, exit_code=1, needle="Failed to connect")

    @pytest.mark.xfail(
        strict=True,
        reason="client maps non-JSON 200 to {'raw_response': ...}; the empty "
               "challenge path exits 0 instead of failing (needs client fix)",
    )
    def test_attest_non_json_challenge_exits_nonzero(self, runner, monkeypatch):
        routes = ok_routes({
            ("POST", "/attestation/challenge"): httpx.Response(
                200, text="not json"
            )
        })
        result, _ = self._invoke(runner, monkeypatch, routes=routes)
        assert_clean_error(result, exit_code=1)


# ---------------------------------------------------------------------------
# Exact amount handling at the CLI boundary — regression #8618
# (unit-level coverage of amounts.py itself lives in
# rustchain_sdk/tests/test_amounts.py; these pin the CLI-facing contract:
# the string a user types is the exact decimal that gets signed for)
# ---------------------------------------------------------------------------
class TestAmountsExactness:
    @pytest.mark.parametrize(
        "amount, micro, wire_json",
        [("0.1", 100000, "0.1"), ("0.29", 290000, "0.29"),
         ("10.5", 10500000, "10.5"), ("0.01", 10000, "0.01"),
         ("0.000001", 1, "1e-06")],
    )
    def test_cli_amounts_convert_to_exact_micro_rtc(self, amount, micro, wire_json):
        assert to_micro_rtc(amount, "amount") == micro
        assert json.dumps({"amount_rtc": micro_rtc_to_float(micro)}) == (
            f'{{"amount_rtc": {wire_json}}}'
        )
        # The node rebuilds amounts via Decimal(str(value)); that must land
        # back on the exact micro-RTC integer that was signed for.
        assert Decimal(str(micro_rtc_to_float(micro))) * MICRO_RTC_PER_RTC == micro

    def test_regression_8618_send_0_1_serialises_exact_decimal(self):
        # The exact assertion bounty #17181 asks for: 0.1 RTC in, the exact
        # decimal out — 100000 micro-RTC, JSON "0.1", never float noise.
        micro = to_micro_rtc("0.1", "amount")
        assert micro == 100000
        assert json.dumps({"amount_rtc": micro_rtc_to_float(micro)}) == (
            '{"amount_rtc": 0.1}'
        )

    def test_float_binary_noise_never_becomes_money(self):
        # Why the CLI parses amounts as str, not float (#8618):
        # 0.1 + 0.2 == 0.30000000000000004 must be rejected, not rounded
        # into a transfer the user did not ask for.
        with pytest.raises(ValidationError, match="more than 6 decimal places"):
            to_micro_rtc(0.1 + 0.2, "amount")

    def test_micro_rtc_to_str_matches_cli_amount_strings(self):
        for micro, text in [(290000, "0.29"), (100000, "0.1"),
                            (10500000, "10.5"), (1000000, "1")]:
            assert micro_rtc_to_str(micro) == text
