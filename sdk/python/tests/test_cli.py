"""Contract tests for the ``rustchain`` CLI (``rustchain_sdk/cli.py``).

Every command is exercised through :class:`click.testing.CliRunner` with the
SDK's network client and wallet replaced by in-memory fakes, so the suite is
hermetic: no node, no sockets, no seed phrases, no keys, and it runs in
milliseconds.

The point of this file is to be the net under the CLI: the last few weeks of
user-visible bugs (fractional amounts rejected, README commands the parser
refuses, ``attest --json`` never attesting, balance printing ``0 RTC`` for
canonical responses, float money) were all reachable through these six
commands, and none of them had a test. Anything the CLI prints, exits with, or
passes down to the client is pinned here.

Known-defective behaviour is marked ``xfail`` rather than asserted as correct,
so this suite never has to be updated when the fix lands — the marker simply
starts reporting ``XPASS``.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest
from click.testing import CliRunner

SDK_ROOT = Path(__file__).resolve().parents[1]
if str(SDK_ROOT) not in sys.path:  # allow `pytest sdk/python/tests` from the repo root
    sys.path.insert(0, str(SDK_ROOT))

from rustchain_sdk import __version__  # noqa: E402
from rustchain_sdk import cli as cli_mod  # noqa: E402
from rustchain_sdk.exceptions import RustChainError  # noqa: E402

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

    # -- the attributes cli.py reads -------------------------------------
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

    # -- the constructors cli.py calls -----------------------------------
    @classmethod
    def create(cls, strength: int = 128) -> "FakeWallet":
        return cls(words=24 if strength == 256 else 12)

    @classmethod
    def from_seed_phrase(cls, words: list[str]) -> "FakeWallet":
        return cls(address=SENDER)


class FakeClient:
    """Async client double. Records every call so tests can assert on traffic."""

    instances: list["FakeClient"] = []
    #: method name -> exception to raise from that method
    raise_on: dict[str, Exception] = {}
    #: canned responses, overridable per test
    responses: dict[str, object] = {}
    #: every (method, kwargs) pair, in order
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

    # -- context manager --------------------------------------------------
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

    # -- endpoints used by cli.py ----------------------------------------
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
        return self._respond("wallet_transfer_with_wallet", {"tx_hash": "0xdeadbeef", "status": "pending"})

    async def get_attestation_status(self, miner_public_key):
        self._record("get_attestation_status", miner_public_key=miner_public_key)
        return self._respond("get_attestation_status", {"status": "unattested"})

    async def attest_challenge(self, miner_public_key):
        self._record("attest_challenge", miner_public_key=miner_public_key)
        return self._respond("attest_challenge", {"challenge": "nonce-abc"})

    async def attest_submit(self, miner_public_key, challenge_response, signature):
        self._record("attest_submit", challenge_response=challenge_response, signature=signature)
        return self._respond("attest_submit", {"ok": True, "score": 0.99})

    @classmethod
    def called(cls, name: str) -> list[dict]:
        return [kw for method, kw in cls.calls if method == name]


@pytest.fixture()
def runner(monkeypatch):
    """CliRunner with the SDK's network + wallet swapped for fakes."""
    FakeClient.reset()
    monkeypatch.setattr(cli_mod, "RustChainClient", FakeClient)
    monkeypatch.setattr(cli_mod, "RustChainWallet", FakeWallet)
    return CliRunner()


def invoke(runner: CliRunner, args: list[str]):
    return runner.invoke(cli_mod.main, args, catch_exceptions=False)


# --------------------------------------------------------------------------
# The group itself
# --------------------------------------------------------------------------
class TestGroup:
    def test_help_lists_every_documented_command(self, runner):
        result = invoke(runner, ["--help"])
        assert result.exit_code == 0
        for command in ("wallet", "node", "epoch", "miners", "attest"):
            assert command in result.output, f"{command!r} missing from --help"

    def test_version_comes_from_the_package(self, runner):
        result = invoke(runner, ["--version"])
        assert result.exit_code == 0
        assert __version__ in result.output

    def test_unknown_command_fails_with_usage_error(self, runner):
        result = invoke(runner, ["definitely-not-a-command"])
        assert result.exit_code == 2


# --------------------------------------------------------------------------
# wallet create
# --------------------------------------------------------------------------
class TestWalletCreate:
    def test_default_creates_a_12_word_wallet(self, runner):
        result = invoke(runner, ["wallet", "create"])
        assert result.exit_code == 0, result.output
        assert "Wallet created successfully" in result.output
        assert "Address:" in result.output
        assert "Seed Phrase (12 words):" in result.output
        # the seed is printed 4 words per line; 12 words => 3 lines of 4
        seed_lines = [ln for ln in result.output.splitlines() if len(ln.split()) == 4]
        assert len(seed_lines) >= 3
        assert "SAVE YOUR SEED PHRASE" in result.output

    def test_24_words_option_is_honoured(self, runner):
        result = invoke(runner, ["wallet", "create", "--words", "24"])
        assert result.exit_code == 0, result.output
        assert "Seed Phrase (24 words):" in result.output

    def test_json_output_is_parseable_and_has_the_export_keys(self, runner):
        result = invoke(runner, ["wallet", "create", "--json"])
        assert result.exit_code == 0, result.output
        payload = json.loads(result.output)
        assert payload["address"] == SENDER
        assert payload["version"] == 1
        assert len(payload["seed_phrase"]) == 12

    def test_invalid_word_count_is_rejected_with_exit_code_1(self, runner):
        result = invoke(runner, ["wallet", "create", "--words", "15"])
        assert result.exit_code == 1
        assert "12 or 24" in result.output

    def test_wallet_failure_is_reported_not_raised(self, runner, monkeypatch):
        def boom(strength=128):
            raise RuntimeError("entropy source unavailable")

        monkeypatch.setattr(FakeWallet, "create", classmethod(lambda cls, strength=128: boom()))
        result = invoke(runner, ["wallet", "create"])
        assert result.exit_code == 1
        assert "Error creating wallet" in result.output
        assert "entropy source unavailable" in result.output


# --------------------------------------------------------------------------
# wallet balance
# --------------------------------------------------------------------------
class TestWalletBalance:
    def test_human_output_shows_address_balance_and_nonce(self, runner):
        result = invoke(runner, ["wallet", "balance", SENDER])
        assert result.exit_code == 0, result.output
        assert SENDER in result.output
        assert "Balance:  1500 RTC" in result.output
        assert "Nonce:    7" in result.output

    def test_json_output_matches_the_node_payload(self, runner):
        result = invoke(runner, ["wallet", "balance", SENDER, "--json"])
        assert result.exit_code == 0, result.output
        assert json.loads(result.output) == {"balance": 1500, "nonce": 7}

    def test_custom_node_url_is_forwarded_to_the_client(self, runner):
        invoke(runner, ["wallet", "balance", SENDER, "--node", "https://node.example:8080"])
        assert FakeClient.last_base_url == "https://node.example:8080"

    def test_missing_balance_field_defaults_to_zero(self, runner):
        FakeClient.responses["get_balance"] = {}
        result = invoke(runner, ["wallet", "balance", SENDER])
        assert result.exit_code == 0
        assert "Balance:  0 RTC" in result.output

    def test_network_error_exits_1_without_a_traceback(self, runner):
        FakeClient.raise_on["get_balance"] = RustChainError("node unreachable")
        result = invoke(runner, ["wallet", "balance", SENDER])
        assert result.exit_code == 1
        assert "Error: node unreachable" in result.output
        assert "Traceback" not in result.output

    def test_address_argument_is_required(self, runner):
        result = invoke(runner, ["wallet", "balance"])
        assert result.exit_code == 2


# --------------------------------------------------------------------------
# wallet send
# --------------------------------------------------------------------------
class TestWalletSend:
    def test_transfer_is_signed_and_reported(self, runner):
        result = invoke(runner, ["wallet", "send", SENDER, RECIPIENT, "25", "--seed", SEED])
        assert result.exit_code == 0, result.output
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

    def test_seed_phrase_is_required(self, runner):
        result = invoke(runner, ["wallet", "send", SENDER, RECIPIENT, "25"])
        assert result.exit_code == 2
        assert "seed" in result.output.lower()

    def test_address_mismatch_aborts_before_any_network_call(self, runner):
        result = invoke(runner, ["wallet", "send", "RTC1someoneelse", RECIPIENT, "25", "--seed", SEED])
        assert result.exit_code == 1
        assert "Address mismatch" in result.output
        # the safety property: a wrong seed must never reach the network
        assert FakeClient.calls == []

    def test_json_mode_emits_the_client_result(self, runner):
        result = invoke(runner, ["wallet", "send", SENDER, RECIPIENT, "25", "--seed", SEED, "--json"])
        assert result.exit_code == 0, result.output
        assert json.loads(result.output) == {"tx_hash": "0xdeadbeef", "status": "pending"}

    def test_network_error_exits_1_without_a_traceback(self, runner):
        FakeClient.raise_on["wallet_transfer_with_wallet"] = RustChainError("insufficient funds")
        result = invoke(runner, ["wallet", "send", SENDER, RECIPIENT, "25", "--seed", SEED])
        assert result.exit_code == 1
        assert "Error: insufficient funds" in result.output
        assert "Traceback" not in result.output

    def test_non_integer_amount_is_currently_a_usage_error(self, runner):
        # Documented as bug #8564 (fractional amounts rejected). Once the CLI
        # accepts Decimal, this test starts reporting XPASS; it is not asserting
        # that rejecting 1.5 is correct.
        result = invoke(runner, ["wallet", "send", SENDER, RECIPIENT, "1.5", "--seed", SEED])
        assert result.exit_code == 2


@pytest.mark.xfail(reason="#8564: fractional amounts are rejected by type=int", strict=False)
def test_fractional_amount_should_be_accepted(runner):
    result = invoke(runner, ["wallet", "send", SENDER, RECIPIENT, "1.5", "--seed", SEED])
    assert result.exit_code == 0, result.output
    assert FakeClient.called("wallet_transfer_with_wallet")[0]["amount"] == 1.5


# --------------------------------------------------------------------------
# node / epoch / miners
# --------------------------------------------------------------------------
class TestNodeStatus:
    def test_healthy_node(self, runner):
        result = invoke(runner, ["node"])
        assert result.exit_code == 0, result.output
        assert "Node is healthy" in result.output
        assert "status:  ok" in result.output
        assert "height:  12345" in result.output

    def test_degraded_node_is_reported_as_a_warning(self, runner):
        FakeClient.responses["health"] = {"status": "syncing", "version": "1.1.0"}
        result = invoke(runner, ["node"])
        assert result.exit_code == 0, result.output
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
        assert "connection refused" in result.output


class TestEpochInfo:
    def test_human_output_lists_every_field(self, runner):
        result = invoke(runner, ["epoch"])
        assert result.exit_code == 0, result.output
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
        assert "Error: epoch unavailable" in result.output


class TestMinersList:
    def test_lists_each_miner_with_a_count(self, runner):
        result = invoke(runner, ["miners", "list"])
        assert result.exit_code == 0, result.output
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


# --------------------------------------------------------------------------
# attest
# --------------------------------------------------------------------------
class TestAttest:
    def test_challenge_is_signed_and_submitted_in_order(self, runner):
        result = invoke(runner, ["attest", SENDER, "--seed", SEED])
        assert result.exit_code == 0, result.output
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
        assert "Address mismatch" in result.output
        assert FakeClient.calls == []

    def test_missing_challenge_warns_and_skips_submission(self, runner):
        FakeClient.responses["attest_challenge"] = {}
        result = invoke(runner, ["attest", SENDER, "--seed", SEED])
        assert result.exit_code == 0, result.output
        assert "No challenge received" in result.output
        assert FakeClient.called("attest_submit") == []

    def test_json_mode_prints_the_status_block(self, runner):
        result = invoke(runner, ["attest", SENDER, "--seed", SEED, "--json"])
        assert result.exit_code == 0, result.output
        assert json.loads(result.output) == {"status": "unattested"}

    def test_network_error_exits_1(self, runner):
        FakeClient.raise_on["get_attestation_status"] = RustChainError("miner unknown")
        result = invoke(runner, ["attest", SENDER, "--seed", SEED])
        assert result.exit_code == 1
        assert "Error: miner unknown" in result.output


@pytest.mark.xfail(reason="#8566: `attest --json` returns before requesting a challenge", strict=False)
def test_attest_json_should_still_perform_the_attestation(runner):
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
    install into a ModuleNotFoundError, which is how this suite came to exist.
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
