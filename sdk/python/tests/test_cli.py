"""Contract tests for the ``rustchain`` CLI (``rustchain_sdk/cli.py``).

Every command is exercised through :class:`click.testing.CliRunner` with the
SDK's network client and wallet replaced by in-memory fakes: no node, no
sockets, no seed phrases, no keys, ~0.5 s for the whole file.

The point of this file is to be the net under the CLI. The last few weeks of
user-visible bugs (#8564 fractional amounts, #8565 README commands the parser
refuses, #8566 ``attest --json`` never attesting, #8580 ``0 RTC`` for canonical
balances, #8618 float money) were all reachable through these six commands and
none of them had a test.

Regression tests for those issues are written against the *expected* behaviour
and marked ``xfail(strict=True, reason="Rustchain#NNNN")``: they report
``xfailed`` today and turn into a hard failure the day the fix lands, which is
exactly when someone should flip the marker.

Run:
    pytest sdk/python/tests/test_cli.py -v
"""

from __future__ import annotations

import json
import sys
from decimal import Decimal
from pathlib import Path

import pytest
from click.testing import CliRunner

SDK_ROOT = Path(__file__).resolve().parents[1]
if str(SDK_ROOT) not in sys.path:  # allow `pytest sdk/python/tests` from the repo root
    sys.path.insert(0, str(SDK_ROOT))

from rustchain_sdk import __version__  # noqa: E402
from rustchain_sdk import cli as cli_mod  # noqa: E402
from rustchain_sdk.exceptions import APIError, RustChainError  # noqa: E402

SENDER = "RTC1sender0000000000000000000000000000"
RECIPIENT = "RTC1recipient000000000000000000000000"
SEED = " ".join(["abandon"] * 11 + ["about"])


# --------------------------------------------------------------------------
# Fakes — deterministic stand-ins for the network and the key material
# --------------------------------------------------------------------------
class FakeWallet:
    """Minimal RustChainWallet look-alike. Never touches real Ed25519 keys."""

    def __init__(self, address: str = SENDER, words: int = 12):
        self._address = address
        self._words = [f"word{i}" for i in range(words)]

    @property
    def address(self) -> str:
        return self._address

    @property
    def public_key_hex(self) -> str:
        return "ab" * 32

    @property
    def seed_phrase(self) -> list[str]:
        return list(self._words)

    def sign(self, message: bytes) -> bytes:
        assert isinstance(message, bytes)
        return b"\x01" * 64

    def export(self) -> dict:
        return {
            "version": 1,
            "address": self._address,
            "seed_phrase": list(self._words),
            "derivation_path": "m/44'/0'/0'/0/0",
        }

    @classmethod
    def create(cls, strength: int = 128) -> "FakeWallet":
        return cls(words=24 if strength == 256 else 12)

    @classmethod
    def from_seed_phrase(cls, words: list[str]) -> "FakeWallet":
        return cls(address=SENDER)


class FakeClient:
    """Async client double. Records every call so tests can assert on traffic."""

    instances: list["FakeClient"] = []
    raise_on: dict[str, Exception] = {}
    responses: dict[str, object] = {}
    calls: list[tuple[str, dict]] = []
    last_base_url: str | None = None

    def __init__(self, base_url: str = "https://rustchain.org", **kwargs):
        self.base_url = base_url
        FakeClient.last_base_url = base_url
        FakeClient.instances.append(self)

    @classmethod
    def reset(cls) -> None:
        cls.instances = []
        cls.raise_on = {}
        cls.responses = {}
        cls.calls = []
        cls.last_base_url = None

    @classmethod
    def called(cls, name: str) -> list[dict]:
        return [kw for method, kw in cls.calls if method == name]

    async def __aenter__(self) -> "FakeClient":
        return self

    async def __aexit__(self, *args) -> bool:
        return False

    def _record(self, name: str, **kwargs) -> None:
        FakeClient.calls.append((name, kwargs))
        if name in FakeClient.raise_on:
            raise FakeClient.raise_on[name]

    def _respond(self, name: str, default):
        return FakeClient.responses.get(name, default)

    async def health(self):
        self._record("health")
        return self._respond("health", {"status": "ok", "version": "1.1.0", "height": 12_345})

    async def get_epoch(self):
        self._record("get_epoch")
        return self._respond("get_epoch", {"epoch": 42, "blocks_per_epoch": 100, "epoch_pot": 5000})

    async def get_miners(self):
        self._record("get_miners")
        return self._respond("get_miners", [{"id": "m1", "shares": 3}, {"id": "m2", "shares": 1}])

    async def get_balance(self, address):
        self._record("get_balance", address=address)
        return self._respond("get_balance", {"balance": 1500, "nonce": 7})

    async def wallet_transfer_with_wallet(self, wallet, to_address, amount, fee=0, **kw):
        self._record("wallet_transfer_with_wallet", to_address=to_address, amount=amount, fee=fee)
        return self._respond(
            "wallet_transfer_with_wallet", {"tx_hash": "0xdeadbeef", "status": "pending"}
        )

    async def get_attestation_status(self, miner_public_key):
        self._record("get_attestation_status", miner_public_key=miner_public_key)
        return self._respond("get_attestation_status", {"status": "unattested"})

    async def attest_challenge(self, miner_public_key):
        self._record("attest_challenge", miner_public_key=miner_public_key)
        return self._respond("attest_challenge", {"challenge": "nonce-abc"})

    async def attest_submit(self, miner_public_key, challenge_response, signature):
        self._record("attest_submit", challenge_response=challenge_response, signature=signature)
        return self._respond("attest_submit", {"ok": True, "score": 0.99})


@pytest.fixture()
def runner(monkeypatch):
    """CliRunner with the SDK's network client and wallet swapped for fakes."""
    FakeClient.reset()
    monkeypatch.setattr(cli_mod, "RustChainClient", FakeClient)
    monkeypatch.setattr(cli_mod, "RustChainWallet", FakeWallet)
    return CliRunner()


def invoke(runner: CliRunner, args: list[str]):
    return runner.invoke(cli_mod.main, args, catch_exceptions=False)


def text(result) -> str:
    """stdout + stderr, whichever Click version decided to split them."""
    return (result.output or "") + (getattr(result, "stderr", "") or "")


# --------------------------------------------------------------------------
# The group itself — every group must answer --help and list its subcommands
# --------------------------------------------------------------------------
class TestGroup:
    def test_root_help_lists_every_command(self, runner):
        result = invoke(runner, ["--help"])
        assert result.exit_code == 0
        for command in ("wallet", "node", "epoch", "miners", "attest"):
            assert command in result.output, f"{command!r} missing from --help"

    def test_version_comes_from_the_package(self, runner):
        result = invoke(runner, ["--version"])
        assert result.exit_code == 0
        assert __version__ in result.output

    def test_wallet_group_help(self, runner):
        result = invoke(runner, ["wallet", "--help"])
        assert result.exit_code == 0
        for sub in ("create", "balance", "send"):
            assert sub in result.output

    def test_miners_group_help(self, runner):
        result = invoke(runner, ["miners", "--help"])
        assert result.exit_code == 0
        assert "list" in result.output

    def test_unknown_command_fails_with_usage_error(self, runner):
        result = invoke(runner, ["definitely-not-a-command"])
        assert result.exit_code == 2


# --------------------------------------------------------------------------
# wallet create
# --------------------------------------------------------------------------
class TestWalletCreate:
    def test_default_creates_a_12_word_wallet(self, runner):
        result = invoke(runner, ["wallet", "create"])
        assert result.exit_code == 0, text(result)
        assert "Wallet created successfully" in result.output
        assert "Address:" in result.output
        assert "Seed Phrase (12 words):" in result.output
        seed_lines = [ln for ln in result.output.splitlines() if len(ln.split()) == 4]
        assert len(seed_lines) >= 3
        assert "SAVE YOUR SEED PHRASE" in result.output

    def test_24_words_option_is_honoured(self, runner):
        result = invoke(runner, ["wallet", "create", "--words", "24"])
        assert result.exit_code == 0, text(result)
        assert "Seed Phrase (24 words):" in result.output

    def test_json_output_is_parseable_and_has_the_export_keys(self, runner):
        result = invoke(runner, ["wallet", "create", "--json"])
        assert result.exit_code == 0, text(result)
        payload = json.loads(result.output)
        assert payload["address"] == SENDER
        assert payload["version"] == 1
        assert len(payload["seed_phrase"]) == 12

    def test_invalid_word_count_is_rejected_with_exit_code_1(self, runner):
        result = invoke(runner, ["wallet", "create", "--words", "15"])
        assert result.exit_code == 1
        assert "12 or 24" in text(result)

    def test_wallet_failure_is_reported_not_raised(self, runner, monkeypatch):
        def boom(cls, strength=128):
            raise RuntimeError("entropy source unavailable")

        monkeypatch.setattr(FakeWallet, "create", classmethod(boom))
        result = invoke(runner, ["wallet", "create"])
        assert result.exit_code == 1
        assert "Error creating wallet" in text(result)
        assert "entropy source unavailable" in text(result)


# --------------------------------------------------------------------------
# wallet balance
# --------------------------------------------------------------------------
class TestWalletBalance:
    def test_human_output_shows_address_balance_and_nonce(self, runner):
        result = invoke(runner, ["wallet", "balance", SENDER])
        assert result.exit_code == 0, text(result)
        assert SENDER in result.output
        assert "Balance:  1500 RTC" in result.output
        assert "Nonce:    7" in result.output

    def test_json_output_matches_the_node_payload(self, runner):
        result = invoke(runner, ["wallet", "balance", SENDER, "--json"])
        assert result.exit_code == 0, text(result)
        assert json.loads(result.output) == {"balance": 1500, "nonce": 7}

    def test_custom_node_url_is_forwarded_to_the_client(self, runner):
        invoke(runner, ["wallet", "balance", SENDER, "--node", "https://node.example:8080"])
        assert FakeClient.last_base_url == "https://node.example:8080"

    def test_missing_balance_field_defaults_to_zero(self, runner):
        FakeClient.responses["get_balance"] = {}
        result = invoke(runner, ["wallet", "balance", SENDER])
        assert result.exit_code == 0
        assert "Balance:  0 RTC" in result.output

    def test_address_argument_is_required(self, runner):
        result = invoke(runner, ["wallet", "balance"])
        assert result.exit_code == 2

    def test_unreachable_node_exits_1_without_a_traceback(self, runner):
        FakeClient.raise_on["get_balance"] = RustChainError("connection refused")
        result = invoke(runner, ["wallet", "balance", SENDER])
        assert result.exit_code == 1
        assert "Error: connection refused" in text(result)
        assert "Traceback" not in text(result)

    def test_http_404_from_the_node_is_surfaced(self, runner):
        FakeClient.raise_on["get_balance"] = APIError(
            "wallet not found", status_code=404, response_body={"error": "wallet not found"})
        result = invoke(runner, ["wallet", "balance", SENDER])
        assert result.exit_code == 1
        assert "wallet not found" in text(result)
        assert "Traceback" not in text(result)

    def test_non_json_200_response_is_surfaced(self, runner):
        FakeClient.raise_on["get_balance"] = APIError(
            "node returned a non-JSON body", status_code=200)
        result = invoke(runner, ["wallet", "balance", SENDER])
        assert result.exit_code == 1
        assert "non-JSON" in text(result)
        assert "Traceback" not in text(result)

    def test_invalid_address_rejected_by_the_node_is_surfaced(self, runner):
        FakeClient.raise_on["get_balance"] = APIError("invalid wallet address", status_code=400)
        result = invoke(runner, ["wallet", "balance", "not-an-address"])
        assert result.exit_code == 1
        assert "invalid wallet address" in text(result)


@pytest.mark.xfail(strict=True, reason="Rustchain#8580: canonical /wallet/balance uses amount_rtc")
def test_balance_reads_the_canonical_amount_rtc_field(runner):
    FakeClient.responses["get_balance"] = {"amount_rtc": "2.5", "nonce": 3}
    result = invoke(runner, ["wallet", "balance", SENDER])
    assert result.exit_code == 0, text(result)
    assert "2.5 RTC" in result.output, "canonical amount_rtc must not render as 0 RTC"
    assert "Nonce:    3" in result.output


# --------------------------------------------------------------------------
# wallet send
# --------------------------------------------------------------------------
class TestWalletSend:
    def test_transfer_is_signed_and_reported(self, runner):
        result = invoke(runner, ["wallet", "send", SENDER, RECIPIENT, "25", "--seed", SEED])
        assert result.exit_code == 0, text(result)
        assert "Transfer submitted" in result.output
        assert "TX Hash:  0xdeadbeef" in result.output
        assert RECIPIENT in result.output
        assert "Amount:   25 RTC" in result.output

    def test_client_receives_recipient_amount_and_fee(self, runner):
        invoke(runner, ["wallet", "send", SENDER, RECIPIENT, "25", "--fee", "2", "--seed", SEED])
        sent = FakeClient.called("wallet_transfer_with_wallet")
        assert len(sent) == 1
        assert sent[0]["to_address"] == RECIPIENT
        assert sent[0]["amount"] == 25
        assert sent[0]["fee"] == 2

    def test_json_mode_emits_the_client_result(self, runner):
        result = invoke(runner, ["wallet", "send", SENDER, RECIPIENT, "25", "--seed", SEED, "--json"])
        assert result.exit_code == 0, text(result)
        assert json.loads(result.output) == {"tx_hash": "0xdeadbeef", "status": "pending"}

    def test_address_mismatch_aborts_before_any_network_call(self, runner):
        result = invoke(runner, ["wallet", "send", "RTC1someoneelse", RECIPIENT, "25", "--seed", SEED])
        assert result.exit_code == 1
        assert "Address mismatch" in text(result)
        assert FakeClient.calls == []

    def test_seed_phrase_is_required(self, runner):
        result = invoke(runner, ["wallet", "send", SENDER, RECIPIENT, "25"])
        assert result.exit_code == 2
        assert "seed" in text(result).lower()

    def test_non_numeric_amount_is_a_usage_error(self, runner):
        result = invoke(runner, ["wallet", "send", SENDER, RECIPIENT, "abc", "--seed", SEED])
        assert result.exit_code == 2
        assert FakeClient.calls == []

    def test_negative_amount_is_a_usage_error(self, runner):
        result = invoke(runner, ["wallet", "send", SENDER, RECIPIENT, "-5", "--seed", SEED])
        assert result.exit_code == 2
        assert FakeClient.calls == []

    def test_missing_positional_arguments_are_usage_errors(self, runner):
        assert invoke(runner, ["wallet", "send", SENDER]).exit_code == 2

    def test_insufficient_funds_from_the_node_exits_1(self, runner):
        FakeClient.raise_on["wallet_transfer_with_wallet"] = RustChainError("insufficient funds")
        result = invoke(runner, ["wallet", "send", SENDER, RECIPIENT, "25", "--seed", SEED])
        assert result.exit_code == 1
        assert "Error: insufficient funds" in text(result)
        assert "Traceback" not in text(result)

    def test_http_500_on_transfer_is_surfaced(self, runner):
        FakeClient.raise_on["wallet_transfer_with_wallet"] = APIError(
            "internal server error", status_code=500)
        result = invoke(runner, ["wallet", "send", SENDER, RECIPIENT, "25", "--seed", SEED])
        assert result.exit_code == 1
        assert "internal server error" in text(result)


@pytest.mark.xfail(strict=True, reason="Rustchain#8564: amount/fee are Click type=int")
def test_fractional_amount_is_accepted(runner):
    result = invoke(runner, ["wallet", "send", SENDER, RECIPIENT, "10.5", "--seed", SEED])
    assert result.exit_code == 0, text(result)
    assert FakeClient.called("wallet_transfer_with_wallet"), "10.5 RTC never reached the client"


@pytest.mark.xfail(strict=True, reason="Rustchain#8564 / #8618: exact decimal, no binary float")
def test_fractional_amount_keeps_exact_decimal_value(runner):
    invoke(runner, ["wallet", "send", SENDER, RECIPIENT, "0.1", "--seed", SEED])
    sent = FakeClient.called("wallet_transfer_with_wallet")
    assert sent, "0.1 RTC never reached the client"
    assert Decimal(str(sent[0]["amount"])) == Decimal("0.1")


@pytest.mark.xfail(strict=True, reason="no amount validation: 0 RTC is accepted and sent")
def test_zero_amount_is_rejected(runner):
    result = invoke(runner, ["wallet", "send", SENDER, RECIPIENT, "0", "--seed", SEED])
    assert result.exit_code != 0, "0 RTC must not be submitted as a transfer"
    assert FakeClient.called("wallet_transfer_with_wallet") == []


# --------------------------------------------------------------------------
# node
# --------------------------------------------------------------------------
class TestNodeStatus:
    def test_help(self, runner):
        assert invoke(runner, ["node", "--help"]).exit_code == 0

    def test_healthy_node(self, runner):
        result = invoke(runner, ["node"])
        assert result.exit_code == 0, text(result)
        assert "Node is healthy" in result.output
        assert "status:  ok" in result.output
        assert "height:  12345" in result.output

    def test_degraded_node_is_reported_as_a_warning(self, runner):
        FakeClient.responses["health"] = {"status": "syncing", "version": "1.1.0"}
        result = invoke(runner, ["node"])
        assert result.exit_code == 0, text(result)
        assert "Node status: syncing" in result.output
        assert "Node is healthy" not in result.output

    def test_json_mode(self, runner):
        result = invoke(runner, ["node", "--json"])
        assert result.exit_code == 0
        assert json.loads(result.output)["status"] == "ok"

    def test_unreachable_node_exits_1(self, runner):
        FakeClient.raise_on["health"] = RustChainError("connection refused")
        result = invoke(runner, ["node"])
        assert result.exit_code == 1
        assert "connection refused" in text(result)
        assert "Traceback" not in text(result)


@pytest.mark.xfail(strict=True, reason="Rustchain#8565: README documents `rustchain node status`")
def test_node_status_subcommand_documented_in_readme(runner):
    result = invoke(runner, ["node", "status"])
    assert result.exit_code == 0, text(result)
    assert "Node is healthy" in result.output


# --------------------------------------------------------------------------
# epoch
# --------------------------------------------------------------------------
class TestEpochInfo:
    def test_help(self, runner):
        assert invoke(runner, ["epoch", "--help"]).exit_code == 0

    def test_human_output_lists_every_field(self, runner):
        result = invoke(runner, ["epoch"])
        assert result.exit_code == 0, text(result)
        assert "Epoch Info" in result.output
        assert "epoch:  42" in result.output
        assert "epoch_pot:  5000" in result.output

    def test_json_mode_passthrough(self, runner):
        result = invoke(runner, ["epoch", "--json"])
        assert result.exit_code == 0
        assert json.loads(result.output)["epoch"] == 42

    def test_error_exits_1(self, runner):
        FakeClient.raise_on["get_epoch"] = RustChainError("epoch unavailable")
        result = invoke(runner, ["epoch"])
        assert result.exit_code == 1
        assert "Error: epoch unavailable" in text(result)


@pytest.mark.xfail(strict=True, reason="Rustchain#8565: README documents `rustchain epoch info`")
def test_epoch_info_subcommand_documented_in_readme(runner):
    result = invoke(runner, ["epoch", "info"])
    assert result.exit_code == 0, text(result)
    assert "Epoch Info" in result.output


# --------------------------------------------------------------------------
# miners list
# --------------------------------------------------------------------------
class TestMinersList:
    def test_lists_each_miner_with_a_count(self, runner):
        result = invoke(runner, ["miners", "list"])
        assert result.exit_code == 0, text(result)
        assert "Active Miners (2):" in result.output
        assert '"id": "m1"' in result.output
        assert '"id": "m2"' in result.output

    def test_empty_miner_set(self, runner):
        FakeClient.responses["get_miners"] = []
        result = invoke(runner, ["miners", "list"])
        assert result.exit_code == 0
        assert "Active Miners (0):" in result.output

    def test_json_mode_emits_a_list(self, runner):
        result = invoke(runner, ["miners", "list", "--json"])
        assert result.exit_code == 0
        assert isinstance(json.loads(result.output), list)

    def test_error_exits_1(self, runner):
        FakeClient.raise_on["get_miners"] = APIError("miners unavailable", status_code=503)
        result = invoke(runner, ["miners", "list"])
        assert result.exit_code == 1
        assert "miners unavailable" in text(result)


# --------------------------------------------------------------------------
# attest
# --------------------------------------------------------------------------
class TestAttest:
    def test_help(self, runner):
        assert invoke(runner, ["attest", "--help"]).exit_code == 0

    def test_challenge_is_signed_and_submitted_in_order(self, runner):
        result = invoke(runner, ["attest", SENDER, "--seed", SEED])
        assert result.exit_code == 0, text(result)
        assert "Attestation submitted" in result.output
        order = [name for name, _ in FakeClient.calls]
        assert order == ["get_attestation_status", "attest_challenge", "attest_submit"]

    def test_signature_passed_to_the_node_is_hex_encoded(self, runner):
        invoke(runner, ["attest", SENDER, "--seed", SEED])
        submitted = FakeClient.called("attest_submit")[0]
        assert submitted["challenge_response"] == "nonce-abc"
        assert submitted["signature"] == (b"\x01" * 64).hex()

    def test_address_mismatch_aborts_before_any_network_call(self, runner):
        result = invoke(runner, ["attest", "RTC1someoneelse", "--seed", SEED])
        assert result.exit_code == 1
        assert "Address mismatch" in text(result)
        assert FakeClient.calls == []

    def test_missing_challenge_warns_and_skips_submission(self, runner):
        FakeClient.responses["attest_challenge"] = {}
        result = invoke(runner, ["attest", SENDER, "--seed", SEED])
        assert result.exit_code == 0, text(result)
        assert "No challenge received" in result.output
        assert FakeClient.called("attest_submit") == []

    def test_json_mode_prints_the_status_block(self, runner):
        result = invoke(runner, ["attest", SENDER, "--seed", SEED, "--json"])
        assert result.exit_code == 0, text(result)
        assert json.loads(result.output) == {"status": "unattested"}

    def test_network_error_exits_1(self, runner):
        FakeClient.raise_on["get_attestation_status"] = RustChainError("miner unknown")
        result = invoke(runner, ["attest", SENDER, "--seed", SEED])
        assert result.exit_code == 1
        assert "Error: miner unknown" in text(result)
        assert "Traceback" not in text(result)


@pytest.mark.xfail(strict=True, reason="Rustchain#8566: attest --json returns before attesting")
def test_attest_json_still_performs_the_attestation(runner):
    result = invoke(runner, ["attest", SENDER, "--seed", SEED, "--json"])
    assert result.exit_code == 0
    assert FakeClient.called("attest_submit"), "--json must not skip the attestation"


# --------------------------------------------------------------------------
# packaging: the CLI is only installable if its runtime deps are declared
# --------------------------------------------------------------------------
def test_requirements_declare_the_cli_runtime_dependencies():
    """`pip install -r requirements.txt` must be enough to run the CLI.

    cli.py imports click, client.py imports httpx, wallet.py imports
    cryptography. A requirements file that omits them turns the documented
    install into a ModuleNotFoundError.
    """
    req = SDK_ROOT / "requirements.txt"
    if not req.exists():
        pytest.skip("requirements.txt not present (installed-package run)")
    declared = {
        line.split("#")[0].strip().split(">=")[0].split("==")[0].strip().lower()
        for line in req.read_text(encoding="utf-8").splitlines()
        if line.split("#")[0].strip()
    }
    for package in ("click", "httpx", "cryptography"):
        assert package in declared, f"{package!r} is imported but missing from requirements.txt"
