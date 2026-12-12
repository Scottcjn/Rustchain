"""Unit tests for the RustChain CLI (``rustchain_sdk.cli``).

Everything here runs offline: the async client is replaced by a fake that
returns canned payloads, so no node, network or credentials are needed.
"""

import json

import pytest
from click.testing import CliRunner

from rustchain_sdk import cli as cli_mod
from rustchain_sdk.exceptions import ConnectionError as RTCConnectionError
from rustchain_sdk.exceptions import RustChainError
from rustchain_sdk.wallet import RustChainWallet


# ────────────────────────────── fakes ──────────────────────────────


class FakeClient:
    """Minimal stand-in for RustChainClient used through the async with block."""

    payloads = {}
    error = None

    def __init__(self, base_url=None, *args, **kwargs):
        self.base_url = base_url

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def _answer(self, name):
        if self.error is not None:
            raise self.error
        return self.payloads[name]

    async def health(self):
        return await self._answer("health")

    async def get_epoch(self):
        return await self._answer("epoch")

    async def get_miners(self):
        return await self._answer("miners")

    async def get_balance(self, address):
        return await self._answer("balance")

    async def get_attestation_status(self, public_key):
        return await self._answer("attest_status")

    async def attest_challenge(self, public_key):
        return await self._answer("attest_challenge")

    async def attest_submit(self, public_key, challenge, signature):
        return await self._answer("attest_submit")

    async def wallet_transfer_with_wallet(self, wallet, to_address, amount, fee):
        return await self._answer("transfer")


@pytest.fixture()
def runner():
    return CliRunner()


@pytest.fixture()
def fake(monkeypatch):
    """Install FakeClient and give each test a fresh payload/error slot."""
    FakeClient.payloads = {
        "health": {"status": "ok", "version": "1.1.0", "height": 42},
        "epoch": {"epoch": 7, "started_at": "2026-12-01T00:00:00Z", "reward": "50"},
        "miners": [
            {"miner_id": "m-1", "online": True},
            {"miner_id": "m-2", "online": True},
        ],
        "balance": {"balance": "123.5", "nonce": 3},
        "attest_status": {"attested": False, "score": 0},
        "attest_challenge": {"challenge": "deadbeef"},
        "attest_submit": {"accepted": True, "tx_hash": "abc123"},
        "transfer": {"status": "submitted", "tx_hash": "ff00aa"},
    }
    FakeClient.error = None
    monkeypatch.setattr(cli_mod, "RustChainClient", FakeClient)
    return FakeClient


def _json(result):
    return json.loads(result.output)


# ───────────────────────--help for every command ───────────────────────


@pytest.mark.parametrize(
    "argv",
    [
        ["--help"],
        ["wallet", "--help"],
        ["wallet", "create", "--help"],
        ["wallet", "balance", "--help"],
        ["wallet", "send", "--help"],
        ["node", "--help"],
        ["epoch", "--help"],
        ["miners", "--help"],
        ["miners", "list", "--help"],
        ["attest", "--help"],
    ],
)
def test_help_pages_render(runner, argv):
    result = runner.invoke(cli_mod.main, argv)
    assert result.exit_code == 0
    assert "Usage" in result.output


def test_version_flag(runner):
    result = runner.invoke(cli_mod.main, ["--version"])
    assert result.exit_code == 0
    assert "rustchain" in result.output.lower()


# ───────────────────────────── wallet create ─────────────────────────────


def test_wallet_create_human_output(runner, fake):
    result = runner.invoke(cli_mod.main, ["wallet", "create"])
    assert result.exit_code == 0
    assert "Wallet created successfully" in result.output
    assert "Address:" in result.output
    assert "Seed Phrase (12 words)" in result.output


def test_wallet_create_json(runner, fake):
    result = runner.invoke(cli_mod.main, ["wallet", "create", "--json"])
    assert result.exit_code == 0
    data = _json(result)
    assert data["version"] == 1
    assert data["address"]
    assert len(data["seed_phrase"]) == 12


def test_wallet_create_24_words(runner, fake):
    result = runner.invoke(cli_mod.main, ["wallet", "create", "--words", "24", "--json"])
    assert result.exit_code == 0
    assert len(_json(result)["seed_phrase"]) == 24


def test_wallet_create_rejects_bad_word_count(runner, fake):
    result = runner.invoke(cli_mod.main, ["wallet", "create", "--words", "13"])
    assert result.exit_code == 1
    assert "must be 12 or 24" in result.output


# ──────────────────────────── wallet balance ────────────────────────────


def test_wallet_balance_human(runner, fake):
    result = runner.invoke(cli_mod.main, ["wallet", "balance", "RTCabc"])
    assert result.exit_code == 0
    assert "RTCabc" in result.output
    assert "123.5 RTC" in result.output
    assert "Nonce:" in result.output


def test_wallet_balance_json(runner, fake):
    result = runner.invoke(cli_mod.main, ["wallet", "balance", "RTCabc", "--json"])
    assert result.exit_code == 0
    assert _json(result) == {"balance": "123.5", "nonce": 3}


def test_wallet_balance_error_exits_nonzero(runner, fake):
    fake.error = RTCConnectionError("node down")
    result = runner.invoke(cli_mod.main, ["wallet", "balance", "RTCabc"])
    assert result.exit_code == 1
    assert "Error" in result.output


# ───────────────────────────── wallet send ─────────────────────────────


def test_wallet_send_rejects_seed_address_mismatch(runner, fake):
    other = RustChainWallet.create()
    result = runner.invoke(
        cli_mod.main,
        [
            "wallet",
            "send",
            "RTCsomeoneelse",
            "RTCdest",
            "10",
            "--seed",
            " ".join(other.seed_phrase),
        ],
    )
    assert result.exit_code == 1
    assert "Address mismatch" in result.output


def test_wallet_send_success_human(runner, fake):
    wallet = RustChainWallet.create()
    result = runner.invoke(
        cli_mod.main,
        [
            "wallet",
            "send",
            wallet.address,
            "RTCdest",
            "10",
            "--fee",
            "2",
            "--seed",
            " ".join(wallet.seed_phrase),
        ],
    )
    assert result.exit_code == 0
    assert "Transfer submitted" in result.output
    assert "ff00aa" in result.output
    assert "10 RTC" in result.output


def test_wallet_send_success_json(runner, fake):
    wallet = RustChainWallet.create()
    result = runner.invoke(
        cli_mod.main,
        [
            "wallet",
            "send",
            wallet.address,
            "RTCdest",
            "10",
            "--seed",
            " ".join(wallet.seed_phrase),
            "--json",
        ],
    )
    assert result.exit_code == 0
    assert _json(result)["tx_hash"] == "ff00aa"


def test_wallet_send_requires_seed_option(runner, fake):
    result = runner.invoke(cli_mod.main, ["wallet", "send", "a", "b", "1"])
    assert result.exit_code != 0
    assert "--seed" in result.output


# ────────────────────────────── node status ──────────────────────────────


def test_node_status_healthy(runner, fake):
    result = runner.invoke(cli_mod.main, ["node"])
    assert result.exit_code == 0
    assert "healthy" in result.output
    assert "version:  1.1.0" in result.output


def test_node_status_unhealthy(runner, fake):
    fake.payloads["health"] = {"status": "degraded", "version": "1.1.0"}
    result = runner.invoke(cli_mod.main, ["node"])
    assert result.exit_code == 0
    assert "degraded" in result.output


def test_node_status_json(runner, fake):
    result = runner.invoke(cli_mod.main, ["node", "--json"])
    assert result.exit_code == 0
    assert _json(result)["status"] == "ok"


def test_node_status_error(runner, fake):
    fake.error = RustChainError("boom")
    result = runner.invoke(cli_mod.main, ["node"])
    assert result.exit_code == 1
    assert "Error" in result.output


# ─────────────────────────────── epoch ───────────────────────────────


def test_epoch_info_human(runner, fake):
    result = runner.invoke(cli_mod.main, ["epoch"])
    assert result.exit_code == 0
    assert "Epoch Info" in result.output
    assert "epoch:  7" in result.output


def test_epoch_info_json(runner, fake):
    result = runner.invoke(cli_mod.main, ["epoch", "--json"])
    assert result.exit_code == 0
    assert _json(result)["epoch"] == 7


# ────────────────────────────── miners list ──────────────────────────────


def test_miners_list_human(runner, fake):
    result = runner.invoke(cli_mod.main, ["miners", "list"])
    assert result.exit_code == 0
    assert "Active Miners (2)" in result.output
    assert "m-1" in result.output


def test_miners_list_json(runner, fake):
    result = runner.invoke(cli_mod.main, ["miners", "list", "--json"])
    assert result.exit_code == 0
    assert len(_json(result)) == 2


def test_miners_list_error(runner, fake):
    fake.error = RTCConnectionError("down")
    result = runner.invoke(cli_mod.main, ["miners", "list"])
    assert result.exit_code == 1


# ─────────────────────────────── attest ───────────────────────────────


def test_attest_json_path_prints_status_and_stops(runner, fake):
    wallet = RustChainWallet.create()
    result = runner.invoke(
        cli_mod.main,
        ["attest", wallet.address, "--seed", " ".join(wallet.seed_phrase), "--json"],
    )
    assert result.exit_code == 0
    assert _json(result)["attested"] is False


def test_attest_human_without_challenge(runner, fake):
    fake.payloads["attest_challenge"] = {"challenge": ""}
    wallet = RustChainWallet.create()
    result = runner.invoke(
        cli_mod.main,
        ["attest", wallet.address, "--seed", " ".join(wallet.seed_phrase)],
    )
    assert result.exit_code == 0
    assert "No challenge received" in result.output


def test_attest_human_success(runner, fake):
    wallet = RustChainWallet.create()
    result = runner.invoke(
        cli_mod.main,
        ["attest", wallet.address, "--seed", " ".join(wallet.seed_phrase)],
    )
    assert result.exit_code == 0
    assert "Requesting attestation challenge" in result.output
    assert "Attestation submitted" in result.output
    assert "abc123" in result.output


def test_attest_rejects_seed_address_mismatch(runner, fake):
    other = RustChainWallet.create()
    result = runner.invoke(
        cli_mod.main,
        ["attest", "RTCnotmine", "--seed", " ".join(other.seed_phrase)],
    )
    assert result.exit_code == 1
    assert "Address mismatch" in result.output


def test_attest_error_exits_nonzero(runner, fake):
    fake.error = RustChainError("attestation rejected")
    wallet = RustChainWallet.create()
    result = runner.invoke(
        cli_mod.main,
        ["attest", wallet.address, "--seed", " ".join(wallet.seed_phrase)],
    )
    assert result.exit_code == 1
    assert "Error" in result.output
